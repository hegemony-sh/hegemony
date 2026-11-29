# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bucket bootstrap for the bundled object store.

With ``HEGEMONY_S3_INTERNAL_ENABLED`` the deployment owns its object store, so
the API makes sure the buckets it is configured for exist instead of leaving
that to an init container: the platform bucket (``HEGEMONY_S3_BUCKET``), any
``HEGEMONY_S3_EXTRA_BUCKETS`` (buckets referenced by extra file repositories
seeded through Configuration Exchange), and — when a seed directory is mounted
(``HEGEMONY_S3_SEED_DIR``, the demo's golden artifacts) — every file under
``<seed>/<bucket>/<key...>`` uploaded into the matching bucket.

Everything here is idempotent and tolerant: an existing bucket or object is
left alone, an unreachable endpoint is retried for a bounded time and then
reported rather than raised (uploads fail until the store is up, exactly as
before), a store that refuses ``CreateBucket`` (an operator-provided S3 whose
identity may not create buckets) or answers ``HeadBucket`` with an error the
bootstrap cannot interpret is logged and skipped, and a seed file the store
rejects is counted as failed and logged without stopping the rest of the seed.
Only genuine bugs propagate, so a broken bootstrap still fails startup loudly.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from packages.core.settings import Settings, get_settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# S3 error codes meaning "the bucket is already there", which is the outcome
# CreateBucket was after.
_BUCKET_EXISTS_CODES = frozenset({"BucketAlreadyOwnedByYou", "BucketAlreadyExists"})
_BUCKET_MISSING_CODES = frozenset({"NoSuchBucket", "404", "NotFound"})
# HeadBucket answers meaning "the bucket is there but this identity may not
# inspect it (or it lives in another region)": not ours to create.
_BUCKET_FORBIDDEN_CODES = frozenset(
    {"AccessDenied", "Forbidden", "403", "PermanentRedirect", "301"}
)

DEFAULT_WAIT_SECONDS = 60.0
_WAIT_INTERVAL_SECONDS = 2.0
# The bootstrap paces its own retries (``wait_for_endpoint``), so the client
# must not stack botocore's exponential backoff on top: one attempt per call
# with a short connect timeout keeps the poll interval honest.
BOOTSTRAP_CLIENT_CONFIG: dict[str, Any] = {
    "retries": {"total_max_attempts": 1, "mode": "standard"},
    "connect_timeout": 5,
    "read_timeout": 30,
}

HeadBucketStatus = Literal["present", "missing", "refused"]


@dataclass(frozen=True, slots=True)
class BucketBootstrapResult:
    """What one bootstrap pass did; every field is safe to log."""

    reachable: bool
    buckets_created: tuple[str, ...] = ()
    buckets_present: tuple[str, ...] = ()
    buckets_refused: tuple[str, ...] = ()
    objects_seeded: int = 0
    objects_skipped: int = 0
    objects_failed: int = 0

    def as_notes(self) -> dict[str, Any]:
        """Compact summary for maintenance job notes and log records."""
        return {
            "reachable": self.reachable,
            "buckets_created": list(self.buckets_created),
            "buckets_present": list(self.buckets_present),
            "buckets_refused": list(self.buckets_refused),
            "objects_seeded": self.objects_seeded,
            "objects_skipped": self.objects_skipped,
            "objects_failed": self.objects_failed,
        }


class SeedCounts(NamedTuple):
    """Per-bucket seed outcome; compares equal to a plain ``(seeded, skipped, failed)``."""

    seeded: int = 0
    skipped: int = 0
    failed: int = 0


class SeedInterrupted(Exception):
    """The store stopped answering while ``seed_bucket`` was running.

    ``counts`` is what the pass did before the transport failure, so the
    caller can still report it; ``__cause__`` is the botocore error.
    """

    def __init__(self, counts: SeedCounts, cause: Exception) -> None:
        super().__init__(f"object store stopped answering while seeding: {cause}")
        self.counts = counts


def configured_buckets(settings: Settings | None = None) -> list[str]:
    """The platform bucket and the extra buckets, deduplicated in order."""
    settings = settings or get_settings()
    names: list[str] = []
    for raw in [settings.s3_bucket, *settings.s3_extra_buckets.split(",")]:
        name = raw.strip()
        if name and name not in names:
            names.append(name)
    return names


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    error = response.get("Error") or {}
    code = str(error.get("Code") or "")
    if not code:
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        code = str(status or "")
    return code


def _is_connection_error(exc: Exception) -> bool:
    """True for any transport-level failure botocore raises before an S3 answer.

    ``ConnectionError`` is the base of the endpoint, TLS, proxy and connect
    timeout errors; ``HTTPClientError`` of read timeouts, closed connections
    and streaming errors. Matching the bases (not a hand-picked list of
    leaves) keeps a store behind TLS or a proxy on the retry path instead of
    aborting startup on the first handshake failure.
    """
    from botocore.exceptions import ConnectionError as BotoConnectionError, HTTPClientError

    return isinstance(exc, (BotoConnectionError, HTTPClientError))


def wait_for_endpoint(client: Any, *, timeout_seconds: float, interval_seconds: float) -> bool:
    """Poll until the endpoint answers S3 requests (any response counts, even 403).

    ``list_buckets`` is the cheapest call that needs no bucket to exist; an
    identity that may not list buckets still proves the endpoint is up by
    answering with an error.

    The call takes no arguments, so any other botocore failure — or the
    ``TypeError`` botocore's S3 redirector raises when the endpoint answers
    with an HTTP redirect (an http:// URL in front of an https-redirecting
    proxy, a host serving a website) — means the endpoint answered but not
    as an S3 store. That is reported as unreachable rather than raised, so
    a misdirected URL does not abort API startup.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    deadline = time.monotonic() + max(timeout_seconds, 0.0)
    while True:
        try:
            client.list_buckets()
            return True
        except ClientError:
            return True
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_connection_error(exc):
                if isinstance(exc, (BotoCoreError, TypeError)):
                    logger.warning(
                        "Object store endpoint answered, but not as an S3 store (redirect "
                        "or protocol mismatch?); buckets are not bootstrapped",
                        extra={"action": "bootstrap_buckets", "error": str(exc)},
                    )
                    return False
                raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval_seconds)


def _head_bucket(client: Any, bucket: str) -> HeadBucketStatus:
    """Classify ``HeadBucket``: ``present``, ``missing`` or ``refused``.

    A forbidden or redirected answer means the bucket exists but is not ours
    to inspect (or create). Anything else — an invalid bucket name, a 5xx —
    is reported as refused rather than guessed at, so a misconfigured name
    surfaces in the bootstrap result instead of masquerading as present.
    """
    from botocore.exceptions import ClientError

    try:
        client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _BUCKET_MISSING_CODES:
            return "missing"
        if code in _BUCKET_FORBIDDEN_CODES:
            return "present"
        logger.warning(
            "Object store answered HeadBucket with an unexpected error; bucket left alone",
            extra={"action": "ensure_bucket", "bucket": bucket, "error_code": code or "unknown"},
        )
        return "refused"
    return "present"


def ensure_bucket(client: Any, bucket: str, *, region: str) -> str:
    """Create ``bucket`` unless present. Returns ``created``, ``present`` or ``refused``."""
    from botocore.exceptions import ClientError

    status = _head_bucket(client, bucket)
    if status != "missing":
        return status

    kwargs: dict[str, Any] = {"Bucket": bucket}
    # AWS rejects a LocationConstraint of us-east-1 and requires one anywhere
    # else; S3-compatible stores accept either form.
    if region and region != "us-east-1":
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}

    try:
        client.create_bucket(**kwargs)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _BUCKET_EXISTS_CODES:
            return "present"
        logger.warning(
            "Object store refused to create bucket; create it manually or grant CreateBucket",
            extra={"action": "ensure_bucket", "bucket": bucket, "error_code": code or "unknown"},
        )
        return "refused"
    return "created"


def _head_object(client: Any, bucket: str, key: str) -> dict[str, Any] | None:
    """``HeadObject`` response, or ``None`` when the object (or bucket) is missing."""
    from botocore.exceptions import ClientError

    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if _error_code(exc) in _BUCKET_MISSING_CODES | {"NoSuchKey"}:
            return None
        raise


def _file_md5_hex(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_object(head: dict[str, Any], path: Path) -> bool:
    """Whether the stored object already holds ``path``'s bytes.

    The size must match; when the store reports a single-part ETag (the plain
    MD5 hex, which every S3-compatible store does for ``PutObject``) the
    content is compared too, so a seed file that changed without changing
    size is re-uploaded. A multipart or opaque ETag falls back to size only.
    """
    if int(head.get("ContentLength", -1)) != path.stat().st_size:
        return False
    etag = str(head.get("ETag") or "").strip('"').lower()
    if len(etag) == 32 and all(ch in "0123456789abcdef" for ch in etag):
        return etag == _file_md5_hex(path)
    return True


def _seed_files(root: Path) -> list[Path]:
    """Regular files under ``root`` in a stable order, symlinks excluded.

    A symlink in a seed directory (bind-mounted from the host) could point
    anywhere on the API container's filesystem, so it is never followed;
    ``os.walk`` without ``followlinks`` also keeps a linked directory out.
    """
    files: list[Path] = []
    if root.is_symlink():
        # os.walk always enters its top even when it is a link; refuse it.
        logger.warning(
            "Ignoring symlink in seed directory",
            extra={"action": "seed_bucket", "path": str(root)},
        )
        return files
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            if (base / name).is_symlink():
                dirnames.remove(name)
                logger.warning(
                    "Ignoring symlink in seed directory",
                    extra={"action": "seed_bucket", "path": str(base / name)},
                )
        for name in filenames:
            path = base / name
            if path.is_symlink():
                logger.warning(
                    "Ignoring symlink in seed directory",
                    extra={"action": "seed_bucket", "path": str(path)},
                )
                continue
            if path.is_file():
                files.append(path)
    return sorted(files)


def seed_bucket(client: Any, bucket: str, root: Path) -> SeedCounts:
    """Upload every regular file under ``root`` as ``<relative path>`` into ``bucket``.

    An object that already exists with the same size and content (single-part
    ETag) is left untouched, so re-running after a restart (or against a
    restored volume) is a no-op. A file the store rejects or that cannot be
    read is logged and counted as failed; the remaining files are still
    seeded. A transport failure (the store stopped answering) raises
    ``SeedInterrupted`` carrying the counts so far: every later file would
    fail the same way, so ``bootstrap_buckets`` reports the store unreachable
    instead. Returns ``(seeded, skipped, failed)``.
    """
    from botocore.exceptions import ClientError

    seeded = skipped = failed = 0
    for path in _seed_files(root):
        key = path.relative_to(root).as_posix()
        try:
            head = _head_object(client, bucket, key)
            if head is not None and _same_object(head, path):
                skipped += 1
                continue
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            with path.open("rb") as body:
                client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
        except Exception as exc:  # noqa: BLE001 - classified below, bugs re-raised
            # botocore's timeout and TLS errors inherit from requests' IOError
            # family, so they would pass as OSError; they mean the store is
            # gone, not that this one file is bad.
            if _is_connection_error(exc):
                raise SeedInterrupted(SeedCounts(seeded, skipped, failed), exc) from exc
            if not isinstance(exc, (ClientError, OSError)):
                raise
            failed += 1
            logger.warning(
                "Seeding object failed; continuing with the remaining seed files",
                extra={
                    "action": "seed_bucket",
                    "bucket": bucket,
                    "key": key,
                    "error_code": _error_code(exc) or type(exc).__name__,
                    "error": str(exc),
                },
            )
            continue
        seeded += 1
    return SeedCounts(seeded, skipped, failed)


def bootstrap_buckets(
    *,
    settings: Settings | None = None,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    client: Any | None = None,
    buckets: Sequence[str] | None = None,
) -> BucketBootstrapResult:
    """Ensure the configured buckets exist and seed them from the seed directory.

    ``buckets`` narrows the pass to those names and skips the seed directory:
    an extension's own bucket (the registry's), which it makes whether the
    object store is the internal one or the operator's. Synchronous (boto3); callers on the event
    loop wrap it in a thread.
    """
    settings = settings or get_settings()
    if client is None:
        from ..s3_client import get_s3_client, platform_connection

        try:
            conn = platform_connection()
        except ValueError as exc:
            logger.warning(
                "Skipping object store bucket bootstrap: %s",
                exc,
                extra={"action": "bootstrap_buckets"},
            )
            return BucketBootstrapResult(reachable=False)
        client = get_s3_client(conn, config_overrides=BOOTSTRAP_CLIENT_CONFIG)

    if not wait_for_endpoint(
        client, timeout_seconds=wait_seconds, interval_seconds=_WAIT_INTERVAL_SECONDS
    ):
        logger.warning(
            "Object store is not reachable; buckets are not bootstrapped and uploads "
            "will fail until it is available",
            extra={"action": "bootstrap_buckets", "endpoint_url": settings.s3_endpoint_url},
        )
        return BucketBootstrapResult(reachable=False)

    created: list[str] = []
    present: list[str] = []
    refused: list[str] = []
    seeded = skipped = failed = 0
    narrowed = buckets is not None
    buckets = list(buckets) if buckets is not None else configured_buckets(settings)
    try:
        for bucket in buckets:
            outcome = ensure_bucket(client, bucket, region=settings.s3_region)
            {"created": created, "present": present, "refused": refused}[outcome].append(bucket)

        seed_root = Path(settings.s3_seed_dir) if settings.s3_seed_dir and not narrowed else None
        if seed_root is not None and seed_root.is_dir():
            for bucket_dir in sorted(p for p in seed_root.iterdir() if p.is_dir()):
                if bucket_dir.is_symlink():
                    # Path.is_dir() follows links; a linked bucket directory
                    # could point anywhere on the API container's filesystem.
                    logger.warning(
                        "Ignoring symlink in seed directory",
                        extra={"action": "seed_bucket", "path": str(bucket_dir)},
                    )
                    continue
                bucket = bucket_dir.name
                if bucket not in buckets:
                    outcome = ensure_bucket(client, bucket, region=settings.s3_region)
                    {"created": created, "present": present, "refused": refused}[outcome].append(
                        bucket
                    )
                    if outcome == "refused":
                        continue
                elif bucket in refused:
                    continue
                counts = seed_bucket(client, bucket, bucket_dir)
                seeded += counts.seeded
                skipped += counts.skipped
                failed += counts.failed
    except Exception as exc:  # noqa: BLE001 - only transport failures are absorbed
        # The store answered the reachability probe and then stopped (restart,
        # network blip, timeout). That is the unreachable case arriving late,
        # not a bug: report what was done and let the backfill job finish the
        # rest, rather than aborting API startup. Anything else propagates.
        if isinstance(exc, SeedInterrupted):
            seeded += exc.counts.seeded
            skipped += exc.counts.skipped
            failed += exc.counts.failed
        elif not _is_connection_error(exc):
            raise
        partial = BucketBootstrapResult(
            reachable=False,
            buckets_created=tuple(created),
            buckets_present=tuple(present),
            buckets_refused=tuple(refused),
            objects_seeded=seeded,
            objects_skipped=skipped,
            objects_failed=failed,
        )
        logger.warning(
            "Object store stopped answering during bucket bootstrap; the remaining "
            "buckets and seed files are left to the next backfill run",
            extra={
                "action": "bootstrap_buckets",
                "endpoint_url": settings.s3_endpoint_url,
                "error": str(exc),
                **partial.as_notes(),
            },
        )
        return partial

    result = BucketBootstrapResult(
        reachable=True,
        buckets_created=tuple(created),
        buckets_present=tuple(present),
        buckets_refused=tuple(refused),
        objects_seeded=seeded,
        objects_skipped=skipped,
        objects_failed=failed,
    )
    log = logger.warning if refused or failed else logger.info
    log(
        "Object store buckets ensured",
        extra={"action": "bootstrap_buckets", **result.as_notes()},
    )
    return result


async def ensure_internal_buckets(db: AsyncSession | None = None) -> BucketBootstrapResult:
    """Startup-provisioner entry point (the session argument is unused)."""
    return await asyncio.to_thread(bootstrap_buckets)
