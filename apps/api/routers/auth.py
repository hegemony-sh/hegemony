# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Auth router for Hegemony API.

Provides endpoints for authentication operations:
- GET /auth/me - Get current authenticated user info
- GET /auth/config - Get OIDC configuration for frontend
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings

from ..auth import CurrentPrincipal, effective_org_roles, is_platform_admin
from ..auth.org_scope import classify_route
from ..auth.permissions import get_all_permissions, get_yaml_policy_name, lookup_permission
from ..db import get_db
from ..models import Organization, OrgMembership, User
from ..schemas import AUTH_ERROR_RESPONSES, CapabilitiesResponse, CapabilityItem
from ..tenancy import OrgContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


# ============================================================
# Endpoints
# ============================================================


@router.get("/me", responses=AUTH_ERROR_RESPONSES)
async def get_current_user(
    request: Request,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Get current authenticated user information.

    Returns the principal extracted from the JWT token, including:
    - User identity (sub, username, email)
    - Roles (realm and client)
    - Groups
    - Service account info (if applicable)
    - Organization memberships, the active org, and the effective roles
      within it (multi-tenancy)
    """
    org_ctx = getattr(request.state, "org", None)
    platform_admin = is_platform_admin(principal)

    orgs: list[dict] = []
    try:
        if platform_admin:
            # Platform admins can act in any organization (org resolution lets
            # them select any org and grants the full role set). Surface every
            # active org — with the caller's own role where they are also a
            # member, else null — so the org switcher can jump to an org they
            # created but have not explicitly joined.
            role_subquery = (
                select(OrgMembership.role)
                .join(User, User.id == OrgMembership.user_id)
                .where(User.sub == principal.sub, OrgMembership.org_id == Organization.id)
                .scalar_subquery()
            )
            stmt = (
                select(Organization, role_subquery.label("role"))
                .where(Organization.is_active.is_(True))
                .order_by(Organization.name)
            )
        else:
            stmt = (
                select(Organization, OrgMembership.role)
                .join(OrgMembership, OrgMembership.org_id == Organization.id)
                .join(User, User.id == OrgMembership.user_id)
                .where(User.sub == principal.sub, Organization.is_active.is_(True))
                .order_by(Organization.name)
            )
        result = await db.execute(stmt)
        orgs = [
            {
                "id": str(org.id),
                "slug": org.slug,
                "name": org.name,
                "role": role,
                "is_shared": org.is_shared,
            }
            for org, role in result.all()
        ]
    except Exception as e:
        # Memberships are informational here; auth itself must not fail
        # (e.g. dev mode without migrations applied).
        await db.rollback()
        logger.warning(f"Failed to load org memberships for {principal.username}: {e}")

    if not orgs and get_settings().auth_disabled and org_ctx is not None:
        # Dev mode: surface the synthesized default org so the UI has one.
        orgs = [
            {
                "id": str(org_ctx.org_id),
                "slug": org_ctx.org_slug,
                "name": org_ctx.org_name,
                "role": org_ctx.role,
                "is_shared": False,
            }
        ]

    active_org = None
    effective_roles: list[str] = []
    if org_ctx is None and orgs:
        # The middleware could not resolve an active org (e.g. a stale or
        # invalid ``X-Org-Id`` left over from a previous session on a shared
        # browser, or multiple memberships with no header). ``/auth/me`` is
        # the identity bootstrap endpoint, not an org-scoped data route, so
        # fall back to one of the caller's memberships instead of returning a
        # null active org. That lets the UI self-correct its header rather
        # than 403 on the first org-scoped call. Prefer the default org when
        # the caller is a member of it; otherwise the first membership (the
        # list is ordered by name, so the choice is deterministic).
        default_slug = get_settings().default_org_slug
        fallback = next((o for o in orgs if o["slug"] == default_slug), orgs[0])
        org_ctx = OrgContext(
            org_id=UUID(fallback["id"]),
            org_slug=fallback["slug"],
            org_name=fallback["name"],
            role=fallback["role"],
            is_platform_admin=platform_admin,
        )
    if org_ctx is not None:
        active_org = {
            "id": str(org_ctx.org_id),
            "slug": org_ctx.org_slug,
            "name": org_ctx.org_name,
            "role": org_ctx.role,
            "is_shared": next(
                (o["is_shared"] for o in orgs if o["id"] == str(org_ctx.org_id)), False
            ),
        }
        effective_roles = sorted(effective_org_roles(principal, org_ctx))

    return {
        "sub": principal.sub,
        "username": principal.username,
        "email": principal.email,
        "realm_roles": principal.realm_roles,
        "client_roles": principal.client_roles,
        "groups": principal.groups,
        "all_roles": principal.all_roles,
        "is_service_account": principal.is_service_account,
        "service_account_client_id": principal.service_account_client_id,
        # Multi-tenancy
        "orgs": orgs,
        "active_org": active_org,
        "effective_roles": effective_roles,
        "is_platform_admin": platform_admin,
    }


@router.get("/capabilities", response_model=CapabilitiesResponse, responses=AUTH_ERROR_RESPONSES)
async def get_capabilities(
    request: Request,
    principal: CurrentPrincipal,
) -> CapabilitiesResponse:
    """Per-route access for the current caller, in their active org.

    Lets the UI gate create/mutate controls on the *actual* RBAC decision
    rather than hardcoded role names. ``allowed`` is computed with the same
    predicates the middleware enforces:

    - **org-scoped role routes** — the caller's effective org roles intersect
      the route's required roles;
    - **platform role routes** — the caller's realm/client roles satisfy them
      (org-effective roles do not grant platform routes);
    - ``public``/``authenticated`` — always allowed for an authenticated caller;
    - ``service`` — never (worker and scheduler only);
    - ``disabled`` — never; an override switched the route off for everyone.

    Overrides are folded in via ``lookup_permission``. The map is keyed by the
    route's template path (e.g. ``/secrets/{secret_id}``), which the UI passes
    verbatim. Each item also carries the route's ``scope`` (``org`` or
    ``platform``), so the UI can say whether a refused action needs an
    organization role or a platform-wide one.
    """
    org_ctx = getattr(request.state, "org", None)
    effective = effective_org_roles(principal, org_ctx) if org_ctx is not None else frozenset()

    seen: set[tuple[str, str]] = set()
    items: list[CapabilityItem] = []
    for rule in get_all_permissions():
        methods = rule.methods or frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
        is_org_route = classify_route(rule.path_pattern) == "org"
        for method in methods:
            key = (method, rule.path_pattern)
            if key in seen:
                continue
            seen.add(key)
            # Fold in any override for the effective policy/required roles.
            effective_rule = lookup_permission(method, rule.path_pattern) or rule
            policy = effective_rule.policy
            if policy in ("public", "authenticated"):
                allowed = True
            elif policy == "roles":
                if is_org_route:
                    allowed = bool(effective & effective_rule.required_roles)
                else:
                    allowed = principal.has_any_role(list(effective_rule.required_roles))
            elif policy == "target_org_roles":
                # Target-org routes authorize against the {org_ref} in the
                # path; here we evaluate them for the caller's ACTIVE org so
                # the UI can gate controls on the org it is showing.
                if org_ctx is not None and org_ctx.is_platform_admin:
                    allowed = True
                elif effective_rule.required_roles:
                    allowed = bool(effective & effective_rule.required_roles)
                else:
                    allowed = bool(effective)
            else:  # service, custom, disabled
                allowed = False
            items.append(
                CapabilityItem(
                    method=method,
                    path=rule.path_pattern,
                    policy=get_yaml_policy_name(effective_rule),
                    allowed=allowed,
                    scope="org" if is_org_route else "platform",
                )
            )
    return CapabilitiesResponse(items=items)


@router.get("/config")
async def get_oidc_config() -> dict:
    """Get OIDC configuration for frontend.

    Returns the Keycloak configuration needed by the UI to
    initiate OIDC authentication flow.

    Note: Returns public_issuer (for browser redirects) if set,
    otherwise falls back to keycloak_issuer.
    """
    settings = get_settings()

    # Use public issuer for browser if configured, otherwise fallback to internal issuer
    public_issuer = settings.keycloak_public_issuer or settings.keycloak_issuer

    return {
        "auth_enabled": not settings.auth_disabled and bool(settings.keycloak_issuer),
        "issuer": public_issuer,
        "client_id": settings.keycloak_ui_client_id,
        "audience": settings.keycloak_audience,
        "docs_base_url": settings.docs_base_url,
    }
