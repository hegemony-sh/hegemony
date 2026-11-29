# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Wire-protocol round trip against a real S3-compatible store.

Every other S3 test in the suite mocks boto3, so nothing there would notice a
store that rejects path-style SigV4, mangles ETags, or refuses a presigned URL
signed for the external hostname. This module runs the platform's own helpers
(``services.s3_client`` and ``services.storage.bootstrap``) against a live
endpoint and is skipped unless one is configured::

    HEGEMONY_TEST_S3_ENDPOINT=http://127.0.0.1:9000 \\
    HEGEMONY_TEST_S3_ACCESS_KEY_ID=objectstoreadmin \\
    HEGEMONY_TEST_S3_SECRET_ACCESS_KEY=objectstoreadmin \\
    uv run pytest tests/integration

ci-heavy.yml runs it against the bundled Versity S3 Gateway image.
"""

from __future__ import annotations

import hashlib
import io
import os
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

ENDPOINT = os.environ.get("HEGEMONY_TEST_S3_ENDPOINT", "")
ACCESS_KEY = os.environ.get("HEGEMONY_TEST_S3_ACCESS_KEY_ID", "objectstoreadmin")
SECRET_KEY = os.environ.get("HEGEMONY_TEST_S3_SECRET_ACCESS_KEY", "objectstoreadmin")
REGION = os.environ.get("HEGEMONY_TEST_S3_REGION", "us-east-1")
# A hostname the store has never heard of: presigned URLs are signed for it and
# the request is then delivered to the real endpoint with this Host header,
# which is exactly what HEGEMONY_S3_EXTERNAL_URL does through a port mapping
# or a reverse proxy.
EXTERNAL_URL = os.environ.get("HEGEMONY_TEST_S3_EXTERNAL_URL", "http://objectstore.test:9000")

pytestmark = pytest.mark.skipif(
    not ENDPOINT, reason="HEGEMONY_TEST_S3_ENDPOINT is not set; no live S3 store to test"
)


@pytest.fixture
def conn():
    from apps.api.services.s3_client import S3Connection

    return S3Connection(
        endpoint_url=ENDPOINT,
        region=REGION,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        external_url=EXTERNAL_URL,
        is_platform=True,
    )


@pytest.fixture
def bucket(conn) -> Iterator[str]:
    """A fresh bucket per test, emptied and removed afterwards."""
    from apps.api.services.s3_client import get_s3_client
    from apps.api.services.storage.bootstrap import ensure_bucket

    client = get_s3_client(conn)
    name = f"hegemony-test-{uuid.uuid4().hex[:12]}"
    assert ensure_bucket(client, name, region=REGION) == "created"
    yield name
    listing = client.list_objects_v2(Bucket=name)
    for obj in listing.get("Contents", []):
        client.delete_object(Bucket=name, Key=obj["Key"])
    client.delete_bucket(Bucket=name)


def _fetch_as(url: str) -> httpx.Response:
    """GET a URL signed for EXTERNAL_URL by sending it to ENDPOINT with that Host."""
    signed = urlsplit(url)
    real = urlsplit(ENDPOINT)
    target = urlunsplit((real.scheme, real.netloc, signed.path, signed.query, ""))
    return httpx.get(target, headers={"Host": signed.netloc}, timeout=30.0)


class TestBucketBootstrap:
    def test_ensure_bucket_is_idempotent(self, conn, bucket: str) -> None:
        from apps.api.services.s3_client import get_s3_client
        from apps.api.services.storage.bootstrap import ensure_bucket

        client = get_s3_client(conn)
        assert ensure_bucket(client, bucket, region=REGION) == "present"
        client.head_bucket(Bucket=bucket)

    def test_seed_bucket_uploads_once(self, conn, bucket: str, tmp_path: Path) -> None:
        from apps.api.services.s3_client import get_object_info, get_s3_client
        from apps.api.services.storage.bootstrap import seed_bucket

        (tmp_path / "firmware").mkdir()
        (tmp_path / "firmware" / "image.bin").write_bytes(b"\x01" * 4096)
        (tmp_path / "readme.txt").write_text("golden")
        client = get_s3_client(conn)

        assert seed_bucket(client, bucket, tmp_path) == (2, 0, 0)
        assert seed_bucket(client, bucket, tmp_path) == (0, 2, 0)

        # Same size, different bytes: the ETag comparison catches it.
        (tmp_path / "readme.txt").write_text("silver")
        assert seed_bucket(client, bucket, tmp_path) == (1, 1, 0)
        assert (
            b"".join(
                __import__("apps.api.services.s3_client", fromlist=["stream_object"]).stream_object(
                    bucket, "readme.txt", conn=conn
                )
            )
            == b"silver"
        )

        info = get_object_info(bucket, "firmware/image.bin", conn=conn)
        assert info["content_length"] == 4096
        assert info["content_type"] == "application/octet-stream"
        assert get_object_info(bucket, "readme.txt", conn=conn)["content_type"].startswith(
            "text/plain"
        )


class TestObjectRoundTrip:
    def test_put_head_stream_list_delete(self, conn, bucket: str) -> None:
        from apps.api.services.s3_client import (
            delete_object,
            get_object_info,
            get_s3_client,
            head_object,
            put_object_stream,
            stream_object,
        )

        payload = os.urandom(3 * 1024 * 1024 + 17)
        key = "files/orgs/acme/ab/" + hashlib.sha256(payload).hexdigest() + "/image.bin"

        put_object_stream(bucket, key, io.BytesIO(payload), "application/octet-stream", conn=conn)

        info = get_object_info(bucket, key, conn=conn)
        assert info["content_length"] == len(payload)
        assert info["content_type"] == "application/octet-stream"
        # A single PUT's ETag is the content MD5 on every S3 implementation
        # the platform targets; a store that breaks this breaks nothing in
        # the app today, but it is the clearest sign of metadata going astray.
        assert info["etag"] == hashlib.md5(payload, usedforsecurity=False).hexdigest()

        assert b"".join(stream_object(bucket, key, chunk_size=256 * 1024, conn=conn)) == payload

        client = get_s3_client(conn)
        listing = client.list_objects_v2(Bucket=bucket, Prefix="files/orgs/acme/", MaxKeys=1)
        assert listing["KeyCount"] == 1
        assert listing["Contents"][0]["Key"] == key
        assert (
            client.list_objects_v2(Bucket=bucket, Prefix="files/orgs/nobody/", MaxKeys=1).get(
                "KeyCount", 0
            )
            == 0
        )

        assert delete_object(bucket, key, conn=conn) is True
        assert head_object(bucket, key, conn=conn) is None

    def test_multipart_upload_round_trips(
        self, conn, bucket: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Large uploads go up in parts; the store must reassemble them byte for byte."""
        from apps.api.services import s3_client

        mib = 1024 * 1024
        # Smallest parts S3 allows, so the test body stays small.
        monkeypatch.setattr(s3_client, "MULTIPART_THRESHOLD_BYTES", 5 * mib)
        monkeypatch.setattr(s3_client, "MULTIPART_CHUNK_BYTES", 5 * mib)

        payload = os.urandom(11 * mib + 17)  # parts of 5, 5 and 1 MiB
        key = "files/orgs/acme/cd/" + hashlib.sha256(payload).hexdigest() + "/firmware.bin"

        s3_client.put_object_stream(
            bucket, key, io.BytesIO(payload), "application/octet-stream", conn=conn
        )

        info = s3_client.get_object_info(bucket, key, conn=conn)
        assert info["content_length"] == len(payload)
        assert info["content_type"] == "application/octet-stream"
        # A multipart ETag carries the part count after a dash.
        assert info["etag"].endswith("-3")
        streamed = b"".join(s3_client.stream_object(bucket, key, chunk_size=mib, conn=conn))
        assert streamed == payload

        assert s3_client.delete_object(bucket, key, conn=conn) is True

    def test_connection_probe(self, conn, bucket: str) -> None:
        import asyncio
        from types import SimpleNamespace
        from typing import Any, cast

        from apps.api.services.storage.s3 import test_s3_connection

        repo = cast(Any, SimpleNamespace(bucket=bucket, prefix="files"))
        outcome = asyncio.run(test_s3_connection(repo, conn))
        assert outcome.ok is True, outcome

        missing = cast(Any, SimpleNamespace(bucket=f"{bucket}-missing", prefix="files"))
        outcome = asyncio.run(test_s3_connection(missing, conn))
        assert outcome.ok is False
        assert outcome.error_kind == "bucket_not_found", outcome


class TestKeyTraversal:
    """Why the API refuses ``.`` and ``..`` filenames before they reach the store.

    A POSIX-backed gateway resolves keys as paths. Whatever it does with a
    ``..`` segment — reject it, or collapse it so the object lands in another
    tenant's prefix — the literal key is never a distinct object of its own.
    The router-side guard (``_build_object_key``) is what keeps that from
    being reachable; this test records the store behaviour the guard exists
    for, so a tag bump that changes it is noticed.
    """

    def test_dot_dot_key_is_rejected_or_collapsed_never_distinct(self, conn, bucket: str) -> None:
        from botocore.exceptions import ClientError

        from apps.api.routers.repositories import _build_object_key
        from apps.api.services.s3_client import get_s3_client, head_object

        client = get_s3_client(conn)
        literal = "files/orgs/attacker/../victim/escaped.bin"
        collapsed = "files/orgs/victim/escaped.bin"

        # The API never builds such a key.
        with pytest.raises(ValueError):
            _build_object_key("files/orgs/attacker", "file", "a" * 64, "..")

        try:
            client.put_object(Bucket=bucket, Key=literal, Body=b"x")
        except ClientError:
            rejected = True
        else:
            rejected = False

        if rejected:
            # Versity 1.9 and later refuse such a key on every request, HEAD
            # included (400); before that it was merely absent (404).
            try:
                assert head_object(bucket, literal, conn=conn) is None
            except ClientError as exc:
                assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 400, exc.response
            assert head_object(bucket, collapsed, conn=conn) is None
            return

        # Accepted: it must have landed at the collapsed path (the hazard the
        # guard exists for), and the literal key must be a mere alias of it —
        # deleting the collapsed object makes the literal key vanish too.
        assert head_object(bucket, collapsed, conn=conn) is not None, (
            "store accepted a '..' key without collapsing it"
        )
        client.delete_object(Bucket=bucket, Key=collapsed)
        assert head_object(bucket, collapsed, conn=conn) is None
        assert head_object(bucket, literal, conn=conn) is None, (
            "store kept a distinct object under the literal '..' key"
        )


class TestPresignedDownload:
    def test_url_signed_for_the_external_host_is_accepted(self, conn, bucket: str) -> None:
        from apps.api.services.s3_client import generate_presigned_get_url, put_object_stream

        payload = b"firmware bytes"
        key = "files/device/image.bin"
        put_object_stream(bucket, key, io.BytesIO(payload), "application/octet-stream", conn=conn)

        url = generate_presigned_get_url(bucket, key, 300, use_external_url=True, conn=conn)
        assert urlsplit(url).netloc == urlsplit(EXTERNAL_URL).netloc

        response = _fetch_as(url)
        assert response.status_code == 200, response.text
        assert response.content == payload

    def test_tampered_url_is_rejected(self, conn, bucket: str) -> None:
        from apps.api.services.s3_client import generate_presigned_get_url, put_object_stream

        put_object_stream(bucket, "a.bin", io.BytesIO(b"a"), conn=conn)
        put_object_stream(bucket, "b.bin", io.BytesIO(b"b"), conn=conn)

        url = generate_presigned_get_url(bucket, "a.bin", 300, use_external_url=True, conn=conn)
        response = _fetch_as(url.replace("/a.bin?", "/b.bin?"))
        assert response.status_code == 403, response.text

    def test_url_signed_for_the_internal_host_fails_on_the_external_one(
        self, conn, bucket: str
    ) -> None:
        """The regression the re-signing design guards against."""
        from apps.api.services.s3_client import generate_presigned_get_url, put_object_stream

        put_object_stream(bucket, "a.bin", io.BytesIO(b"a"), conn=conn)
        internal_only = replace(conn, external_url=None)
        url = generate_presigned_get_url(
            bucket, "a.bin", 300, use_external_url=True, conn=internal_only
        )
        assert urlsplit(url).netloc == urlsplit(ENDPOINT).netloc

        signed = urlsplit(url)
        rewritten = urlunsplit(
            (signed.scheme, urlsplit(EXTERNAL_URL).netloc, signed.path, signed.query, "")
        )
        response = _fetch_as(rewritten)
        assert response.status_code == 403, response.text


@pytest.fixture
def zot_key(conn) -> Iterator[str]:
    """An access key id for zot's account, removed from the gateway's user store afterwards."""
    from hegemony_registry.services.zot_s3_key import _admin

    key = f"zot-{uuid.uuid4().hex[:12]}"
    yield key
    _admin(conn, "/delete-user", {"access": key})


class TestZotsOwnKey:
    """The registry's zot stores under an account the API makes on the bundled gateway.

    The account reaches the registry's bucket and nothing else, and a changed
    secret takes over at once. The gateway must run with its user store
    (VGW_IAM_DIR), as the s3 overlay and both CI jobs start it.
    """

    def test_the_account_reaches_its_bucket_and_nothing_else(
        self, conn, bucket: str, zot_key: str
    ) -> None:
        from botocore.exceptions import ClientError

        from apps.api.services.s3_client import get_s3_client
        from apps.api.services.storage.bootstrap import ensure_bucket
        from hegemony_registry.services.zot_s3_key import ensure_zot_s3_key
        from hegemony_registry.settings import RegistrySettings
        from packages.core import get_settings

        root = get_s3_client(conn)
        platform_bucket = f"hegemony-test-{uuid.uuid4().hex[:12]}"
        assert ensure_bucket(root, platform_bucket, region=REGION) == "created"
        root.put_object(Bucket=platform_bucket, Key="artifact.bin", Body=b"platform")
        settings = get_settings().model_copy(
            update={"s3_internal_enabled": True, "s3_bucket": platform_bucket}
        )

        def zot_client(secret: str):
            return get_s3_client(
                replace(conn, access_key_id=zot_key, secret_access_key=secret, external_url=None)
            )

        def code(call) -> str:
            with pytest.raises(ClientError) as raised:
                call()
            return raised.value.response["Error"]["Code"]

        first, second = "zot-first-secret-0123456789", "zot-second-secret-0123456789"
        try:
            registry = RegistrySettings(
                bucket=bucket, zot_s3_access_key_id=zot_key, zot_s3_secret_access_key=first
            )
            assert ensure_zot_s3_key(registry, settings, platform=conn) is None
            zot = zot_client(first)

            # Everything zot does in its bucket, a multipart upload included.
            zot.put_object(Bucket=bucket, Key="zot/blob", Body=b"blob")
            assert zot.get_object(Bucket=bucket, Key="zot/blob")["Body"].read() == b"blob"
            upload = zot.create_multipart_upload(Bucket=bucket, Key="zot/big")
            part = zot.upload_part(
                Bucket=bucket,
                Key="zot/big",
                UploadId=upload["UploadId"],
                PartNumber=1,
                Body=b"p" * 1024,
            )
            zot.complete_multipart_upload(
                Bucket=bucket,
                Key="zot/big",
                UploadId=upload["UploadId"],
                MultipartUpload={"Parts": [{"ETag": part["ETag"], "PartNumber": 1}]},
            )
            listed = zot.list_objects_v2(Bucket=bucket)["Contents"]
            assert {item["Key"] for item in listed} == {"zot/blob", "zot/big"}
            zot.delete_object(Bucket=bucket, Key="zot/big")

            # Nothing outside it.
            assert [b["Name"] for b in zot.list_buckets()["Buckets"]] == [bucket]
            assert code(lambda: zot.list_objects_v2(Bucket=platform_bucket)) == "AccessDenied"
            assert (
                code(lambda: zot.get_object(Bucket=platform_bucket, Key="artifact.bin"))
                == "AccessDenied"
            )
            assert (
                code(lambda: zot.put_object(Bucket=platform_bucket, Key="x", Body=b"x"))
                == "AccessDenied"
            )
            assert code(lambda: zot.create_bucket(Bucket=f"{bucket}-zot")) == "AccessDenied"
            # The platform's key still reaches the registry's bucket.
            assert root.list_objects_v2(Bucket=bucket)["KeyCount"] == 1

            # A changed secret takes over at the next start, the old one is refused.
            rotated = RegistrySettings(
                bucket=bucket, zot_s3_access_key_id=zot_key, zot_s3_secret_access_key=second
            )
            assert ensure_zot_s3_key(rotated, settings, platform=conn) is None
            assert code(lambda: zot.list_objects_v2(Bucket=bucket)) == "SignatureDoesNotMatch"
            assert zot_client(second).list_objects_v2(Bucket=bucket)["KeyCount"] == 1
        finally:
            root.delete_object(Bucket=platform_bucket, Key="artifact.bin")
            root.delete_bucket(Bucket=platform_bucket)
