# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""File repository and stored file management endpoints.

Handles the generic file catalog backed by S3 file repositories.
"""

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import posixpath
import socket
import ssl
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, BinaryIO, Literal, cast
from urllib.parse import unquote, urljoin, urlparse
from uuid import UUID, uuid4

import httpx
from botocore.exceptions import ClientError
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import StreamingResponse
from sqlalchemy import String, cast as sa_cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from packages.core.enums import AuditAction, AuditOutcome
from packages.core.settings import get_settings

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import (
    FileRepository as FileRepositoryModel,
    FileRepositoryFolder as FileRepositoryFolderModel,
    Organization,
    StoredFile as StoredFileModel,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ConflictDetail,
    ErrorDetail,
    FileDownloadUrlResponse,
    FileImportRequest,
    FileMoveRequest,
    FileRepository,
    FileRepositoryCreate,
    FileRepositoryFolder,
    FileRepositoryFolderCreate,
    FileRepositoryFolderRenameRequest,
    FileRepositoryFolderSummary,
    FileRepositoryKindInfo,
    FileRepositoryKindsResponse,
    FileRepositoryTestConnectionResult,
    FileRepositoryUpdate,
    FileUsageResponse,
    StoredFile,
    StoredFileSummary,
    StoredFileUpdate,
    normalize_object_prefix,
)
from ..services.s3_client import (
    STORE_UNREACHABLE_ERRORS,
    delete_object,
    generate_presigned_get_url,
    get_object_info,
    put_object_stream,
    stream_object,
)
from ..services.storage import (
    StorageKindValidationError,
    get_storage_kind,
    list_storage_kinds,
    normalize_storage_config,
)
from ..services.storage.connections import (
    StorageConnectionError,
    resolve_repository_connection,
)
from ..services.storage.s3 import uses_custom_credentials
from ..services.tag_filters import extract_tag_filters, json_text_value
from ..stored_file_fields import (
    FileFieldError,
    merge_map,
    parse_attributes,
    parse_json_object_field,
    parse_tags,
)
from ..tenancy import UNSCOPED, OrgContext, Unscoped, current_org_id
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter
from ..utils import attachment_content_disposition

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/file-repositories", tags=["file-repositories"])
files_router = APIRouter(prefix="/files", tags=["files"])

DEFAULT_FILE_REPOSITORY_NAME = "Internal object storage"
# Name the managed row is provisioned under when a user-created repository in
# the organization already holds DEFAULT_FILE_REPOSITORY_NAME (a numbered
# variant when this one is taken too; see _free_managed_fallback_name). The
# reconcile renames it back to the default once that name is free again.
MANAGED_FILE_REPOSITORY_FALLBACK_NAME = f"{DEFAULT_FILE_REPOSITORY_NAME} (platform)"
DEFAULT_FILE_REPOSITORY_KIND = "s3"

# A POSIX-backed store maps one key segment to one directory entry (255 bytes)
# and caps the whole key; refusing up front turns its opaque failure into a
# clear client error.
MAX_OBJECT_FILENAME_BYTES = 255
MAX_OBJECT_KEY_BYTES = 1024
# StoredFile.object_key is String(500): a longer key would be written to the
# store and then refused by the database, leaving an orphaned object.
MAX_OBJECT_KEY_CHARS = 500
# Store-side refusals of a key that still slipped through, mapped to 400.
_OBJECT_KEY_REJECTED_CODES = frozenset(
    {
        "KeyTooLongError",
        "InvalidObjectName",
        "DirectoryObjectContainsData",
        "ExistingObjectIsDirectory",
        "ObjectParentIsFile",
    }
)

# Fields to include in audit log snapshots for file repositories
FILE_REPOSITORY_AUDIT_FIELDS = [
    "id",
    "name",
    "kind",
    "endpoint_url",
    "bucket",
    "prefix",
    "is_default",
    "managed",
]

# Fields to include in audit log snapshots for stored files
STORED_FILE_AUDIT_FIELDS = [
    "id",
    "file_repository_id",
    "type",
    "filename",
    "size_bytes",
    "sha256",
    "source",
    "source_url",
]

# Fields to include in audit log snapshots for logical folders
FILE_REPOSITORY_FOLDER_AUDIT_FIELDS = ["id", "file_repository_id", "path"]


async def _audit_repository_created(db: AsyncSession, repo: FileRepositoryModel) -> None:
    """Record a repository the ensure-default route just provisioned."""
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="file_repository",
        after_state=entity_to_dict(repo, FILE_REPOSITORY_AUDIT_FIELDS),
        extra_details={"source": "ensure_default"},
        org_id=repo.org_id,
        entity=repo,
    )


# ============================================================
# SSRF Protection Helpers
# ============================================================


# Ranges `is_private` does not cover on the Python versions we support. Applied
# only under ``strict``: a cluster can legitimately sit behind carrier-grade NAT
# (EKS hands out 100.64/10 for pod secondary CIDRs), so tightening this for the
# file-repository endpoint checks would make existing rows un-editable.
_CARRIER_NAT = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598
_IPV6_SITE_LOCAL = ipaddress.ip_network("fec0::/10")  # deprecated, still routed


def _is_forbidden_address(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, strict: bool
) -> bool:
    """True for an address a server-side fetch must not reach."""
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return True
    if not strict:
        return False
    if ip.is_multicast or ip.is_unspecified:
        return True
    return ip in (_CARRIER_NAT if ip.version == 4 else _IPV6_SITE_LOCAL)


def validate_url_for_ssrf(url: str, *, strict: bool = False) -> list[str]:
    """Validate a URL is safe to fetch (SSRF protection).

    Raises HTTPException if URL points to private/internal networks. Returns the
    addresses the hostname resolved to, so a caller that goes on to issue the
    request can pin the connection to an address that was actually checked --
    resolving here and letting the client resolve again leaves a window in which
    the answer can change (DNS rebinding).

    ``strict`` additionally rejects carrier-grade NAT, IPv6 site-local,
    multicast, the unspecified address and credentials embedded in the URL. Only
    the file-import path passes it: the endpoint checks at
    :func:`_validate_endpoint_for_mode` keep today's acceptance criteria so that
    stored repositories stay creatable, editable and appliable from a bundle.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs are supported")

    if strict and (parsed.username or parsed.password):
        # Credentials in the URL would be replayed to every redirect target.
        raise HTTPException(status_code=400, detail="URL must not contain embedded credentials")

    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Invalid URL: missing hostname")

    resolved: list[str] = []
    try:
        addr_info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        for _family, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue  # Not a valid IP, continue
            if _is_forbidden_address(ip, strict=strict):
                raise HTTPException(
                    status_code=400,
                    detail=f"URL resolves to private/internal network ({ip_str}) which is not allowed",
                )
            # Normalized form of an address we just checked, for the pin below.
            resolved.append(str(ip))
    except socket.gaierror as e:
        raise HTTPException(status_code=400, detail=f"Cannot resolve hostname: {e}") from e

    if not resolved:
        raise HTTPException(status_code=400, detail="Cannot resolve hostname to a usable address")
    return resolved


def _import_ssl_context() -> ssl.SSLContext:
    """The TLS trust store httpx would have built with ``trust_env`` on.

    The import client passes ``trust_env=False`` to stop proxy discovery
    undoing the address pin, but the same flag also makes httpx ignore
    ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``. Rebuilding the context with
    ``trust_env=True`` keeps an operator's CA bundle working: only proxy
    discovery is meant to be disabled, not certificate trust.
    """
    return httpx.create_ssl_context(trust_env=True)


@contextlib.asynccontextmanager
async def _stream_from_validated_address(client: httpx.AsyncClient, url: str, addresses: list[str]):
    """GET ``url`` with the connection pinned to one of ``addresses``.

    The SSRF check resolves the hostname, but the client resolves it again when
    it opens the connection, so a name whose answer flips in between passes the
    check and still lands somewhere internal. Connecting to a literal we already
    checked closes that window: the Host header keeps virtual hosting working
    and ``sni_hostname`` keeps TLS verified against the real name.

    Every validated address is tried in turn -- a dual-stack name resolves
    AAAA-first under RFC 6724, and pinning to just the first would strand any
    host without global IPv6 egress.
    """
    parsed = urlparse(url)
    port = f":{parsed.port}" if parsed.port else ""
    last_error: Exception | None = None

    async with contextlib.AsyncExitStack() as stack:
        for address in addresses:
            literal = f"[{address}]" if ":" in address else address
            pinned = parsed._replace(netloc=f"{literal}{port}").geturl()
            try:
                response = await stack.enter_async_context(
                    client.stream(
                        "GET",
                        pinned,
                        headers={"Host": parsed.netloc},
                        extensions={"sni_hostname": parsed.hostname or ""},
                    )
                )
            except httpx.TransportError as exc:
                last_error = exc
                continue
            yield response
            return

    raise last_error or httpx.ConnectError("No validated address could be reached")


def normalize_folder_path(folder_path: str) -> str:
    """Normalize and validate a logical folder path.

    Empty path means repository root and is represented as an empty string.
    """
    decoded = unquote(folder_path or "").strip()
    if not decoded:
        return ""

    if "\x00" in decoded:
        raise HTTPException(status_code=400, detail="Invalid folder_path: null bytes not allowed")
    if "\\" in decoded:
        raise HTTPException(status_code=400, detail="Invalid folder_path: backslashes not allowed")
    if decoded.startswith("/"):
        raise HTTPException(
            status_code=400,
            detail="Invalid folder_path: use relative path without leading '/'.",
        )
    if ".." in decoded:
        raise HTTPException(
            status_code=400, detail="Invalid folder_path: path traversal not allowed"
        )
    if "//" in decoded:
        raise HTTPException(
            status_code=400, detail="Invalid folder_path: double slashes not allowed"
        )

    segments = [s for s in decoded.split("/") if s]
    if len(segments) > 8:
        raise HTTPException(
            status_code=400,
            detail="Invalid folder_path: maximum 8 path segments allowed",
        )

    normalized = "/".join(segments)
    if len(normalized) > 500:
        raise HTTPException(
            status_code=400,
            detail="Invalid folder_path: maximum length 500 characters",
        )
    return normalized


def _folder_expr():
    """The column holding a stored file's folder ("" for the root)."""
    return StoredFileModel.folder_path


def _file_folder_path(file_record: StoredFileModel) -> str:
    """The stored file's normalized folder path ("" for the root)."""
    return file_record.folder_path or ""


def _same_json(left: object, right: object) -> bool:
    """Whether two JSON values are the same JSON, value types included."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _file_fields_or_422(
    *,
    folder_path: str | None,
    tags: object,
    attributes: dict[str, Any] | None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """The folder, tags and attributes a new file gets from an upload or import."""
    try:
        return (
            normalize_folder_path(folder_path or ""),
            parse_tags(tags),
            parse_attributes(attributes or {}),
        )
    except FileFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


async def _lock_file_repository(db: AsyncSession, file_repository_id: UUID) -> None:
    """Lock the repository's row until the caller commits.

    Two changes that check the repository's files and then write must not both
    pass the check: the second waits here and then sees what the first did.
    FOR NO KEY UPDATE: uploads into the repository (whose rows take a key
    share on it) are not held up.
    """
    await db.execute(
        select(FileRepositoryModel.id)
        .where(FileRepositoryModel.id == file_repository_id)
        .with_for_update(key_share=True)
    )


async def _find_folder_conflict(
    db: AsyncSession,
    file_repository_id: UUID,
    filename: str,
    folder_path: str,
    exclude_file_id: UUID | None = None,
) -> StoredFileModel | None:
    """Find an active file with same filename in destination logical folder."""
    folder_expr = _folder_expr()
    query = select(StoredFileModel).where(
        StoredFileModel.file_repository_id == file_repository_id,
        StoredFileModel.deleted_at.is_(None),
        StoredFileModel.filename == filename,
    )

    if exclude_file_id is not None:
        query = query.where(StoredFileModel.id != exclude_file_id)

    if folder_path:
        query = query.where(folder_expr == folder_path)
    else:
        query = query.where(or_(folder_expr.is_(None), folder_expr == ""))

    result = await db.execute(query.limit(1))
    return result.scalar_one_or_none()


async def _refuse_a_taken_name(
    db: AsyncSession, file_repository_id: UUID, filename: str, folder_path: str
) -> None:
    """Refuse (409) a new file whose name another live file in the folder has.

    Two files under one path make a reference to it ambiguous. The same
    content is not a conflict: callers return the existing file before this.
    """
    if await _find_folder_conflict(db, file_repository_id, filename, folder_path) is not None:
        where = f"folder {folder_path}" if folder_path else "the repository root"
        raise HTTPException(
            status_code=409,
            detail=f"A file named {filename} already exists in {where}",
        )


async def _claim_new_file(
    db: AsyncSession,
    file_repository_id: UUID,
    sha256: str,
    filename: str,
    folder_path: str,
    *,
    written: tuple[str, str, Any] | None = None,
) -> StoredFileModel | None:
    """Check again, under the repository lock, just before a new file is saved.

    The checks before the object store write run unlocked, so that uploads do
    not wait on each other while bytes are sent. Two of them can both pass:
    here the second waits for the first to commit and then sees its file. The
    same content returns that file; another file under the name is refused.
    The lock is held until the caller commits.

    *written* is the object this request already put (bucket, key,
    connection): when no row is saved for it, it is logged and kept (see
    ``_note_unclaimed_object``).
    """
    await _lock_file_repository(db, file_repository_id)
    same = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.file_repository_id == file_repository_id,
            StoredFileModel.sha256 == sha256,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    existing = same.scalar_one_or_none()
    try:
        if existing is None:
            await _refuse_a_taken_name(db, file_repository_id, filename, folder_path)
    except HTTPException:
        await _note_unclaimed_object(db, file_repository_id, written)
        raise
    if existing is not None:
        await _note_unclaimed_object(db, file_repository_id, written)
    return existing


async def _note_unclaimed_object(
    db: AsyncSession, file_repository_id: UUID, written: tuple[str, str, Any] | None
) -> None:
    """Log an object this request put that no row points at; it is kept.

    The key is derived from the content and the name, so another upload of
    the same bytes under the same name, into another folder, may have written
    it too and still be about to save its row. Deleting it here could leave
    that row pointing at nothing; an unused object is the lesser harm, and a
    later upload of the same file reuses it.
    """
    if written is None:
        return
    _bucket, key, _conn = written
    used = await db.execute(
        select(StoredFileModel.id).where(
            StoredFileModel.file_repository_id == file_repository_id,
            StoredFileModel.object_key == key,
        )
    )
    if used.first() is None:
        logger.warning(
            json.dumps(
                {
                    "action": "upload_object_unclaimed",
                    "file_repository_id": str(file_repository_id),
                    "object_key": key,
                }
            )
        )


def _replace_folder_prefix(path: str, source_prefix: str, destination_prefix: str) -> str:
    """Replace a folder prefix preserving child suffixes."""
    if path == source_prefix:
        return destination_prefix
    suffix = path[len(source_prefix) :]
    if suffix.startswith("/"):
        suffix = suffix[1:]
    if not destination_prefix:
        return suffix
    if not suffix:
        return destination_prefix
    return f"{destination_prefix}/{suffix}"


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_object_filename(filename: str) -> str:
    """Reject a filename that cannot be a single object-key segment.

    Object keys join fixed segments with the client-supplied filename. The S3
    API treats ``/`` as the key delimiter and a POSIX-backed store maps keys
    to paths, collapsing ``.`` and ``..`` components, so a filename that
    escapes its own segment would land the object under another key —
    another tenant's prefix included. The byte length is capped at the POSIX
    filename limit for the same reason: a refusal here is a clear 400 where
    the store's would be an opaque failure.
    """
    if not filename or filename in {".", ".."}:
        raise HTTPException(status_code=400, detail="Filename must not be empty, '.' or '..'")
    if any(ch in filename for ch in ("/", "\\", "\x00")):
        raise HTTPException(
            status_code=400, detail="Filename must not contain '/', '\\' or NUL characters"
        )
    if len(filename.encode("utf-8")) > MAX_OBJECT_FILENAME_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Filename must not exceed {MAX_OBJECT_FILENAME_BYTES} bytes of UTF-8",
        )
    return filename


def _build_object_key(prefix: str, file_type: str, sha256: str, filename: str) -> str:
    """Join object-key segments, skipping empties so no ``//`` can appear.

    Splitting the prefix on ``/`` and dropping empty segments tolerates
    legacy rows whose prefix still carries leading/trailing or doubled
    slashes (rows created before prefixes were normalized on write).

    Every segment must stay one path component: a ``.``/``..`` segment or an
    embedded slash would let the key resolve elsewhere on a POSIX-backed
    store, so those raise instead of building a key. Callers that take the
    filename from a client validate it first (``_validate_object_filename``)
    and turn this ``ValueError`` into a 400 (``_object_key_or_400``).
    """
    segments = [*[part for part in prefix.split("/") if part], file_type, sha256[:2], sha256]
    segments.append(filename)
    segments = [segment for segment in segments if segment]
    for segment in segments:
        if segment in {".", ".."} or any(ch in segment for ch in ("/", "\\", "\x00")):
            raise ValueError(f"Object key segment {segment!r} is not a single path component")
    key = "/".join(segments)
    if posixpath.normpath(key) != key:
        raise ValueError(f"Object key {key!r} does not normalize to itself")
    if len(key.encode("utf-8")) > MAX_OBJECT_KEY_BYTES:
        raise ValueError(f"Object key exceeds {MAX_OBJECT_KEY_BYTES} bytes")
    if len(key) > MAX_OBJECT_KEY_CHARS:
        raise ValueError(f"Object key exceeds {MAX_OBJECT_KEY_CHARS} characters")
    return key


def _object_key_or_400(prefix: str, file_type: str, sha256: str, filename: str) -> str:
    try:
        return _build_object_key(prefix, file_type, sha256, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _put_object_or_400(**kwargs: Any) -> None:
    """``put_object_stream`` off the event loop, with store errors mapped to HTTP.

    The upload runs in a worker thread: a large body (or a store riding out
    a restart under the retry budget) must not stall every other request.

    Key refusals become 400s: the validation above should leave nothing for
    the store to reject, but a key the POSIX backend cannot represent (too
    long once encoded, or colliding with a directory) must not surface as an
    opaque 500. A store that stays unreachable after the retries becomes a
    503 so clients know to try again.
    """
    try:
        await asyncio.to_thread(put_object_stream, **kwargs)
    except ClientError as exc:
        code = str((exc.response.get("Error") or {}).get("Code") or "")
        if code in _OBJECT_KEY_REJECTED_CODES:
            raise HTTPException(
                status_code=400, detail=f"Object store rejected the object key ({code})"
            ) from exc
        raise
    except STORE_UNREACHABLE_ERRORS as exc:
        logger.warning("Object store unreachable during upload: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Object store is unreachable; the upload was not stored. Try again later.",
        ) from exc


async def _get_file_repository_in_org(
    db: AsyncSession, file_repository_id: UUID, org: OrgContext, *, readable: bool = False
) -> FileRepositoryModel | None:
    """Fetch a file repository by id within the active org.

    ``readable`` additionally admits the designated shared org's repositories
    (view/browse endpoints only; mutations — including uploads and folder
    changes — stay strict so shared repositories are read-only for tenants).
    """
    criterion = (
        org_read_filter(FileRepositoryModel, org)
        if readable
        else org_filter(FileRepositoryModel, org)
    )
    result = await db.execute(
        select(FileRepositoryModel).where(FileRepositoryModel.id == file_repository_id, criterion)
    )
    return result.scalar_one_or_none()


async def _find_internal_file_repository(
    db: AsyncSession, org_id: UUID
) -> FileRepositoryModel | None:
    """Find the org's platform-managed internal file repository row."""
    return await db.scalar(_internal_file_repository_query(org_id))


async def _has_any_default_file_repository(db: AsyncSession, org_id: UUID) -> bool:
    """Return True when the org already has a repository marked default."""
    result = await db.execute(
        select(FileRepositoryModel.id)
        .where(
            FileRepositoryModel.org_id == org_id,
            FileRepositoryModel.is_default == True,  # noqa: E712
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _probe_s3_endpoint(endpoint_url: str) -> bool:
    """Probe the S3 endpoint with a HEAD request.

    Returns True if the endpoint is reachable, False otherwise.
    Does not raise; failures are logged as a structured warning.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.head(endpoint_url)
        return True
    except Exception as exc:
        logger.warning(
            "Internal S3 endpoint is not reachable; file uploads will fail until it is available",
            extra={
                "action": "probe_s3_endpoint",
                "endpoint_url": endpoint_url,
                "error": str(exc),
            },
        )
        return False


def _apply_default_file_repository_config(
    file_repository: FileRepositoryModel, *, rename: bool = True, prefix: str | None = None
) -> bool:
    """Apply env-driven internal repository settings to an existing row.

    ``rename=False`` leaves the display name alone; the caller uses it when
    another repository in the organization already holds the default name,
    where renaming would only trip the per-org name uniqueness. ``prefix``
    is the org-scoped key prefix for tenant rows; the default org's row uses
    the bare platform prefix.
    """
    settings = get_settings()
    desired_values = {
        "name": DEFAULT_FILE_REPOSITORY_NAME,
        "kind": DEFAULT_FILE_REPOSITORY_KIND,
        "endpoint_url": settings.s3_endpoint_url,
        "bucket": settings.s3_bucket,
        "prefix": normalize_object_prefix(settings.s3_prefix) if prefix is None else prefix,
        # Managed rows stay in platform-credential mode forever; wiping the
        # config on every boot reverts anything injected (e.g. by a bundle).
        "config": {},
        # Self-heals rows that predate the managed flag (migration 041
        # backfills by name+kind; this reconciles the full identity).
        "managed": True,
    }
    if not rename:
        desired_values.pop("name")

    updated = False
    for field_name, desired_value in desired_values.items():
        if getattr(file_repository, field_name) != desired_value:
            setattr(file_repository, field_name, desired_value)
            updated = True

    if updated:
        file_repository.updated_at = datetime.now(UTC)
    return updated


async def _managed_rename_is_blocked(
    db: AsyncSession, org_id: UUID, file_repository: FileRepositoryModel
) -> bool:
    """Whether renaming the managed row to the default name would collide.

    The default name changed once ("Internal MinIO" became "Internal object
    storage"), so a managed row can still carry the old one while a
    user-created repository already took the new one. Renaming would violate
    the per-org name uniqueness and abort startup; keeping the old name keeps
    the row working and leaves the operator a warning to act on.
    """
    if file_repository.name == DEFAULT_FILE_REPOSITORY_NAME:
        return False
    other = await db.scalar(
        select(FileRepositoryModel.id)
        .where(
            FileRepositoryModel.org_id == org_id,
            FileRepositoryModel.name == DEFAULT_FILE_REPOSITORY_NAME,
            FileRepositoryModel.id != file_repository.id,
        )
        .limit(1)
    )
    if other is None:
        return False
    logger.warning(
        "Keeping the managed file repository's current name: another repository "
        "in the organization already uses the default name",
        extra={
            "action": "ensure_default_file_repository",
            "file_repository_id": str(file_repository.id),
            "current_name": file_repository.name,
            "default_name": DEFAULT_FILE_REPOSITORY_NAME,
            "conflicting_file_repository_id": str(other),
        },
    )
    return True


async def _find_repository_by_name(
    db: AsyncSession, org_id: UUID, name: str
) -> FileRepositoryModel | None:
    """Return the org's repository carrying ``name`` (unique per org), if any."""
    return await db.scalar(
        select(FileRepositoryModel).where(
            FileRepositoryModel.org_id == org_id,
            FileRepositoryModel.name == name,
        )
    )


def _new_managed_file_repository(
    *, name: str, prefix: str, is_default: bool, org_id: UUID | None = None
) -> FileRepositoryModel:
    """Build the env-configured managed repository row (not yet added to a session)."""
    settings = get_settings()
    values: dict[str, Any] = {
        "id": uuid4(),
        "name": name,
        "kind": DEFAULT_FILE_REPOSITORY_KIND,
        "endpoint_url": settings.s3_endpoint_url,
        "bucket": settings.s3_bucket,
        "prefix": prefix,
        "is_default": is_default,
        "managed": True,
        "created_at": datetime.now(UTC),
    }
    if org_id is not None:
        values["org_id"] = org_id
    return FileRepositoryModel(**values)


async def _free_managed_fallback_name(db: AsyncSession, org_id: UUID) -> str:
    """Pick the first fallback name no repository in the org is using.

    ``MANAGED_FILE_REPOSITORY_FALLBACK_NAME`` first, then numbered variants.
    Both reserved names can be user-created, and colliding on the fallback
    would otherwise abort startup.
    """
    stem = f"{DEFAULT_FILE_REPOSITORY_NAME} (platform"
    taken = set(
        await db.scalars(
            select(FileRepositoryModel.name).where(
                FileRepositoryModel.org_id == org_id,
                FileRepositoryModel.name.startswith(stem),
            )
        )
    )
    if MANAGED_FILE_REPOSITORY_FALLBACK_NAME not in taken:
        return MANAGED_FILE_REPOSITORY_FALLBACK_NAME
    n = 2
    while True:
        candidate = f"{stem} {n})"
        if candidate not in taken:
            return candidate
        n += 1


def _log_default_name_taken(
    org_id: UUID, occupant: FileRepositoryModel, fallback_name: str
) -> None:
    logger.warning(
        "Provisioning the managed file repository under a fallback name: another "
        "repository in the organization already uses the default name",
        extra={
            "action": "ensure_default_file_repository",
            "org_id": str(org_id),
            "conflicting_file_repository_id": str(occupant.id),
            "default_name": DEFAULT_FILE_REPOSITORY_NAME,
            "fallback_name": fallback_name,
        },
    )


async def ensure_default_file_repository(db: AsyncSession) -> tuple[FileRepositoryModel, bool]:
    """Ensure the env-configured internal file repository exists for the active org.

    Runs under the ambient org context (startup binds the default org;
    request paths bind the caller's org). Bootstrap-only default semantics:
    - On first creation, the internal repository becomes default only when the org has
      no default yet.
    - On subsequent runs, admin-selected defaults are preserved.

    Returns:
        A tuple of (file_repository, created).
    """
    settings = get_settings()
    org_id = current_org_id.get()
    if isinstance(org_id, Unscoped):
        raise RuntimeError("ensure_default_file_repository requires an active organization")
    file_repository = await _find_internal_file_repository(db, org_id)

    if file_repository is None:
        prefix = normalize_object_prefix(settings.s3_prefix)
        should_set_default = not await _has_any_default_file_repository(db, org_id)
        file_repository = _new_managed_file_repository(
            name=DEFAULT_FILE_REPOSITORY_NAME, prefix=prefix, is_default=should_set_default
        )
        db.add(file_repository)
        try:
            await db.commit()
            await db.refresh(file_repository)
        except IntegrityError:
            await db.rollback()
            adopted = await _find_internal_file_repository(db, org_id)
            if adopted is not None:
                # A concurrent provisioner won the insert; reconcile its row.
                rename = not await _managed_rename_is_blocked(db, org_id, adopted)
                if _apply_default_file_repository_config(adopted, rename=rename):
                    await db.commit()
                    await db.refresh(adopted)
                return adopted, False
            # Not the platform's row: a user-created repository holds the default
            # name. Leave it untouched and provision under a free fallback name;
            # the reconcile restores the default name once it is free. Any other
            # cause (the one-default-per-org race) is unexpected and propagates.
            occupant = await _find_repository_by_name(db, org_id, DEFAULT_FILE_REPOSITORY_NAME)
            if occupant is None:
                raise
            fallback_name = await _free_managed_fallback_name(db, org_id)
            _log_default_name_taken(org_id, occupant, fallback_name)
            should_set_default = not await _has_any_default_file_repository(db, org_id)
            file_repository = _new_managed_file_repository(
                name=fallback_name, prefix=prefix, is_default=should_set_default
            )
            db.add(file_repository)
            try:
                await db.commit()
                await db.refresh(file_repository)
            except IntegrityError:
                # Lost the race for the fallback name too; the winner is managed.
                await db.rollback()
                winner = await _find_internal_file_repository(db, org_id)
                if winner is None:
                    raise
                return winner, False

        logger.info(
            "Created default file repository",
            extra={
                "action": "ensure_default_file_repository",
                "file_repository_id": str(file_repository.id),
                "file_repository_name": file_repository.name,
                "file_repository_is_default": file_repository.is_default,
            },
        )
        if await _probe_s3_endpoint(settings.s3_endpoint_url):
            file_repository.last_connected_at = datetime.now(UTC)
            await db.commit()
        return file_repository, True

    rename = not await _managed_rename_is_blocked(db, org_id, file_repository)
    updated = _apply_default_file_repository_config(file_repository, rename=rename)
    if updated:
        try:
            await db.commit()
            await db.refresh(file_repository)
        except IntegrityError:
            # Single retry: re-fetch after a concurrent write races us, then reapply config.
            # A second IntegrityError here is unexpected and intentionally propagates to the caller.
            await db.rollback()
            file_repository = await _find_internal_file_repository(db, org_id)
            if file_repository is None:
                raise
            rename = not await _managed_rename_is_blocked(db, org_id, file_repository)
            updated = _apply_default_file_repository_config(file_repository, rename=rename)
            if updated:
                logger.warning(
                    "Retrying file repository config update after IntegrityError race",
                    extra={"action": "ensure_default_file_repository"},
                )
                await db.commit()
                await db.refresh(file_repository)
        logger.info(
            "Updated default file repository",
            extra={
                "action": "ensure_default_file_repository",
                "file_repository_id": str(file_repository.id),
                "file_repository_name": file_repository.name,
                "file_repository_is_default": file_repository.is_default,
            },
        )

    if await _probe_s3_endpoint(settings.s3_endpoint_url):
        file_repository.last_connected_at = datetime.now(UTC)
        await db.commit()
    return file_repository, False


def _org_file_repository_prefix(org_slug: str, *, is_default_org: bool) -> str:
    """Object-key prefix that isolates one org's files within the shared bucket.

    The default org keeps the bare env prefix so objects it already stored stay
    addressable; every other org gets a slug-scoped namespace, mirroring the
    per-org secret paths.
    """
    settings = get_settings()
    base = normalize_object_prefix(settings.s3_prefix)
    if is_default_org:
        return base
    slug_segment = f"orgs/{org_slug}"
    return f"{base}/{slug_segment}" if base else slug_segment


def _internal_file_repository_query(org_id: UUID):
    """Select an org's platform-provisioned internal repository row.

    Matched on the ``managed`` flag alone. Migration 041 stamped every legacy
    internal row and the platform has flagged its own rows ever since, so an
    unflagged row can only be user-created or imported: even one that reuses
    the display name and points at the configured endpoint and bucket must
    never be mistaken for the managed row, or it would be reconciled (prefix
    and config overwritten, ``managed`` set) or later deleted as "internal
    scaffolding".
    """
    return (
        select(FileRepositoryModel)
        .where(
            FileRepositoryModel.org_id == org_id,
            FileRepositoryModel.managed == True,  # noqa: E712
        )
        .order_by(FileRepositoryModel.created_at)
        .limit(1)
    )


async def provision_org_file_repository(
    db: AsyncSession, org_id: UUID, org_slug: str
) -> tuple[FileRepositoryModel, bool]:
    """Ensure ``org`` sees the shared internal object store as a file repository.

    The object store is shared infrastructure — one endpoint and bucket for the whole
    platform — so each org gets its own :class:`FileRepository` row pointing at
    it, isolated by an org-scoped key prefix. This mirrors the shared internal
    secret backend with per-org secret paths and makes object storage usable
    from a freshly created org with no manual setup.

    Net-agnostic and idempotent: it disables the tenancy filter and addresses
    the target org explicitly, so it is safe to call from org creation (which
    runs under the admin's own org context) and from startup backfill alike.
    Flushes but does not commit — the caller owns the transaction boundary.

    Returns ``(file_repository, created)``.
    """
    settings = get_settings()
    is_default_org = org_slug == settings.default_org_slug
    prefix = _org_file_repository_prefix(org_slug, is_default_org=is_default_org)

    token = current_org_id.set(UNSCOPED)
    try:
        existing = await db.scalar(_internal_file_repository_query(org_id))
        if existing is not None:
            # Reconcile the connection settings from the environment on every
            # pass, so a store swap or a rename reaches every organization's
            # managed row through the backfill, not only the default org's
            # (which the startup provisioner handles). The org-scoped prefix
            # is kept.
            rename = not await _managed_rename_is_blocked(db, org_id, existing)
            if _apply_default_file_repository_config(existing, rename=rename, prefix=prefix):
                await db.flush()
            return existing, False

        has_default = await db.scalar(
            select(FileRepositoryModel.id)
            .where(
                FileRepositoryModel.org_id == org_id,
                FileRepositoryModel.is_default == True,  # noqa: E712
            )
            .limit(1)
        )
        repo = _new_managed_file_repository(
            name=DEFAULT_FILE_REPOSITORY_NAME,
            prefix=prefix,
            is_default=has_default is None,
            org_id=org_id,
        )
        # Two concurrent provisioners (startup replicas, simultaneous org
        # creates) can both observe "missing" and insert; the per-org name
        # uniqueness makes the loser fail. Confine that failure to a savepoint
        # and adopt the winner's row instead of aborting the caller's
        # transaction.
        savepoint = await db.begin_nested()
        try:
            db.add(repo)
            await db.flush()
        except IntegrityError:
            await savepoint.rollback()
            winner = await db.scalar(_internal_file_repository_query(org_id))
            if winner is not None:
                return winner, False
            # A user-created repository holds the default name: never adopt it
            # (see _internal_file_repository_query); provision under a free
            # fallback name instead. Anything else is unexpected and propagates.
            occupant = await _find_repository_by_name(db, org_id, DEFAULT_FILE_REPOSITORY_NAME)
            if occupant is None:
                raise
            fallback_name = await _free_managed_fallback_name(db, org_id)
            _log_default_name_taken(org_id, occupant, fallback_name)
            repo = _new_managed_file_repository(
                name=fallback_name,
                prefix=prefix,
                is_default=has_default is None,
                org_id=org_id,
            )
            savepoint = await db.begin_nested()
            try:
                db.add(repo)
                await db.flush()
            except IntegrityError:
                # Lost the race for the fallback name too; the winner is managed.
                await savepoint.rollback()
                winner = await db.scalar(_internal_file_repository_query(org_id))
                if winner is None:
                    raise
                return winner, False
        logger.info(
            "Provisioned internal file repository for organization",
            extra={
                "action": "provision_org_file_repository",
                "org_id": str(org_id),
                "file_repository_id": str(repo.id),
                "prefix": prefix,
            },
        )
        return repo, True
    finally:
        current_org_id.reset(token)


async def ensure_org_file_repositories(db: AsyncSession) -> tuple[int, int]:
    """Backfill the shared internal file repository for every active org.

    New orgs are provisioned at creation time; this covers orgs that predate
    that wiring (or whose creation-time provisioning failed). Runs as a
    periodic maintenance job, not at startup. One org's failure never stops
    the sweep, but failures are counted and returned so the caller can report
    the run as degraded instead of silently succeeding.

    Returns ``(ensured, failed)`` — orgs now holding their internal
    repository (pre-existing or just created) vs. orgs whose provisioning
    failed this pass.
    """
    token = current_org_id.set(UNSCOPED)
    try:
        rows = (
            await db.execute(
                select(Organization.id, Organization.slug).where(
                    Organization.is_active == True  # noqa: E712
                )
            )
        ).all()
    finally:
        current_org_id.reset(token)

    ensured = 0
    failed = 0
    for org_id, org_slug in rows:
        try:
            await provision_org_file_repository(db, org_id, org_slug)
            # Commit after every org, not only after a creation: a reconcile
            # of an existing row is only flushed, and the rollback below for
            # a later org would otherwise discard it while it is already
            # counted as ensured. A commit on a clean session is a no-op.
            await db.commit()
            ensured += 1
        except Exception:
            failed += 1
            await db.rollback()
            logger.warning(
                "Failed to provision internal file repository for organization",
                extra={"action": "ensure_org_file_repositories", "org_id": str(org_id)},
                exc_info=True,
            )
    return ensured, failed


async def delete_empty_internal_file_repository(db: AsyncSession, org_id: UUID) -> bool:
    """Drop an org's auto-provisioned internal file repository when it is empty.

    Org deletion requires a resource-free org (``org_id`` FKs are ``ON DELETE
    RESTRICT``). Since every org is auto-provisioned an internal file
    repository, that scaffolding would otherwise make an empty org permanently
    undeletable. Remove it only when it holds no files — a repository with
    stored files means the org owns real data and the RESTRICT guard should
    (correctly) keep blocking deletion. Flushes; the caller owns the commit.

    Returns True if a repository was removed.
    """
    token = current_org_id.set(UNSCOPED)
    try:
        repo = await db.scalar(_internal_file_repository_query(org_id))
        if repo is None:
            return False
        file_count = await db.scalar(
            select(func.count())
            .select_from(StoredFileModel)
            .where(StoredFileModel.file_repository_id == repo.id)
        )
        if file_count:
            return False
        await db.delete(repo)
        await db.flush()
        return True
    finally:
        current_org_id.reset(token)


def _require_platform_endpoint(endpoint_url: str) -> None:
    """422 unless the URL equals the configured platform S3 endpoint.

    Applies to platform-credential-mode repositories only (no per-repo
    credential refs): their operations use the platform credential set, so
    accepting a different URL here would create a repository that silently
    reads and writes somewhere else.
    """
    settings = get_settings()
    if endpoint_url.rstrip("/") != settings.s3_endpoint_url.rstrip("/"):
        raise HTTPException(
            status_code=422,
            detail=(
                "Endpoint URL must match the platform S3 endpoint "
                f"({settings.s3_endpoint_url}); set per-repository credential "
                "refs in the repository config to use a different endpoint."
            ),
        )


def _validate_endpoint_for_mode(endpoint_url: str, config: dict) -> None:
    """Endpoint policy depends on the credential mode.

    Platform-credential mode (no per-repo refs): the endpoint must equal the
    platform endpoint. Per-repo mode: any endpoint is allowed, but it must
    pass the SSRF check unless the repository's ``allow_insecure_url`` opt-in
    is set (mirroring ``GitRepository.allow_insecure_url``).
    """
    if not uses_custom_credentials(config):
        _require_platform_endpoint(endpoint_url)
        return
    if not config.get("allow_insecure_url"):
        validate_url_for_ssrf(endpoint_url)


def _scope_location_for_mode(
    org: OrgContext, endpoint_url: str, bucket: str, prefix: str, config: dict
) -> str:
    """Enforce the tenant boundary of a repository's location; return the prefix to store.

    Per-repo credential mode may address any bucket the referenced credentials
    can reach - the tenant supplies its own keys. Platform-credential mode
    reuses the deployment's ``HEGEMONY_S3_*`` identity, so an org admin could
    otherwise point a repository at another tenant's bucket or key prefix and
    read, overwrite or delete its objects with the platform's credentials.
    Callers who are not platform admins are therefore confined to the
    platform bucket and to their organization's key namespace
    (``<s3_prefix>/orgs/<slug>/…``, the same namespace the managed repository
    is provisioned under). A prefix outside that namespace is scoped into it
    rather than rejected, so the form's default ``files`` lands at
    ``…/orgs/<slug>/files``. The default org keeps its pre-tenancy bare
    prefix, under which every other org's ``orgs/<slug>`` namespace nests, so
    its admins are kept out of that subtree instead. Platform admins are
    unrestricted: they provision cross-org resources such as a shared
    golden-image bucket for the shared org.
    """
    _validate_endpoint_for_mode(endpoint_url, config)
    normalized = normalize_object_prefix(prefix)
    if uses_custom_credentials(config) or org.is_platform_admin:
        return normalized
    settings = get_settings()
    if bucket != settings.s3_bucket:
        raise HTTPException(
            status_code=422,
            detail=(
                "Platform-credential repositories must use the platform bucket "
                f"({settings.s3_bucket}); set per-repository credential refs in the "
                "repository config to address another bucket."
            ),
        )
    is_default_org = org.org_slug == settings.default_org_slug
    org_prefix = _org_file_repository_prefix(org.org_slug, is_default_org=is_default_org)
    if not org_prefix or normalized == org_prefix or normalized.startswith(f"{org_prefix}/"):
        scoped = normalized
    else:
        scoped = f"{org_prefix}/{normalized}" if normalized else org_prefix
    if is_default_org:
        # Checked on the FINAL key prefix: a relative ``orgs/<slug>/...`` would
        # otherwise be scoped straight into the tenant subtree.
        tenant_root = f"{org_prefix}/orgs" if org_prefix else "orgs"
        if scoped == tenant_root or scoped.startswith(f"{tenant_root}/"):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Prefix '{tenant_root}/' holds other organizations' file "
                    "namespaces; choose a prefix outside it."
                ),
            )
    return scoped


async def _clear_other_default_file_repositories(
    db: AsyncSession, org_id: UUID, keep_id: UUID, now: datetime
) -> None:
    """Clear the org's default flag on every repository except ``keep_id``.

    Core UPDATE with an explicit org filter — the session-level tenancy
    guard only rewrites ORM SELECTs, so the criterion must be spelled out
    here. Clearing before setting keeps the partial unique index satisfied
    within a single transaction.
    """
    await db.execute(
        update(FileRepositoryModel)
        .where(
            FileRepositoryModel.org_id == org_id,
            FileRepositoryModel.id != keep_id,
            FileRepositoryModel.is_default == True,  # noqa: E712
        )
        .values(is_default=False, updated_at=now)
        .execution_options(synchronize_session="fetch")
    )


def _definition_references_file(definition: object, file_id_str: str) -> bool:
    """True when any ``file_ids`` list anywhere in the definition holds the id.

    Step configs are plugin-defined (``file_ids`` is the convention for steps
    that take repository files, including out-of-tree plugins), so walk the
    whole JSON document rather than assuming a fixed schema path.
    """
    if isinstance(definition, dict):
        for key, value in definition.items():
            if (
                key == "file_ids"
                and isinstance(value, list)
                and any(isinstance(item, str) and item.lower() == file_id_str for item in value)
            ):
                return True
            if _definition_references_file(value, file_id_str):
                return True
        return False
    if isinstance(definition, list):
        return any(_definition_references_file(item, file_id_str) for item in definition)
    return False


@dataclass(frozen=True)
class _RepositoryReach:
    """Which organizations' flows find a repository when they name it.

    A file reference names its repository by name, looked up in the run's
    organization first and then in the shared organization's. So a flow of the
    repository's own organization finds it; a flow of any organization without
    a repository of that name finds the shared organization's; and a flow of
    the shared organization, which other organizations can run, finds each
    organization's own repository there.
    """

    name: str
    repository_org_id: UUID
    owners: frozenset[UUID]
    shared_org_id: UUID | None

    def reaches(self, flow_org_id: UUID) -> bool:
        if flow_org_id == self.repository_org_id:
            return True
        if self.shared_org_id is None:
            return False
        if self.repository_org_id == self.shared_org_id:
            return flow_org_id not in self.owners
        return flow_org_id == self.shared_org_id


async def _repository_reach(
    db: AsyncSession, repository_org_id: UUID, name: str
) -> _RepositoryReach:
    """The reach of the repository called ``name`` in ``repository_org_id`` (run UNSCOPED)."""
    from ..services.shared_org import resolve_shared_org_id

    owners = frozenset(
        (
            await db.execute(
                select(FileRepositoryModel.org_id).where(FileRepositoryModel.name == name)
            )
        ).scalars()
    )
    return _RepositoryReach(
        name=name,
        repository_org_id=repository_org_id,
        owners=owners,
        shared_org_id=await resolve_shared_org_id(db),
    )


async def _scan_flows(
    db: AsyncSession,
    *,
    caller_org_id: UUID,
    fragments: list[tuple[str, bool]],
    matches: Callable[[UUID, object], bool],
) -> tuple[list[str], int]:
    """Flows whose definition ``matches``: live drafts and committed versions.

    ``fragments`` is a cheap SQL pre-filter: ``(text, case_insensitive)``
    pairs, already LIKE-escaped, one of which every matching definition's
    JSON text contains. Runs UNSCOPED, since any organization's flow may name
    a shared file. Returns the caller organization's matching flow names and
    the number of matching flows of other organizations (never their names).

    Historical versions are not scanned: immutable records would block a
    change forever (the same policy as the secret-backend usage scan).
    """
    from sqlalchemy import and_

    from ..models import FlowDefinition, FlowDefinitionVersion

    def prefilter(column: Any) -> Any:
        text = sa_cast(column, String)
        return or_(
            *(
                text.ilike(f"%{fragment}%", escape="\\")
                if case_insensitive
                else text.like(f"%{fragment}%", escape="\\")
                for fragment, case_insensitive in fragments
            )
        )

    own_names: set[str] = set()
    foreign_flow_ids: set[UUID] = set()

    def collect(flow_id: UUID, flow_name: str, org_id: UUID, definition: object) -> None:
        if not matches(org_id, definition):
            return
        if org_id == caller_org_id:
            own_names.add(flow_name)
        else:
            foreign_flow_ids.add(flow_id)

    token = current_org_id.set(UNSCOPED)
    try:
        drafts = await db.execute(
            select(
                FlowDefinition.id,
                FlowDefinition.name,
                FlowDefinition.org_id,
                FlowDefinition.definition_json,
            ).where(
                FlowDefinition.deleted_at.is_(None),
                prefilter(FlowDefinition.definition_json),
            )
        )
        for row in drafts.fetchall():
            collect(*row)
        committed = await db.execute(
            select(
                FlowDefinition.id,
                FlowDefinition.name,
                FlowDefinition.org_id,
                FlowDefinitionVersion.definition_json,
            )
            .join(
                FlowDefinitionVersion,
                and_(
                    FlowDefinitionVersion.flow_id == FlowDefinition.id,
                    FlowDefinitionVersion.version == FlowDefinition.committed_version,
                ),
            )
            .where(
                FlowDefinition.deleted_at.is_(None),
                prefilter(FlowDefinitionVersion.definition_json),
            )
        )
        for row in committed.fetchall():
            collect(*row)
    finally:
        current_org_id.reset(token)
    return sorted(own_names), len(foreign_flow_ids)


def _name_fragments(name: str) -> list[tuple[str, bool]]:
    """Pre-filter fragments for a repository name, as references spell it."""
    from ..services.file_refs import text_fragments

    return [
        ("%".join(_escape_like(piece) for piece in pieces), False)
        for pieces in text_fragments(name)
    ]


async def _another_copy_remains(
    db: AsyncSession, stored_file: StoredFileModel, leaving: set[UUID]
) -> bool:
    """Whether a live file other than those ``leaving`` has ``stored_file``'s path.

    Two files under one path make a reference to it ambiguous; removing the
    extra copy is how that is put right, so it must not be refused.
    """
    from ..services.file_refs import file_path

    # Two moves or deletes of the copies at one path must not each count the
    # other as the copy that remains.
    await _lock_file_repository(db, stored_file.file_repository_id)
    # The folder as a reference's path finds it: stored text, not decoded.
    folder = file_path(stored_file).rpartition("/")[0]
    folder_expr = _folder_expr()
    query = select(StoredFileModel.id).where(
        StoredFileModel.file_repository_id == stored_file.file_repository_id,
        StoredFileModel.deleted_at.is_(None),
        StoredFileModel.filename == stored_file.filename,
        StoredFileModel.id.not_in(leaving),
    )
    if folder:
        query = query.where(folder_expr == folder)
    else:
        query = query.where(or_(folder_expr.is_(None), folder_expr == ""))
    return (await db.scalar(query.limit(1))) is not None


async def _find_file_references_in_flows(
    db: AsyncSession,
    file_id: UUID,
    caller_org_id: UUID,
    stored_file: StoredFileModel | None = None,
    *,
    by_path_only: bool = False,
) -> tuple[list[str], int]:
    """Flows that reference ``file_id`` (they block its deletion).

    A flow references the file by id (a ``file_ids`` list) or, when
    ``stored_file`` is given, by a file reference (repository name and path,
    see :mod:`apps.api.services.file_refs`). With ``by_path_only`` only the
    second kind counts: a move changes a file's path, not its id. A reference
    by path does not count while another live copy keeps that path.

    Returns ``(caller_org_flow_names, foreign_flow_count)``.
    """
    from ..services.file_refs import file_path, iter_file_refs

    file_id_str = str(file_id).lower()
    # UUID strings contain no LIKE metacharacters; ilike tolerates any case.
    fragments: list[tuple[str, bool]] = [] if by_path_only else [(file_id_str, True)]

    reach: _RepositoryReach | None = None
    ref_path = ""
    if stored_file is not None:
        token = current_org_id.set(UNSCOPED)
        try:
            repository_name = await db.scalar(
                select(FileRepositoryModel.name).where(
                    FileRepositoryModel.id == stored_file.file_repository_id
                )
            )
            if repository_name is not None and not await _another_copy_remains(
                db, stored_file, {stored_file.id}
            ):
                reach = await _repository_reach(db, stored_file.org_id, repository_name)
                ref_path = file_path(stored_file)
        finally:
            current_org_id.reset(token)
    if reach is not None:
        fragments += _name_fragments(reach.name)
    if not fragments:
        return [], 0

    def matches(org_id: UUID, definition: object) -> bool:
        if not by_path_only and _definition_references_file(definition, file_id_str):
            return True
        if reach is None or not reach.reaches(org_id):
            return False
        return any(
            ref.repository == reach.name and ref.path == ref_path
            for ref in iter_file_refs(definition)
        )

    return await _scan_flows(db, caller_org_id=caller_org_id, fragments=fragments, matches=matches)


async def _refuse_moving_files_flows_name(
    db: AsyncSession,
    stored_files: list[StoredFileModel],
    caller_org_id: UUID,
    *,
    whole_subtree: bool = False,
    action: str = "moving",
) -> None:
    """Refuse (409) a move or rename that would change the path a flow names.

    A flow that names a file by repository and path (a file reference) stops
    finding it once the file's folder changes, so such a move is refused like
    a delete. A flow that names the file only by id is unaffected, and so is
    moving an extra copy while another file keeps the path. The flows are
    scanned once per repository, however many files move.
    ``whole_subtree``: every file under the moved folder moves, so no copy of
    one stays behind and the copy check is skipped. ``action`` names the
    change in the refusal ("moving", "renaming").
    """
    from ..services.file_refs import file_path, iter_file_refs

    leaving = {stored_file.id for stored_file in stored_files}
    by_repository: dict[UUID, list[StoredFileModel]] = {}
    for stored_file in stored_files:
        by_repository.setdefault(stored_file.file_repository_id, []).append(stored_file)

    own_names: set[str] = set()
    foreign_count = 0
    named: set[str] = set()
    for repository_id, files in by_repository.items():
        token = current_org_id.set(UNSCOPED)
        try:
            repository_name = await db.scalar(
                select(FileRepositoryModel.name).where(FileRepositoryModel.id == repository_id)
            )
            if repository_name is None:
                continue
            paths: dict[str, str] = {}
            for stored_file in files:
                if whole_subtree or not await _another_copy_remains(db, stored_file, leaving):
                    paths[file_path(stored_file)] = stored_file.filename
            reach = await _repository_reach(db, files[0].org_id, repository_name)
        finally:
            current_org_id.reset(token)
        if not paths:
            continue

        def matches(org_id: UUID, definition: object, reach=reach, paths=paths) -> bool:
            if not reach.reaches(org_id):
                return False
            hit = False
            for ref in iter_file_refs(definition):
                if ref.repository == reach.name and ref.path in paths:
                    named.add(paths[ref.path])
                    hit = True
            return hit

        flows, foreign = await _scan_flows(
            db,
            caller_org_id=caller_org_id,
            fragments=_name_fragments(repository_name),
            matches=matches,
        )
        own_names.update(flows)
        foreign_count += foreign
    if not own_names and not foreign_count:
        return
    ordered = sorted(named)
    files_text = ", ".join(ordered[:5]) + (
        f" (+{len(ordered) - 5} more)" if len(ordered) > 5 else ""
    )
    if own_names:
        detail = f"Flow(s) name {files_text} by its path: " + ", ".join(sorted(own_names))
        if foreign_count:
            detail += f" (+{foreign_count} in other organizations)"
    else:
        detail = f"{foreign_count} flow(s) in other organizations name {files_text} by its path"
    detail += f"; {action} it would break them. Change those flows first."
    raise HTTPException(status_code=409, detail=detail)


async def _refuse_renaming_a_file_runs_download(
    db: AsyncSession, stored_file: StoredFileModel
) -> None:
    """Refuse (409) renaming a file a running step holds a download link to.

    The link carries the file's name and opens the file only under it, so a
    rename would break a transfer to a device in the middle of a run.
    """
    from ..services.file_links import runs_with_live_links

    runs = await runs_with_live_links(db, stored_file.id)
    if runs:
        listed = ", ".join(str(run_id) for run_id in runs[:3])
        more = f" (+{len(runs) - 3} more)" if len(runs) > 3 else ""
        raise HTTPException(
            status_code=409,
            detail=(
                f"A running step is downloading {stored_file.filename} (run {listed}{more}); "
                "renaming it would break the download. Rename it after the run ends."
            ),
        )


async def _refuse_renaming_a_repository_flows_name(
    db: AsyncSession, file_repository: FileRepositoryModel, caller_org_id: UUID
) -> None:
    """Refuse (409) renaming a repository while a flow names it in a file reference.

    A file reference names its repository by name, so a rename would break
    every flow that finds this repository by that name (see
    :class:`_RepositoryReach`).
    """
    from ..services.file_refs import definition_names_repository

    token = current_org_id.set(UNSCOPED)
    try:
        reach = await _repository_reach(db, file_repository.org_id, file_repository.name)
    finally:
        current_org_id.reset(token)
    own_names, foreign_count = await _scan_flows(
        db,
        caller_org_id=caller_org_id,
        fragments=_name_fragments(reach.name),
        matches=lambda org_id, definition: reach.reaches(org_id)
        and definition_names_repository(definition, reach.name),
    )
    if not own_names and not foreign_count:
        return
    if own_names:
        detail = "Flow(s) name files of this repository by its name: " + ", ".join(own_names)
        if foreign_count:
            detail += f" (+{foreign_count} in other organizations)"
    else:
        detail = (
            f"{foreign_count} flow(s) in other organizations name files of this "
            "repository by its name"
        )
    detail += "; renaming it would break them. Change those flows first."
    raise HTTPException(status_code=409, detail=detail)


async def _refuse_shadowing_a_shared_repository(db: AsyncSession, name: str, org_id: UUID) -> None:
    """Refuse (409) giving an organization's repository a name its flows find shared.

    A flow running in ``org_id`` that names the shared organization's
    repository ``name`` finds it only while ``org_id`` has no repository of
    that name. A repository of its own called ``name`` (created or renamed)
    would take its place for those flows, which then download another file or
    none.
    """
    from ..services.file_refs import definition_names_repository
    from ..services.shared_org import resolve_shared_org_id

    token = current_org_id.set(UNSCOPED)
    try:
        shared_org_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
        shared_has_it = (
            shared_org_id is not None
            and (
                await db.scalar(
                    select(FileRepositoryModel.id).where(
                        FileRepositoryModel.org_id == shared_org_id,
                        FileRepositoryModel.name == name,
                    )
                )
            )
            is not None
        )
    finally:
        current_org_id.reset(token)
    if not shared_has_it:
        return
    own_names, foreign_count = await _scan_flows(
        db,
        caller_org_id=org_id,
        fragments=_name_fragments(name),
        # This organization's flows, and the shared organization's flows it runs.
        matches=lambda flow_org_id, definition: flow_org_id in (org_id, shared_org_id)
        and definition_names_repository(definition, name),
    )
    if not own_names and not foreign_count:
        return
    flows = ", ".join(own_names) if own_names else ""
    if foreign_count:
        flows = (flows + f" (+{foreign_count} of the shared organization)").strip()
    raise HTTPException(
        status_code=409,
        detail=(
            f"Flow(s) find the shared repository {name!r} by that name: {flows}. "
            "A repository of this organization with the same name would take its place "
            "for them. Choose another name, or change those flows first."
        ),
    )


async def _resolve_connection_or_503(db: AsyncSession, file_repository: FileRepositoryModel):
    """Resolve the repository's connection, mapping failures to HTTP 503.

    The error detail is the tenant-safe StorageConnectionError message
    (repository name + exception class name; never refs or values).
    """
    try:
        return await resolve_repository_connection(db, file_repository)
    except StorageConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _file_repository_response(file_repository: FileRepositoryModel) -> FileRepository:
    """Build the response schema, flagging shared-org rows.

    Shared rows expose connection facts but never the owning org's secret
    layout: the kind's sensitive config keys (credential refs) are dropped
    while the ``*_set`` booleans still say credentials exist.
    """
    response = FileRepository.model_validate(file_repository)
    config = dict(file_repository.config or {})
    response.access_key_id_ref_set = bool(config.get("access_key_id_ref"))
    response.secret_access_key_ref_set = bool(config.get("secret_access_key_ref"))
    response.shared = is_shared_org_row(file_repository)
    if response.shared:
        info = get_storage_kind(file_repository.kind)
        if info is None:
            # Fail closed: without the kind's sensitive-field declaration
            # (e.g. a plugin kind that is no longer installed) nothing in the
            # config can be proven safe to show tenants.
            config = {}
        else:
            config = {
                key: value for key, value in config.items() if key not in info.sensitive_fields
            }
    response.config = config
    return response


# ============================================================
# File repository endpoints
# ============================================================


@router.post(
    "",
    response_model=FileRepository,
    status_code=201,
    responses={
        409: {
            "description": "Conflict - repository name already in use",
            "model": ConflictDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def create_file_repository(
    request: FileRepositoryCreate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FileRepository:
    """Create a file repository in the active organization.

    Without per-repo credential refs in ``config``, the repository uses the
    platform's S3 credentials (HEGEMONY_S3_*) and the endpoint URL must match
    the configured platform endpoint. With both refs set, any endpoint that
    passes the SSRF check (or the repository's allow-insecure opt-in) is
    accepted and credentials are resolved at use time. The organization's
    first repository automatically becomes its default.
    """
    prefix = _scope_location_for_mode(
        org, request.endpoint_url, request.bucket, request.prefix, request.config
    )
    await _refuse_shadowing_a_shared_repository(db, request.name, org.org_id)

    now = datetime.now(UTC)
    repo_id = uuid4()
    make_default = request.is_default or not await _has_any_default_file_repository(db, org.org_id)
    if make_default:
        await _clear_other_default_file_repositories(db, org.org_id, keep_id=repo_id, now=now)

    repo = FileRepositoryModel(
        id=repo_id,
        org_id=org.org_id,
        name=request.name,
        kind=request.kind,
        endpoint_url=request.endpoint_url,
        bucket=request.bucket,
        prefix=prefix,
        config=request.config,
        is_default=make_default,
        managed=False,
        created_at=now,
    )
    db.add(repo)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="file_repository",
        resource_id=str(repo.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(repo, FILE_REPOSITORY_AUDIT_FIELDS),
    )

    try:
        await db.commit()
        await db.refresh(repo)
    except IntegrityError as exc:
        await db.rollback()
        # Two constraints can land here: the name uniqueness, and the partial
        # one-default-per-org index when this create also claims the default.
        # Reporting the latter as a name clash sends the caller looking for a
        # duplicate that does not exist, when in fact a retry would succeed.
        if "uq_file_repositories_org_default" in str(exc):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Another request changed this organization's default repository; "
                    "retry the operation."
                ),
            ) from exc
        raise HTTPException(
            status_code=409,
            detail="File repository with this name already exists in this organization",
        ) from exc

    logger.info(
        "create_file_repository",
        extra={"file_repository_id": str(repo.id), "file_repository_name": repo.name},
    )
    return _file_repository_response(repo)


@router.post(
    "/ensure-default",
    response_model=FileRepository,
    status_code=201,
    responses={
        **AUTH_ERROR_RESPONSES,
        201: {
            "model": FileRepository,
            "description": "Created — default file repository was created.",
        },
        200: {
            "model": FileRepository,
            "description": "Existing default file repository (already created).",
        },
    },
)
async def ensure_default_file_repository_endpoint(
    response: Response,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileRepository:
    """Create the org's platform-managed internal file repository if missing.

    The default org gets the env-configured repository (bare env prefix);
    every other org gets its slug-scoped provisioned repository, exactly as
    org creation and the backfill job would.
    """
    settings = get_settings()
    if org.org_slug == settings.default_org_slug:
        file_repository, created = await ensure_default_file_repository(db)
        if created:
            await _audit_repository_created(db, file_repository)
            await db.commit()
    else:
        file_repository, created = await provision_org_file_repository(db, org.org_id, org.org_slug)
        if created:
            await _audit_repository_created(db, file_repository)
            await db.commit()
            await db.refresh(file_repository)
    if not created:
        response.status_code = 200
    return _file_repository_response(file_repository)


@router.get(
    "",
    response_model=list[FileRepository],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_file_repositories(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FileRepository]:
    """List the active org's file repositories plus shared-org ones (read-only)."""
    result = await db.execute(
        select(FileRepositoryModel).where(org_read_filter(FileRepositoryModel, org))
    )
    items = [_file_repository_response(row) for row in result.scalars().all()]
    # Own org first (its default leading), shared rows last; name/id keep the
    # order deterministic even for equal names across orgs.
    items.sort(key=lambda item: (item.shared, not item.is_default, item.name.lower(), str(item.id)))
    return items


@router.get(
    "/kinds",
    response_model=FileRepositoryKindsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_file_repository_kinds(org: CurrentOrg) -> FileRepositoryKindsResponse:
    """Registered storage kinds (for the create form's kind selector).

    Registered above the ``/{file_repository_id}`` route — that path parameter
    is UUID-typed and would otherwise capture ``/kinds`` into a 422.
    """
    return FileRepositoryKindsResponse(
        kinds=[
            FileRepositoryKindInfo(
                kind=info.kind,
                display_name=info.display_name,
                description=info.description,
                config_schema=info.config_schema,
            )
            for info in list_storage_kinds()
        ]
    )


@router.get(
    "/{file_repository_id}",
    response_model=FileRepository,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_file_repository(
    file_repository_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileRepository:
    """Get a file repository by ID (own org, or the shared org view-only)."""
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org, readable=True)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")
    return _file_repository_response(file_repository)


@router.patch(
    "/{file_repository_id}",
    response_model=FileRepository,
    responses={
        404: {"description": "Not Found", "model": ErrorDetail},
        409: {
            "description": (
                "Conflict - duplicate name, managed repository, or a flow names the "
                "repository's files by its name"
            ),
            "model": ConflictDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def update_file_repository(
    file_repository_id: UUID,
    request: FileRepositoryUpdate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FileRepository:
    """Update a file repository's metadata.

    Managed repositories (provisioned from HEGEMONY_S3_* environment
    settings) cannot be edited — their configuration is re-applied from the
    environment on every startup. The default flag is switched via the
    set-default endpoint, never here.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    update_data = request.model_dump(exclude_unset=True)
    if file_repository.managed and update_data:
        raise HTTPException(
            status_code=409,
            detail=(
                "This repository is managed by deployment configuration "
                "(HEGEMONY_S3_*); its settings cannot be edited here."
            ),
        )
    # An explicit ``"config": null`` clears back to platform-credential mode
    # (the column is NOT NULL, so a bare None must never reach the setattr).
    if "config" in update_data and update_data["config"] is None:
        update_data["config"] = {}
    # An explicit ``"prefix": null`` means the bucket root (scoped into the
    # org namespace below for non-platform-admins); the column is NOT NULL.
    if "prefix" in update_data and update_data["prefix"] is None:
        update_data["prefix"] = ""
    # Validate the MERGED state whenever any side changes. The endpoint rule
    # follows the merged credential mode (flipping allow_insecure_url off must
    # re-check the existing endpoint). The location rules - platform bucket
    # and org key namespace - apply when the bucket or prefix is submitted or
    # when dropping the credential refs returns the repository to
    # platform-credential mode; an edit that leaves the location alone never
    # relocates a stored prefix (a legacy row outside the namespace keeps
    # addressing the objects it already holds). Both the policy check and
    # persistence use the NORMALIZED config — pydantic's coercions (e.g.
    # "false" -> False for the SSRF opt-in) must reach the database, or a raw
    # truthy string would pass as an opt-in.
    if any(field in update_data for field in ("endpoint_url", "config", "bucket", "prefix")):
        merged_endpoint = update_data.get("endpoint_url", file_repository.endpoint_url)
        merged_config = update_data.get("config", file_repository.config or {})
        merged_bucket = update_data.get("bucket", file_repository.bucket)
        merged_prefix = update_data.get("prefix", file_repository.prefix)
        try:
            merged_config = normalize_storage_config(file_repository.kind, merged_config)
        except StorageKindValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if "config" in update_data:
            update_data["config"] = merged_config
        returns_to_platform_mode = uses_custom_credentials(
            file_repository.config or {}
        ) and not uses_custom_credentials(merged_config)
        location_submitted = (
            "bucket" in update_data or "prefix" in update_data or returns_to_platform_mode
        )
        if location_submitted:
            scoped_prefix = _scope_location_for_mode(
                org, merged_endpoint, merged_bucket, merged_prefix, merged_config
            )
            if scoped_prefix != merged_prefix:
                update_data["prefix"] = scoped_prefix
        else:
            _validate_endpoint_for_mode(merged_endpoint, merged_config)

    if "name" in update_data and update_data["name"] != file_repository.name:
        await _refuse_renaming_a_repository_flows_name(db, file_repository, org.org_id)
        await _refuse_shadowing_a_shared_repository(db, update_data["name"], org.org_id)

    before_state = entity_to_dict(file_repository, FILE_REPOSITORY_AUDIT_FIELDS)
    for field_name, value in update_data.items():
        setattr(file_repository, field_name, value)
    if update_data:
        file_repository.updated_at = datetime.now(UTC)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="file_repository",
        resource_id=str(file_repository.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(file_repository, FILE_REPOSITORY_AUDIT_FIELDS),
    )

    try:
        await db.commit()
        await db.refresh(file_repository)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="File repository with this name already exists in this organization",
        ) from exc

    logger.info(
        "update_file_repository",
        extra={
            "file_repository_id": str(file_repository.id),
            "file_repository_name": file_repository.name,
        },
    )
    return _file_repository_response(file_repository)


@router.post(
    "/{file_repository_id}/set-default",
    response_model=FileRepository,
    responses={
        404: {"description": "Not Found", "model": ErrorDetail},
        409: {
            "description": "Conflict - concurrent default change",
            "model": ConflictDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def set_default_file_repository(
    file_repository_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FileRepository:
    """Make a repository the organization's default, clearing the previous one.

    Shared-org repositories cannot be another org's default (404); managed
    repositories can be the default like any other.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    if file_repository.is_default:
        return _file_repository_response(file_repository)

    before_state = entity_to_dict(file_repository, FILE_REPOSITORY_AUDIT_FIELDS)
    now = datetime.now(UTC)
    await _clear_other_default_file_repositories(
        db, org.org_id, keep_id=file_repository.id, now=now
    )
    file_repository.is_default = True
    file_repository.updated_at = now

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="set_default",
        outcome="success",
        resource_type="file_repository",
        resource_id=str(file_repository.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(file_repository, FILE_REPOSITORY_AUDIT_FIELDS),
    )

    try:
        await db.commit()
        await db.refresh(file_repository)
    except IntegrityError as exc:
        # The partial unique index (one default per org) makes the loser of a
        # concurrent default change fail here; surface a retryable conflict.
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                "Another request changed this organization's default repository; "
                "retry the operation."
            ),
        ) from exc

    logger.info(
        "set_default_file_repository",
        extra={
            "file_repository_id": str(file_repository.id),
            "file_repository_name": file_repository.name,
        },
    )
    return _file_repository_response(file_repository)


# error_kind values the response schema admits; kinds returning anything else
# (a plugin bug) degrade to "unknown" instead of failing response validation.
_TestErrorKind = Literal["auth", "network", "bucket_not_found", "endpoint_invalid", "unknown"]
_TEST_ERROR_KINDS: frozenset[str] = frozenset(
    {"auth", "network", "bucket_not_found", "endpoint_invalid", "unknown"}
)


def _normalize_test_error_kind(error_kind: str | None) -> _TestErrorKind | None:
    if error_kind is None:
        return None
    if error_kind in _TEST_ERROR_KINDS:
        return cast(_TestErrorKind, error_kind)
    return "unknown"


@router.post(
    "/{file_repository_id}/test-connection",
    response_model=FileRepositoryTestConnectionResult,
    responses={
        404: {"description": "Not Found", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def test_file_repository_connection(
    file_repository_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileRepositoryTestConnectionResult:
    """Probe the repository's bucket with its effective connection identity.

    Always returns HTTP 200; failures are encoded in ``ok``/``error_kind``.
    Shared-org repositories 404 like other mutations — tenants must not be
    able to probe the owning org's credentials.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    info = get_storage_kind(file_repository.kind)
    if info is None:
        return FileRepositoryTestConnectionResult(
            ok=False,
            bucket=file_repository.bucket,
            message=f"Kind '{file_repository.kind}' is not registered",
            error_kind="unknown",
        )
    try:
        conn = await resolve_repository_connection(db, file_repository)
    except StorageConnectionError as exc:
        return FileRepositoryTestConnectionResult(
            ok=False,
            bucket=file_repository.bucket,
            message=str(exc),
            error_kind=_normalize_test_error_kind(exc.error_kind),
        )

    try:
        outcome = await info.test_connection(file_repository, conn)
    except Exception as exc:
        # The kind contract says test_connection encodes failures in the
        # outcome instead of raising; a raising kind (plugin bug) must not
        # break the documented always-200 envelope. Class name only — the
        # exception text may embed endpoint or credential material.
        logger.warning(
            "test_file_repository_connection_kind_raised",
            extra={
                "file_repository_id": str(file_repository.id),
                "kind": file_repository.kind,
                "error": type(exc).__name__,
            },
        )
        return FileRepositoryTestConnectionResult(
            ok=False,
            bucket=file_repository.bucket,
            message=f"Connection test failed ({type(exc).__name__})",
            error_kind="unknown",
        )
    if outcome.ok:
        file_repository.last_connected_at = datetime.now(UTC)
        await db.commit()

    logger.info(
        "test_file_repository_connection",
        extra={
            "file_repository_id": str(file_repository.id),
            "file_repository_name": file_repository.name,
            "ok": outcome.ok,
            "error_kind": outcome.error_kind,
        },
    )
    return FileRepositoryTestConnectionResult(
        ok=outcome.ok,
        bucket=file_repository.bucket,
        message=outcome.message,
        error_kind=_normalize_test_error_kind(outcome.error_kind),
    )


@router.delete(
    "/{file_repository_id}",
    status_code=204,
    responses={
        404: {"description": "Not Found", "model": ErrorDetail},
        409: {
            "description": "Conflict - managed, default, or non-empty repository",
            "model": ConflictDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def delete_file_repository(
    file_repository_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a file repository.

    Refused for managed repositories (platform scaffolding), the current
    default (set another default first), and repositories still holding
    active files. Folder metadata and soft-deleted file records cascade;
    objects of soft-deleted files remain in the bucket.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")
    if file_repository.managed:
        raise HTTPException(
            status_code=409,
            detail=(
                "This repository is managed by deployment configuration "
                "(HEGEMONY_S3_*) and cannot be deleted."
            ),
        )
    if file_repository.is_default:
        raise HTTPException(
            status_code=409,
            detail="This repository is the organization's default; set another default first.",
        )
    active_files = await db.scalar(
        select(func.count())
        .select_from(StoredFileModel)
        .where(
            StoredFileModel.file_repository_id == file_repository.id,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    if active_files:
        raise HTTPException(
            status_code=409,
            detail=f"Repository still contains {active_files} file(s); delete them first.",
        )

    before_state = entity_to_dict(file_repository, FILE_REPOSITORY_AUDIT_FIELDS)
    # Soft-deleted file rows cascade away with the repository while their
    # objects stay in the bucket; record bucket + keys in the audit entry so
    # a reconciliation job can identify and reclaim the orphaned storage.
    orphaned_keys = (
        (
            await db.execute(
                select(StoredFileModel.object_key).where(
                    StoredFileModel.file_repository_id == file_repository.id,
                    StoredFileModel.deleted_at.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if orphaned_keys:
        before_state["orphaned_object_keys"] = sorted(orphaned_keys)
    await db.delete(file_repository)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="delete",
        outcome="success",
        resource_type="file_repository",
        resource_id=str(file_repository_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()

    logger.info(
        "delete_file_repository",
        extra={"file_repository_id": str(file_repository_id)},
    )


@router.get(
    "/{file_repository_id}/folders",
    response_model=list[FileRepositoryFolder],
    responses={
        404: {
            "description": "Not Found - file repository or folder does not exist",
            "model": ErrorDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def list_file_repository_folders(
    file_repository_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FileRepositoryFolder]:
    """List logical folders for a file repository (shared repos stay browsable)."""
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org, readable=True)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    result = await db.execute(
        select(FileRepositoryFolderModel)
        .where(FileRepositoryFolderModel.file_repository_id == file_repository_id)
        .order_by(FileRepositoryFolderModel.path.asc())
    )
    rows = result.scalars().all()
    return [FileRepositoryFolder.model_validate(row) for row in rows]


@router.get(
    "/{file_repository_id}/folders/summary",
    response_model=list[FileRepositoryFolderSummary],
    responses={
        404: {"description": "Not Found - file repository does not exist", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def list_file_repository_folder_summary(
    file_repository_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FileRepositoryFolderSummary]:
    """List every folder of a repository once, with the number of files directly in it.

    Covers folders created on their own and folders implied by the files'
    paths, ancestors included, so a browser can draw the whole tree without
    listing every file.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org, readable=True)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    registered_rows = await db.execute(
        select(FileRepositoryFolderModel.path).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id
        )
    )
    folder_expr = _folder_expr()
    count_rows = await db.execute(
        select(folder_expr, func.count())
        .where(
            StoredFileModel.file_repository_id == file_repository_id,
            StoredFileModel.deleted_at.is_(None),
            folder_expr.is_not(None),
            folder_expr != "",
        )
        .group_by(folder_expr)
    )

    file_counts: dict[str, int] = {}
    for raw_path, count in count_rows.all():
        # Stored paths were normalized on write; a trim is enough here, and a
        # stray legacy value must not fail the whole listing.
        path = (raw_path or "").strip("/")
        if path:
            file_counts[path] = file_counts.get(path, 0) + int(count)
    registered = {(path or "").strip("/") for (path,) in registered_rows.all()}
    registered.discard("")

    # Every ancestor of a folder is a folder too, with or without files of its own.
    paths: set[str] = set()
    for path in registered | file_counts.keys():
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            paths.add("/".join(parts[:depth]))

    return [
        FileRepositoryFolderSummary(
            path=path, file_count=file_counts.get(path, 0), registered=path in registered
        )
        for path in sorted(paths)
    ]


@router.post(
    "/{file_repository_id}/folders",
    response_model=FileRepositoryFolder,
    status_code=201,
    responses={
        404: {
            "description": "Not Found - file repository or folder does not exist",
            "model": ErrorDetail,
        },
        409: {
            "description": "Conflict - folder already exists",
            "model": ErrorDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def create_file_repository_folder(
    file_repository_id: UUID,
    request: FileRepositoryFolderCreate,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileRepositoryFolder:
    """Create a logical folder in file repository metadata space.

    Strict own-org lookup: shared-org repositories are read-only for tenants.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    normalized_path = normalize_folder_path(request.path)
    if not normalized_path:
        raise HTTPException(status_code=400, detail="Folder path cannot be root")

    existing_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            FileRepositoryFolderModel.path == normalized_path,
        )
    )
    if existing_result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Folder already exists")

    folder = FileRepositoryFolderModel(
        id=uuid4(),
        file_repository_id=file_repository_id,
        path=normalized_path,
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(folder)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="file_repository_folder",
        after_state=entity_to_dict(folder, FILE_REPOSITORY_FOLDER_AUDIT_FIELDS),
        entity=folder,
        resource_name=normalized_path,
    )
    try:
        await db.commit()
        await db.refresh(folder)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Folder already exists") from None

    return FileRepositoryFolder.model_validate(folder)


@router.post(
    "/{file_repository_id}/folders/rename",
    response_model=dict,
    responses={
        404: {
            "description": "Not Found - file repository or folder does not exist",
            "model": ErrorDetail,
        },
        409: {
            "description": (
                "Conflict - destination folder already exists, rename would conflict, "
                "or a flow names a file in the folder by its path"
            ),
            "model": ErrorDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def rename_file_repository_folder(
    file_repository_id: UUID,
    request: FileRepositoryFolderRenameRequest,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Rename or move a logical folder subtree within a file repository.

    Strict own-org lookup: shared-org repositories are read-only for tenants.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    source_path = normalize_folder_path(request.from_path)
    destination_path = normalize_folder_path(request.to_path)

    if not source_path or not destination_path:
        raise HTTPException(status_code=400, detail="from_path and to_path must be non-empty")
    if source_path == destination_path:
        raise HTTPException(status_code=400, detail="Source and destination folder are identical")
    if destination_path.startswith(f"{source_path}/"):
        raise HTTPException(
            status_code=400,
            detail="Cannot move folder into its own descendant",
        )

    source_folder_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            FileRepositoryFolderModel.path == source_path,
        )
    )
    source_folder = source_folder_result.scalar_one_or_none()
    if source_folder is None:
        raise HTTPException(status_code=404, detail="Source folder not found")
    before_state = entity_to_dict(source_folder, FILE_REPOSITORY_FOLDER_AUDIT_FIELDS)

    destination_exists_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            FileRepositoryFolderModel.path == destination_path,
        )
    )
    if destination_exists_result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Destination folder already exists")

    folder_expr = _folder_expr()
    subtree_files_result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.file_repository_id == file_repository_id,
            StoredFileModel.deleted_at.is_(None),
            or_(
                folder_expr == source_path,
                folder_expr.like(f"{_escape_like(source_path)}/%", escape="\\"),
            ),
        )
    )
    subtree_files = list(subtree_files_result.scalars())

    for file_record in subtree_files:
        current_folder = _file_folder_path(file_record)
        new_folder = _replace_folder_prefix(current_folder, source_path, destination_path)
        if len(new_folder) > 500:
            raise HTTPException(
                status_code=400,
                detail="Resulting folder path exceeds 500-character limit",
            )
        conflict = await _find_folder_conflict(
            db,
            file_repository_id=file_repository_id,
            filename=file_record.filename,
            folder_path=new_folder,
            exclude_file_id=file_record.id,
        )
        if conflict is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Move would cause filename conflict in destination folder: "
                    f"{file_record.filename}"
                ),
            )

    await _refuse_moving_files_flows_name(db, subtree_files, org.org_id, whole_subtree=True)

    for file_record in subtree_files:
        current_folder = _file_folder_path(file_record)
        new_folder = _replace_folder_prefix(current_folder, source_path, destination_path)
        file_record.folder_path = new_folder
        file_record.updated_at = datetime.now(UTC).replace(tzinfo=None)

    subtree_folders_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            or_(
                FileRepositoryFolderModel.path == source_path,
                FileRepositoryFolderModel.path.like(f"{_escape_like(source_path)}/%", escape="\\"),
            ),
        )
    )
    folder_rows = subtree_folders_result.scalars().all()

    new_folder_paths: list[str] = []
    for folder_row in folder_rows:
        new_path = _replace_folder_prefix(folder_row.path, source_path, destination_path)
        if len(new_path) > 500:
            raise HTTPException(
                status_code=400,
                detail="Resulting folder path exceeds 500-character limit",
            )
        new_folder_paths.append(new_path)

    moved_folder_ids = [folder_row.id for folder_row in folder_rows]
    if new_folder_paths:
        conflict_result = await db.execute(
            select(FileRepositoryFolderModel.id).where(
                FileRepositoryFolderModel.file_repository_id == file_repository_id,
                FileRepositoryFolderModel.path.in_(new_folder_paths),
                FileRepositoryFolderModel.id.not_in(moved_folder_ids),
            )
        )
        if conflict_result.first() is not None:
            raise HTTPException(status_code=409, detail="Destination folder path conflict")

    for folder_row, new_path in zip(folder_rows, new_folder_paths, strict=True):
        folder_row.path = new_path
        folder_row.updated_at = datetime.now(UTC).replace(tzinfo=None)

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="rename",
        outcome="success",
        resource_type="file_repository_folder",
        before_state=before_state,
        after_state=entity_to_dict(source_folder, FILE_REPOSITORY_FOLDER_AUDIT_FIELDS),
        extra_details={
            "from_path": source_path,
            "to_path": destination_path,
            "files_updated": len(subtree_files),
            "folders_updated": len(folder_rows),
        },
        entity=source_folder,
        resource_name=destination_path,
    )
    await db.commit()
    return {
        "status": "renamed",
        "from_path": source_path,
        "to_path": destination_path,
        "files_updated": len(subtree_files),
    }


@router.delete(
    "/{file_repository_id}/folders",
    response_model=dict,
    responses={
        404: {
            "description": "Not Found - file repository or folder does not exist",
            "model": ErrorDetail,
        },
        409: {
            "description": "Conflict - folder contains child folders or files",
            "model": ErrorDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def delete_file_repository_folder(
    file_repository_id: UUID,
    org: CurrentOrg,
    path: str = Query(..., max_length=500),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete an empty logical folder from a file repository.

    Strict own-org lookup: shared-org repositories are read-only for tenants.
    """
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    normalized_path = normalize_folder_path(path)
    if not normalized_path:
        raise HTTPException(status_code=400, detail="Folder path cannot be root")

    folder_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            FileRepositoryFolderModel.path == normalized_path,
        )
    )
    folder = folder_result.scalar_one_or_none()
    if folder is None:
        raise HTTPException(status_code=404, detail="Folder not found")

    child_folder_result = await db.execute(
        select(FileRepositoryFolderModel).where(
            FileRepositoryFolderModel.file_repository_id == file_repository_id,
            FileRepositoryFolderModel.path.like(f"{_escape_like(normalized_path)}/%", escape="\\"),
        )
    )
    if child_folder_result.scalars().first() is not None:
        raise HTTPException(status_code=409, detail="Folder is not empty")

    folder_expr = _folder_expr()
    file_result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.file_repository_id == file_repository_id,
            StoredFileModel.deleted_at.is_(None),
            or_(
                folder_expr == normalized_path,
                folder_expr.like(f"{_escape_like(normalized_path)}/%", escape="\\"),
            ),
        )
    )
    if file_result.scalars().first() is not None:
        raise HTTPException(status_code=409, detail="Folder is not empty")

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="delete",
        outcome="success",
        resource_type="file_repository_folder",
        before_state=entity_to_dict(folder, FILE_REPOSITORY_FOLDER_AUDIT_FIELDS),
        entity=folder,
        resource_name=normalized_path,
    )
    await db.delete(folder)
    await db.commit()
    return {"status": "deleted", "path": normalized_path}


async def _store_received_file(
    db: AsyncSession,
    principal: Any,
    file_repository: FileRepositoryModel,
    *,
    computed_sha256: str,
    computed_md5: str,
    size_bytes: int,
    filename: str | None,
    file_type: str,
    content_type: str | None,
    file_folder: str,
    file_tags: dict[str, Any],
    file_attributes: dict[str, Any],
    write: Callable[[str, Any], Awaitable[None]],
    via: str,
) -> StoredFile:
    """Save a file whose bytes the API has received and hashed.

    Shared by the one-request upload and the resumable upload. Content the
    repository already holds returns that file as it is; a soft-deleted file
    with the same object key comes back under the name and folder given;
    another file under the name is refused (409). Otherwise *write* puts the
    object at its key (it gets the key and the repository's connection),
    and the row is saved after the name is checked again under the lock.
    """
    # Check for existing file with same SHA-256 (dedup)
    existing = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.file_repository_id == file_repository.id,
            StoredFileModel.sha256 == computed_sha256,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    existing_file = existing.scalar_one_or_none()
    if existing_file:
        # Return existing file (idempotent)
        logger.info(f"File with SHA-256 {computed_sha256} already exists, returning existing")
        return StoredFile.model_validate(existing_file)

    # Build object key: {prefix}/{type}/{sha256[:2]}/{sha256}/{filename}
    filename = _validate_object_filename(filename or "upload.bin")
    await _refuse_a_taken_name(db, file_repository.id, filename, file_folder or "")
    object_key = _object_key_or_400(file_repository.prefix, file_type, computed_sha256, filename)

    # Check for existing file with same object_key (could be soft-deleted)
    # If found, reuse the existing record by restoring it
    existing_key = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.file_repository_id == file_repository.id,
            StoredFileModel.object_key == object_key,
        )
    )
    existing_key_file = existing_key.scalar_one_or_none()
    if existing_key_file:
        # File with this object_key exists (possibly soft-deleted)
        # Restore it and update metadata
        claimed = await _claim_new_file(
            db, file_repository.id, computed_sha256, filename, file_folder or ""
        )
        if claimed is not None:
            return StoredFile.model_validate(claimed)
        # Read the row again under the lock: it was loaded before, and a
        # restore, rename and delete since then would leave a stale copy.
        await db.refresh(existing_key_file)
        before_state = entity_to_dict(existing_key_file, STORED_FILE_AUDIT_FIELDS)
        # It comes back under the name just checked: a rename since it was
        # stored may have given it another name, which may now be taken.
        existing_key_file.filename = filename
        existing_key_file.deleted_at = None
        existing_key_file.updated_at = datetime.now(UTC).replace(tzinfo=None)
        existing_key_file.folder_path = file_folder
        existing_key_file.tags = file_tags
        existing_key_file.attributes = file_attributes
        await db.commit()
        await db.refresh(existing_key_file)

        # Emit audit log for restored file
        actor_sub, actor_username = get_actor_info(principal)
        await emit_audit_log(
            db=db,
            event_type="entity.restored",
            action=AuditAction.RESTORE,
            outcome="success",
            resource_type="stored_file",
            resource_id=str(existing_key_file.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state=before_state,
            after_state=entity_to_dict(existing_key_file, STORED_FILE_AUDIT_FIELDS),
            extra_details={
                "file_repository_id": str(file_repository.id),
                "object_key": object_key,
                "via": via,
            },
        )
        await db.commit()

        logger.info(f"File with object_key {object_key} already exists, restored/updated existing")
        return StoredFile.model_validate(existing_key_file)

    # Write the object (the connection is resolved late: the dedup/restore
    # paths above never touch object storage, so they must not fail on a
    # broken connection)
    conn = await _resolve_connection_or_503(db, file_repository)
    await write(object_key, conn)

    claimed = await _claim_new_file(
        db,
        file_repository.id,
        computed_sha256,
        filename,
        file_folder or "",
        written=(file_repository.bucket, object_key, conn),
    )
    if claimed is not None:
        return StoredFile.model_validate(claimed)

    # Create StoredFile record
    stored_file = StoredFileModel(
        id=uuid4(),
        file_repository_id=file_repository.id,
        type=file_type,
        filename=filename,
        content_type=content_type,
        size_bytes=size_bytes,
        sha256=computed_sha256,
        md5=computed_md5,
        object_key=object_key,
        source="upload",
        folder_path=file_folder,
        tags=file_tags,
        attributes=file_attributes,
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(stored_file)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="upload",
        outcome="success",
        resource_type="stored_file",
        resource_id=str(stored_file.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS),
        extra_details={"via": via},
    )

    await db.commit()
    await db.refresh(stored_file)

    logger.info(
        json.dumps(
            {
                "action": "upload_file",
                "via": via,
                "file_id": str(stored_file.id),
                "filename": filename,
                "size_bytes": size_bytes,
                "sha256": computed_sha256,
            }
        )
    )

    return StoredFile.model_validate(stored_file)


# ============================================================
# File upload endpoint (on file repository)
# ============================================================


@router.post(
    "/{file_repository_id}/files/upload",
    response_model=StoredFile,
    status_code=201,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {
            "description": "Conflict - another file in the folder has this name",
            "model": ConflictDetail,
        },
    },
)
async def upload_file(
    file_repository_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    file: UploadFile = File(...),
    file_type: str = Form("file", max_length=50),
    expected_sha256: str | None = Form(None),
    tags: str | None = Form(
        None, description='JSON object of key=value tags, e.g. {"role": "firmware"}'
    ),
    attributes: str | None = Form(None, description="JSON object of the file's attributes"),
    folder_path: str | None = Form(None, max_length=500),
    db: AsyncSession = Depends(get_db),
) -> StoredFile:
    """Upload a file to the file repository.

    Computes SHA-256 while uploading, verifies if expected hash provided.
    Creates StoredFile record after successful upload. Strict own-org
    lookup: shared-org repositories are read-only for tenants.

    Uploading content the repository already holds returns that file as it
    is: its folder, tags and attributes are not changed. Edit them with
    ``PATCH /files/{file_id}``.
    """
    settings = get_settings()

    # Verify file repository exists in the caller's org
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    try:
        tags_value = parse_json_object_field("tags", tags)
        attributes_value = parse_json_object_field("attributes", attributes)
    except FileFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    file_folder, file_tags, file_attributes = _file_fields_or_422(
        folder_path=folder_path,
        tags=tags_value,
        attributes=attributes_value,
    )

    # Read file content into temp file and compute hash
    hasher_sha256 = hashlib.sha256()
    # MD5 is computed for Cisco device verification (IOS-XE/NX-OS use MD5 for file integrity)
    hasher_md5 = hashlib.md5(usedforsecurity=False)  # nosec B324
    total_size = 0

    with tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024) as temp_file:
        # Read and hash in chunks
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            hasher_sha256.update(chunk)
            hasher_md5.update(chunk)
            temp_file.write(chunk)
            total_size += len(chunk)

            # Check max size
            if total_size > settings.image_repo_max_image_size_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=f"File exceeds maximum size of {settings.image_repo_max_image_size_bytes} bytes",
                )

        computed_sha256 = hasher_sha256.hexdigest()
        computed_md5 = hasher_md5.hexdigest()

        # Verify expected hash if provided
        if expected_sha256 and computed_sha256.lower() != expected_sha256.lower():
            raise HTTPException(
                status_code=400,
                detail=f"SHA-256 mismatch: expected {expected_sha256}, got {computed_sha256}",
            )

        async def _put_spooled(object_key: str, conn: Any) -> None:
            temp_file.seek(0)
            await _put_object_or_400(
                bucket=file_repository.bucket,
                key=object_key,
                body=cast(BinaryIO, temp_file),
                content_type=file.content_type,
                conn=conn,
            )

        return await _store_received_file(
            db,
            principal,
            file_repository,
            computed_sha256=computed_sha256,
            computed_md5=computed_md5,
            size_bytes=total_size,
            filename=file.filename,
            file_type=file_type,
            content_type=file.content_type,
            file_folder=file_folder,
            file_tags=file_tags,
            file_attributes=file_attributes,
            write=_put_spooled,
            via="upload",
        )


# ============================================================
# File import endpoint (download from URL to file repository)
# ============================================================


@router.post(
    "/{file_repository_id}/files/import",
    response_model=StoredFile,
    status_code=201,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {
            "description": "Conflict - another file in the folder has this name",
            "model": ConflictDetail,
        },
    },
)
async def import_file(
    file_repository_id: UUID,
    request: FileImportRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StoredFile:
    """Import a file from HTTP(S) URL to the file repository.

    Downloads the file, computes hashes, verifies against expected if provided,
    uploads to S3, and creates StoredFile record. Strict own-org lookup:
    shared-org repositories are read-only for tenants.

    SSRF Protection:
    - Only http/https schemes allowed
    - All hostnames resolved and checked for private IPs
    - Redirects are followed manually with re-validation at each hop
    - Maximum 10 redirect hops
    """
    settings = get_settings()

    # Verify file repository exists in the caller's org
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    # The folder, tags and attributes come from the request alone: refuse a
    # bad one before anything is downloaded or stored.
    file_folder, file_tags, file_attributes = _file_fields_or_422(
        folder_path=request.folder_path,
        tags=request.tags,
        attributes=request.attributes,
    )

    # Validate initial URL for SSRF
    validate_url_for_ssrf(request.url, strict=True)

    # Extract filename from URL or use override
    parsed_url = urlparse(request.url)
    filename = _validate_object_filename(
        request.filename or parsed_url.path.split("/")[-1] or "imported.bin"
    )

    # Download file with streaming
    hasher_sha256 = hashlib.sha256()
    # MD5 is computed for Cisco device verification (IOS-XE/NX-OS use MD5 for file integrity)
    hasher_md5 = hashlib.md5(usedforsecurity=False)  # nosec B324
    total_size = 0

    # SSRF protection: disable automatic redirects, re-validate each hop
    max_redirects = 10
    current_url = request.url

    try:
        async with httpx.AsyncClient(
            timeout=settings.image_repo_request_timeout_seconds,
            follow_redirects=False,  # Manually handle redirects for SSRF protection
            # Without this a configured HTTPS_PROXY would receive the pinned
            # literal as the target and resolve the name itself, making the
            # address check advisory. Same reason as sandbox_image_pruning.
            trust_env=False,
            # trust_env=False also stops httpx reading SSL_CERT_FILE and
            # SSL_CERT_DIR, so an operator's CA bundle is rebuilt here. Only
            # proxy discovery is meant to be disabled, not certificate trust.
            verify=_import_ssl_context(),
        ) as client:
            redirect_count = 0

            while True:
                # Validate current URL for SSRF before each request
                addresses = validate_url_for_ssrf(current_url, strict=True)

                async with _stream_from_validated_address(
                    client, current_url, addresses
                ) as response:
                    # Handle redirects manually with SSRF re-validation
                    if response.is_redirect:
                        redirect_count += 1
                        if redirect_count > max_redirects:
                            raise HTTPException(
                                status_code=400, detail=f"Too many redirects (max {max_redirects})"
                            )
                        redirect_location = response.headers.get("location")
                        if not redirect_location:
                            raise HTTPException(
                                status_code=400, detail="Redirect without location header"
                            )

                        # Resolve against the current URL. The previous
                        # `startswith("/")` special case turned a scheme-relative
                        # `//host/p` into a path on the *current* host, and left
                        # a path-relative `next/f` unresolved. The loop head
                        # re-validates (strictly) before the next request, so the
                        # hop is still checked -- without resolving DNS twice.
                        current_url = urljoin(current_url, redirect_location)
                        continue

                    # Not a redirect, proceed with streaming download
                    response.raise_for_status()

                    # Check content length
                    # A malformed or duplicated header ("123, 123") is not a
                    # usable declared size; fall through to the streaming guard
                    # below, which counts the bytes that actually arrive.
                    declared_size = None
                    with contextlib.suppress(TypeError, ValueError):
                        declared_size = int(response.headers.get("content-length"))
                    if declared_size and declared_size > settings.image_repo_max_image_size_bytes:
                        raise HTTPException(
                            status_code=400,
                            detail=f"File exceeds maximum size of {settings.image_repo_max_image_size_bytes} bytes",
                        )

                    # Stream to temp file
                    with tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024) as temp_file:
                        async for chunk in response.aiter_bytes(8192):
                            hasher_sha256.update(chunk)
                            hasher_md5.update(chunk)
                            temp_file.write(chunk)
                            total_size += len(chunk)

                            if total_size > settings.image_repo_max_image_size_bytes:
                                raise HTTPException(
                                    status_code=400,
                                    detail=f"File exceeds maximum size of {settings.image_repo_max_image_size_bytes} bytes",
                                )

                        computed_sha256 = hasher_sha256.hexdigest()
                        computed_md5 = hasher_md5.hexdigest()

                        # Verify expected hashes if provided
                        if request.sha256 and computed_sha256.lower() != request.sha256.lower():
                            raise HTTPException(
                                status_code=400,
                                detail=f"SHA-256 mismatch: expected {request.sha256}, got {computed_sha256}",
                            )

                        # Check for existing file with same SHA-256 (dedup)
                        existing = await db.execute(
                            select(StoredFileModel).where(
                                StoredFileModel.file_repository_id == file_repository_id,
                                StoredFileModel.sha256 == computed_sha256,
                                StoredFileModel.deleted_at.is_(None),
                            )
                        )
                        existing_file = existing.scalar_one_or_none()
                        if existing_file:
                            logger.info(f"File with SHA-256 {computed_sha256} already exists")
                            return StoredFile.model_validate(existing_file)
                        await _refuse_a_taken_name(
                            db, file_repository_id, filename, file_folder or ""
                        )

                        # Build object key
                        object_key = _object_key_or_400(
                            file_repository.prefix, request.type, computed_sha256, filename
                        )

                        # Upload to S3
                        conn = await _resolve_connection_or_503(db, file_repository)
                        temp_file.seek(0)
                        await _put_object_or_400(
                            bucket=file_repository.bucket,
                            key=object_key,
                            body=cast(BinaryIO, temp_file),
                            conn=conn,
                        )

                # Downloaded and stored: no further hop to follow.
                break

    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to download file: {e}") from e

    claimed = await _claim_new_file(
        db,
        file_repository_id,
        computed_sha256,
        filename,
        file_folder or "",
        written=(file_repository.bucket, object_key, conn),
    )
    if claimed is not None:
        return StoredFile.model_validate(claimed)

    # Store source URL without query string for privacy
    source_url = request.url.split("?")[0]

    # Create StoredFile record
    stored_file = StoredFileModel(
        id=uuid4(),
        file_repository_id=file_repository_id,
        type=request.type,
        filename=filename,
        size_bytes=total_size,
        sha256=computed_sha256,
        md5=computed_md5,
        object_key=object_key,
        source="import_http",
        source_url=source_url,
        folder_path=file_folder,
        tags=file_tags,
        attributes=file_attributes,
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(stored_file)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="import",
        outcome="success",
        resource_type="stored_file",
        resource_id=str(stored_file.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS),
        extra_details={"source_url": source_url},
    )

    await db.commit()
    await db.refresh(stored_file)

    logger.info(
        json.dumps(
            {
                "action": "import_file",
                "file_id": str(stored_file.id),
                "filename": filename,
                "size_bytes": total_size,
                "sha256": computed_sha256,
                "source_url": source_url,
            }
        )
    )

    return StoredFile.model_validate(stored_file)


# ============================================================
# File listing and retrieval endpoints
# ============================================================


def _validation_or_detail_422(description: str) -> dict[str, Any]:
    """A 422 that is either FastAPI's validation error list or a text detail."""
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {
                    "anyOf": [
                        {"$ref": "#/components/schemas/HTTPValidationError"},
                        {"$ref": "#/components/schemas/ErrorDetail"},
                    ]
                }
            }
        },
    }


FILE_TAG_FILTER_QUERY = Query(
    description=(
        "Tag filters as an object (deepObject style, e.g. tags[role]=firmware). "
        "A file matches when it carries every named tag with exactly that value."
    ),
    json_schema_extra={"$ref": "#/components/schemas/TagFilters"},
)


@files_router.get(
    "",
    response_model=list[StoredFileSummary],
    responses={
        **AUTH_ERROR_RESPONSES,
        422: _validation_or_detail_422(
            "Invalid query: FastAPI's validation errors (a bad limit or offset), "
            "or a text detail for a malformed tags filter"
        ),
    },
)
async def list_files(
    request: Request,
    file_type: str | None = None,
    file_repository_id: UUID | None = None,
    search: str | None = None,
    folder_path: str | None = Query(None, max_length=500),
    tags: Annotated[Any, FILE_TAG_FILTER_QUERY] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[StoredFileSummary]:
    """List stored files with optional filtering and paging."""
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 1000")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be >= 0")

    query = select(StoredFileModel).where(StoredFileModel.deleted_at.is_(None))

    if file_type:
        query = query.where(StoredFileModel.type == file_type)
    if file_repository_id:
        query = query.where(StoredFileModel.file_repository_id == file_repository_id)
    if search:
        search_value = f"%{_escape_like(search.strip())}%"
        query = query.where(StoredFileModel.filename.ilike(search_value, escape="\\"))
    if folder_path is not None:
        normalized_folder = normalize_folder_path(folder_path)
        folder_expr = _folder_expr()
        if normalized_folder:
            query = query.where(folder_expr == normalized_folder)
        else:
            query = query.where((folder_expr.is_(None)) | (folder_expr == ""))
    dialect_name = db.get_bind().dialect.name
    # Exact values: a file tag may be empty or padded, and a filter for it
    # must match that value, not be dropped or trimmed.
    for tag_key, tag_value in extract_tag_filters(request, tags, exact=True).items():
        query = query.where(
            json_text_value(StoredFileModel.tags, tag_key, dialect_name) == tag_value
        )

    query = query.order_by(StoredFileModel.created_at.desc()).offset(offset).limit(limit)

    result = await db.execute(query)
    files = result.scalars().all()
    return [StoredFileSummary.model_validate(f) for f in files]


@files_router.get(
    "/{file_id}",
    response_model=StoredFile,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_file(
    file_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> StoredFile:
    """Get file metadata by ID."""
    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")
    return StoredFile.model_validate(stored_file)


@files_router.patch(
    "/{file_id}",
    response_model=StoredFile,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: {"description": "The new filename is not one path segment", "model": ErrorDetail},
        404: {"description": "File not found", "model": ErrorDetail},
        409: {
            "description": (
                "Conflict - a file with the new name already exists in the folder, a "
                "flow names the file by its path, or a running step is downloading it"
            ),
            "model": ConflictDetail,
        },
        422: _validation_or_detail_422(
            "Invalid edit: FastAPI's validation errors for the request body, or a "
            "text detail when the merged tags or attributes break a limit"
        ),
    },
)
async def update_file(
    file_id: UUID,
    request: StoredFileUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StoredFile:
    """Rename a file, or edit its tags and attributes field by field.

    Only the keys the request names change: ``remove_tags`` and
    ``remove_attributes`` drop keys (a key the file lacks is ignored), then
    ``tags`` and ``attributes`` add or overwrite keys. Two people editing
    different keys at the same time both keep their change.

    ``filename`` renames the file in its folder. It is refused (409) when
    another file in the folder has that name, when a flow names the file by
    its path (as a move is), or while a running step holds a download link to
    it (the link carries the name).

    The stored object is not touched: the name, tags and attributes live only
    in the catalog. The folder changes with ``POST /files/{file_id}/move``.
    Strict own-org lookup: shared-org files are read-only for tenants.
    """
    result = await db.execute(
        select(StoredFileModel)
        .where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
            org_filter(StoredFileModel, org),
        )
        .with_for_update()
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    before_filename = stored_file.filename
    new_filename = before_filename
    if request.filename is not None and request.filename != before_filename:
        new_filename = _validate_object_filename(request.filename)
        # Locked before the name is checked: two renames of different files
        # to one free name must not both pass the check.
        await _lock_file_repository(db, stored_file.file_repository_id)
        folder = _file_folder_path(stored_file)
        conflict = await _find_folder_conflict(
            db,
            file_repository_id=stored_file.file_repository_id,
            filename=new_filename,
            folder_path=folder,
            exclude_file_id=stored_file.id,
        )
        if conflict is not None:
            raise HTTPException(
                status_code=409,
                detail=f"A file named {new_filename} already exists in this folder",
            )
        await _refuse_moving_files_flows_name(db, [stored_file], org.org_id, action="renaming")
        await _refuse_renaming_a_file_runs_download(db, stored_file)

    before_tags = dict(stored_file.tags or {})
    before_attributes = dict(stored_file.attributes or {})
    try:
        # The merged maps are checked again: the limits (tag count, attribute
        # size) bind the result, not only the keys this request sends.
        new_tags = parse_tags(merge_map(before_tags, request.tags, request.remove_tags))
        new_attributes = parse_attributes(
            merge_map(before_attributes, request.attributes, request.remove_attributes)
        )
    except FileFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    # Compared as JSON, not as Python values: True == 1 in Python, but
    # changing an attribute from 1 to true is a change.
    if (
        new_filename == before_filename
        and _same_json(new_tags, before_tags)
        and _same_json(new_attributes, before_attributes)
    ):
        return StoredFile.model_validate(stored_file)

    before_fields = entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS)
    stored_file.filename = new_filename
    stored_file.tags = new_tags
    stored_file.attributes = new_attributes
    # A change only of a value's JSON type compares equal in Python too, so
    # the ORM is told explicitly that both columns changed.
    flag_modified(stored_file, "tags")
    flag_modified(stored_file, "attributes")
    stored_file.updated_at = datetime.now(UTC).replace(tzinfo=None)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome="success",
        resource_type="stored_file",
        resource_id=str(stored_file.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={
            **before_fields,
            "tags": before_tags,
            "attributes": before_attributes,
        },
        after_state={
            **entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS),
            "tags": new_tags,
            "attributes": new_attributes,
        },
    )
    await db.commit()
    await db.refresh(stored_file)
    return StoredFile.model_validate(stored_file)


@files_router.post(
    "/{file_id}/download-url",
    response_model=FileDownloadUrlResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_file_download_url(
    file_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> FileDownloadUrlResponse:
    """Get presigned download URL for a file."""
    settings = get_settings()

    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    # Get file repository info
    repo_result = await db.execute(
        select(FileRepositoryModel).where(FileRepositoryModel.id == stored_file.file_repository_id)
    )
    file_repository = repo_result.scalar_one_or_none()
    if not file_repository:
        raise HTTPException(status_code=500, detail="File repository not found")

    # Generate presigned URL (rewritten to a client-reachable base). Only the
    # platform connection depends on HEGEMONY_S3_EXTERNAL_URL; a per-repo
    # connection without an external_url is presumed reachable as given.
    conn = await _resolve_connection_or_503(db, file_repository)
    if conn.is_platform and not conn.external_url:
        raise HTTPException(
            status_code=503,
            detail="External S3 URL not configured. Set HEGEMONY_S3_EXTERNAL_URL to enable browser downloads.",
        )
    url = generate_presigned_get_url(
        bucket=file_repository.bucket,
        key=stored_file.object_key,
        expiry_seconds=settings.s3_presign_expiry_seconds,
        use_external_url=True,
        conn=conn,
        # The catalog name, not the key's last segment: a renamed file keeps
        # its key, and a browser would otherwise save it under the old name.
        content_disposition=attachment_content_disposition(stored_file.filename),
    )

    expires_at = datetime.now(UTC) + timedelta(seconds=settings.s3_presign_expiry_seconds)

    return FileDownloadUrlResponse(
        url=url,
        expires_at=expires_at,
        filename=stored_file.filename,
    )


@files_router.get(
    "/{file_id}/download",
    responses=AUTH_ERROR_RESPONSES,
)
async def download_file_stream(
    file_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream file content directly from object storage."""
    return await _stream_file_by_id(file_id, db)


@files_router.get(
    "/{file_id}/usage",
    response_model=FileUsageResponse,
    responses={
        404: {"description": "File not found", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def get_file_usage(
    file_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileUsageResponse:
    """Flows referencing this file (they block its deletion).

    Same visibility as ``GET /files/{file_id}``. Registered above the
    ``/{file_id}/{filename}`` streaming route, which would otherwise capture
    ``usage`` as a filename.
    """
    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    flows, foreign_count = await _find_file_references_in_flows(
        db, file_id, org.org_id, stored_file
    )
    return FileUsageResponse(flows=flows, foreign_flow_count=foreign_count)


@files_router.get(
    "/{file_id}/{filename}",
    responses=AUTH_ERROR_RESPONSES,
)
async def download_file_stream_with_filename(
    file_id: UUID,
    filename: str,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream file content with filename in URL path.

    This endpoint is useful for Cisco IOS devices that may require a recognizable
    filename extension in the URL. The filename parameter is validated against
    the stored filename for security.

    Example: /files/0c7f1ee3-d824-4dea-9c07-bd44e5fe188b/cat3k_caa-universalk9.16.12.14.SPA.bin
    """
    return await _stream_file_by_id(file_id, db, expected_filename=filename)


async def _stream_file_by_id(
    file_id: UUID,
    db: AsyncSession,
    expected_filename: str | None = None,
) -> StreamingResponse:
    """Stream file content directly from object storage.

    This endpoint proxies the file content through the API server, streaming
    it directly to the client. This is useful for devices that don't support
    HTTP redirects or can't handle complex URLs with query parameters
    (e.g., Cisco IOS HTTP client).

    The file is streamed in chunks to avoid loading the entire file into memory.
    """
    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    # Validate filename if provided (security check)
    if expected_filename and expected_filename != stored_file.filename:
        raise HTTPException(status_code=404, detail="File not found")

    return await stream_stored_file(stored_file, db)


async def stream_stored_file(stored_file: StoredFileModel, db: AsyncSession) -> StreamingResponse:
    """Stream ``stored_file`` from object storage in chunks.

    The caller has decided that the request may read the file: this only
    resolves the repository's connection and streams the object. Shared with
    the download-link route (``routers/file_links.py``).
    """
    file_id = stored_file.id

    # Get file repository info
    repo_result = await db.execute(
        select(FileRepositoryModel).where(FileRepositoryModel.id == stored_file.file_repository_id)
    )
    file_repository = repo_result.scalar_one_or_none()
    if not file_repository:
        raise HTTPException(status_code=500, detail="File repository not found")

    conn = await _resolve_connection_or_503(db, file_repository)

    # Get object metadata for headers
    try:
        # A blocking HEAD against the object store: off the event loop, so a
        # slow store delays this download and not every other request.
        obj_info = await asyncio.to_thread(
            get_object_info,
            bucket=file_repository.bucket,
            key=stored_file.object_key,
            conn=conn,
        )
    except ValueError as e:
        logger.error(f"Failed to get object info for file {file_id}: {e}")
        raise HTTPException(status_code=404, detail="File not found in storage") from e

    logger.info(
        json.dumps(
            {
                "action": "file_download_stream",
                "file_id": str(file_id),
                "filename": stored_file.filename,
                "size_bytes": obj_info["content_length"],
            }
        )
    )

    # Stream the file content
    return StreamingResponse(
        stream_object(bucket=file_repository.bucket, key=stored_file.object_key, conn=conn),
        media_type="application/octet-stream",
        headers={
            # An ASCII fallback plus the RFC 5987 form: a stored name outside
            # Latin-1 cannot be written into a header as it is.
            "Content-Disposition": attachment_content_disposition(stored_file.filename),
            "Content-Length": str(obj_info["content_length"]),
        },
    )


@files_router.post(
    "/{file_id}/move",
    response_model=StoredFile,
    responses={
        400: {
            "description": "Bad request - invalid destination path",
            "model": ErrorDetail,
        },
        404: {
            "description": "File not found",
            "model": ErrorDetail,
        },
        409: {
            "description": (
                "Conflict - filename already exists in destination, or a flow names "
                "the file by its path"
            ),
            "model": ConflictDetail,
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def move_file(
    file_id: UUID,
    request: FileMoveRequest,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StoredFile:
    """Move a file to a different logical folder (metadata-only).

    Strict own-org lookup: shared-org files are read-only for tenants.
    """
    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            StoredFileModel.deleted_at.is_(None),
            org_filter(StoredFileModel, org),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    destination_folder = normalize_folder_path(request.destination_folder_path or "")
    current_folder = _file_folder_path(stored_file)

    if current_folder == destination_folder:
        return StoredFile.model_validate(stored_file)

    await _refuse_moving_files_flows_name(db, [stored_file], org.org_id)

    conflict = await _find_folder_conflict(
        db,
        file_repository_id=stored_file.file_repository_id,
        filename=stored_file.filename,
        folder_path=destination_folder,
        exclude_file_id=stored_file.id,
    )
    if conflict is not None:
        raise HTTPException(
            status_code=409,
            detail="A file with the same filename already exists in the destination folder",
        )

    before_state = {
        **entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS),
        "folder_path": current_folder,
    }
    stored_file.folder_path = destination_folder
    stored_file.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="move",
        outcome="success",
        resource_type="stored_file",
        before_state=before_state,
        after_state={
            **entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS),
            "folder_path": destination_folder,
        },
        entity=stored_file,
    )
    await db.commit()
    await db.refresh(stored_file)

    return StoredFile.model_validate(stored_file)


@files_router.delete(
    "/{file_id}",
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_file(
    file_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Permanently delete a file from the file repository and S3 storage.

    Strict own-org lookup: shared-org files are read-only for tenants.
    Refused while any flow definition still references the file (409) —
    deleting it would silently break those flows at run time.
    """
    result = await db.execute(
        select(StoredFileModel).where(
            StoredFileModel.id == file_id,
            org_filter(StoredFileModel, org),
        )
    )
    stored_file = result.scalar_one_or_none()
    if not stored_file:
        raise HTTPException(status_code=404, detail="File not found")

    referencing_flows, foreign_count = await _find_file_references_in_flows(
        db, file_id, org.org_id, stored_file
    )
    if referencing_flows or foreign_count:
        if referencing_flows:
            detail = "File is referenced by flow(s): " + ", ".join(referencing_flows)
            if foreign_count:
                detail += f" (+{foreign_count} in other organizations)"
        else:
            detail = f"File is referenced by {foreign_count} flow(s) in other organizations"
        detail += "; remove the references or delete those flows first."
        raise HTTPException(status_code=409, detail=detail)

    # Get file repository for bucket info
    file_repository = (
        await db.execute(
            select(FileRepositoryModel).where(
                FileRepositoryModel.id == stored_file.file_repository_id
            )
        )
    ).scalar_one_or_none()
    if not file_repository:
        raise HTTPException(status_code=404, detail="File repository not found")

    # Capture before state for audit
    before_state = entity_to_dict(stored_file, STORED_FILE_AUDIT_FIELDS)

    # Delete from S3 - track outcome for audit. A connection-resolution
    # failure is tolerated exactly like an S3 failure: a broken credential
    # must never block catalog deletion.
    #
    # A failed object delete is recorded as ``failure``, the vocabulary's term
    # for a post-commit side effect that did not happen. The catalog row is
    # still removed, so the entry says so in its details rather than inventing
    # an outcome: the column is a closed set with a CHECK constraint behind it.
    outcome = AuditOutcome.SUCCESS
    s3_error = None
    try:
        conn = await resolve_repository_connection(db, file_repository)
        deleted = delete_object(
            bucket=file_repository.bucket, key=stored_file.object_key, conn=conn
        )
        if not deleted:
            logger.warning(f"delete_object returned False for {stored_file.object_key}")
            outcome = AuditOutcome.FAILURE
            s3_error = "delete_object returned False"
    except Exception as e:
        logger.error(f"Failed to delete S3 object {stored_file.object_key}: {e}")
        outcome = AuditOutcome.FAILURE
        s3_error = str(e)
        # Continue with DB deletion even if S3 fails (object may already be gone)

    # Delete from database
    await db.delete(stored_file)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome=outcome,
        resource_type="stored_file",
        resource_id=str(file_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        extra_details=({"s3_error": s3_error, "catalog_row_deleted": True} if s3_error else None),
    )

    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "delete_file",
                "file_id": str(file_id),
                "filename": stored_file.filename,
            }
        )
    )

    return {"status": "deleted", "id": str(file_id)}
