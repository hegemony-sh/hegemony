# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Authentication module for Hegemony API.

Implements Keycloak OIDC JWT validation with JWKS and role-based access control.

This module provides:
- Principal: Authenticated user/service account model
- CurrentPrincipal: FastAPI dependency for getting the authenticated user
- RBACMiddleware: Centralized permission enforcement middleware
- ROUTE_PERMISSIONS: Declarative permission registry
"""

from .dependencies import CurrentOrg, CurrentPrincipal, get_current_org, get_current_principal
from .jwt_validator import JWTValidator, get_jwt_validator
from .org_cache import invalidate_org_caches
from .org_resolution import (
    ORG_HEADER,
    ORG_ROLE_EXPANSION,
    effective_org_roles,
    is_platform_admin,
    resolve_org_context,
)
from .permissions import (
    ACTION_PERMISSIONS,
    ROUTE_PERMISSIONS,
    RoutePermission,
    get_all_actions,
    get_all_permissions,
    get_permission_summary,
    lookup_permission,
)
from .principal import Principal
from .rbac_middleware import RBACMiddleware

__all__ = [
    # Principal
    "Principal",
    "CurrentPrincipal",
    # JWT Validation
    "JWTValidator",
    "get_jwt_validator",
    "get_current_principal",
    # Multi-tenancy (active org context)
    "CurrentOrg",
    "get_current_org",
    "ORG_HEADER",
    "ORG_ROLE_EXPANSION",
    "effective_org_roles",
    "is_platform_admin",
    "resolve_org_context",
    "invalidate_org_caches",
    # RBAC Middleware (centralized auth)
    "RBACMiddleware",
    "ACTION_PERMISSIONS",
    "ROUTE_PERMISSIONS",
    "get_all_actions",
    "RoutePermission",
    "lookup_permission",
    "get_all_permissions",
    "get_permission_summary",
]
