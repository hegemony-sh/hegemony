# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Active-organization resolution for API requests.

The active org is chosen per request, in this order:

1. PAT binding — a personal access token with ``org_id`` set is locked to
   that org; a conflicting explicit ``X-Org-Id`` header is rejected.
2. ``X-Org-Id`` header (org UUID or slug), validated against membership.
3. Sole membership — a caller who belongs to exactly one org gets it
   implicitly (keeps single-tenant deployments header-free).
4. Platform admins (Keycloak realm role ``admin``) fall back to the
   default org, and so does a platform auditor token (an unbound PAT whose
   one scope is ``auditor``) that sent no header.
5. Otherwise resolution fails (400 header-required / 403 no memberships).

Cross-org rules: an unknown org ref yields 404; an inactive org or a
missing membership yields 403 (org existence is not secret — slugs are
user-visible; row-level existence of resources is, which is why resource
lookups return 404 instead).
"""

import logging
from dataclasses import dataclass
from uuid import UUID

from packages.core import get_settings

from ..tenancy import OrgContext
from .org_cache import get_membership_role, get_org_by_ref, list_membership_org_ids
from .principal import Principal

logger = logging.getLogger(__name__)

ORG_HEADER = "X-Org-Id"

# Effective-role expansion within an org. A single membership role implies
# the roles below it (admin > editor > operator > auditor > viewer): an editor
# builds flows and can also run them. ``approver`` is a separate branch that
# only implies read access (separation of duties: approvers neither build nor
# run, and editors and operators do not approve).
ORG_ROLE_EXPANSION: dict[str, frozenset[str]] = {
    "admin": frozenset({"admin", "editor", "operator", "approver", "auditor", "viewer"}),
    "editor": frozenset({"editor", "operator", "auditor", "viewer"}),
    "operator": frozenset({"operator", "auditor", "viewer"}),
    "auditor": frozenset({"auditor", "viewer"}),
    "approver": frozenset({"approver", "viewer"}),
    "viewer": frozenset({"viewer"}),
}


@dataclass(frozen=True)
class OrgResolutionError:
    """Structured failure from org resolution (mapped to an HTTP response)."""

    status_code: int
    detail: str


def is_platform_admin(principal: Principal) -> bool:
    """Return whether the principal is a platform super-admin.

    JWT principals derive this from their Keycloak realm/client ``admin``
    role. Other authentication methods may set an explicit classification;
    notably, an org-bound PAT with an ``admin`` scope is *not* a platform
    administrator, while an unbound admin PAT is.
    """
    if principal.platform_admin is not None:
        return principal.platform_admin
    if principal.sub.startswith("pat:"):
        return False
    return principal.has_role("admin")


def platform_roles(principal: Principal) -> frozenset[str]:
    """The caller's roles on a platform route.

    Bound PAT scopes are organization-local. In particular, their ``admin``
    scope must not satisfy an admin policy on a platform route.
    """
    roles = frozenset(principal.all_roles)
    return roles if is_platform_admin(principal) else roles - {"admin"}


#: The org-scoped actions a platform auditor token may call. Every other
#: org-scoped route refuses it, so it reads the audit log of every organization
#: and nothing else. Platform routes keep their usual role check.
PLATFORM_AUDITOR_ACTIONS: frozenset[str] = frozenset({"audit_log:view", "audit_log:export"})

#: The scopes that make an unbound PAT a platform auditor: exactly these.
PLATFORM_AUDITOR_SCOPES: frozenset[str] = frozenset({"auditor"})


def is_platform_auditor_token(org_id: UUID | None, scopes: list[str]) -> bool:
    """Return whether a PAT with this binding and these scopes is a platform auditor.

    Only an unbound token whose one scope is ``auditor`` is. Adding any other
    scope, or binding the token to an organization, makes it an ordinary token.
    """
    return org_id is None and frozenset(scopes) == PLATFORM_AUDITOR_SCOPES


def effective_org_roles(principal: Principal, org: OrgContext) -> frozenset[str]:
    """Compute the caller's effective roles within the active org.

    - Platform admins get the full role set.
    - PAT principals carry their scopes as roles (expanded).
    - Members get their membership role expanded per ORG_ROLE_EXPANSION.
    """
    if org.is_platform_admin:
        return ORG_ROLE_EXPANSION["admin"]

    # PATs and run step tokens carry their scopes as roles.
    if principal.sub.startswith(("pat:", "run:")):
        expanded: set[str] = set()
        for scope in principal.realm_roles:
            expanded |= ORG_ROLE_EXPANSION.get(scope, frozenset({scope}))
        return frozenset(expanded)

    if org.role is None:
        return frozenset()
    return ORG_ROLE_EXPANSION.get(org.role, frozenset({org.role}))


async def resolve_org_context(
    principal: Principal,
    *,
    org_ref: str | None,
    pat_org_id: UUID | None,
    session_factory,
) -> OrgContext | OrgResolutionError:
    """Resolve the active organization for a request.

    Args:
        principal: The authenticated principal.
        org_ref: Raw ``X-Org-Id`` header value (UUID or slug), if any.
        pat_org_id: Org binding of the presented PAT, if any.
        session_factory: async_sessionmaker used for cache-miss lookups.
    """
    platform_admin = is_platform_admin(principal)

    # 1. PAT binding wins; a conflicting header is an explicit error.
    if pat_org_id is not None:
        org = await get_org_by_ref(str(pat_org_id), session_factory)
        if org is None:
            return OrgResolutionError(403, "Token is bound to an unknown organization")
        if org_ref is not None:
            requested = await get_org_by_ref(org_ref, session_factory)
            if requested is None or requested.id != org.id:
                return OrgResolutionError(
                    403, "Token is bound to a different organization than X-Org-Id"
                )
        if not org.is_active:
            return OrgResolutionError(403, "Organization is deactivated")
        return OrgContext(
            org_id=org.id,
            org_slug=org.slug,
            org_name=org.name,
            role=None,
            is_platform_admin=platform_admin,
        )

    # 2. Explicit header.
    if org_ref is not None:
        org = await get_org_by_ref(org_ref, session_factory)
        if org is None:
            return OrgResolutionError(404, "Organization not found")
        if not org.is_active:
            return OrgResolutionError(403, "Organization is deactivated")
        role = await get_membership_role(principal.sub, org.id, session_factory)
        if role is None and not platform_admin:
            return OrgResolutionError(403, "Not a member of this organization")
        return OrgContext(
            org_id=org.id,
            org_slug=org.slug,
            org_name=org.name,
            role=role,
            is_platform_admin=platform_admin,
        )

    # 3. No header: sole membership.
    org_ids = await list_membership_org_ids(principal.sub, session_factory)
    if len(org_ids) == 1:
        org = await get_org_by_ref(str(org_ids[0]), session_factory)
        if org is not None:
            if not org.is_active:
                return OrgResolutionError(403, "Organization is deactivated")
            role = await get_membership_role(principal.sub, org.id, session_factory)
            return OrgContext(
                org_id=org.id,
                org_slug=org.slug,
                org_name=org.name,
                role=role,
                is_platform_admin=platform_admin,
            )

    # 4. Platform admins fall back to the default org.
    if platform_admin:
        org = await get_org_by_ref(get_settings().default_org_slug, session_factory)
        if org is not None and org.is_active:
            role = await get_membership_role(principal.sub, org.id, session_factory)
            return OrgContext(
                org_id=org.id,
                org_slug=org.slug,
                org_name=org.name,
                role=role,
                is_platform_admin=True,
            )

    # 4b. A platform auditor token has no membership and needs no header: it
    # takes the default org as a placeholder. The audit-log routes, the only
    # org-scoped routes it may call, read every organization regardless, so the
    # placeholder's active state does not matter: deactivating the default org
    # must not stop platform-wide audit collection.
    if principal.platform_auditor and org_ref is None:
        org = await get_org_by_ref(get_settings().default_org_slug, session_factory)
        if org is None:
            # Say why rather than fall through to "No organization memberships",
            # which would puzzle whoever holds the token.
            return OrgResolutionError(
                403,
                "A platform auditor token needs the default organization "
                f"'{get_settings().default_org_slug}', which does not exist",
            )
        return OrgContext(
            org_id=org.id,
            org_slug=org.slug,
            org_name=org.name,
            role=None,
            is_platform_admin=False,
            is_platform_auditor=True,
        )

    # 5. Unresolvable.
    if len(org_ids) == 0:
        return OrgResolutionError(403, "No organization memberships")
    return OrgResolutionError(
        400, f"Multiple organization memberships: {ORG_HEADER} header required"
    )
