# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow git-sync endpoints (link, detach, pull, push, history)."""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import SyncMode

from ...audit import emit_audit_log, entity_to_dict, get_actor_info
from ...auth import CurrentOrg, CurrentPrincipal
from ...db import get_db
from ...models import (
    FlowAttachment as FlowAttachmentModel,
    FlowDefinition as FlowDefinitionModel,
    GitRepository as GitRepositoryModel,
)
from ...schemas import (
    AUTH_ERROR_RESPONSES,
    ErrorDetail,
    FlowDefinition,
    FlowGitConfigUpdate,
    FlowPushToGitRequest,
    FlowPushToGitResponse,
    FlowSyncFromGitRequest,
    FlowSyncFromGitResponse,
    GitSyncHistoryItem,
    GitSyncHistoryListResponse,
)
from ...services.sync.flow_git.pull import sync_flow_from_git
from ...services.sync.flow_git.push import push_flow_to_git
from ...tenancy_orm import org_filter
from ._shared import (
    FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
    FLOW_LAYOUT_CONFLICT_RESPONSE,
    _build_git_section,
    _delete_flow_layout_owner_or_raise,
    _upsert_flow_layout_owner_or_raise,
    get_flow_in_org,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/flows", tags=["flows"])

FLOW_GIT_AUDIT_FIELDS = [
    "id",
    "git_repo_id",
    "git_path",
    "git_branch",
    "sync_mode",
    "auto_commit",
    "last_synced_sha",
    "last_synced_at",
]


async def _clear_flow_attachment_git_config(db: AsyncSession, flow_id: UUID) -> None:
    """Remove attachment-level Git linkage metadata for a flow."""
    await db.execute(
        update(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == flow_id)
        .values(
            git_repo_id=None,
            git_file_path=None,
            last_synced_sha=None,
            last_synced_at=None,
        )
    )


def _build_flow_git_audit_action(
    before_state: dict[str, object | None],
    after_state: dict[str, object | None],
) -> str:
    """Choose a flow Git audit action name from the before/after transition."""
    before_repo_id = before_state.get("git_repo_id")
    after_repo_id = after_state.get("git_repo_id")
    before_sync_mode = before_state.get("sync_mode")
    after_sync_mode = after_state.get("sync_mode")

    if before_sync_mode != SyncMode.DETACHED and after_sync_mode == SyncMode.DETACHED:
        return "detach_git"
    if before_repo_id is None and after_repo_id is not None:
        return "link_git"
    if before_repo_id is not None and after_repo_id is None:
        return "clear_git"
    if before_sync_mode != after_sync_mode:
        return "update_git"
    return "update_git"


async def _emit_flow_git_audit_log(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    principal: CurrentPrincipal,
    *,
    action: str,
    before_state: dict[str, object | None],
    after_state: dict[str, object | None],
    extra_details: dict[str, object] | None = None,
) -> None:
    """Record an audit log entry for a flow Git configuration change."""
    if before_state == after_state:
        return

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=action,
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=after_state,
        extra_details=extra_details,
    )


async def _clear_flow_git_config(db: AsyncSession, flow: FlowDefinitionModel) -> None:
    """Remove all Git linkage metadata from a detached flow."""
    await _delete_flow_layout_owner_or_raise(db, flow_id=flow.id)
    flow.git_repo_id = None
    flow.git_path = None
    flow.git_branch = None
    flow.sync_mode = None
    flow.auto_commit = True
    flow.last_synced_sha = None
    flow.last_synced_at = None

    await _clear_flow_attachment_git_config(db, flow.id)


@router.patch(
    "/{flow_id}/git",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
        404: {"description": "Flow or repository not found", "model": ErrorDetail},
        409: FLOW_LAYOUT_CONFLICT_RESPONSE,
    },
)
async def update_flow_git_config(
    flow_id: UUID,
    request: FlowGitConfigUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Attach/update git configuration for a flow."""
    result = await db.execute(
        select(FlowDefinitionModel)
        .where(
            FlowDefinitionModel.id == flow_id,
            org_filter(FlowDefinitionModel, org),
            FlowDefinitionModel.deleted_at.is_(None),
        )
        .with_for_update()
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    before_state = entity_to_dict(flow, FLOW_GIT_AUDIT_FIELDS)
    attachment_git_metadata_cleared = False

    fields_set = request.model_fields_set
    explicit_clear = "git_repo_id" in fields_set and request.git_repo_id is None

    if explicit_clear:
        if flow.git_repo_id is not None and flow.sync_mode != SyncMode.DETACHED:
            raise HTTPException(
                status_code=400,
                detail="Detach the flow from Git before removing Git integration.",
            )
        await _clear_flow_git_config(db, flow)
    elif request.git_repo_id is not None:
        # Validate repo exists in the active org (cross-org link -> 404)
        repo_result = await db.execute(
            select(GitRepositoryModel).where(
                GitRepositoryModel.id == request.git_repo_id,
                org_filter(GitRepositoryModel, org),
            )
        )
        repo = repo_result.scalar_one_or_none()
        if not repo or repo.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Git repository not found")

        if not request.git_path or not request.sync_mode:
            raise HTTPException(
                status_code=400,
                detail="git_path and sync_mode are required when git_repo_id is set",
            )
        if flow.git_repo_id is None and request.sync_mode == SyncMode.DETACHED:
            raise HTTPException(
                status_code=400,
                detail="Cannot create a detached Git integration without existing Git configuration.",
            )
        # Validate git_path
        from ..git_repositories import _validate_git_path

        _validate_git_path(request.git_path, required=True)

        if flow.git_repo_id is not None and flow.git_repo_id != request.git_repo_id:
            await _clear_flow_attachment_git_config(db, flow.id)
            attachment_git_metadata_cleared = True

        flow.git_repo_id = request.git_repo_id
        flow.git_path = request.git_path
        flow.git_branch = request.git_branch
        flow.last_synced_sha = None
        flow.last_synced_at = None

        flow.sync_mode = request.sync_mode
    elif flow.git_repo_id is not None:
        # Flow already linked — allow partial field updates
        target_changed = False

        if request.git_path is not None:
            from ..git_repositories import _validate_git_path

            _validate_git_path(request.git_path, required=True)
            if request.git_path != flow.git_path:
                target_changed = True
            flow.git_path = request.git_path
        if "git_branch" in fields_set:
            if request.git_branch != flow.git_branch:
                target_changed = True
            flow.git_branch = request.git_branch
        if request.sync_mode is not None:
            flow.sync_mode = request.sync_mode

        if target_changed:
            flow.last_synced_sha = None
            flow.last_synced_at = None
    else:
        # Flow is not linked and no git_repo_id provided — nothing to update
        raise HTTPException(
            status_code=400,
            detail="Flow is not linked to a Git repository. Provide git_repo_id to link.",
        )

    if request.auto_commit is not None:
        flow.auto_commit = request.auto_commit

    try:
        if flow.git_repo_id and flow.git_path and flow.sync_mode != SyncMode.DETACHED:
            owner_repo_result = await db.execute(
                select(GitRepositoryModel).where(
                    GitRepositoryModel.id == flow.git_repo_id,
                    org_filter(GitRepositoryModel, org),
                )
            )
            owner_repo = owner_repo_result.scalar_one_or_none()
            if not owner_repo or owner_repo.deleted_at is not None:
                raise HTTPException(status_code=404, detail="Git repository not found")
            await _upsert_flow_layout_owner_or_raise(
                db,
                flow_id=flow.id,
                git_repo_id=flow.git_repo_id,
                branch=flow.git_branch or owner_repo.branch,
                git_path=flow.git_path,
            )
        elif flow.sync_mode == SyncMode.DETACHED:
            await _delete_flow_layout_owner_or_raise(db, flow_id=flow.id)

        after_state = entity_to_dict(flow, FLOW_GIT_AUDIT_FIELDS)
        await _emit_flow_git_audit_log(
            db,
            flow,
            principal,
            action=_build_flow_git_audit_action(before_state, after_state),
            before_state=before_state,
            after_state=after_state,
            extra_details=(
                {"attachment_git_metadata_cleared": True}
                if attachment_git_metadata_cleared
                else None
            ),
        )

        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    await db.refresh(flow, attribute_names=["git_repo"])
    resp = FlowDefinition.model_validate(flow)
    resp.git = _build_git_section(flow)
    return resp


@router.post(
    "/{flow_id}/git/detach",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
        404: {"description": "Flow not found", "model": ErrorDetail},
        409: FLOW_LAYOUT_CONFLICT_RESPONSE,
    },
)
async def detach_flow_from_git(
    flow_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """One-way detach a flow from its Git repository."""

    result = await db.execute(
        select(FlowDefinitionModel)
        .where(
            FlowDefinitionModel.id == flow_id,
            org_filter(FlowDefinitionModel, org),
            FlowDefinitionModel.deleted_at.is_(None),
        )
        .with_for_update()
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    if not flow.git_repo_id:
        raise HTTPException(status_code=400, detail="Flow is not linked to Git")

    before_state = entity_to_dict(flow, FLOW_GIT_AUDIT_FIELDS)
    flow.sync_mode = SyncMode.DETACHED
    await _delete_flow_layout_owner_or_raise(db, flow_id=flow.id)
    await _emit_flow_git_audit_log(
        db,
        flow,
        principal,
        action="detach_git",
        before_state=before_state,
        after_state=entity_to_dict(flow, FLOW_GIT_AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(flow, attribute_names=["git_repo"])
    resp = FlowDefinition.model_validate(flow)
    resp.git = _build_git_section(flow)
    return resp


@router.post(
    "/{flow_id}/sync-from-git",
    response_model=FlowSyncFromGitResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Flow not found or not linked to Git", "model": ErrorDetail},
        409: {"description": "Conflict - dirty draft", "model": ErrorDetail},
    },
)
async def sync_flow_from_git_endpoint(
    flow_id: UUID,
    request: FlowSyncFromGitRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowSyncFromGitResponse:
    """Pull sync a single linked flow from Git."""
    if await get_flow_in_org(db, flow_id, org) is None:
        raise HTTPException(status_code=404, detail="Flow not found")

    result = await sync_flow_from_git(
        db,
        flow_id=flow_id,
        conflict_policy=request.conflict_policy,
        force=request.force,
        trigger_source=request.trigger_source,
        requested_by=principal.sub,
        # Saving container host-access options is admin-only; so is pulling
        # them in. Mirrors _ensure_run_container_host_access_authorized.
        allow_host_access=principal.has_role("admin"),
    )
    return FlowSyncFromGitResponse(**result)


@router.post(
    "/{flow_id}/push-to-git",
    response_model=FlowPushToGitResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Flow not found or not linked to Git", "model": ErrorDetail},
        409: {"description": "Conflict - stale remote", "model": ErrorDetail},
    },
)
async def push_flow_to_git_endpoint(
    flow_id: UUID,
    request: FlowPushToGitRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowPushToGitResponse:
    """Push the flow's committed version to its linked Git repository."""
    if await get_flow_in_org(db, flow_id, org) is None:
        raise HTTPException(status_code=404, detail="Flow not found")

    result = await push_flow_to_git(
        db,
        flow_id=flow_id,
        force=request.force,
        requested_by=principal.sub,
    )
    return FlowPushToGitResponse(**result)


@router.get(
    "/{flow_id}/git-sync-history",
    response_model=GitSyncHistoryListResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Flow not found", "model": ErrorDetail},
    },
)
async def get_flow_git_sync_history(
    flow_id: UUID,
    org: CurrentOrg,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> GitSyncHistoryListResponse:
    """Get sync history for a flow."""
    # Verify flow exists in the active org
    flow = await get_flow_in_org(db, flow_id, org)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    from ...models import GitSyncHistory

    result = await db.execute(
        select(GitSyncHistory)
        .where(GitSyncHistory.flow_id == flow_id)
        .order_by(GitSyncHistory.started_at.desc().nulls_last())
        .limit(limit)
    )
    items = [GitSyncHistoryItem.model_validate(row) for row in result.scalars().all()]
    return GitSyncHistoryListResponse(items=items)
