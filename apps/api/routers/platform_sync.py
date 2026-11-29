# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform Sync routes.

The router owns HTTP request/response shaping for profile CRUD, the export
trigger and run reads. A profile only exports: Git never applies configuration
back to the platform. The engine under ``services.sync.platform.engine`` owns
the business logic.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    PlatformSyncOperation,
    PlatformSyncTriggerSource,
)

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..models import (
    GitRepository,
    PlatformSyncProfile,
    PlatformSyncRun,
    User,
)
from ..schemas import AUTH_ERROR_RESPONSES
from ..schemas_platform_sync import (
    PlatformSyncExportRequest,
    PlatformSyncOperationResponse,
    PlatformSyncProfileCreate,
    PlatformSyncProfileListItem,
    PlatformSyncProfileRead,
    PlatformSyncProfileUpdate,
    PlatformSyncRunListItem,
    PlatformSyncRunRead,
)
from ..services.sync._shared.errors import LayoutPathError
from ..services.sync._shared.layout_ownership import (
    LayoutOverlapConflictError,
    LayoutOwnershipBusyError,
    delete_platform_profile_owner,
    upsert_platform_profile_owner,
)
from ..services.sync.platform.engine.export import export_profile
from ..services.sync.platform.errors import PlatformSyncError

router = APIRouter(prefix="/platform-sync", tags=["platform-sync"])
logger = logging.getLogger(__name__)


PLATFORM_SYNC_PROFILE_AUDIT_FIELDS = [
    "id",
    "name",
    "description",
    "git_repo_id",
    "branch",
    "base_path",
    "enabled",
    "schedule_enabled",
    "schedule_interval_seconds",
    "included_families",
    "excluded_families",
    "deleted_at",
    "deleted_by",
]


async def _audit_profile(
    db: AsyncSession,
    profile: PlatformSyncProfile,
    principal: CurrentPrincipal,
    *,
    event_type: str,
    action: AuditAction,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    """Record a profile lifecycle change against the profile."""
    await emit_audit_log(
        db,
        event_type,
        action,
        AuditOutcome.SUCCESS,
        AuditResourceType.PLATFORM_SYNC_PROFILE,
        before_state=before,
        after_state=after,
        entity=profile,
        actor=principal,
    )


async def _require_active_profile(db: AsyncSession, profile_id: UUID) -> PlatformSyncProfile:
    profile = await db.get(PlatformSyncProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Platform sync profile not found")
    return profile


async def _require_visible_profile(db: AsyncSession, profile_id: UUID) -> PlatformSyncProfile:
    """Load a profile for a read-only history endpoint, soft-deleted included.

    Retiring a profile must not take its run records with it: those rows are the
    record of what this profile did, and they outlive it. Everything that acts on a profile uses
    :func:`_require_active_profile` and stays strict.

    A SELECT rather than ``db.get`` so the session scoping guard runs even when
    the row is already in the identity map.
    """
    profile = (
        await db.execute(select(PlatformSyncProfile).where(PlatformSyncProfile.id == profile_id))
    ).scalar_one_or_none()
    if profile is None:
        raise HTTPException(status_code=404, detail="Platform sync profile not found")
    return profile


async def _profile_visible_to_active_org(db: AsyncSession, profile_id: UUID) -> bool:
    """Is the owning profile in scope for the active org?

    Deliberately a SELECT rather than ``db.get``: a primary-key get that hits
    the identity map returns the row without querying, so the session scoping
    guard never runs. Soft-deleted profiles still count as visible — this is
    the tenant boundary, not a lifecycle check.
    """
    result = await db.execute(
        select(PlatformSyncProfile.id).where(PlatformSyncProfile.id == profile_id)
    )
    return result.scalar_one_or_none() is not None


async def _get_run_in_org(db: AsyncSession, run_id: UUID) -> PlatformSyncRun:
    """Load a sync run by id, constrained to the active org through its profile.

    ``platform_sync_runs`` is ORG_SCOPED_DERIVED — no org_id column — so the
    session guard has nothing to filter on and a bare by-id load would return
    any org's row. The owning profile is org-scoped, so resolving it restores
    the boundary. Both failure modes answer alike, so the id cannot be probed.
    """
    run = (
        await db.execute(select(PlatformSyncRun).where(PlatformSyncRun.id == run_id))
    ).scalar_one_or_none()
    if run is None or not await _profile_visible_to_active_org(db, run.profile_id):
        raise HTTPException(status_code=404, detail="Platform sync run not found")
    return run


async def _resolve_principal_user_id_optional(
    db: AsyncSession, principal: CurrentPrincipal
) -> UUID | None:
    """Resolve the authenticated principal to a User row for the run's actor field.

    This is not route authorization; RBAC remains centralized in
    auth/actions.yaml + auth/routes.yaml and enforced by RBACMiddleware.
    A service principal with no local user row records no actor id.
    """
    principal_uuid: UUID | None = None
    try:
        principal_uuid = UUID(principal.sub)
    except ValueError:
        principal_uuid = None

    if principal_uuid is not None:
        user_by_id = await db.get(User, principal_uuid)
        if user_by_id is not None:
            return user_by_id.id

    result = await db.execute(select(User.id).where(User.sub == principal.sub))
    return result.scalar_one_or_none()


def _normalize_families(values: list) -> list[str]:
    normalized: list[str] = []
    for value in values:
        if hasattr(value, "value"):
            normalized.append(value.value)
        else:
            normalized.append(str(value))
    return normalized


def _profile_to_read(profile: PlatformSyncProfile) -> PlatformSyncProfileRead:
    return PlatformSyncProfileRead.model_validate(profile)


def _profile_to_list_item(profile: PlatformSyncProfile) -> PlatformSyncProfileListItem:
    return PlatformSyncProfileListItem.model_validate(profile)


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


async def _upsert_profile_layout_owner_or_raise(
    db: AsyncSession,
    profile: PlatformSyncProfile,
) -> None:
    try:
        await upsert_platform_profile_owner(
            db,
            profile_id=profile.id,
            git_repo_id=profile.git_repo_id,
            branch=profile.branch,
            base_path=profile.base_path,
        )
    except LayoutOverlapConflictError as exc:
        raise _layout_overlap_http_exception(exc) from exc
    except LayoutOwnershipBusyError as exc:
        raise _layout_busy_http_exception(exc) from exc
    except LayoutPathError as exc:
        raise _layout_path_http_exception(exc) from exc


def _run_to_read(run: PlatformSyncRun) -> PlatformSyncRunRead:
    return PlatformSyncRunRead.model_validate(run)


def _run_to_list_item(run: PlatformSyncRun) -> PlatformSyncRunListItem:
    return PlatformSyncRunListItem.model_validate(run)


@router.get(
    "/profiles", response_model=list[PlatformSyncProfileListItem], responses=AUTH_ERROR_RESPONSES
)
async def list_platform_sync_profiles(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    include_deleted: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> list[PlatformSyncProfileListItem]:
    """List Platform Sync profiles, optionally including soft-deleted rows."""
    query = select(PlatformSyncProfile).order_by(PlatformSyncProfile.created_at.desc())
    if not include_deleted:
        query = query.where(PlatformSyncProfile.deleted_at.is_(None))
    result = await db.execute(query.limit(limit).offset(offset))
    rows = result.scalars().all()
    return [_profile_to_list_item(row) for row in rows]


@router.post(
    "/profiles",
    response_model=PlatformSyncProfileRead,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_platform_sync_profile(
    request: PlatformSyncProfileCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformSyncProfileRead:
    """Create a Platform Sync profile and register its layout ownership row."""
    # Validate linked git repository exists and is active.
    git_repo = await db.get(GitRepository, request.git_repo_id)
    if git_repo is None or git_repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    # Case-insensitive duplicate check for active profiles.
    existing = await db.execute(
        select(PlatformSyncProfile).where(
            func.lower(PlatformSyncProfile.name) == request.name.lower(),
            PlatformSyncProfile.deleted_at.is_(None),
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Platform sync profile name already exists")

    # Check (repo, branch, base_path) uniqueness — DB has a partial unique index on this triple.
    path_conflict = await db.execute(
        select(PlatformSyncProfile).where(
            PlatformSyncProfile.git_repo_id == request.git_repo_id,
            PlatformSyncProfile.branch == request.branch,
            PlatformSyncProfile.base_path == request.base_path,
            PlatformSyncProfile.deleted_at.is_(None),
        )
    )
    if path_conflict.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=409,
            detail="A profile already uses this repository, branch, and base path combination",
        )

    profile = PlatformSyncProfile(
        id=uuid4(),
        name=request.name,
        description=request.description,
        git_repo_id=request.git_repo_id,
        branch=request.branch,
        base_path=request.base_path,
        enabled=request.enabled,
        schedule_enabled=request.schedule_enabled,
        schedule_interval_seconds=request.schedule_interval_seconds,
        included_families=_normalize_families(request.included_families),
        excluded_families=_normalize_families(request.excluded_families),
        created_by=principal.sub,
        updated_by=principal.sub,
    )
    db.add(profile)

    try:
        await _upsert_profile_layout_owner_or_raise(db, profile)
        await _audit_profile(
            db,
            profile,
            principal,
            event_type="entity.created",
            action=AuditAction.CREATE,
            after=entity_to_dict(profile, PLATFORM_SYNC_PROFILE_AUDIT_FIELDS),
        )
        await db.commit()
        await db.refresh(profile)
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError as exc:
        await db.rollback()
        detail = "Platform sync profile name already exists"
        if "repo_branch_path" in str(
            exc.orig
        ) or "ix_platform_sync_profiles_repo_branch_path" in str(exc.orig):
            detail = "A profile already uses this repository, branch, and base path combination"
        raise HTTPException(status_code=409, detail=detail) from exc

    return _profile_to_read(profile)


@router.get(
    "/profiles/{profile_id}", response_model=PlatformSyncProfileRead, responses=AUTH_ERROR_RESPONSES
)
async def get_platform_sync_profile(
    profile_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> PlatformSyncProfileRead:
    """Return one active Platform Sync profile by id."""
    profile = await db.get(PlatformSyncProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Platform sync profile not found")
    return _profile_to_read(profile)


@router.patch(
    "/profiles/{profile_id}",
    response_model=PlatformSyncProfileRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_platform_sync_profile(
    profile_id: UUID,
    request: PlatformSyncProfileUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformSyncProfileRead:
    """Update a Platform Sync profile and revalidate layout ownership."""
    profile = await db.get(PlatformSyncProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Platform sync profile not found")
    before_state = entity_to_dict(profile, PLATFORM_SYNC_PROFILE_AUDIT_FIELDS)

    update_data = request.model_dump(exclude_unset=True)

    if "git_repo_id" in update_data:
        git_repo = await db.get(GitRepository, update_data["git_repo_id"])
        if git_repo is None or git_repo.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Git repository not found")

    if "name" in update_data and update_data["name"].lower() != profile.name.lower():
        existing = await db.execute(
            select(PlatformSyncProfile).where(
                func.lower(PlatformSyncProfile.name) == update_data["name"].lower(),
                PlatformSyncProfile.id != profile.id,
                PlatformSyncProfile.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="Platform sync profile name already exists")

    new_git_repo_id = update_data.get("git_repo_id", profile.git_repo_id)
    new_branch = update_data.get("branch", profile.branch)
    new_base_path = update_data.get("base_path", profile.base_path)
    if (new_git_repo_id, new_branch, new_base_path) != (
        profile.git_repo_id,
        profile.branch,
        profile.base_path,
    ):
        path_conflict = await db.execute(
            select(PlatformSyncProfile).where(
                PlatformSyncProfile.git_repo_id == new_git_repo_id,
                PlatformSyncProfile.branch == new_branch,
                PlatformSyncProfile.base_path == new_base_path,
                PlatformSyncProfile.id != profile.id,
                PlatformSyncProfile.deleted_at.is_(None),
            )
        )
        if path_conflict.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=409,
                detail="A profile already uses this repository, branch, and base path combination",
            )

    # Validate final semantics by reusing create schema with merged payload.
    merged_payload = {
        "name": update_data.get("name", profile.name),
        "description": update_data.get("description", profile.description),
        "git_repo_id": update_data.get("git_repo_id", profile.git_repo_id),
        "branch": update_data.get("branch", profile.branch),
        "base_path": update_data.get("base_path", profile.base_path),
        "enabled": update_data.get("enabled", profile.enabled),
        "schedule_enabled": update_data.get("schedule_enabled", profile.schedule_enabled),
        "schedule_interval_seconds": update_data.get(
            "schedule_interval_seconds", profile.schedule_interval_seconds
        ),
        "included_families": update_data.get("included_families", profile.included_families),
        "excluded_families": update_data.get("excluded_families", profile.excluded_families),
    }
    validated = PlatformSyncProfileCreate.model_validate(merged_payload)

    profile.name = validated.name
    profile.description = validated.description
    profile.git_repo_id = validated.git_repo_id
    profile.branch = validated.branch
    profile.base_path = validated.base_path
    profile.enabled = validated.enabled
    profile.schedule_enabled = validated.schedule_enabled
    profile.schedule_interval_seconds = validated.schedule_interval_seconds
    profile.included_families = _normalize_families(validated.included_families)
    profile.excluded_families = _normalize_families(validated.excluded_families)
    profile.updated_by = principal.sub

    try:
        await _upsert_profile_layout_owner_or_raise(db, profile)
        await _audit_profile(
            db,
            profile,
            principal,
            event_type="entity.updated",
            action=AuditAction.UPDATE,
            before=before_state,
            after=entity_to_dict(profile, PLATFORM_SYNC_PROFILE_AUDIT_FIELDS),
        )
        await db.commit()
        await db.refresh(profile)
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError as exc:
        await db.rollback()
        detail = "Platform sync profile name already exists"
        if "repo_branch_path" in str(
            exc.orig
        ) or "ix_platform_sync_profiles_repo_branch_path" in str(exc.orig):
            detail = "A profile already uses this repository, branch, and base path combination"
        raise HTTPException(status_code=409, detail=detail) from exc

    return _profile_to_read(profile)


@router.delete("/profiles/{profile_id}", status_code=204, responses=AUTH_ERROR_RESPONSES)
async def delete_platform_sync_profile(
    profile_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a Platform Sync profile and remove its layout ownership row."""
    profile = await db.get(PlatformSyncProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Platform sync profile not found")
    before_state = entity_to_dict(profile, PLATFORM_SYNC_PROFILE_AUDIT_FIELDS)

    profile.deleted_at = datetime.now(UTC)
    profile.deleted_by = principal.sub
    profile.updated_by = principal.sub
    await delete_platform_profile_owner(db, profile_id=profile.id)
    await _audit_profile(
        db,
        profile,
        principal,
        event_type="entity.deleted",
        action=AuditAction.SOFT_DELETE,
        before=before_state,
        after=entity_to_dict(profile, PLATFORM_SYNC_PROFILE_AUDIT_FIELDS),
    )
    await db.commit()


@router.get(
    "/profiles/{profile_id}/runs",
    response_model=list[PlatformSyncRunListItem],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_platform_sync_profile_runs(
    profile_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[PlatformSyncRunListItem]:
    """List recent run records for one Platform Sync profile.

    Soft-deleted profiles keep their run history and are listed here too.
    """
    await _require_visible_profile(db, profile_id)

    result = await db.execute(
        select(PlatformSyncRun)
        .where(PlatformSyncRun.profile_id == profile_id)
        .order_by(PlatformSyncRun.started_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = result.scalars().all()
    return [_run_to_list_item(row) for row in rows]


@router.get("/runs/{run_id}", response_model=PlatformSyncRunRead, responses=AUTH_ERROR_RESPONSES)
async def get_platform_sync_run(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> PlatformSyncRunRead:
    """Return one Platform Sync run by id."""
    run = await _get_run_in_org(db, run_id)
    return _run_to_read(run)


@router.post(
    "/profiles/{profile_id}/export",
    response_model=PlatformSyncOperationResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def trigger_platform_sync_export(
    profile_id: UUID,
    _principal: CurrentPrincipal,
    _request: PlatformSyncExportRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> PlatformSyncOperationResponse:
    """Run an immediate export from platform state into the profile's Git layout."""
    profile = await _require_active_profile(db, profile_id)
    actor_user_id = await _resolve_principal_user_id_optional(db, _principal)
    actor_sub, actor_username = get_actor_info(_principal)

    try:
        result = await export_profile(
            db,
            profile_id=profile.id,
            trigger_source=PlatformSyncTriggerSource.MANUAL,
            actor_user_id=actor_user_id,
            requested_by=actor_sub,
            actor_sub=actor_sub,
            actor_username=actor_username,
        )
    except PlatformSyncError as exc:
        raise exc.to_http_exception() from exc

    return PlatformSyncOperationResponse(
        accepted=True,
        profile_id=profile.id,
        operation=PlatformSyncOperation.EXPORT,
        queued_run_id=result.run_id,
        message=result.message,
    )
