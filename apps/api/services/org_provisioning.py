# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Login-time user provisioning and default-org auto-join.

Keycloak remains the source of truth for authentication; this module keeps
the local ``users`` table in sync so org memberships can reference users.

On the first authenticated JWT request (throttled by the org cache):
1. The user row is upserted by ``sub`` (username/email refresh + last_login_at).
2. If the user has no org memberships and ``HEGEMONY_ORG_AUTO_JOIN`` is on,
   they join the default org with a role mapped from their realm roles.

Never called for PAT or internal-token requests. Failures are logged and
swallowed by the caller — provisioning must not break authentication.

Every durable change here is audited in the caller's session: the local
user row (``user.provisioned``), the default-org auto-join
(``org.member_added`` with ``source: auto_join``), and IdP-driven
membership grants, role changes, and removals (``source: idp``). The
actor is the signing-in principal.
"""

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log, entity_to_dict
from ..auth.org_cache import invalidate_org_caches
from ..auth.principal import Principal
from ..models import Organization, OrgIdpMapping, OrgMembership, User

logger = logging.getLogger(__name__)

USER_AUDIT_FIELDS = ["id", "sub", "username", "email", "display_name", "is_active"]
ORG_MEMBERSHIP_AUDIT_FIELDS = ["id", "org_id", "user_id", "role", "source"]

# Role precedence (highest first), used both for realm-role auto-join and for
# resolving the strongest role when several IdP mappings target one org.
_ROLE_PRECEDENCE = ("admin", "editor", "operator", "approver", "auditor", "viewer")


def map_realm_roles_to_org_role(realm_roles: list[str]) -> str:
    """Map Keycloak realm roles to an initial org membership role.

    Highest matching role wins; anything else becomes viewer.
    """
    roles = set(realm_roles)
    for role in _ROLE_PRECEDENCE:
        if role in roles:
            return role
    return "viewer"


def _stronger_role(current: str | None, candidate: str) -> str:
    """Return whichever of two org roles ranks higher (admin strongest)."""
    if current is None:
        return candidate
    order = {r: i for i, r in enumerate(_ROLE_PRECEDENCE)}
    return current if order.get(current, 99) <= order.get(candidate, 99) else candidate


def _membership_snapshot(membership: OrgMembership) -> dict[str, Any]:
    return entity_to_dict(membership, ORG_MEMBERSHIP_AUDIT_FIELDS)


async def _emit_membership_event(
    db: AsyncSession,
    event_type: str,
    action: AuditAction,
    *,
    user: User,
    principal: Principal,
    org_id: UUID,
    membership_id: UUID,
    source: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    """One membership event, filed under the org it concerns and named after the user."""
    await emit_audit_log(
        db,
        event_type,
        action,
        AuditOutcome.SUCCESS,
        AuditResourceType.ORG_MEMBERSHIP,
        resource_id=str(membership_id),
        before_state=before,
        after_state=after,
        extra_details={"source": source, "user_sub": user.sub, "username": user.username},
        org_id=org_id,
        resource_name=user.username,
        actor=principal,
    )


async def ensure_user_provisioned(db: AsyncSession, principal: Principal) -> User:
    """Upsert the local user row for a JWT principal (keyed by ``sub``)."""
    result = await db.execute(select(User).where(User.sub == principal.sub))
    user = result.scalar_one_or_none()
    now = datetime.now(UTC)

    if user is None:
        user = User(
            sub=principal.sub,
            username=principal.username or principal.sub,
            email=principal.email,
            is_active=True,
            last_login_at=now,
        )
        db.add(user)
        try:
            await db.flush()
        except IntegrityError:
            # Concurrent first login for the same sub: fall back to the winner.
            await db.rollback()
            result = await db.execute(select(User).where(User.sub == principal.sub))
            user = result.scalar_one()
        else:
            await emit_audit_log(
                db,
                "user.provisioned",
                AuditAction.PROVISION,
                AuditOutcome.SUCCESS,
                AuditResourceType.USER,
                after_state=entity_to_dict(user, USER_AUDIT_FIELDS),
                extra_details={"source": "login"},
                org_id=None,
                entity=user,
                actor=principal,
            )
            logger.info(
                "Provisioned local user for sub=%s username=%s", principal.sub, user.username
            )
            return user

    changed = False
    if principal.username and user.username != principal.username:
        user.username = principal.username
        changed = True
    if principal.email and user.email != principal.email:
        user.email = principal.email
        changed = True
    user.last_login_at = now
    if changed:
        user.updated_at = now
    await db.flush()
    return user


async def maybe_auto_join_default_org(
    db: AsyncSession, user: User, principal: Principal
) -> OrgMembership | None:
    """Join the default org on first login when the user has no memberships.

    Controlled by ``HEGEMONY_ORG_AUTO_JOIN`` (default on). Returns the new
    membership, or None when auto-join is disabled, the user already has
    memberships, or the default org does not exist.
    """
    settings = get_settings()
    if not settings.org_auto_join:
        return None

    result = await db.execute(
        select(OrgMembership.id).where(OrgMembership.user_id == user.id).limit(1)
    )
    if result.scalar_one_or_none() is not None:
        return None

    result = await db.execute(
        select(Organization).where(
            Organization.slug == settings.default_org_slug,
            Organization.is_active.is_(True),
        )
    )
    default_org = result.scalar_one_or_none()
    if default_org is None:
        logger.warning(
            "Auto-join skipped: active default org '%s' not found (migrations applied?)",
            settings.default_org_slug,
        )
        return None

    role = map_realm_roles_to_org_role(list(principal.realm_roles))
    membership = OrgMembership(user_id=user.id, org_id=default_org.id, role=role)
    db.add(membership)
    try:
        await db.flush()
    except IntegrityError:
        # Concurrent auto-join for the same user; the winner's row stands.
        await db.rollback()
        return None
    await _emit_membership_event(
        db,
        "org.member_added",
        AuditAction.CREATE,
        user=user,
        principal=principal,
        org_id=default_org.id,
        membership_id=membership.id,
        source="auto_join",
        after={**_membership_snapshot(membership), "org_slug": default_org.slug},
    )
    logger.info(
        "Auto-joined user %s to org '%s' with role '%s'",
        user.username,
        default_org.slug,
        role,
    )
    return membership


async def reconcile_idp_memberships(db: AsyncSession, user: User, principal: Principal) -> bool:
    """Reconcile IdP-sourced org memberships from the caller's group claim.

    When ``HEGEMONY_ORG_IDP_SYNC`` is on, each active ``org_idp_mappings`` row
    whose ``value`` appears in the principal's group claim grants an
    ``idp``-sourced membership in that org (strongest role wins per org).
    Manual memberships always take precedence and are never modified. In
    authoritative mode, IdP-sourced memberships whose mapping no longer
    matches are removed.

    Returns True when any membership changed (so the caller can invalidate
    caches). Safe no-op when sync is disabled.
    """
    settings = get_settings()
    if not settings.org_idp_sync:
        return False

    user_groups = set(principal.groups or [])

    # Desired IdP memberships: org_id -> strongest role from matching mappings.
    desired: dict = {}
    if user_groups:
        result = await db.execute(
            select(OrgIdpMapping).where(
                OrgIdpMapping.is_active.is_(True),
                OrgIdpMapping.claim == settings.org_idp_group_claim,
                OrgIdpMapping.value.in_(user_groups),
            )
        )
        for mapping in result.scalars().all():
            desired[mapping.org_id] = _stronger_role(desired.get(mapping.org_id), mapping.role)

    # Current memberships for this user, split by provenance.
    result = await db.execute(select(OrgMembership).where(OrgMembership.user_id == user.id))
    memberships = list(result.scalars().all())
    manual_orgs = {m.org_id for m in memberships if m.source != "idp"}
    idp_current = {m.org_id: m for m in memberships if m.source == "idp"}

    now = datetime.now(UTC)
    changed = False
    added: list[OrgMembership] = []
    role_changes: list[tuple[OrgMembership, dict[str, Any]]] = []
    removed: list[tuple[UUID, UUID, dict[str, Any]]] = []

    # Add or update IdP memberships (never shadow a manual grant).
    for org_id, role in desired.items():
        if org_id in manual_orgs:
            continue
        existing = idp_current.get(org_id)
        if existing is None:
            membership = OrgMembership(user_id=user.id, org_id=org_id, role=role, source="idp")
            db.add(membership)
            added.append(membership)
            changed = True
        elif existing.role != role:
            role_changes.append((existing, _membership_snapshot(existing)))
            existing.role = role
            existing.updated_at = now
            changed = True

    # Remove stale IdP memberships when the IdP is authoritative. The
    # snapshot is taken before the delete so the entry shows what was lost.
    if settings.org_idp_sync_authoritative:
        for org_id, membership in idp_current.items():
            if org_id not in desired:
                removed.append((membership.org_id, membership.id, _membership_snapshot(membership)))
                await db.delete(membership)
                changed = True

    if changed:
        # Flush first: new rows only have ids afterwards.
        await db.flush()
        for membership in added:
            await _emit_membership_event(
                db,
                "org.member_added",
                AuditAction.CREATE,
                user=user,
                principal=principal,
                org_id=membership.org_id,
                membership_id=membership.id,
                source="idp",
                after=_membership_snapshot(membership),
            )
        for membership, before in role_changes:
            await _emit_membership_event(
                db,
                "org.member_role_changed",
                AuditAction.UPDATE,
                user=user,
                principal=principal,
                org_id=membership.org_id,
                membership_id=membership.id,
                source="idp",
                before=before,
                after=_membership_snapshot(membership),
            )
        for org_id, membership_id, before in removed:
            await _emit_membership_event(
                db,
                "org.member_removed",
                AuditAction.DELETE,
                user=user,
                principal=principal,
                org_id=org_id,
                membership_id=membership_id,
                source="idp",
                before=before,
            )
        invalidate_org_caches()
        logger.info(
            "Reconciled IdP memberships for user %s (%d desired orgs)",
            user.username,
            len(desired),
        )
    return changed
