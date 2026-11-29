# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Organization and membership management endpoints (multi-tenancy).

Authorization model (fully centralized in ``RBACMiddleware``):
- Org lifecycle (create/update/delete) is platform-admin only (``admin``
  policy of its action in ``auth/actions.yaml``).
- Org detail and member/IdP-mapping routes use the target-org policies
  (``org_member`` / ``org_admin``): the middleware authorizes against the
  organization named by the ``{org_ref}`` path parameter — platform admins
  always pass; otherwise the caller's membership in the *target* org decides,
  which gives org admins self-service member management without realm roles.
  Handlers therefore carry no inline access checks.

Every mutation emits an audit log entry and invalidates the in-process
org/membership caches used by the middleware's org resolution.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.core.settings import get_settings

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal, invalidate_org_caches, is_platform_admin
from ..db import get_db
from ..models import (
    Organization,
    OrgIdpMapping,
    OrgMembership,
    RegistryCredential,
    SshHostKey,
    SshHostKeyExemption,
    SshHostKeyRefusal,
    TrustedCa,
    User,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ErrorDetail,
    OrgAddableUserItem,
    OrgAddableUsersResponse,
    OrganizationCreateRequest,
    OrganizationDeleteResponse,
    OrganizationItem,
    OrganizationListResponse,
    OrganizationUpdateRequest,
    OrgIdpMappingCreateRequest,
    OrgIdpMappingItem,
    OrgIdpMappingListResponse,
    OrgIdpMappingUpdateRequest,
    OrgMemberAddRequest,
    OrgMemberItem,
    OrgMemberListResponse,
    OrgMemberRemoveResponse,
    OrgMemberUpdateRequest,
    OrgRole,
)

MemberSource = Literal["manual", "idp"]

# Endpoints that surface a 409 (duplicate slug/value, already-a-member,
# last-admin guard, ON DELETE RESTRICT) declare it so the generated contract
# carries the error shape. Merge into AUTH_ERROR_RESPONSES per endpoint.
CONFLICT_RESPONSE: dict = {409: {"description": "Conflict", "model": ErrorDetail}}
AUTH_OR_CONFLICT_RESPONSES = {**AUTH_ERROR_RESPONSES, **CONFLICT_RESPONSE}

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/orgs", tags=["orgs"])

ORG_AUDIT_FIELDS = ["slug", "name", "description", "is_active", "is_shared"]


# ============================================================
# Helpers
# ============================================================


async def _get_org_or_404(db: AsyncSession, org_ref: str) -> Organization:
    """Resolve an org by UUID or slug; 404 when missing."""
    stmt = select(Organization)
    try:
        stmt = stmt.where(Organization.id == UUID(org_ref))
    except ValueError:
        stmt = stmt.where(Organization.slug == org_ref)
    result = await db.execute(stmt)
    org = result.scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")
    return org


async def _member_counts(db: AsyncSession, org_ids: list[UUID]) -> dict[UUID, int]:
    if not org_ids:
        return {}
    result = await db.execute(
        select(OrgMembership.org_id, func.count(OrgMembership.id))
        .where(OrgMembership.org_id.in_(org_ids))
        .group_by(OrgMembership.org_id)
    )
    return {org_id: count for org_id, count in result.all()}


def _to_item(org: Organization, member_count: int | None = None) -> OrganizationItem:
    return OrganizationItem(
        id=org.id,
        slug=org.slug,
        name=org.name,
        description=org.description,
        is_active=org.is_active,
        is_shared=org.is_shared,
        created_at=org.created_at,
        updated_at=org.updated_at,
        member_count=member_count,
    )


async def _require_shared_designation_free(db: AsyncSession, *, exclude_id: UUID | None) -> None:
    """409 when another org already carries the is_shared flag.

    The partial unique index is the real guard against concurrent writes;
    this pre-check turns the common case into a friendly error. Explicitly
    re-designating requires clearing the current shared org first — an
    intentional two-step so nobody flips sharing between tenants by
    accident.
    """
    stmt = select(Organization.slug).where(Organization.is_shared.is_(True))
    if exclude_id is not None:
        stmt = stmt.where(Organization.id != exclude_id)
    current = await db.scalar(stmt)
    if current is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Organization '{current}' is already designated shared; "
            "clear its shared flag first",
        )


async def _count_org_admins(db: AsyncSession, org_id: UUID) -> int:
    result = await db.execute(
        select(func.count(OrgMembership.id)).where(
            OrgMembership.org_id == org_id, OrgMembership.role == "admin"
        )
    )
    return int(result.scalar_one())


async def _lock_org_admins(db: AsyncSession, org_id: UUID) -> None:
    """Row-lock the org's admin memberships to serialize the last-admin guard.

    Two concurrent demotions/removals of *different* admins would otherwise
    each read ``count == 2`` and both proceed, leaving the org with zero
    admins. Locking every current admin row forces the second transaction to
    wait and re-observe the reduced count. (No-op on SQLite in tests, where
    concurrency isn't exercised.)
    """
    await db.execute(
        select(OrgMembership.id)
        .where(OrgMembership.org_id == org_id, OrgMembership.role == "admin")
        .with_for_update()
    )


# ============================================================
# Organization lifecycle
# ============================================================


@router.get("", response_model=OrganizationListResponse, responses=AUTH_ERROR_RESPONSES)
async def list_organizations(
    principal: CurrentPrincipal,
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
) -> OrganizationListResponse:
    """List organizations.

    Platform admins see every organization; other callers see only the
    organizations they *administer* (an ``admin`` membership). This is the
    tenant-management view — being a mere member (editor/operator/auditor/viewer) of
    an org does not surface it here, so an admin-of-A / viewer-of-B user sees
    only A. Members still reach any org they belong to via the org switcher
    (which is sourced from ``/auth/me``, not this endpoint).
    """
    stmt = select(Organization).order_by(Organization.name)
    if not include_inactive:
        stmt = stmt.where(Organization.is_active.is_(True))
    if not is_platform_admin(principal):
        stmt = (
            stmt.join(OrgMembership, OrgMembership.org_id == Organization.id)
            .join(User, User.id == OrgMembership.user_id)
            .where(User.sub == principal.sub, OrgMembership.role == "admin")
        )
    result = await db.execute(stmt)
    orgs = list(result.scalars().all())
    counts = await _member_counts(db, [o.id for o in orgs])
    return OrganizationListResponse(
        items=[_to_item(o, counts.get(o.id, 0)) for o in orgs],
        total=len(orgs),
    )


@router.post(
    "",
    response_model=OrganizationItem,
    status_code=status.HTTP_201_CREATED,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def create_organization(
    body: OrganizationCreateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrganizationItem:
    """Create an organization (platform admin only). The slug is immutable."""
    existing = await db.scalar(
        select(func.count()).select_from(Organization).where(Organization.slug == body.slug)
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Organization slug '{body.slug}' already exists",
        )
    if body.is_shared:
        await _require_shared_designation_free(db, exclude_id=None)

    org = Organization(
        id=uuid4(),
        slug=body.slug,
        name=body.name,
        description=body.description,
        is_active=True,
        is_shared=body.is_shared,
    )
    db.add(org)
    # The pre-checks above race concurrent creates; the unique constraints
    # (slug, single shared org) are the real guard — surface as 409, not 500.
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Organization slug '{body.slug}' already exists or another "
            "organization is already designated shared",
        ) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.created",
        action="create",
        outcome="success",
        resource_type="organization",
        resource_id=str(org.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(org, ORG_AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(org)
    invalidate_org_caches()
    # Snapshot the response now: the best-effort provisioning below may roll
    # back, which expires the ORM instance — a lazy refresh in _to_item would
    # then turn an org that WAS created into a 500.
    item = _to_item(org, member_count=0)

    # Make the shared object store immediately usable from the new org by
    # provisioning its internal file repository (isolated by an org-scoped key
    # prefix), mirroring how the shared secret backend serves every org. Best
    # effort in a separate transaction: a storage hiccup must not fail — or
    # roll back — the organization that was just created.
    if get_settings().s3_internal_enabled:
        from .repositories import provision_org_file_repository

        try:
            _, created = await provision_org_file_repository(db, org.id, org.slug)
            if created:
                await db.commit()
        except Exception:
            await db.rollback()
            logger.warning(
                "Could not auto-provision file repository for new organization",
                extra={"action": "create_organization", "org_id": str(org.id)},
                exc_info=True,
            )

    return item


@router.get("/{org_ref}", response_model=OrganizationItem, responses=AUTH_ERROR_RESPONSES)
async def get_organization(
    org_ref: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrganizationItem:
    """Get one organization (members and platform admins only)."""
    org = await _get_org_or_404(db, org_ref)
    counts = await _member_counts(db, [org.id])
    return _to_item(org, counts.get(org.id, 0))


@router.patch("/{org_ref}", response_model=OrganizationItem, responses=AUTH_ERROR_RESPONSES)
async def update_organization(
    org_ref: str,
    body: OrganizationUpdateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrganizationItem:
    """Update an organization's name/description/active/shared flags (platform admin only).

    The slug is immutable (secret folders embed it) — requests carrying
    a ``slug`` field are rejected by schema validation.
    """
    org = await _get_org_or_404(db, org_ref)
    before = entity_to_dict(org, ORG_AUDIT_FIELDS)

    if body.name is not None:
        org.name = body.name
    if body.description is not None:
        org.description = body.description
    if body.is_active is not None:
        org.is_active = body.is_active
    if body.is_shared is not None:
        if body.is_shared:
            await _require_shared_designation_free(db, exclude_id=org.id)
        org.is_shared = body.is_shared
    try:
        await db.flush()
    except IntegrityError as exc:
        # Concurrent designation raced the pre-check; the partial unique
        # index on is_shared is the source of truth.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another organization is already designated shared",
        ) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.updated",
        action="update",
        outcome="success",
        resource_type="organization",
        resource_id=str(org.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before,
        after_state=entity_to_dict(org, ORG_AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(org)
    invalidate_org_caches()
    counts = await _member_counts(db, [org.id])
    return _to_item(org, counts.get(org.id, 0))


@router.delete(
    "/{org_ref}",
    response_model=OrganizationDeleteResponse,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def delete_organization(
    org_ref: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete an organization (platform admin only).

    Only deactivated, resource-free organizations can be deleted; org-scoped
    resources reference organizations with ON DELETE RESTRICT, so deletion of
    a non-empty org fails with 409. Prefer deactivation (is_active=false).
    """
    org = await _get_org_or_404(db, org_ref)
    if org.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deactivate the organization before deleting it",
        )

    before = entity_to_dict(org, ORG_AUDIT_FIELDS)

    # Drop the auto-provisioned (empty) internal file repository so it doesn't
    # make an otherwise resource-free org permanently undeletable; a repo that
    # still holds files is left in place and the RESTRICT guard below 409s.
    from .repositories import delete_empty_internal_file_repository

    await delete_empty_internal_file_repository(db, org.id)

    # Registry credentials hold only secret references and nothing links to
    # them, so they go with the organization instead of blocking its deletion
    # through the RESTRICT foreign key.
    await db.execute(delete(RegistryCredential).where(RegistryCredential.org_id == org.id))
    # Trusted SSH host keys are the organization's own verification state:
    # nothing else refers to them either, nor to its refused keys and exempt
    # hosts.
    await db.execute(delete(SshHostKey).where(SshHostKey.org_id == org.id))
    await db.execute(delete(SshHostKeyRefusal).where(SshHostKeyRefusal.org_id == org.id))
    await db.execute(delete(SshHostKeyExemption).where(SshHostKeyExemption.org_id == org.id))
    # Its trusted CAs are its own TLS trust: nothing refers to them.
    await db.execute(delete(TrustedCa).where(TrustedCa.org_id == org.id))

    await db.delete(org)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Organization still owns resources and cannot be deleted",
        ) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.deleted",
        action="delete",
        outcome="success",
        resource_type="organization",
        resource_id=str(org.id),
        # The org row is hard-deleted just above; the journal has no FK to it
        # (migration 048), so its history keeps naming the org that was removed.
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before,
    )
    await db.commit()
    invalidate_org_caches()
    return {"status": "deleted", "id": str(org.id)}


# ============================================================
# Membership management
# ============================================================


@router.get(
    "/{org_ref}/members", response_model=OrgMemberListResponse, responses=AUTH_ERROR_RESPONSES
)
async def list_org_members(
    org_ref: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgMemberListResponse:
    """List members of an organization (members and platform admins only)."""
    org = await _get_org_or_404(db, org_ref)

    result = await db.execute(
        select(OrgMembership, User)
        .join(User, User.id == OrgMembership.user_id)
        .where(OrgMembership.org_id == org.id)
        .order_by(User.username)
    )
    items = [
        OrgMemberItem(
            user_id=user.id,
            sub=user.sub,
            username=user.username,
            email=user.email,
            role=cast("OrgRole", membership.role),
            source=cast(MemberSource, membership.source),
            created_at=membership.created_at,
        )
        for membership, user in result.all()
    ]
    return OrgMemberListResponse(items=items, total=len(items))


@router.get(
    "/{org_ref}/addable-users",
    response_model=OrgAddableUsersResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_addable_users(
    org_ref: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    q: str | None = None,
    limit: int = 50,
) -> OrgAddableUsersResponse:
    """List active users who are not yet members of this organization.

    Powers the "add member" picker so an admin can grant an existing (already
    logged-in) user membership without typing their identifier. Users who have
    never logged in do not appear — add those by Keycloak subject to
    pre-provision. Org admin or platform admin only.
    """
    org = await _get_org_or_404(db, org_ref)

    member_ids = select(OrgMembership.user_id).where(OrgMembership.org_id == org.id)
    stmt = select(User).where(User.is_active.is_(True), User.id.not_in(member_ids))
    if not is_platform_admin(principal):
        # A non-platform admin must not enumerate the whole deployment's user
        # directory (username/email/sub of unrelated tenants). Restrict the
        # picker to users who already share at least one organization with the
        # caller; platform admins legitimately manage every org and keep the
        # full directory.
        caller = aliased(User)
        caller_org_ids = (
            select(OrgMembership.org_id)
            .join(caller, caller.id == OrgMembership.user_id)
            .where(caller.sub == principal.sub)
        )
        co_member_ids = select(OrgMembership.user_id).where(
            OrgMembership.org_id.in_(caller_org_ids)
        )
        stmt = stmt.where(User.id.in_(co_member_ids))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(User.username.ilike(like), User.email.ilike(like)))
    stmt = stmt.order_by(User.username).limit(max(1, min(limit, 200)))

    users = (await db.execute(stmt)).scalars().all()
    items = [
        OrgAddableUserItem(user_id=u.id, sub=u.sub, username=u.username, email=u.email)
        for u in users
    ]
    return OrgAddableUsersResponse(items=items, total=len(items))


async def _resolve_target_user(db: AsyncSession, body: OrgMemberAddRequest) -> User:
    """Find the user referenced by the add-member request.

    Adding by ``sub`` pre-provisions a local user row when the user has not
    logged in yet (the profile fills in on their first login).
    """
    if body.user_id is not None:
        user = await db.get(User, body.user_id)
        if user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        return user

    if body.sub is not None:
        result = await db.execute(select(User).where(User.sub == body.sub))
        user = result.scalar_one_or_none()
        if user is None:
            user = User(sub=body.sub, username=body.sub, is_active=True)
            db.add(user)
            await db.flush()
        return user

    if body.username is not None:
        result = await db.execute(select(User).where(User.username == body.username))
        users = list(result.scalars().all())
    else:
        result = await db.execute(select(User).where(User.email == body.email))
        users = list(result.scalars().all())

    if not users:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found. Users are provisioned on first login; "
            "use 'sub' to pre-provision before that.",
        )
    if len(users) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Multiple users match; identify the user by user_id or sub",
        )
    return users[0]


@router.post(
    "/{org_ref}/members",
    response_model=OrgMemberItem,
    status_code=status.HTTP_201_CREATED,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def add_org_member(
    org_ref: str,
    body: OrgMemberAddRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgMemberItem:
    """Add a member to an organization (org admin or platform admin)."""
    org = await _get_org_or_404(db, org_ref)

    user = await _resolve_target_user(db, body)

    existing = await db.scalar(
        select(func.count())
        .select_from(OrgMembership)
        .where(OrgMembership.user_id == user.id, OrgMembership.org_id == org.id)
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of this organization",
        )

    membership = OrgMembership(user_id=user.id, org_id=org.id, role=body.role)
    db.add(membership)
    # Same as create: the (user_id, org_id) unique constraint is the real
    # guard against a concurrent double-add — turn it into 409, not 500.
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of this organization",
        ) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.member_added",
        action="create",
        outcome="success",
        resource_type="org_membership",
        resource_id=str(membership.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "org_id": str(org.id),
            "org_slug": org.slug,
            "user_id": str(user.id),
            "user_sub": user.sub,
            "role": body.role,
        },
    )
    await db.commit()
    await db.refresh(membership)
    invalidate_org_caches()
    return OrgMemberItem(
        user_id=user.id,
        sub=user.sub,
        username=user.username,
        email=user.email,
        role=cast("OrgRole", membership.role),
        source=cast(MemberSource, membership.source),
        created_at=membership.created_at,
    )


@router.patch(
    "/{org_ref}/members/{user_id}",
    response_model=OrgMemberItem,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def update_org_member(
    org_ref: str,
    user_id: UUID,
    body: OrgMemberUpdateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgMemberItem:
    """Change a member's role (org admin or platform admin).

    Refuses to demote the last org admin so the org cannot lock itself out.
    """
    org = await _get_org_or_404(db, org_ref)

    result = await db.execute(
        select(OrgMembership, User)
        .join(User, User.id == OrgMembership.user_id)
        .where(OrgMembership.org_id == org.id, OrgMembership.user_id == user_id)
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Membership not found")
    membership, user = row

    if membership.role == "admin" and body.role != "admin":
        await _lock_org_admins(db, org.id)
        if await _count_org_admins(db, org.id) <= 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot demote the last organization admin",
            )

    before_role = membership.role
    membership.role = body.role
    await db.flush()

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.member_role_changed",
        action="update",
        outcome="success",
        resource_type="org_membership",
        resource_id=str(membership.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"role": before_role},
        after_state={"role": body.role, "org_slug": org.slug, "user_sub": user.sub},
    )
    await db.commit()
    invalidate_org_caches()
    return OrgMemberItem(
        user_id=user.id,
        sub=user.sub,
        username=user.username,
        email=user.email,
        role=cast("OrgRole", membership.role),
        source=cast(MemberSource, membership.source),
        created_at=membership.created_at,
    )


@router.delete(
    "/{org_ref}/members/{user_id}",
    response_model=OrgMemberRemoveResponse,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def remove_org_member(
    org_ref: str,
    user_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Remove a member from an organization (org admin or platform admin).

    Refuses to remove the last org admin so the org cannot lock itself out.
    """
    org = await _get_org_or_404(db, org_ref)

    result = await db.execute(
        select(OrgMembership, User)
        .join(User, User.id == OrgMembership.user_id)
        .where(OrgMembership.org_id == org.id, OrgMembership.user_id == user_id)
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Membership not found")
    membership, user = row

    if membership.role == "admin":
        await _lock_org_admins(db, org.id)
        if await _count_org_admins(db, org.id) <= 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot remove the last organization admin",
            )

    await db.delete(membership)
    await db.flush()

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.member_removed",
        action="delete",
        outcome="success",
        resource_type="org_membership",
        resource_id=str(membership.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"org_slug": org.slug, "user_sub": user.sub, "role": membership.role},
    )
    await db.commit()
    invalidate_org_caches()
    return {"status": "removed", "org_id": str(org.id), "user_id": str(user_id)}


# ============================================================
# IdP group-claim -> org role mappings
# ============================================================


def _to_mapping_item(m: OrgIdpMapping) -> OrgIdpMappingItem:
    return OrgIdpMappingItem(
        id=m.id,
        org_id=m.org_id,
        claim=m.claim,
        value=m.value,
        role=cast(OrgRole, m.role),
        is_active=m.is_active,
        created_at=m.created_at,
        updated_at=m.updated_at,
    )


@router.get(
    "/{org_ref}/idp-mappings",
    response_model=OrgIdpMappingListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_idp_mappings(
    org_ref: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgIdpMappingListResponse:
    """List the IdP group-claim -> role mappings for an organization.

    Org admin or platform admin. Mappings are applied on login when
    ``HEGEMONY_ORG_IDP_SYNC`` is enabled.
    """
    org = await _get_org_or_404(db, org_ref)
    result = await db.execute(
        select(OrgIdpMapping)
        .where(OrgIdpMapping.org_id == org.id)
        .order_by(OrgIdpMapping.claim, OrgIdpMapping.value)
    )
    items = [_to_mapping_item(m) for m in result.scalars().all()]
    return OrgIdpMappingListResponse(items=items, total=len(items))


@router.post(
    "/{org_ref}/idp-mappings",
    response_model=OrgIdpMappingItem,
    status_code=status.HTTP_201_CREATED,
    responses=AUTH_OR_CONFLICT_RESPONSES,
)
async def create_idp_mapping(
    org_ref: str,
    body: OrgIdpMappingCreateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgIdpMappingItem:
    """Create an IdP group-claim -> role mapping for an organization."""
    org = await _get_org_or_404(db, org_ref)

    # Reconciliation only reads the configured group claim; a mapping for any
    # other claim would be stored but never grant membership. Reject it so the
    # admin isn't left with a silently dead rule.
    configured_claim = get_settings().org_idp_group_claim
    if body.claim != configured_claim:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Mappings must use the configured IdP group claim "
                f"'{configured_claim}' (HEGEMONY_ORG_IDP_GROUP_CLAIM); "
                f"got '{body.claim}'"
            ),
        )

    mapping = OrgIdpMapping(
        id=uuid4(),
        org_id=org.id,
        claim=body.claim,
        value=body.value,
        role=body.role,
        is_active=body.is_active,
    )
    db.add(mapping)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A mapping for claim '{body.claim}' value '{body.value}' already exists",
        ) from exc

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.idp_mapping_created",
        action="create",
        outcome="success",
        resource_type="org_idp_mapping",
        resource_id=str(mapping.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "org_slug": org.slug,
            "claim": mapping.claim,
            "value": mapping.value,
            "role": mapping.role,
        },
    )
    await db.commit()
    await db.refresh(mapping)
    return _to_mapping_item(mapping)


async def _get_mapping_in_org(
    db: AsyncSession, org: Organization, mapping_id: UUID
) -> OrgIdpMapping:
    result = await db.execute(
        select(OrgIdpMapping).where(OrgIdpMapping.id == mapping_id, OrgIdpMapping.org_id == org.id)
    )
    mapping = result.scalar_one_or_none()
    if mapping is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mapping not found")
    return mapping


@router.patch(
    "/{org_ref}/idp-mappings/{mapping_id}",
    response_model=OrgIdpMappingItem,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_idp_mapping(
    org_ref: str,
    mapping_id: UUID,
    body: OrgIdpMappingUpdateRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgIdpMappingItem:
    """Update a mapping's role or active state."""
    org = await _get_org_or_404(db, org_ref)
    mapping = await _get_mapping_in_org(db, org, mapping_id)
    before_state = {"role": mapping.role, "is_active": mapping.is_active}

    if body.role is not None:
        mapping.role = body.role
    if body.is_active is not None:
        mapping.is_active = body.is_active
    mapping.updated_at = datetime.now(UTC)
    await db.flush()

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.idp_mapping_updated",
        action="update",
        outcome="success",
        resource_type="org_idp_mapping",
        resource_id=str(mapping.id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state={"role": mapping.role, "is_active": mapping.is_active},
        resource_name=f"{mapping.claim}={mapping.value}",
    )
    await db.commit()
    await db.refresh(mapping)
    return _to_mapping_item(mapping)


@router.delete(
    "/{org_ref}/idp-mappings/{mapping_id}",
    response_model=OrgMemberRemoveResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_idp_mapping(
    org_ref: str,
    mapping_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> OrgMemberRemoveResponse:
    """Delete an IdP mapping (does not remove already-granted memberships)."""
    org = await _get_org_or_404(db, org_ref)
    mapping = await _get_mapping_in_org(db, org, mapping_id)

    before = {"claim": mapping.claim, "value": mapping.value, "role": mapping.role}
    await db.delete(mapping)
    await db.flush()

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db,
        event_type="org.idp_mapping_deleted",
        action="delete",
        outcome="success",
        resource_type="org_idp_mapping",
        resource_id=str(mapping_id),
        org_id=org.id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"org_slug": org.slug, **before},
    )
    await db.commit()
    return OrgMemberRemoveResponse(status="deleted", org_id=str(org.id), user_id=str(mapping_id))
