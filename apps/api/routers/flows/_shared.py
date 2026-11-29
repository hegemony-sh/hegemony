# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Helpers shared across the flows sub-routers."""

import logging
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import SyncMode

from ...models import (
    FlowDefinition as FlowDefinitionModel,
)
from ...schemas import (
    ErrorDetail,
    FlowDeleteConflictResponse,
    FlowGitSection,
    LayoutOperationInProgressResponse,
    LayoutOverlapResponse,
    LayoutPathInvalidResponse,
)
from ...services.sync._shared.errors import LayoutPathError
from ...services.sync._shared.layout_ownership import (
    LayoutOverlapConflictError,
    LayoutOwnershipBusyError,
    delete_flow_owner,
    upsert_flow_owner,
)
from ...tenancy import OrgContext
from ...tenancy_orm import org_filter, org_read_filter

logger = logging.getLogger(__name__)


async def get_flow_in_org(
    db: AsyncSession, flow_id: UUID, org: OrgContext, *, include_deleted: bool = False
) -> FlowDefinitionModel | None:
    """Fetch a flow by id within the active org (db.get bypasses the scoping net).

    Returns None when the flow does not exist, belongs to another org, or is
    soft-deleted (unless include_deleted). Cross-org access thus reads as 404.
    Use for mutations so shared-org flows stay read-only from other orgs.
    """
    stmt = select(FlowDefinitionModel).where(
        FlowDefinitionModel.id == flow_id, org_filter(FlowDefinitionModel, org)
    )
    result = await db.execute(stmt)
    flow = result.scalar_one_or_none()
    if flow is None:
        return None
    if not include_deleted and flow.deleted_at is not None:
        return None
    return flow


async def get_flow_readable(
    db: AsyncSession, flow_id: UUID, org: OrgContext, *, include_deleted: bool = False
) -> FlowDefinitionModel | None:
    """Read-path variant of :func:`get_flow_in_org` that also admits the shared org.

    Use for GET/download endpoints so a consumer org can read a shared-org
    flow's data (e.g. its attachments) — the flow list/detail already show
    shared flows via the read fallback, so their sub-resources must load too.
    Degrades to the strict single-org filter when the fallback is inactive.
    """
    stmt = select(FlowDefinitionModel).where(
        FlowDefinitionModel.id == flow_id, org_read_filter(FlowDefinitionModel, org)
    )
    result = await db.execute(stmt)
    flow = result.scalar_one_or_none()
    if flow is None:
        return None
    if not include_deleted and flow.deleted_at is not None:
        return None
    return flow


def _sanitize_attachment_archive_name(flow_name: str) -> str:
    """Return a browser-safe filename for attachment archives."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", flow_name).strip("-._")
    return safe or "flow"


def _build_git_section(flow: FlowDefinitionModel) -> FlowGitSection:
    """Build the nested git info section for flow responses."""
    return FlowGitSection(
        git_repo_id=flow.git_repo_id,
        git_repo_name=flow.git_repo.name if flow.git_repo else None,
        git_path=flow.git_path,
        git_branch=flow.git_branch,
        sync_mode=flow.sync_mode.value if flow.sync_mode else None,
        auto_commit=flow.auto_commit,
        last_synced_sha=flow.last_synced_sha,
        last_synced_at=flow.last_synced_at,
        sync_stale_seconds=flow.git_repo.sync_stale_seconds if flow.git_repo else None,
    )


def _layout_overlap_http_exception(exc: LayoutOverlapConflictError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "LAYOUT_OVERLAP",
            "message": str(exc),
            "candidate_path": exc.candidate_path,
            "conflict": {
                "owner_kind": exc.conflict.owner_kind,
                "owner_id": str(exc.conflict.owner_id),
                "base_path": exc.conflict.base_path,
            },
        },
    )


def _layout_busy_http_exception(exc: LayoutOwnershipBusyError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": "OPERATION_IN_PROGRESS", "message": str(exc)},
        headers={"Retry-After": "1"},
    )


def _layout_path_http_exception(exc: LayoutPathError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "LAYOUT_PATH_INVALID", "message": str(exc)},
    )


_LAYOUT_RETRY_AFTER_HEADER = {
    "description": "Seconds to wait before retrying when code is OPERATION_IN_PROGRESS.",
    "schema": {"type": "string", "example": "1"},
}

FLOW_LAYOUT_BAD_REQUEST_RESPONSE = {
    "description": "Invalid request or layout path",
    "model": ErrorDetail | LayoutPathInvalidResponse,
}

FLOW_LAYOUT_CONFLICT_RESPONSE = {
    "description": "Layout ownership conflict or operation in progress",
    "model": LayoutOverlapResponse | LayoutOperationInProgressResponse,
    "headers": {"Retry-After": _LAYOUT_RETRY_AFTER_HEADER},
}

FLOW_DELETE_CONFLICT_RESPONSE = {
    "description": "Conflict - flow is still referenced, layout overlaps, or operation is in progress",
    "model": FlowDeleteConflictResponse | LayoutOverlapResponse | LayoutOperationInProgressResponse,
    "headers": {"Retry-After": _LAYOUT_RETRY_AFTER_HEADER},
}


async def _upsert_flow_layout_owner_or_raise(
    db: AsyncSession,
    *,
    flow_id: UUID,
    git_repo_id: UUID,
    branch: str,
    git_path: str,
) -> None:
    try:
        await upsert_flow_owner(
            db,
            flow_id=flow_id,
            git_repo_id=git_repo_id,
            branch=branch,
            git_path=git_path,
        )
    except LayoutOverlapConflictError as exc:
        raise _layout_overlap_http_exception(exc) from exc
    except LayoutOwnershipBusyError as exc:
        raise _layout_busy_http_exception(exc) from exc
    except LayoutPathError as exc:
        raise _layout_path_http_exception(exc) from exc


async def _delete_flow_layout_owner_or_raise(db: AsyncSession, *, flow_id: UUID) -> None:
    try:
        await delete_flow_owner(db, flow_id=flow_id)
    except LayoutOwnershipBusyError as exc:
        raise _layout_busy_http_exception(exc) from exc
    except LayoutPathError as exc:
        raise _layout_path_http_exception(exc) from exc


def _ensure_flow_api_mutable(flow: FlowDefinitionModel) -> None:
    """Raise 403 if the flow is in read-only sync mode."""
    if flow.sync_mode == SyncMode.READONLY:
        raise HTTPException(
            status_code=403,
            detail="Flow is in read-only sync mode; edits must be made in the linked Git repository.",
        )
