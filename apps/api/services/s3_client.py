# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""S3 client utilities for file storage.

Uses boto3 for S3-compatible operations.
Never logs credentials.

Every helper accepts an optional :class:`S3Connection`; without one it uses the
platform connection from ``HEGEMONY_S3_*`` settings (the pre-per-repo behavior,
still the right default for run artifacts, binary artifacts, and internal
callers that are not repository-scoped).
"""

import hashlib
import logging
from dataclasses import dataclass, replace
from typing import Any, BinaryIO

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from packages.core.settings import get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class S3Connection:
    """Resolved connection identity for one S3-compatible endpoint.

    ``is_platform`` marks the deployment's ``HEGEMONY_S3_*`` connection;
    per-repository connections come from
    ``services.storage.connections.resolve_repository_connection`` with
    credential refs resolved in the owning org's secret namespace.
    ``external_url`` is the client-reachable base substituted into presigned
    URLs (browsers/devices cannot reach in-cluster endpoints).
    """

    endpoint_url: str
    region: str
    access_key_id: str
    secret_access_key: str
    external_url: str | None = None
    is_platform: bool = False

    def __repr__(self) -> str:
        # Credentials must never reach logs or error messages.
        return (
            f"S3Connection(endpoint_url={self.endpoint_url!r}, region={self.region!r}, "
            f"external_url={self.external_url!r}, is_platform={self.is_platform}, "
            "credentials=<redacted>)"
        )


def platform_connection() -> S3Connection:
    """The deployment's ``HEGEMONY_S3_*`` connection."""
    settings = get_settings()

    if not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise ValueError(
            "S3 credentials not configured. Set HEGEMONY_S3_ACCESS_KEY_ID and "
            "HEGEMONY_S3_SECRET_ACCESS_KEY environment variables."
        )

    return S3Connection(
        endpoint_url=settings.s3_endpoint_url,
        region=settings.s3_region,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        external_url=settings.s3_external_url or None,
        is_platform=True,
    )


def get_s3_client(
    conn: S3Connection | None = None, *, config_overrides: dict[str, Any] | None = None
):
    """Get configured boto3 S3 client for ``conn`` (platform connection if omitted).

    Configures path-style addressing, which every self-hosted S3-compatible
    store accepts (the bundled Versity S3 Gateway defaults to it).
    ``config_overrides`` are extra ``botocore.config.Config`` keyword
    arguments merged on top (timeouts, retry mode) for callers that manage
    their own retry budget.
    """
    if conn is None:
        conn = platform_connection()

    config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},  # Bucket in the path, not the hostname
    )
    if config_overrides:
        config = config.merge(Config(**config_overrides))

    client = boto3.client(
        "s3",
        endpoint_url=conn.endpoint_url,
        aws_access_key_id=conn.access_key_id,
        aws_secret_access_key=conn.secret_access_key,
        region_name=conn.region,
        config=config,
    )

    return client


# Uploads at or above this size go up as a multipart upload: the body is sent
# in parts and a dropped connection re-sends one part, not the whole file.
# Firmware images routinely exceed 1 GB, where a single PUT is fragile.
MULTIPART_THRESHOLD_BYTES = 64 * 1024 * 1024
MULTIPART_CHUNK_BYTES = 16 * 1024 * 1024
# Parallel part uploads. Kept low: the bundled store usually shares the host.
MULTIPART_MAX_CONCURRENCY = 4

# Retry budget for each upload request (each part, for multipart), first try
# included. The "standard" mode retries connection errors with randomized
# exponential backoff capped at 20 s: ten attempts wait about 75 s on average
# (150 s at most), enough to ride out an object-store container restart (its
# DNS name vanishes while it is down) instead of failing within seconds.
UPLOAD_RETRY_MAX_ATTEMPTS = 10
UPLOAD_CONNECT_TIMEOUT_SECONDS = 10

# Errors that mean the store could not be reached, as opposed to a request
# the store refused. Callers map these to HTTP 503 (retry later).
STORE_UNREACHABLE_ERRORS: tuple[type[Exception], ...] = (
    EndpointConnectionError,
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
)


def put_object_stream(
    bucket: str,
    key: str,
    body: BinaryIO,
    content_type: str | None = None,
    *,
    conn: S3Connection | None = None,
) -> None:
    """Upload object from a file-like stream, resilient to short outages.

    Small bodies go up in one PUT; large ones as a multipart upload whose
    parts are retried one by one (a failed multipart upload is aborted, so no
    orphaned parts stay behind). Each request retries connection failures
    with backoff for about a minute or more (see ``UPLOAD_RETRY_MAX_ATTEMPTS``).

    Blocking: call it via ``asyncio.to_thread`` from async code.

    Args:
        bucket: S3 bucket name
        key: Object key (path in bucket)
        body: Readable file-like object positioned at the start of the data
        content_type: Optional MIME type
        conn: Optional per-repository connection (platform if omitted)

    Raises:
        botocore.exceptions.ClientError: the store refused the request.
        One of ``STORE_UNREACHABLE_ERRORS``: the store stayed unreachable
        after all retries.
    """
    client = get_s3_client(
        conn,
        config_overrides={
            "retries": {"mode": "standard", "total_max_attempts": UPLOAD_RETRY_MAX_ATTEMPTS},
            "connect_timeout": UPLOAD_CONNECT_TIMEOUT_SECONDS,
        },
    )
    transfer_config = TransferConfig(
        multipart_threshold=MULTIPART_THRESHOLD_BYTES,
        multipart_chunksize=MULTIPART_CHUNK_BYTES,
        max_concurrency=MULTIPART_MAX_CONCURRENCY,
    )

    extra_args = {}
    if content_type:
        extra_args["ContentType"] = content_type

    client.upload_fileobj(
        Fileobj=body,
        Bucket=bucket,
        Key=key,
        ExtraArgs=extra_args or None,
        Config=transfer_config,
    )

    logger.info(f"Uploaded object to s3://{bucket}/{key}")


def head_object(bucket: str, key: str, *, conn: S3Connection | None = None) -> dict | None:
    """Get object metadata without downloading.

    Args:
        bucket: S3 bucket name
        key: Object key
        conn: Optional per-repository connection (platform if omitted)

    Returns:
        dict with object metadata, or None if not found
    """
    client = get_s3_client(conn)

    try:
        response = client.head_object(Bucket=bucket, Key=key)
        return response
    except client.exceptions.NoSuchKey:
        return None
    except Exception as e:
        if "404" in str(e) or "Not Found" in str(e):
            return None
        raise


def generate_presigned_get_url(
    bucket: str,
    key: str,
    expiry_seconds: int | None = None,
    use_external_url: bool = False,
    *,
    conn: S3Connection | None = None,
    content_disposition: str | None = None,
) -> str:
    """Generate presigned URL for downloading an object.

    Args:
        bucket: S3 bucket name
        key: Object key
        expiry_seconds: URL expiry (defaults to settings)
        use_external_url: If True, sign against the connection's external URL
            so the result is usable from a browser or device
        conn: Optional per-repository connection (platform if omitted)
        content_disposition: Signed ``Content-Disposition`` the store answers
            with, so a browser saves the object under this name and not the
            last segment of its key

    Returns:
        Presigned URL string
    """
    settings = get_settings()
    if conn is None:
        conn = platform_connection()

    # Sign against the external endpoint rather than rewriting the host into
    # the URL afterwards. SigV4 signs the Host header -- every URL this
    # produces carries X-Amz-SignedHeaders=host -- so substituting a different
    # host into a finished URL leaves a signature computed for the old one, and
    # the store answers SignatureDoesNotMatch. Signing with the endpoint the
    # client will actually call keeps the two in agreement.
    #
    # A per-repo connection without an external URL is presumed reachable as
    # given, so it signs with its own endpoint.
    if use_external_url and conn.external_url:
        conn = replace(conn, endpoint_url=conn.external_url)
    client = get_s3_client(conn)

    if expiry_seconds is None:
        expiry_seconds = settings.s3_presign_expiry_seconds

    params = {"Bucket": bucket, "Key": key}
    if content_disposition:
        params["ResponseContentDisposition"] = content_disposition
    return client.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=expiry_seconds,
    )


def generate_presigned_put_url(
    bucket: str,
    key: str,
    content_type: str | None = None,
    expiry_seconds: int | None = None,
    *,
    conn: S3Connection | None = None,
) -> str:
    """Generate presigned URL for uploading an object.

    Args:
        bucket: S3 bucket name
        key: Object key
        content_type: Expected content type
        expiry_seconds: URL expiry (defaults to settings)
        conn: Optional per-repository connection (platform if omitted)

    Returns:
        Presigned URL string
    """
    settings = get_settings()
    client = get_s3_client(conn)

    if expiry_seconds is None:
        expiry_seconds = settings.s3_presign_expiry_seconds

    params = {"Bucket": bucket, "Key": key}
    if content_type:
        params["ContentType"] = content_type

    url = client.generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=expiry_seconds,
    )

    return url


def delete_object(bucket: str, key: str, *, conn: S3Connection | None = None) -> bool:
    """Delete an object from S3.

    Args:
        bucket: S3 bucket name
        key: Object key
        conn: Optional per-repository connection (platform if omitted)

    Returns:
        True if deleted successfully
    """
    client = get_s3_client(conn)

    try:
        client.delete_object(Bucket=bucket, Key=key)
        logger.info(f"Deleted object s3://{bucket}/{key}")
        return True
    except Exception as e:
        logger.error(f"Failed to delete object s3://{bucket}/{key}: {e}")
        return False


def compute_sha256_stream(stream: BinaryIO, chunk_size: int = 8192) -> tuple[str, int]:
    """Compute SHA-256 hash of stream content.

    Args:
        stream: File-like object to hash
        chunk_size: Read chunk size

    Returns:
        Tuple of (sha256_hex, total_bytes)
    """
    hasher = hashlib.sha256()
    total_bytes = 0

    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        hasher.update(chunk)
        total_bytes += len(chunk)

    return hasher.hexdigest(), total_bytes


def compute_md5_stream(stream: BinaryIO, chunk_size: int = 8192) -> str:
    """Compute MD5 hash of stream content.

    Args:
        stream: File-like object to hash
        chunk_size: Read chunk size

    Returns:
        MD5 hex digest
    """
    hasher = hashlib.md5(usedforsecurity=False)  # nosec B324

    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        hasher.update(chunk)

    return hasher.hexdigest()


def stream_object(
    bucket: str,
    key: str,
    chunk_size: int = 1024 * 1024,
    *,
    conn: S3Connection | None = None,
):
    """Stream object content from S3.

    Yields chunks of the object content. Useful for proxying large files
    without loading them entirely into memory.

    Args:
        bucket: S3 bucket name
        key: Object key
        chunk_size: Size of chunks to yield (default 1MB)
        conn: Optional per-repository connection (platform if omitted)

    Yields:
        Bytes chunks of the object content

    Raises:
        ValueError: If object not found or access denied
    """
    client = get_s3_client(conn)

    try:
        response = client.get_object(Bucket=bucket, Key=key)
        body = response["Body"]

        while True:
            chunk = body.read(chunk_size)
            if not chunk:
                break
            yield chunk

    except client.exceptions.NoSuchKey:
        raise ValueError(f"Object not found: s3://{bucket}/{key}") from None
    except Exception as e:
        logger.error(f"Failed to stream object s3://{bucket}/{key}: {e}")
        raise ValueError(f"Failed to stream object: {e}") from e


def object_missing(exc: BaseException) -> bool:
    """Whether an error from ``get_object_info`` means the object does not exist.

    ``get_object_info`` raises ``ValueError`` for every failure. A missing key
    raises it with no cause (``NoSuchKey``) or from a 404 ``ClientError`` (a
    HEAD request has no error body); anything else, such as an unreachable
    store, is not a missing object.
    """
    cause = exc.__cause__
    if cause is None:
        return True
    if isinstance(cause, ClientError):
        error = cause.response.get("Error", {})
        status = cause.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return str(error.get("Code")) in {"404", "NoSuchKey", "NotFound"} or status == 404
    return False


def get_object_info(bucket: str, key: str, *, conn: S3Connection | None = None) -> dict:
    """Get object metadata without downloading content.

    Args:
        bucket: S3 bucket name
        key: Object key
        conn: Optional per-repository connection (platform if omitted)

    Returns:
        Dict with 'content_length', 'content_type', 'etag'

    Raises:
        ValueError: If object not found
    """
    client = get_s3_client(conn)

    try:
        response = client.head_object(Bucket=bucket, Key=key)
        return {
            "content_length": response.get("ContentLength", 0),
            "content_type": response.get("ContentType", "application/octet-stream"),
            "etag": response.get("ETag", "").strip('"'),
        }
    except client.exceptions.NoSuchKey:
        raise ValueError(f"Object not found: s3://{bucket}/{key}") from None
    except Exception as e:
        logger.error(f"Failed to get object info s3://{bucket}/{key}: {e}")
        raise ValueError(f"Failed to get object info: {e}") from e


# ============================================================
# Multipart uploads driven part by part (resumable uploads)
# ============================================================
#
# ``put_object_stream`` sends a whole body in one call. A resumable upload
# receives its body over many requests, so the API drives the multipart
# upload itself: start it, send each part as it arrives, then complete or
# abort it. All blocking: call them via ``asyncio.to_thread``.

#: The smallest part S3 accepts, the last part excepted.
MULTIPART_MIN_PART_BYTES = 5 * 1024 * 1024
#: The most parts one multipart upload may have.
MULTIPART_MAX_PARTS = 10_000


def _upload_client(conn: S3Connection | None):
    return get_s3_client(
        conn,
        config_overrides={
            "retries": {"mode": "standard", "total_max_attempts": UPLOAD_RETRY_MAX_ATTEMPTS},
            "connect_timeout": UPLOAD_CONNECT_TIMEOUT_SECONDS,
        },
    )


def create_multipart_upload(
    bucket: str, key: str, content_type: str | None = None, *, conn: S3Connection | None = None
) -> str:
    """Start a multipart upload at ``key`` and return its upload ID."""
    extra = {"ContentType": content_type} if content_type else {}
    response = _upload_client(conn).create_multipart_upload(Bucket=bucket, Key=key, **extra)
    return str(response["UploadId"])


def upload_part(
    bucket: str,
    key: str,
    upload_id: str,
    part_number: int,
    body: BinaryIO,
    *,
    conn: S3Connection | None = None,
) -> str:
    """Send one part (numbered from 1) and return its ETag."""
    response = _upload_client(conn).upload_part(
        Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=part_number, Body=body
    )
    return str(response["ETag"])


def complete_multipart_upload(
    bucket: str,
    key: str,
    upload_id: str,
    parts: list[dict[str, Any]],
    *,
    conn: S3Connection | None = None,
) -> None:
    """Join the parts (``[{"PartNumber": n, "ETag": e}, ...]``) into the object."""
    _upload_client(conn).complete_multipart_upload(
        Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
    )


def abort_multipart_upload(
    bucket: str, key: str, upload_id: str, *, conn: S3Connection | None = None
) -> bool:
    """Discard a multipart upload and its parts. A missing upload counts as done."""
    try:
        _upload_client(conn).abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) != "NoSuchUpload":
            logger.warning(f"Failed to abort multipart upload s3://{bucket}/{key}: {exc}")
            return False
    return True


def list_multipart_uploads(
    bucket: str,
    prefix: str,
    *,
    conn: S3Connection | None = None,
    after: tuple[str, str] | None = None,
    page_size: int = 1000,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    """One page of the multipart uploads in progress under ``prefix``.

    Returns the uploads (``{"Key", "UploadId", "Initiated"}``, ``Initiated``
    aware UTC) and the marker to pass as ``after`` for the next page, or None
    after the last page.
    """
    markers = {"KeyMarker": after[0], "UploadIdMarker": after[1]} if after else {}
    response = get_s3_client(conn).list_multipart_uploads(
        Bucket=bucket, Prefix=prefix, MaxUploads=page_size, **markers
    )
    uploads = [
        {"Key": item["Key"], "UploadId": item["UploadId"], "Initiated": item["Initiated"]}
        for item in response.get("Uploads", [])
    ]
    following = None
    if response.get("IsTruncated"):
        following = (response.get("NextKeyMarker", ""), response.get("NextUploadIdMarker", ""))
    return uploads, following


def copy_object(
    bucket: str, source_key: str, key: str, *, conn: S3Connection | None = None
) -> None:
    """Copy an object inside the bucket, in parts when it is large (in the store)."""
    _upload_client(conn).copy(
        CopySource={"Bucket": bucket, "Key": source_key},
        Bucket=bucket,
        Key=key,
        Config=TransferConfig(
            multipart_threshold=MULTIPART_THRESHOLD_BYTES,
            multipart_chunksize=MULTIPART_CHUNK_BYTES,
            max_concurrency=MULTIPART_MAX_CONCURRENCY,
        ),
    )
    logger.info(f"Copied object s3://{bucket}/{source_key} to {key}")
