# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Binary artifact management endpoints (Settings → Binary Artifacts).

Admin-only management surface for downloadable binary artifacts produced by
runs. Lists every binary artifact across runs with its storage usage, supports
purging an artifact's object-storage content (retaining the row so the run
detail can show it as deleted), and bulk delete/download. Authorization is
enforced centrally by the RBAC middleware (see ``auth/actions.yaml`` and
``auth/routes.yaml``).
"""

from __future__ import annotations

import logging
import tempfile
import zipfile
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import ColumnElement, Select, String, case, cast, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log, emit_audit_log_now, entity_to_dict
from ..db import get_db
from ..models import Run as RunModel, RunArtifact as RunArtifactModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    BinaryArtifactBulkRequest,
    BinaryArtifactListItem,
    BinaryArtifactListResponse,
    ErrorDetail,
)
from ..utils import attachment_content_disposition, sanitize_run_artifact_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/binary-artifacts", tags=["binary-artifacts"])

BinaryArtifactSortBy = Literal["name", "size", "run", "status", "created"]
SortDirection = Literal["asc", "desc"]


# The content itself is never snapshotted; its hash, size, and object
# reference are, so a purge shows exactly what was removed.
BINARY_ARTIFACT_AUDIT_FIELDS = [
    "id",
    "run_id",
    "step_run_id",
    "step_id",
    "name",
    "content_type",
    "size_bytes",
    "sha256",
    "content_bucket",
    "content_object_key",
    "content_deleted_at",
]


def _is_binary_artifact() -> ColumnElement[bool]:
    """Filter selecting rows that are (or were) downloadable binary artifacts.

    A row qualifies if it currently references object storage or has already had
    its content purged (``content_deleted_at`` set). This keeps purged rows
    visible in the management list while excluding plain text/JSON artifacts.
    """
    return RunArtifactModel.content_object_key.isnot(None) | (
        RunArtifactModel.content_deleted_at.isnot(None)
    )


def _escape_like(value: str) -> str:
    """Escape characters with special meaning in SQL LIKE patterns."""
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _like_pattern(value: str | None) -> str | None:
    cleaned = value.strip() if value else ""
    return f"%{_escape_like(cleaned)}%" if cleaned else None


def _status_filter_clause(value: str | None) -> ColumnElement[bool] | None:
    """Return a content-deleted status filter matching DataTable text semantics."""
    cleaned = value.strip().lower() if value else ""
    if not cleaned:
        return None

    matches_available = cleaned in "available"
    matches_deleted = cleaned in "deleted"
    if matches_available and matches_deleted:
        return None
    if matches_available:
        return RunArtifactModel.content_deleted_at.is_(None)
    if matches_deleted:
        return RunArtifactModel.content_deleted_at.isnot(None)
    return false()


def _run_deleted_filter_clause(value: str | None) -> ColumnElement[bool] | None:
    cleaned = value.strip().lower() if value else ""
    if cleaned and cleaned in "deleted":
        return RunModel.deleted_at.isnot(None)
    return None


def _apply_binary_artifact_filters(
    query: Select[tuple[RunArtifactModel, str, datetime | None]],
    *,
    filter_name: str | None,
    filter_size: str | None,
    filter_run: str | None,
    filter_status: str | None,
    filter_created: str | None,
) -> Select[tuple[RunArtifactModel, str, datetime | None]]:
    """Apply whitelisted server-side filters for the binary artifact table."""
    name_pattern = _like_pattern(filter_name)
    if name_pattern:
        query = query.where(RunArtifactModel.name.ilike(name_pattern, escape="\\"))

    size_pattern = _like_pattern(filter_size)
    if size_pattern:
        query = query.where(
            cast(func.coalesce(RunArtifactModel.size_bytes, 0), String).ilike(
                size_pattern,
                escape="\\",
            )
        )

    run_pattern = _like_pattern(filter_run)
    if run_pattern:
        run_deleted_clause = _run_deleted_filter_clause(filter_run)
        run_clauses = [RunModel.name.ilike(run_pattern, escape="\\")]
        if run_deleted_clause is not None:
            run_clauses.append(run_deleted_clause)
        query = query.where(or_(*run_clauses))

    status_clause = _status_filter_clause(filter_status)
    if status_clause is not None:
        query = query.where(status_clause)

    created_pattern = _like_pattern(filter_created)
    if created_pattern:
        query = query.where(
            cast(RunArtifactModel.created_at, String).ilike(created_pattern, escape="\\")
        )

    return query


def _apply_binary_artifact_sort(
    query: Select[tuple[RunArtifactModel, str, datetime | None]],
    *,
    sort_by: BinaryArtifactSortBy,
    sort_dir: SortDirection,
) -> Select[tuple[RunArtifactModel, str, datetime | None]]:
    """Apply stable server-side sorting for the binary artifact table."""
    status_sort = case(
        (RunArtifactModel.content_deleted_at.isnot(None), "deleted"),
        else_="available",
    )
    sort_columns = {
        "name": func.lower(RunArtifactModel.name),
        "size": func.coalesce(RunArtifactModel.size_bytes, 0),
        "run": func.lower(RunModel.name),
        "status": status_sort,
        "created": RunArtifactModel.created_at,
    }
    sort_column = sort_columns.get(sort_by, RunArtifactModel.created_at)
    sort_expression = sort_column.desc() if sort_dir == "desc" else sort_column.asc()
    return query.order_by(sort_expression, RunArtifactModel.id.asc())


@router.get(
    "",
    response_model=BinaryArtifactListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_binary_artifacts(
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    per_page: int = Query(50, ge=1, le=500, description="Items per page"),
    sort_by: BinaryArtifactSortBy = Query("created", description="Sort column"),
    sort_dir: SortDirection = Query("desc", description="Sort direction"),
    filter_name: str | None = Query(None, description="Filter artifact name"),
    filter_size: str | None = Query(None, description="Filter artifact size in bytes"),
    filter_run: str | None = Query(None, description="Filter run name or deleted state"),
    filter_status: str | None = Query(None, description="Filter content status"),
    filter_created: str | None = Query(None, description="Filter created timestamp"),
) -> BinaryArtifactListResponse:
    """List downloadable binary artifacts across all runs with storage usage."""
    base_filter = _is_binary_artifact()

    base_query = (
        select(RunArtifactModel, RunModel.name, RunModel.deleted_at)
        .join(RunModel, RunArtifactModel.run_id == RunModel.id)
        .where(base_filter)
    )
    filtered_query = _apply_binary_artifact_filters(
        base_query,
        filter_name=filter_name,
        filter_size=filter_size,
        filter_run=filter_run,
        filter_status=filter_status,
        filter_created=filter_created,
    )

    total = (
        await db.execute(
            select(func.count()).select_from(
                filtered_query.with_only_columns(RunArtifactModel.id).order_by(None).subquery()
            )
        )
    ).scalar_one()

    # Aggregate storage usage counts only artifacts whose content still exists.
    total_size_bytes = (
        await db.execute(
            select(func.coalesce(func.sum(RunArtifactModel.size_bytes), 0)).where(
                RunArtifactModel.content_object_key.isnot(None),
                RunArtifactModel.content_deleted_at.is_(None),
                RunArtifactModel.size_bytes.isnot(None),
            )
        )
    ).scalar_one()

    offset = (page - 1) * per_page
    rows = (
        await db.execute(
            _apply_binary_artifact_sort(
                filtered_query,
                sort_by=sort_by,
                sort_dir=sort_dir,
            )
            .offset(offset)
            .limit(per_page)
        )
    ).all()

    items = [
        BinaryArtifactListItem(
            id=artifact.id,
            name=artifact.name,
            content_type=artifact.content_type,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            created_at=artifact.created_at,
            run_id=artifact.run_id,
            run_name=run_name,
            run_deleted=run_deleted_at is not None,
            content_deleted=artifact.content_deleted_at is not None,
            content_deleted_at=artifact.content_deleted_at,
        )
        for artifact, run_name, run_deleted_at in rows
    ]

    total_pages = (total + per_page - 1) // per_page if total else 0
    return BinaryArtifactListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_size_bytes=int(total_size_bytes),
    )


async def _purge_artifact_content(db: AsyncSession, artifact: RunArtifactModel) -> None:
    """Delete an artifact's object then mark its content deleted.

    The row is retained (with size/name metadata) so the run detail can show the
    content as deleted. The object-storage reference is cleared and excluded from
    the storage-usage aggregate. Storage deletion failures leave the pointer in
    place so callers can retry cleanup later.
    """
    bucket = artifact.content_bucket
    object_key = artifact.content_object_key
    if bucket and object_key:
        from ..services.s3_client import delete_object

        try:
            deleted = await run_in_threadpool(delete_object, bucket=bucket, key=object_key)
        except Exception as exc:  # noqa: BLE001 - cleanup must not block delete
            logger.warning(
                "Failed to delete binary artifact object",
                extra={
                    "artifact_id": str(artifact.id),
                    "object_key": object_key,
                    "error": str(exc),
                },
            )
            raise HTTPException(
                status_code=502,
                detail="Failed to delete artifact content from object storage; retry later.",
            ) from exc
        if not deleted:
            logger.warning(
                "Binary artifact object was not deleted",
                extra={"artifact_id": str(artifact.id), "object_key": object_key},
            )
            raise HTTPException(
                status_code=502,
                detail="Failed to delete artifact content from object storage; retry later.",
            )

    artifact.content_object_key = None
    artifact.content_bucket = None
    if artifact.content_deleted_at is None:
        artifact.content_deleted_at = datetime.now(UTC)


async def _run_org_id(db: AsyncSession, run_id: UUID) -> UUID | None:
    result = await db.execute(select(RunModel.org_id).where(RunModel.id == run_id))
    return result.scalar_one_or_none()


async def _purge_and_audit(
    db: AsyncSession, artifact: RunArtifactModel, *, batch_id: str | None = None
) -> None:
    """Purge one artifact and record it under its run's org.

    A storage failure rolls the session back (nothing durable changed) and is
    recorded as a failed purge through the independent writer before the
    502 propagates; a success joins the caller's transaction.
    """
    org_id = await _run_org_id(db, artifact.run_id)
    artifact_id = str(artifact.id)
    before = entity_to_dict(artifact, BINARY_ARTIFACT_AUDIT_FIELDS)
    details: dict[str, Any] = {"batch_id": batch_id} if batch_id else {}
    try:
        await _purge_artifact_content(db, artifact)
    except HTTPException as exc:
        await db.rollback()
        await emit_audit_log_now(
            "entity.purged",
            AuditAction.PURGE,
            AuditOutcome.FAILURE,
            AuditResourceType.BINARY_ARTIFACT,
            artifact_id,
            before_state=before,
            # The rollback put the row back, so after is before. Recording it
            # keeps the entry to the snapshot: both the registry promises, and
            # says plainly that nothing changed.
            after_state=before,
            extra_details={**details, "error": str(exc.detail)},
            org_id=org_id,
            resource_name=before.get("name"),
            db=db,
        )
        raise
    await emit_audit_log(
        db,
        "entity.purged",
        AuditAction.PURGE,
        AuditOutcome.SUCCESS,
        AuditResourceType.BINARY_ARTIFACT,
        before_state=before,
        after_state=entity_to_dict(artifact, BINARY_ARTIFACT_AUDIT_FIELDS),
        extra_details=details or None,
        org_id=org_id,
        entity=artifact,
    )


@router.delete(
    "/{artifact_id}",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_binary_artifact(
    artifact_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Purge a single binary artifact's content from object storage."""
    artifact = await db.get(RunArtifactModel, artifact_id)
    if not artifact or (
        artifact.content_object_key is None and artifact.content_deleted_at is None
    ):
        raise HTTPException(status_code=404, detail="Binary artifact not found")

    await _purge_and_audit(db, artifact)
    await db.commit()


@router.post(
    "/bulk-delete",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def bulk_delete_binary_artifacts(
    request: BinaryArtifactBulkRequest,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Purge multiple binary artifacts' content from object storage."""
    rows = (
        (
            await db.execute(
                select(RunArtifactModel).where(
                    RunArtifactModel.id.in_(request.ids),
                    _is_binary_artifact(),
                )
            )
        )
        .scalars()
        .all()
    )

    # One id ties the per-artifact entries of this request together.
    batch_id = str(uuid4())
    # Committed per artifact, not once at the end: the object is deleted from
    # storage before the row is, so a rollback triggered by a later artifact
    # would restore rows whose objects are already gone. Each purge stands or
    # falls on its own, and a failure leaves the ones before it done.
    for artifact in rows:
        await _purge_and_audit(db, artifact, batch_id=batch_id)
        await db.commit()


@router.post(
    "/bulk-download",
    responses={
        200: {
            "description": "ZIP archive containing selected binary artifacts",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        },
        404: {"description": "No downloadable artifacts selected", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def bulk_download_binary_artifacts(
    request: BinaryArtifactBulkRequest,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Bundle the selected binary artifacts into a single ZIP archive."""
    from ..services.s3_client import stream_object

    rows = (
        (
            await db.execute(
                select(RunArtifactModel)
                .where(
                    RunArtifactModel.id.in_(request.ids),
                    RunArtifactModel.content_object_key.isnot(None),
                    RunArtifactModel.content_bucket.isnot(None),
                )
                .order_by(RunArtifactModel.created_at)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        raise HTTPException(status_code=404, detail="No downloadable artifacts selected")

    used_names: set[str] = set()

    def _unique(name: str) -> str:
        candidate = name
        counter = 1
        while candidate in used_names:
            base, dot, ext = name.partition(".")
            candidate = f"{base}_{counter}{dot}{ext}" if dot else f"{name}_{counter}"
            counter += 1
        used_names.add(candidate)
        return candidate

    spooled = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)  # noqa: SIM115
    try:
        with zipfile.ZipFile(spooled, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for artifact in rows:
                if not (artifact.content_object_key and artifact.content_bucket):
                    continue
                entry = _unique(
                    sanitize_run_artifact_name(artifact.name or f"artifact-{artifact.id}")
                )
                try:
                    with zf.open(entry, "w") as dest:
                        for chunk in stream_object(
                            bucket=artifact.content_bucket,
                            key=artifact.content_object_key,
                        ):
                            dest.write(chunk)
                except ValueError as e:
                    logger.warning(
                        "Skipping unreadable artifact in zip",
                        extra={"artifact_id": str(artifact.id), "error": str(e)},
                    )
    except Exception:
        spooled.close()
        raise

    spooled.seek(0)

    def _iter_zip():
        try:
            while True:
                chunk = spooled.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            spooled.close()

    archive_name = "binary-artifacts.zip"
    return StreamingResponse(
        _iter_zip(),
        media_type="application/zip",
        headers={"Content-Disposition": attachment_content_disposition(archive_name)},
    )
