# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow attachment endpoints (single and bulk file management)."""

import asyncio
import hashlib
import json
import logging
import tempfile
import zipfile
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ...audit import emit_audit_log, entity_to_dict, get_actor_info
from ...auth import CurrentOrg, CurrentPrincipal
from ...db import get_db
from ...models import (
    FlowAttachment as FlowAttachmentModel,
    FlowDefinition as FlowDefinitionModel,
)
from ...schemas import (
    AUTH_ERROR_RESPONSES,
    BulkAttachmentCreateRequest,
    BulkAttachmentCreateResponse,
    BulkAttachmentRenameRequest,
    BulkAttachmentRenameResponse,
    BulkAttachmentRenameResult,
    BulkAttachmentResult,
    ConflictDetail,
    ErrorDetail,
    FlowAttachmentCreate,
    FlowAttachmentDetail,
    FlowAttachmentFolderDeleteResponse,
    FlowAttachmentRead,
    FlowAttachmentUpdate,
)
from ...services.egress_admission import (
    host_access_attachment_error,
    host_access_attachment_steps,
)
from ...tenancy_orm import org_filter
from ...utils import (
    attachment_content_disposition,
    sanitize_attachment_archive_entry_name,
    validate_attachment_path,
)
from ._shared import (
    _ensure_flow_api_mutable,
    _sanitize_attachment_archive_name,
    get_flow_in_org,
    get_flow_readable,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/flows", tags=["flows"])

FLOW_ATTACHMENT_FLOW_NOT_FOUND_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    404: {"description": "Flow not found", "model": ErrorDetail},
}

FLOW_ATTACHMENT_DETAIL_NOT_FOUND_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    404: {"description": "Flow or attachment not found", "model": ErrorDetail},
}

FLOW_ATTACHMENT_MUTATION_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    400: {"description": "Invalid attachment request", "model": ErrorDetail},
    404: {"description": "Flow or attachment not found", "model": ErrorDetail},
    409: {
        "description": "Conflict - attachment with this filename already exists",
        "model": ConflictDetail,
    },
}

FLOW_ATTACHMENT_FOLDER_RESPONSES = {
    **AUTH_ERROR_RESPONSES,
    400: {"description": "Invalid attachment folder path", "model": ErrorDetail},
    404: {"description": "Flow or folder not found", "model": ErrorDetail},
}

FLOW_ATTACHMENT_ARCHIVE_RESPONSES = {
    200: {
        "description": "ZIP archive containing all flow attachments",
        "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
    },
    404: {"description": "Flow not found or no attachments found", "model": ErrorDetail},
    **AUTH_ERROR_RESPONSES,
}

FLOW_ATTACHMENT_DOWNLOAD_RESPONSES = {
    200: {
        "description": "Binary attachment content",
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    },
    404: {"description": "Flow or attachment not found", "model": ErrorDetail},
    **AUTH_ERROR_RESPONSES,
}


# flow_attachments rows are not org-scoped, so the session tenancy guard does
# not reach a lookup by attachment id. Splitting "Attachment not found" from
# "Flow not found" therefore tells a caller in another org whether a given
# (flow_id, attachment_id) pair exists. Both failure modes answer with this one
# message instead — which is also what the routes already document.
_FLOW_OR_ATTACHMENT_NOT_FOUND = "Flow or attachment not found"


# Every column a handler can change; content itself is not snapshotted, its
# hash and size are, so an edit still shows as a change.
FLOW_ATTACHMENT_AUDIT_FIELDS = ["id", "flow_id", "filename", "content_hash", "size_bytes"]


async def _get_attachment_or_404(
    db: AsyncSession, flow_id: UUID, attachment_id: UUID
) -> FlowAttachmentModel:
    """Load an attachment constrained to its flow.

    Call only after the flow itself resolved, so a caller who cannot read the
    flow never reaches the attachment lookup at all.
    """
    result = await db.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.id == attachment_id,
            FlowAttachmentModel.flow_id == flow_id,
        )
    )
    attachment = result.scalar_one_or_none()
    if attachment is None:
        raise HTTPException(status_code=404, detail=_FLOW_OR_ATTACHMENT_NOT_FOUND)
    return attachment


def _ensure_attachment_change_authorized(
    flow: FlowDefinitionModel, filenames: list[str], principal: CurrentPrincipal
) -> None:
    """Refuse a non-admin change to attachments a host-access step mounts.

    Those files are part of what the step runs, so changing them takes the
    same admin authority as changing the step's host-access options.
    """
    if principal.has_role("admin"):
        return
    steps = host_access_attachment_steps(flow.definition_json, filenames)
    if steps:
        raise HTTPException(status_code=403, detail=host_access_attachment_error(steps))


def _mark_flow_draft_updated(flow: FlowDefinitionModel) -> None:
    """Touch the flow draft timestamp after draft-level mutations."""
    flow.draft_updated_at = datetime.now(UTC)


def _normalize_attachment_folder_path(folder_path: str) -> str:
    """Normalize and validate a logical attachment folder path."""
    normalized = folder_path.strip().strip("/")
    if not normalized:
        raise HTTPException(status_code=400, detail="Folder path is required")

    path_error = validate_attachment_path(f"{normalized}/__folder_marker__")
    if path_error:
        raise HTTPException(status_code=400, detail=f"Invalid folder path: {path_error}")

    return normalized


@router.post(
    "/{flow_id}/attachments",
    response_model=FlowAttachmentRead,
    status_code=201,
    responses=FLOW_ATTACHMENT_MUTATION_RESPONSES,
)
async def create_flow_attachment(
    flow_id: UUID,
    request: FlowAttachmentCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowAttachmentRead:
    """Create a flow-level attachment."""
    # Validate flow exists in the active org (exclude soft-deleted)
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id,
            org_filter(FlowDefinitionModel, org),
            FlowDefinitionModel.deleted_at.is_(None),
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    _ensure_flow_api_mutable(flow)

    # Validate attachment path
    path_error = validate_attachment_path(request.filename)
    if path_error:
        raise HTTPException(status_code=400, detail=f"Invalid filename: {path_error}")
    _ensure_attachment_change_authorized(flow, [request.filename], principal)

    # Compute hash and size
    content_bytes = request.content.encode("utf-8")
    content_hash = hashlib.sha256(content_bytes).hexdigest()
    size_bytes = len(content_bytes)

    actor_sub, actor_username = get_actor_info(principal)

    attachment = FlowAttachmentModel(
        id=uuid4(),
        flow_id=flow_id,
        filename=request.filename,
        content=request.content,
        content_hash=content_hash,
        size_bytes=size_bytes,
        created_by=actor_sub,
    )
    db.add(attachment)
    _mark_flow_draft_updated(flow)

    try:
        await db.flush()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Attachment with this filename already exists"
        ) from e

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="flow_attachment",
        resource_id=str(attachment.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(attachment)

    logger.info(
        json.dumps(
            {
                "action": "create_flow_attachment",
                "flow_id": str(flow_id),
                "attachment_id": str(attachment.id),
                "filename": attachment.filename,
            }
        )
    )

    return FlowAttachmentRead.model_validate(attachment)


@router.get(
    "/{flow_id}/attachments",
    response_model=list[FlowAttachmentRead],
    responses=FLOW_ATTACHMENT_FLOW_NOT_FOUND_RESPONSES,
)
async def list_flow_attachments(
    flow_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FlowAttachmentRead]:
    """List metadata for attachments belonging to a flow.

    Attachments of a soft-deleted flow are listed too, so a deleted flow can be
    reviewed before it is restored or purged.
    """
    # Soft delete keeps the attachment rows, and the detail page loads deleted
    # flows on purpose (GET /flows/{id}?include_deleted=true) so they can be
    # restored — 404ing here would fail the Files tab on a page the flow itself
    # renders fine. Attachment writes stay strict: each mutation path owns a
    # deleted_at filter, which _ensure_flow_api_mutable does not cover.
    flow = await get_flow_readable(db, flow_id, org, include_deleted=True)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    attach_result = await db.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == flow_id)
        .order_by(FlowAttachmentModel.filename.asc())
        .options(defer(FlowAttachmentModel.content))
    )
    attachments = attach_result.scalars().all()
    attachment_reads = [FlowAttachmentRead.model_validate(a) for a in attachments]
    logger.info(
        json.dumps(
            {
                "action": "list_flow_attachments",
                "flow_id": str(flow_id),
                "attachment_ids": [str(attachment.id) for attachment in attachments],
                "attachment_count": len(attachments),
            }
        )
    )
    return attachment_reads


@router.delete(
    "/{flow_id}/attachments/folder",
    response_model=FlowAttachmentFolderDeleteResponse,
    responses=FLOW_ATTACHMENT_FOLDER_RESPONSES,
)
async def delete_flow_attachment_folder(
    flow_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    folder_path: str = Query(..., description="Relative folder path containing attachments"),
    db: AsyncSession = Depends(get_db),
) -> FlowAttachmentFolderDeleteResponse:
    """Delete all flow attachments under a folder path."""
    flow = await get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    _ensure_flow_api_mutable(flow)

    normalized_folder = _normalize_attachment_folder_path(folder_path)
    prefix = f"{normalized_folder}/"

    result = await db.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == flow_id)
        .where(FlowAttachmentModel.filename.startswith(prefix, autoescape=True))
        .order_by(FlowAttachmentModel.filename.asc())
    )
    attachments = result.scalars().all()
    if not attachments:
        raise HTTPException(status_code=404, detail="Folder not found")
    _ensure_attachment_change_authorized(flow, [a.filename for a in attachments], principal)

    actor_sub, actor_username = get_actor_info(principal)

    for attachment in attachments:
        await emit_audit_log(
            db=db,
            event_type="entity.deleted",
            action="delete",
            outcome="success",
            resource_type="flow_attachment",
            resource_id=str(attachment.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state=entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS),
        )
        await db.delete(attachment)

    _mark_flow_draft_updated(flow)
    await db.commit()

    return FlowAttachmentFolderDeleteResponse(
        folder_path=normalized_folder,
        deleted_count=len(attachments),
    )


@router.get(
    "/{flow_id}/attachments/archive",
    response_class=StreamingResponse,
    responses=FLOW_ATTACHMENT_ARCHIVE_RESPONSES,
)
async def download_flow_attachments_archive(
    flow_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Download all flow attachments as a zip archive.

    Attachments of a soft-deleted flow remain downloadable.
    """
    # Deleted-flow tolerance: see list_flow_attachments.
    flow = await get_flow_readable(db, flow_id, org, include_deleted=True)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    result = await db.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == flow_id)
        .order_by(FlowAttachmentModel.filename.asc())
    )
    attachments = result.scalars().all()
    if not attachments:
        raise HTTPException(status_code=404, detail="No attachments found")
    attachment_rows = [(attachment.filename, attachment.content) for attachment in attachments]

    def _build_zip_archive() -> tuple[tempfile.SpooledTemporaryFile, int]:
        used_names: set[str] = set()

        def _unique(name: str) -> str:
            candidate = name
            counter = 1
            while candidate in used_names:
                parent, separator, leaf = name.rpartition("/")
                stem, dot, ext = leaf.rpartition(".")
                next_leaf = f"{stem}_{counter}.{ext}" if dot else f"{leaf}_{counter}"
                candidate = f"{parent}{separator}{next_leaf}" if separator else next_leaf
                counter += 1
            used_names.add(candidate)
            return candidate

        spooled = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)  # noqa: SIM115
        try:
            with zipfile.ZipFile(spooled, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                for filename, content in attachment_rows:
                    entry_name = filename
                    path_error = validate_attachment_path(filename)
                    if path_error:
                        entry_name = sanitize_attachment_archive_entry_name(
                            filename,
                            default="attachment.txt",
                        )
                        logger.warning(
                            "Sanitized unsafe flow attachment archive entry",
                            extra={
                                "flow_id": str(flow_id),
                                "original_filename": filename,
                                "archive_filename": entry_name,
                                "reason": path_error,
                            },
                        )
                    archive.writestr(_unique(entry_name), content)
            size = spooled.tell()
        except Exception:
            spooled.close()
            raise

        spooled.seek(0)
        return spooled, size

    spooled, archive_size = await asyncio.to_thread(_build_zip_archive)

    def _iter_zip():
        try:
            while True:
                chunk = spooled.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            spooled.close()

    archive_name = f"{_sanitize_attachment_archive_name(flow.name)}-attachments.zip"
    return StreamingResponse(
        _iter_zip(),
        media_type="application/zip",
        headers={
            "Content-Disposition": attachment_content_disposition(archive_name),
            "Content-Length": str(archive_size),
        },
    )


@router.get(
    "/{flow_id}/attachments/{attachment_id}",
    response_model=FlowAttachmentDetail,
    responses=FLOW_ATTACHMENT_DETAIL_NOT_FOUND_RESPONSES,
)
async def get_flow_attachment(
    flow_id: UUID,
    attachment_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowAttachmentDetail:
    """Fetch a single flow attachment including its content.

    Attachments of a soft-deleted flow remain readable.
    """
    flow = await get_flow_readable(db, flow_id, org, include_deleted=True)
    if not flow:
        raise HTTPException(status_code=404, detail=_FLOW_OR_ATTACHMENT_NOT_FOUND)
    attachment = await _get_attachment_or_404(db, flow_id, attachment_id)

    logger.info(
        json.dumps(
            {
                "action": "get_flow_attachment",
                "flow_id": str(flow_id),
                "attachment_id": str(attachment.id),
                "filename": attachment.filename,
            }
        )
    )
    return FlowAttachmentDetail.model_validate(attachment)


@router.get(
    "/{flow_id}/attachments/{attachment_id}/download",
    response_class=StreamingResponse,
    responses=FLOW_ATTACHMENT_DOWNLOAD_RESPONSES,
)
async def download_flow_attachment(
    flow_id: UUID,
    attachment_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Download a single flow attachment as a file.

    Attachments of a soft-deleted flow remain downloadable.
    """
    flow = await get_flow_readable(db, flow_id, org, include_deleted=True)
    if not flow:
        raise HTTPException(status_code=404, detail=_FLOW_OR_ATTACHMENT_NOT_FOUND)
    attachment = await _get_attachment_or_404(db, flow_id, attachment_id)

    content_bytes = attachment.content.encode("utf-8")
    download_name = attachment.filename.rsplit("/", 1)[-1] or "attachment.txt"
    return StreamingResponse(
        iter([content_bytes]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": attachment_content_disposition(download_name),
            "Content-Length": str(len(content_bytes)),
        },
    )


@router.patch(
    "/{flow_id}/attachments/{attachment_id}",
    response_model=FlowAttachmentRead,
    responses=FLOW_ATTACHMENT_MUTATION_RESPONSES,
)
async def update_flow_attachment(
    flow_id: UUID,
    attachment_id: UUID,
    request: FlowAttachmentUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowAttachmentRead:
    """Update a flow attachment's content and/or rename/move it."""
    flow = await get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail=_FLOW_OR_ATTACHMENT_NOT_FOUND)
    _ensure_flow_api_mutable(flow)
    attachment = await _get_attachment_or_404(db, flow_id, attachment_id)

    if request.filename is None and request.content is None:
        raise HTTPException(status_code=400, detail="Nothing to update")
    _ensure_attachment_change_authorized(
        flow, [attachment.filename, request.filename or attachment.filename], principal
    )

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS)

    if request.filename is not None:
        path_error = validate_attachment_path(request.filename)
        if path_error:
            raise HTTPException(status_code=400, detail=f"Invalid filename: {path_error}")
        attachment.filename = request.filename

    if request.content is not None:
        content_bytes = request.content.encode("utf-8")
        attachment.content = request.content
        attachment.content_hash = hashlib.sha256(content_bytes).hexdigest()
        attachment.size_bytes = len(content_bytes)

    _mark_flow_draft_updated(flow)

    try:
        await db.flush()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Attachment with this filename already exists"
        ) from e

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="flow_attachment",
        resource_id=str(attachment.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(attachment)

    return FlowAttachmentRead.model_validate(attachment)


@router.delete(
    "/{flow_id}/attachments/{attachment_id}",
    status_code=204,
    responses=FLOW_ATTACHMENT_DETAIL_NOT_FOUND_RESPONSES,
)
async def delete_flow_attachment(
    flow_id: UUID,
    attachment_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a flow attachment."""
    flow = await get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail=_FLOW_OR_ATTACHMENT_NOT_FOUND)
    _ensure_flow_api_mutable(flow)
    attachment = await _get_attachment_or_404(db, flow_id, attachment_id)
    _ensure_attachment_change_authorized(flow, [attachment.filename], principal)

    actor_sub, actor_username = get_actor_info(principal)
    deleted_attachment_id = str(attachment.id)
    deleted_filename = attachment.filename

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="delete",
        outcome="success",
        resource_type="flow_attachment",
        resource_id=str(attachment.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS),
    )

    await db.delete(attachment)
    _mark_flow_draft_updated(flow)
    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "delete_flow_attachment",
                "flow_id": str(flow_id),
                "attachment_id": deleted_attachment_id,
                "filename": deleted_filename,
            }
        )
    )


@router.post(
    "/{flow_id}/attachments/bulk",
    response_model=BulkAttachmentCreateResponse,
    status_code=200,
    responses=FLOW_ATTACHMENT_FLOW_NOT_FOUND_RESPONSES,
)
async def bulk_create_flow_attachments(
    flow_id: UUID,
    request: BulkAttachmentCreateRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> BulkAttachmentCreateResponse:
    """Bulk-create flow attachments (for folder upload).

    Processes each item individually using savepoints so per-file errors
    don't roll back the entire batch.
    """
    # Validate flow exists in the active org (exclude soft-deleted)
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id,
            org_filter(FlowDefinitionModel, org),
            FlowDefinitionModel.deleted_at.is_(None),
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    _ensure_flow_api_mutable(flow)

    _ensure_attachment_change_authorized(flow, [item.filename for item in request.items], principal)
    actor_sub, actor_username = get_actor_info(principal)

    results: list[BulkAttachmentResult] = []
    created = 0
    overwritten = 0
    skipped = 0
    errors = 0

    # Batch-fetch existing attachments to avoid N+1 queries
    all_filenames = [item.filename for item in request.items]
    existing_result = await db.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.flow_id == flow_id,
            FlowAttachmentModel.filename.in_(all_filenames),
        )
    )
    existing_by_name: dict[str, FlowAttachmentModel] = {
        a.filename: a for a in existing_result.scalars().all()
    }
    # One id ties the per-item entries of this request to its summary entry.
    batch_id = str(uuid4())
    # Snapshots are taken per write, not looked up afterwards: the request may
    # name one filename twice, and by the end of the loop the model holds only
    # the last write's content. (status, attachment_id, before_state, after_state)
    audit_items: list[tuple[str, str, dict[str, Any] | None, dict[str, Any]]] = []

    for item in request.items:
        # Validate path
        path_error = validate_attachment_path(item.filename)
        if path_error:
            results.append(
                BulkAttachmentResult(
                    filename=item.filename,
                    status="error",
                    error=f"Invalid filename: {path_error}",
                )
            )
            errors += 1
            continue

        content_bytes = item.content.encode("utf-8")
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        size_bytes = len(content_bytes)

        existing = existing_by_name.get(item.filename)

        if existing:
            if request.on_conflict == "skip":
                results.append(
                    BulkAttachmentResult(
                        filename=item.filename,
                        status="skipped_conflict",
                        attachment_id=str(existing.id),
                    )
                )
                skipped += 1
            else:
                # overwrite — use savepoint for isolation
                before_state = entity_to_dict(existing, FLOW_ATTACHMENT_AUDIT_FIELDS)
                async with db.begin_nested():
                    existing.content = item.content
                    existing.content_hash = content_hash
                    existing.size_bytes = size_bytes
                    await db.flush()
                existing_by_name[item.filename] = existing
                audit_items.append(
                    (
                        "overwritten",
                        str(existing.id),
                        before_state,
                        entity_to_dict(existing, FLOW_ATTACHMENT_AUDIT_FIELDS),
                    )
                )
                results.append(
                    BulkAttachmentResult(
                        filename=item.filename,
                        status="overwritten",
                        attachment_id=str(existing.id),
                    )
                )
                overwritten += 1
        else:
            attachment = FlowAttachmentModel(
                id=uuid4(),
                flow_id=flow_id,
                filename=item.filename,
                content=item.content,
                content_hash=content_hash,
                size_bytes=size_bytes,
                created_by=actor_sub,
            )
            try:
                async with db.begin_nested():
                    db.add(attachment)
                    await db.flush()
                existing_by_name[item.filename] = attachment
                audit_items.append(
                    (
                        "created",
                        str(attachment.id),
                        None,
                        entity_to_dict(attachment, FLOW_ATTACHMENT_AUDIT_FIELDS),
                    )
                )
                results.append(
                    BulkAttachmentResult(
                        filename=item.filename,
                        status="created",
                        attachment_id=str(attachment.id),
                    )
                )
                created += 1
            except IntegrityError:
                results.append(
                    BulkAttachmentResult(
                        filename=item.filename,
                        status="error",
                        error="Unexpected conflict during insert",
                    )
                )
                errors += 1

    # Emit per-item audit logs for created/overwritten items (before commit)
    for status, attachment_id, before_state, after_state in audit_items:
        created_item = status == "created"
        await emit_audit_log(
            db=db,
            event_type="entity.created" if created_item else "entity.updated",
            action="create" if created_item else "update",
            outcome="success",
            resource_type="flow_attachment",
            resource_id=attachment_id,
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state=before_state,
            after_state=after_state,
            extra_details={"batch_id": batch_id},
        )

    if created > 0 or overwritten > 0:
        _mark_flow_draft_updated(flow)

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="bulk_create",
        outcome="success",
        resource_type="flow_attachment",
        resource_id=str(flow_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "flow_id": str(flow_id),
            "created": created,
            "overwritten": overwritten,
            "skipped": skipped,
            "errors": errors,
        },
        extra_details={"batch_id": batch_id},
    )

    await db.commit()

    return BulkAttachmentCreateResponse(
        results=results,
        created=created,
        overwritten=overwritten,
        skipped=skipped,
        errors=errors,
    )


@router.post(
    "/{flow_id}/attachments/bulk-rename",
    response_model=BulkAttachmentRenameResponse,
    status_code=200,
    responses=FLOW_ATTACHMENT_FLOW_NOT_FOUND_RESPONSES,
)
async def bulk_rename_flow_attachments(
    flow_id: UUID,
    request: BulkAttachmentRenameRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> BulkAttachmentRenameResponse:
    """Rename multiple flow attachments in bulk (folder move).

    Processes each item individually using savepoints so per-file errors
    don't roll back the entire batch.
    """
    # Validate flow exists in the active org (exclude soft-deleted)
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id,
            org_filter(FlowDefinitionModel, org),
            FlowDefinitionModel.deleted_at.is_(None),
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    _ensure_flow_api_mutable(flow)

    actor_sub, actor_username = get_actor_info(principal)

    # Batch-fetch all referenced attachments
    attachment_ids = [item.attachment_id for item in request.items]
    existing_result = await db.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.flow_id == flow_id,
            FlowAttachmentModel.id.in_(attachment_ids),
        )
    )
    existing_by_id: dict[UUID, FlowAttachmentModel] = {
        a.id: a for a in existing_result.scalars().all()
    }
    _ensure_attachment_change_authorized(
        flow,
        [
            name
            for item in request.items
            if (attachment := existing_by_id.get(item.attachment_id)) is not None
            for name in (attachment.filename, item.new_filename)
        ],
        principal,
    )

    results: list[BulkAttachmentRenameResult] = []
    renamed = 0
    errors = 0

    for item in request.items:
        attachment = existing_by_id.get(item.attachment_id)
        if not attachment:
            results.append(
                BulkAttachmentRenameResult(
                    attachment_id=item.attachment_id,
                    old_filename="",
                    new_filename=item.new_filename,
                    status="error",
                    error="Attachment not found",
                )
            )
            errors += 1
            continue

        # Validate new filename path
        path_error = validate_attachment_path(item.new_filename)
        if path_error:
            results.append(
                BulkAttachmentRenameResult(
                    attachment_id=item.attachment_id,
                    old_filename=attachment.filename,
                    new_filename=item.new_filename,
                    status="error",
                    error=f"Invalid filename: {path_error}",
                )
            )
            errors += 1
            continue

        old_filename = attachment.filename
        try:
            async with db.begin_nested():
                attachment.filename = item.new_filename
                await db.flush()
            results.append(
                BulkAttachmentRenameResult(
                    attachment_id=item.attachment_id,
                    old_filename=old_filename,
                    new_filename=item.new_filename,
                    status="renamed",
                )
            )
            renamed += 1
        except IntegrityError:
            results.append(
                BulkAttachmentRenameResult(
                    attachment_id=item.attachment_id,
                    old_filename=old_filename,
                    new_filename=item.new_filename,
                    status="error",
                    error=f"Filename conflict: '{item.new_filename}' already exists",
                )
            )
            errors += 1

    # Emit per-item audit logs for renamed items, tied to the summary by batch id
    batch_id = str(uuid4())
    for item_result in results:
        if item_result.status == "renamed":
            await emit_audit_log(
                db=db,
                event_type="entity.updated",
                action="rename",
                outcome="success",
                resource_type="flow_attachment",
                resource_id=str(item_result.attachment_id),
                actor_sub=actor_sub,
                actor_username=actor_username,
                before_state={"filename": item_result.old_filename},
                after_state={"filename": item_result.new_filename},
                extra_details={"batch_id": batch_id},
            )

    if renamed > 0:
        _mark_flow_draft_updated(flow)

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="bulk_rename",
        outcome="success",
        resource_type="flow_attachment",
        resource_id=str(flow_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "flow_id": str(flow_id),
            "renamed": renamed,
            "errors": errors,
        },
        extra_details={"batch_id": batch_id},
    )

    await db.commit()

    return BulkAttachmentRenameResponse(
        results=results,
        renamed=renamed,
        errors=errors,
    )
