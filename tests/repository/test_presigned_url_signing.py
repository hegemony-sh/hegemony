# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A presigned URL must be signed for the host it is handed to.

``generate_presigned_get_url`` used to sign against the internal endpoint and
then substitute the external base into the finished URL. SigV4 signs the Host
header, so that left a signature computed for the internal host on a URL
pointing at the external one, and every such download failed with
``SignatureDoesNotMatch`` -- exactly the case the ``use_external_url`` argument
exists to serve.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from apps.api.services.s3_client import S3Connection, generate_presigned_get_url

INTERNAL = "http://objectstore:9000"
EXTERNAL = "https://s3.example.com"

# boto3 stamps X-Amz-Date from the wall clock, and the signature covers it. Two
# calls either side of a UTC second boundary therefore sign differently for a
# reason that has nothing to do with the host, which would make the comparisons
# below flaky in one direction and vacuous in the other. Freezing the clock
# leaves the host as the only thing that can differ.
FROZEN_SIGNING_TIME = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

CONNECTION = S3Connection(
    endpoint_url=INTERNAL,
    region="us-east-1",
    access_key_id="AKIAEXAMPLE",
    secret_access_key="secret",  # noqa: S106 - fixture value, not a real credential
    external_url=EXTERNAL,
)


def _query(url: str, field: str) -> str:
    return parse_qs(urlparse(url).query).get(field, [""])[0]


def _presign(**kwargs: object) -> str:
    """Presign with the signing clock frozen, so only the host can vary."""
    with patch("botocore.auth.get_current_datetime", return_value=FROZEN_SIGNING_TIME):
        return generate_presigned_get_url(**kwargs)  # type: ignore[arg-type]


def test_signed_headers_include_host() -> None:
    """The premise: swapping the host after signing can only ever break it."""
    url = _presign(bucket="bucket", key="key", conn=CONNECTION)

    assert "host" in _query(url, "X-Amz-SignedHeaders").split(";")


def test_external_url_is_signed_for_the_external_host() -> None:
    """The signature must be the one the external host will compute."""
    external = _presign(bucket="bucket", key="key", use_external_url=True, conn=CONNECTION)

    assert urlparse(external).netloc == urlparse(EXTERNAL).netloc

    # What a store at EXTERNAL recomputes: the same request signed with that
    # endpoint as its own. The old post-hoc string replacement produced the
    # internal signature here instead, which is the bug.
    reference = _presign(
        bucket="bucket",
        key="key",
        conn=S3Connection(
            endpoint_url=EXTERNAL,
            region=CONNECTION.region,
            access_key_id=CONNECTION.access_key_id,
            secret_access_key=CONNECTION.secret_access_key,
        ),
    )

    assert _query(external, "X-Amz-Signature") == _query(reference, "X-Amz-Signature")


def test_internal_signature_differs_so_the_assertion_has_teeth() -> None:
    """Guard the test above: the two hosts must really sign differently."""
    internal = _presign(bucket="bucket", key="key", conn=CONNECTION)
    external = _presign(bucket="bucket", key="key", use_external_url=True, conn=CONNECTION)

    assert _query(internal, "X-Amz-Signature") != _query(external, "X-Amz-Signature")


def test_without_an_external_url_the_endpoint_is_used_as_given() -> None:
    """A per-repo connection with no external URL signs for its own endpoint."""
    conn = S3Connection(
        endpoint_url=INTERNAL,
        region="us-east-1",
        access_key_id="AKIAEXAMPLE",
        secret_access_key="secret",  # noqa: S106 - fixture value, not a real credential
    )

    url = _presign(bucket="bucket", key="key", use_external_url=True, conn=conn)

    assert urlparse(url).netloc == urlparse(INTERNAL).netloc


def test_the_signing_clock_is_really_frozen() -> None:
    """Guard the guard.

    The comparison above is only meaningful while the patch target actually
    drives boto3's timestamp. If botocore stops routing through
    ``get_current_datetime``, ``patch`` would still succeed and the signature
    comparison would quietly go back to being time-dependent -- passing most of
    the time and failing across a second boundary. Asserting the stamped date
    is the frozen one keeps that failure loud and immediate.
    """
    url = _presign(bucket="bucket", key="key", conn=CONNECTION)

    assert _query(url, "X-Amz-Date") == FROZEN_SIGNING_TIME.strftime("%Y%m%dT%H%M%SZ")


def test_a_named_download_signs_the_name_the_browser_saves() -> None:
    """A renamed file keeps its key; the link must carry the catalog name."""
    disposition = "attachment; filename=\"new.bin\"; filename*=UTF-8''new.bin"
    url = _presign(
        bucket="bucket",
        key="files/file/ab/abcd/old.bin",
        conn=CONNECTION,
        content_disposition=disposition,
    )

    assert _query(url, "response-content-disposition") == disposition
    assert _query(url, "X-Amz-Signature")
