# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Large uploads survive short object-store outages.

A firmware image upload once failed mid-copy when the store's container
restarted: its DNS name vanished, the single PUT's few quick retries ran out,
and the whole file was lost. ``put_object_stream`` now uploads large bodies in
parts and retries each request with backoff. These tests fake the store
inside botocore (a ``before-send`` hook answers every request), inject
connection failures, and check what reaches the store.
"""

from __future__ import annotations

import io
import re
from typing import Any

import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import EndpointConnectionError

from apps.api.services import s3_client
from apps.api.services.s3_client import S3Connection, put_object_stream

MIB = 1024 * 1024

CONN = S3Connection(
    endpoint_url="http://store.test:9000",
    region="us-east-1",
    access_key_id="test-key",
    secret_access_key="test-secret",
)


class _Raw:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def stream(self, **_kwargs: Any):
        yield self._body


def _ok(url: str, body: bytes = b"", headers: dict[str, str] | None = None) -> AWSResponse:
    return AWSResponse(url, 200, headers or {}, _Raw(body))


class FakeStore:
    """Answers S3 requests in-process; ``fail[(operation, part)]`` = failures left."""

    def __init__(self) -> None:
        self.fail: dict[tuple[str, int | None], int] = {}
        self.attempts: list[tuple[str, int | None]] = []
        self.parts: dict[int, bytes] = {}
        self.put_body: bytes | None = None
        self.completed = False
        self.aborted = False

    def handle(self, request: Any, **_kwargs: Any) -> AWSResponse:
        url = request.url
        method = request.method
        part_match = re.search(r"partNumber=(\d+)", url)
        part = int(part_match.group(1)) if part_match else None
        if method == "POST" and "uploads" in url and "uploadId" not in url:
            op = "CreateMultipartUpload"
        elif method == "PUT" and part is not None:
            op = "UploadPart"
        elif method == "POST" and "uploadId" in url:
            op = "CompleteMultipartUpload"
        elif method == "DELETE" and "uploadId" in url:
            op = "AbortMultipartUpload"
        elif method == "PUT":
            op = "PutObject"
        else:
            raise AssertionError(f"unexpected request {method} {url}")
        self.attempts.append((op, part))

        left = self.fail.get((op, part), 0)
        if left:
            self.fail[(op, part)] = left - 1
            raise EndpointConnectionError(endpoint_url=url)

        body = request.body
        data = body.read() if hasattr(body, "read") else (body or b"")
        if op == "CreateMultipartUpload":
            return _ok(
                url,
                b"<InitiateMultipartUploadResult><Bucket>b</Bucket><Key>k</Key>"
                b"<UploadId>up-1</UploadId></InitiateMultipartUploadResult>",
            )
        if op == "UploadPart":
            assert part is not None
            self.parts[part] = bytes(data)
            return _ok(url, headers={"ETag": f'"etag-{part}"'})
        if op == "CompleteMultipartUpload":
            self.completed = True
            return _ok(
                url,
                b"<CompleteMultipartUploadResult><Bucket>b</Bucket><Key>k</Key>"
                b'<ETag>"done-3"</ETag></CompleteMultipartUploadResult>',
            )
        if op == "AbortMultipartUpload":
            self.aborted = True
            return AWSResponse(url, 204, {}, _Raw(b""))
        self.put_body = bytes(data)
        return _ok(url, headers={"ETag": '"single"'})

    def assembled(self) -> bytes:
        return b"".join(self.parts[n] for n in sorted(self.parts))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    real_get_client = s3_client.get_s3_client

    def _client(conn=None, *, config_overrides=None):
        client = real_get_client(conn, config_overrides=config_overrides)
        client.meta.events.register_first("before-send.s3", fake.handle)
        return client

    monkeypatch.setattr(s3_client, "get_s3_client", _client)
    # No real waiting between retries.
    monkeypatch.setattr(
        "botocore.retries.standard.ExponentialBackoff.delay_amount", lambda *_a, **_k: 0
    )
    # Smallest parts S3 allows (s3transfer enforces 5 MiB), so a test body
    # spans several of them without being large.
    monkeypatch.setattr(s3_client, "MULTIPART_THRESHOLD_BYTES", 5 * MIB)
    monkeypatch.setattr(s3_client, "MULTIPART_CHUNK_BYTES", 5 * MIB)
    monkeypatch.setattr(s3_client, "MULTIPART_MAX_CONCURRENCY", 1)
    return fake


PAYLOAD = bytes(range(256)) * (11 * MIB // 256)  # 11 MiB -> parts of 5, 5 and 1 MiB


def test_large_body_goes_up_in_parts(store: FakeStore) -> None:
    put_object_stream("b", "k", io.BytesIO(PAYLOAD), "application/octet-stream", conn=CONN)

    assert store.completed
    assert sorted(store.parts) == [1, 2, 3]
    assert store.assembled() == PAYLOAD
    assert store.put_body is None


def test_small_body_is_a_single_put(store: FakeStore) -> None:
    put_object_stream("b", "k", io.BytesIO(b"tiny"), "text/plain", conn=CONN)

    assert store.put_body == b"tiny"
    assert not store.parts


def test_store_outage_mid_upload_retries_only_the_failed_part(store: FakeStore) -> None:
    # The store vanishes while part 2 is in flight, long enough to exhaust
    # the old five-attempt budget, then comes back.
    store.fail[("UploadPart", 2)] = 6

    put_object_stream("b", "k", io.BytesIO(PAYLOAD), None, conn=CONN)

    assert store.completed
    assert store.assembled() == PAYLOAD
    assert store.attempts.count(("UploadPart", 1)) == 1
    assert store.attempts.count(("UploadPart", 2)) == 7
    assert store.attempts.count(("UploadPart", 3)) == 1


def test_lasting_outage_raises_unreachable_and_aborts(store: FakeStore) -> None:
    store.fail[("UploadPart", 2)] = 10_000

    with pytest.raises(s3_client.STORE_UNREACHABLE_ERRORS):
        put_object_stream("b", "k", io.BytesIO(PAYLOAD), None, conn=CONN)

    assert store.attempts.count(("UploadPart", 2)) == s3_client.UPLOAD_RETRY_MAX_ATTEMPTS
    assert not store.completed
    # No orphaned parts left behind on the store.
    assert store.aborted
