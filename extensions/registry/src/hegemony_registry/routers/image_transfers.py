# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Container image import and export: the routes.

An import takes an OCI image layout archive (the format ``docker save``
writes on Docker 25 and later, and ``skopeo copy … oci-archive:`` reads and
writes) as the request body (``…/transfers/upload``, spooled to the API's
disk as it arrives, bounded by ``HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES``)
and pushes its image into the platform registry under a chosen name and tag,
the name given within the route's namespace (``path``).
An export writes such an archive, streamed straight to the browser
(``…/repository/archive``).

An import runs in the background (:mod:`hegemony_registry.services.image_transfers`)
and answers 202 with the transfer, whose progress the transfer routes report.
It records an ``attempt`` audit entry here and its outcome when it ends; a
download is recorded once, as it starts.

Who may: an organization admin in the organization's own namespace
(``image:manage``, these routes under ``/images``), a platform admin in
``global`` (``image:manage_global``, the same routes under
``/platform/images``, where ``admin`` is the realm role). An imported image's
name must be a valid repository name inside that namespace, and its first
part must not look like a registry host: ``orgs/<slug>/<host>/…`` is where
the organization's cached copies live, and that shape stays theirs. Exports
take any image of the namespace, cached copies included.

Repository names carry slashes, so they travel as query parameters, as on
the other ``/images`` routes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit import emit_audit_log
from apps.api.audit_context import current_audit_context
from apps.api.auth import CurrentOrg, CurrentPrincipal
from apps.api.db import get_db
from apps.api.schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from apps.api.tenancy import OrgContext
from apps.api.utils.request_body import spool_bounded_body
from packages.core.enums import AuditAction, AuditOutcome

from ..models import ImageTransfer, ImageTransferStatus
from ..permissions import CONTAINER_IMAGE
from ..services import image_transfers as transfers
from ..services.container_images import RegistryBackendError, RegistryBackendUnavailable
from ..services.image_transfers import LocalArchive, Progress, TransferError
from ..services.oci_archive import ArchiveFormatError, LayoutArchive
from ..services.registry_tokens import (
    _NAME_RE,
    GLOBAL_NAMESPACE,
    looks_like_host,
    org_namespace,
)
from ..settings import registry_settings
from . import images
from .images import _TAG_QUERY, split_namespace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/images", tags=["images"])
platform_router = APIRouter(prefix="/platform/images", tags=["images"])

_TRANSFER_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"description": "Not an image name, or not an image archive", "model": ErrorDetail},
    404: {"description": "Not Found", "model": ErrorDetail},
    413: {"description": "The archive is larger than the limit", "model": ErrorDetail},
    502: {"description": "The registry answered with an error", "model": ErrorDetail},
    503: {"description": "The registry is not reachable", "model": ErrorDetail},
    **AUTH_ERROR_RESPONSES,
}

_ARCHIVE_BODY = {
    "requestBody": {
        "required": True,
        "description": (
            "The archive: an OCI image layout in a tar file, as `docker save` writes it on "
            "Docker 25 or later, or `skopeo copy … oci-archive:<file>`. Not compressed."
        ),
        "content": {
            "application/x-tar": {"schema": {"type": "string", "format": "binary"}},
            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
        },
    }
}


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


class ImageTransferRead(BaseModel):
    """An image import (an uploaded archive) and how far it got."""

    id: UUID
    status: ImageTransferStatus = Field(
        description=(
            "`queued` (waiting for a free slot), `running`, `succeeded` or `failed`. A "
            "transfer whose API stopped is shown failed."
        )
    )
    namespace: str
    repository: str = Field(description="Full repository name, namespace included.")
    tag: str
    archive_name: str | None = Field(
        default=None, description="An uploaded archive's file name, as the browser sent it."
    )
    archive_bytes: int | None = None
    digest: str | None = Field(default=None, description="The manifest the tag points at.")
    media_type: str | None = None
    bytes_total: int | None = None
    bytes_done: int
    blobs_total: int
    blobs_done: int
    blobs_skipped: int = Field(
        description="Blobs the registry already held, so the import did not upload them again."
    )
    percent: int | None = Field(
        default=None,
        description="How much of the image is pushed, 0 to 100; unknown before it is read.",
    )
    notes: list[str]
    error: str | None = None
    created_by: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


# ---------------------------------------------------------------------------
# Namespaces and names
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Scope:
    """The namespace a route works in, and the organization its transfers belong to."""

    namespace: str
    org_id: UUID | None


def _org_scope(org: OrgContext) -> _Scope:
    return _Scope(namespace=org_namespace(org.org_slug), org_id=org.org_id)


_GLOBAL_SCOPE = _Scope(namespace=GLOBAL_NAMESPACE, org_id=None)


def _namespace_or_403(scope: _Scope, namespace: str) -> None:
    if namespace == scope.namespace:
        return
    if scope.namespace == GLOBAL_NAMESPACE:
        detail = (
            "Only global images are imported and exported here; an organization's are "
            "handled from within that organization"
        )
    elif namespace == GLOBAL_NAMESPACE:
        detail = "Global images are imported and exported by platform admins"
    else:
        detail = (
            f"This organization's images are under {scope.namespace}/; another namespace "
            "is out of reach from here"
        )
    raise HTTPException(status_code=403, detail=detail)


def _import_name(path: str, scope: _Scope) -> str:
    """The repository an import may write: a valid name, in the namespace, not cache-shaped.

    ``path`` is the name within the route's namespace; the namespace goes
    before it.
    """
    path = path.strip().strip("/")
    if not path:
        raise HTTPException(status_code=400, detail="Give the name to import the image as")
    name = f"{scope.namespace}/{path}"
    if not name or len(name) > 255 or not _NAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{name!r} is not a repository name: lowercase letters and digits in parts "
                "separated by '/', each part joined by '.', '_' or '-'"
            ),
        )
    namespace, path = split_namespace(name) or ("", "")
    _namespace_or_403(scope, namespace)
    first = path.split("/", 1)[0]
    if looks_like_host(first):
        raise HTTPException(
            status_code=400,
            detail=(
                f"The name's first part {first!r} looks like a registry host: names of that "
                "shape are where cached copies live. Choose a first part without a dot that "
                "is not localhost."
            ),
        )
    return name


def _export_name(name: str, scope: _Scope) -> str:
    """The repository an export may read: any image of the namespace."""
    name = images._valid_name(name)
    namespace, _path = split_namespace(name) or ("", name)
    _namespace_or_403(scope, namespace)
    return name


def archive_filename(name: str, tag: str) -> str:
    """The file name of a download: the path within its namespace and the tag."""
    _namespace, path = split_namespace(name) or ("", name)
    return f"{path.replace('/', '_')}_{tag}.tar"


def _registry_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RegistryBackendUnavailable):
        return images._unavailable(exc)
    return images._bad_gateway(exc)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _percent(transfer: ImageTransfer, status: str) -> int | None:
    """How much of the image is pushed, in whole percent; None while unknown."""
    if status == ImageTransferStatus.SUCCEEDED.value:
        return 100
    total = transfer.bytes_total
    if total is None or total <= 0:
        return None
    return min(100, (transfer.bytes_done or 0) * 100 // total)


def _read(transfer: ImageTransfer) -> ImageTransferRead:
    effective, error = transfers.effective_status(transfer)
    return ImageTransferRead(
        id=transfer.id,
        status=ImageTransferStatus(effective),
        namespace=transfer.namespace,
        repository=transfer.repository,
        tag=transfer.tag,
        archive_name=transfer.archive_name,
        archive_bytes=transfer.archive_bytes,
        digest=transfer.digest,
        media_type=transfer.media_type,
        bytes_total=transfer.bytes_total,
        bytes_done=transfer.bytes_done or 0,
        blobs_total=transfer.blobs_total or 0,
        blobs_done=transfer.blobs_done or 0,
        blobs_skipped=transfer.blobs_skipped or 0,
        percent=_percent(transfer, effective),
        notes=list(transfer.notes or []),
        error=error,
        created_by=transfer.created_by,
        created_at=transfer.created_at,
        started_at=transfer.started_at,
        finished_at=transfer.finished_at,
    )


def _new_transfer(
    principal: CurrentPrincipal,
    scope: _Scope,
    *,
    transfer_id: UUID,
    name: str,
    tag: str,
    **columns: Any,
) -> ImageTransfer:
    return ImageTransfer(
        id=transfer_id,
        org_id=scope.org_id,
        status=ImageTransferStatus.QUEUED.value,
        namespace=scope.namespace,
        repository=name,
        tag=tag,
        created_by=getattr(principal, "username", None) or getattr(principal, "sub", None),
        created_by_sub=getattr(principal, "sub", None),
        notes=[],
        # Claimed from the start: the job's heartbeat renews it from here.
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=transfers.LEASE_SECONDS),
        **columns,
    )


async def _record_start(db: AsyncSession, transfer: ImageTransfer) -> None:
    """Store the queued transfer with its ``attempt`` audit entry; the job records the outcome."""
    db.add(transfer)
    await db.flush()
    await emit_audit_log(
        db=db,
        event_type="entity.imported",
        action=AuditAction.IMPORT,
        outcome=AuditOutcome.ATTEMPT,
        resource_type=CONTAINER_IMAGE,
        resource_id=transfer.repository,
        resource_name=f"{transfer.repository}:{transfer.tag}",
        after_state=transfers.transfer_audit_state(transfer),
        org_id=transfer.org_id,
    )
    await db.commit()


async def _list_transfers(
    db: AsyncSession, scope: _Scope, repository: str | None, limit: int
) -> list[ImageTransferRead]:
    query = select(ImageTransfer).where(ImageTransfer.namespace == scope.namespace)
    if scope.org_id is None:
        query = query.where(ImageTransfer.org_id.is_(None))
    else:
        query = query.where(ImageTransfer.org_id == scope.org_id)
    if repository:
        query = query.where(ImageTransfer.repository == repository.strip().strip("/"))
    rows = await db.execute(query.order_by(ImageTransfer.created_at.desc()).limit(limit))
    return [_read(transfer) for transfer in rows.scalars().all()]


async def _get_transfer(db: AsyncSession, scope: _Scope, transfer_id: UUID) -> ImageTransferRead:
    transfer = await transfers.get_transfer(db, transfer_id)
    if transfer is None or transfer.namespace != scope.namespace or transfer.org_id != scope.org_id:
        raise HTTPException(status_code=404, detail="No such transfer")
    return _read(transfer)


# ---------------------------------------------------------------------------
# Imports and downloads
# ---------------------------------------------------------------------------


def _import_spooled(
    client: Any, name: str, tag: str, source: LocalArchive, layout: LayoutArchive
) -> transfers.Job:
    async def job(progress: Progress) -> None:
        await transfers.push_archive(client, name, tag, source, layout, progress)

    return job


def _display_archive_name(filename: str | None) -> str | None:
    if not filename:
        return None
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return base[:255] or None


async def _start_upload(
    request: Request,
    db: AsyncSession,
    principal: CurrentPrincipal,
    scope: _Scope,
    path: str,
    tag: str,
    filename: str | None,
) -> ImageTransferRead:
    name = _import_name(path, scope)
    limit = registry_settings().transfer_max_upload_bytes
    transfer_id = uuid4()
    work_path = transfers.work_file(transfer_id)
    try:
        handle = await asyncio.to_thread(transfers.open_binary, work_path, "wb")
        try:
            size = await spool_bounded_body(
                request,
                limit,
                handle,
                detail=(
                    f"The archive is larger than the {limit}-byte upload limit "
                    "(HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES)"
                ),
            )
        finally:
            await asyncio.to_thread(handle.close)
        if size == 0:
            raise HTTPException(status_code=400, detail="No archive was sent")
        source = LocalArchive(path=work_path, size=size)
        try:
            layout = await asyncio.to_thread(transfers.read_archive, source, tag)
        except ArchiveFormatError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        plan = layout.plan
        transfer = _new_transfer(
            principal,
            scope,
            transfer_id=transfer_id,
            name=name,
            tag=tag,
            archive_name=_display_archive_name(filename),
            archive_bytes=size,
            bytes_total=plan.total_bytes,
            blobs_total=len(plan.blobs),
        )
        await _record_start(db, transfer)
    except BaseException:
        transfers.remove_work_file(work_path)
        raise
    transfers.spawn(
        transfer.id,
        _import_spooled(images.backend_client(), name, tag, source, layout),
        audit=current_audit_context.get(),
        cleanup=work_path,
        progress=Progress(bytes_total=plan.total_bytes, blobs_total=len(plan.blobs)),
    )
    return _read(transfer)


async def _download(db: AsyncSession, scope: _Scope, name: str, tag: str) -> StreamingResponse:
    name = _export_name(name, scope)
    client = images.backend_client()
    try:
        export = await transfers.layout_export(client, name, tag)
    except (RegistryBackendUnavailable, RegistryBackendError) as exc:
        raise _registry_error(exc) from exc
    except TransferError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if export is None:
        raise HTTPException(status_code=404, detail="No such tag")
    root = export.plan.root.descriptor
    await emit_audit_log(
        db=db,
        event_type="entity.exported",
        action=AuditAction.EXPORT,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE,
        resource_id=name,
        resource_name=f"{name}:{tag}",
        after_state={
            "repository": name,
            "tag": tag,
            "digest": root.digest,
            "media_type": root.media_type,
            "archive_bytes": export.size,
        },
        org_id=scope.org_id,
    )
    await db.commit()

    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in transfers.stream_export(client, name, export):
                yield chunk
        except Exception:
            # The response is under way: all that is left is to cut it short
            # (the client sees fewer bytes than the Content-Length promised).
            logger.warning("Download of %s:%s broke off", name, tag, exc_info=True)
            raise

    return StreamingResponse(
        body(),
        media_type="application/x-tar",
        headers={
            "Content-Length": str(export.size),
            "Content-Disposition": f'attachment; filename="{archive_filename(name, tag)}"',
        },
    )


_ARCHIVE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The archive (an OCI image layout in a tar file).",
        "content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}},
    },
    **{code: spec for code, spec in _TRANSFER_ERRORS.items() if code not in (400, 413)},
}


_IMPORT_PATH_QUERY = Query(
    ...,
    max_length=255,
    description=(
        "The name to import the image as, within the namespace: `orgs/<slug>/` (or "
        "`global/`) goes before it."
    ),
)


# ---------------------------------------------------------------------------
# The organization's namespace
# ---------------------------------------------------------------------------


@router.post(
    "/transfers/upload",
    response_model=ImageTransferRead,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_TRANSFER_ERRORS,
    openapi_extra=_ARCHIVE_BODY,
)
async def upload_image_archive(
    request: Request,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    path: str = _IMPORT_PATH_QUERY,
    tag: str = _TAG_QUERY,
    filename: str | None = Query(None, max_length=255, description="The archive's file name."),
    db: AsyncSession = Depends(get_db),
) -> ImageTransferRead:
    """Import an uploaded archive into the organization's namespace.

    The body is the archive. It is checked (an OCI image layout, the image
    found, every manifest verified) before the answer, which is the queued
    transfer; the push runs in the background.
    """
    return await _start_upload(request, db, principal, _org_scope(org), path, tag, filename)


@router.get(
    "/repository/archive",
    response_class=StreamingResponse,
    responses=_ARCHIVE_RESPONSES,
)
async def download_image_archive(
    org: CurrentOrg,
    name: str = Query(..., max_length=512, description="Full repository name."),
    tag: str = _TAG_QUERY,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Download an image of the organization's namespace as an archive, streamed.

    `docker load -i <file>` or `skopeo copy oci-archive:<file> …` reads it.
    """
    return await _download(db, _org_scope(org), name, tag)


@router.get("/transfers", response_model=list[ImageTransferRead], responses=AUTH_ERROR_RESPONSES)
async def list_image_transfers(
    org: CurrentOrg,
    repository: str | None = Query(None, max_length=512, description="Only this repository's."),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[ImageTransferRead]:
    """The organization's imports, newest first."""
    return await _list_transfers(db, _org_scope(org), repository, limit)


@router.get(
    "/transfers/{transfer_id}",
    response_model=ImageTransferRead,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def get_image_transfer(
    transfer_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> ImageTransferRead:
    """One of the organization's transfers."""
    return await _get_transfer(db, _org_scope(org), transfer_id)


# ---------------------------------------------------------------------------
# Platform admins: the global namespace
# ---------------------------------------------------------------------------


@platform_router.post(
    "/transfers/upload",
    response_model=ImageTransferRead,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_TRANSFER_ERRORS,
    openapi_extra=_ARCHIVE_BODY,
)
async def upload_global_image_archive(
    request: Request,
    principal: CurrentPrincipal,
    path: str = _IMPORT_PATH_QUERY,
    tag: str = _TAG_QUERY,
    filename: str | None = Query(None, max_length=255, description="The archive's file name."),
    db: AsyncSession = Depends(get_db),
) -> ImageTransferRead:
    """Import an uploaded archive into the global namespace."""
    return await _start_upload(request, db, principal, _GLOBAL_SCOPE, path, tag, filename)


@platform_router.get(
    "/repository/archive",
    response_class=StreamingResponse,
    responses=_ARCHIVE_RESPONSES,
)
async def download_global_image_archive(
    name: str = Query(..., max_length=512, description="Full repository name."),
    tag: str = _TAG_QUERY,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Download a global image as an archive, streamed."""
    return await _download(db, _GLOBAL_SCOPE, name, tag)


@platform_router.get(
    "/transfers", response_model=list[ImageTransferRead], responses=AUTH_ERROR_RESPONSES
)
async def list_global_image_transfers(
    repository: str | None = Query(None, max_length=512, description="Only this repository's."),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[ImageTransferRead]:
    """Imports into the global namespace, newest first."""
    return await _list_transfers(db, _GLOBAL_SCOPE, repository, limit)


@platform_router.get(
    "/transfers/{transfer_id}",
    response_model=ImageTransferRead,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def get_global_image_transfer(
    transfer_id: UUID, db: AsyncSession = Depends(get_db)
) -> ImageTransferRead:
    """One transfer of the global namespace."""
    return await _get_transfer(db, _GLOBAL_SCOPE, transfer_id)
