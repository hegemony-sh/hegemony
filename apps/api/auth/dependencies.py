# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""FastAPI dependencies for authentication and authorization.

Provides:
- get_current_principal: Extracts authenticated principal from JWT
- CurrentPrincipal: Annotated dependency alias

Role-based access control and service-token validation are enforced
centrally by RBACMiddleware (see ``rbac_middleware.py``).
"""

import logging
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClientError

from packages.core import get_settings

from ..tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG, OrgContext
from .jwt_validator import get_jwt_validator
from .org_resolution import ORG_HEADER
from .principal import Principal

logger = logging.getLogger(__name__)

# OAuth2 Bearer token scheme
bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> Principal:
    """FastAPI dependency to get the authenticated principal.

    First checks if the RBACMiddleware has already validated the token and stored
    the principal in request.state. This avoids duplicate JWT validation/JWKS calls.

    If not already set, extracts and validates JWT from Authorization header.
    Returns Principal with identity and roles.

    If auth is disabled (dev mode), returns a mock admin principal.

    Raises:
        HTTPException 401: Missing or invalid token
        HTTPException 503: Auth service unavailable
    """
    # Check if middleware already validated the principal
    if hasattr(request.state, "principal") and request.state.principal is not None:
        logger.debug("Reusing principal from RBAC middleware")
        return request.state.principal

    settings = get_settings()

    # Dev mode: return mock principal
    if settings.auth_disabled:
        logger.debug("Auth disabled, returning mock principal")
        return Principal(
            sub="dev-user",
            username="dev",
            email="dev@localhost",
            realm_roles=["admin", "editor", "operator", "auditor"],
            client_roles=["admin"],
            groups=[],
            is_service_account=False,
        )

    # Validate JWT is present
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Get validator
    validator = get_jwt_validator()
    if validator is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service not configured",
        )

    # Validate token
    try:
        principal = validator.validate_token(credentials.credentials)
        logger.debug(f"Authenticated: {principal.username} (roles: {principal.all_roles})")
        return principal

    except PyJWKClientError as e:
        # Network/infrastructure error - Keycloak unreachable, DNS failure, etc.
        logger.error(f"JWKS fetch failed (Keycloak unreachable?): {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable",
            headers={"Retry-After": "30"},
        ) from e

    except jwt.exceptions.ExpiredSignatureError as e:
        logger.debug("Token expired")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from e

    except jwt.exceptions.InvalidTokenError as e:
        # Covers InvalidAudienceError, InvalidIssuerError, DecodeError, etc.
        logger.warning(f"Token validation failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


# Type alias for dependency injection
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def get_current_org(request: Request) -> OrgContext:
    """FastAPI dependency returning the active organization context.

    The org context is resolved and attached by RBACMiddleware
    (``request.state.org``). Raises 400 when no org could be resolved —
    callers with multiple memberships must send the X-Org-Id header.
    """
    org = getattr(request.state, "org", None)
    if org is not None:
        return org

    # If the middleware recorded a *specific* resolution failure (unknown
    # org, deactivated, not-a-member, ambiguous), surface that instead of the
    # generic "provide X-Org-Id" hint — the caller already sent one.
    org_error = getattr(request.state, "org_error", None)
    if org_error is not None:
        raise HTTPException(status_code=org_error.status_code, detail=org_error.detail)

    # Dev-mode fallback (e.g. handlers invoked outside the middleware stack).
    if get_settings().auth_disabled:
        return OrgContext(
            org_id=DEFAULT_ORG_ID,
            org_slug=DEFAULT_ORG_SLUG,
            org_name=DEFAULT_ORG_NAME,
            role="admin",
            is_platform_admin=True,
        )

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Organization context required. Provide the {ORG_HEADER} header.",
    )


# Type alias for dependency injection
CurrentOrg = Annotated[OrgContext, Depends(get_current_org)]
