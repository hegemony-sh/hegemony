# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""BFF (Backend-for-Frontend) Auth Gateway.

Module boundary: this module owns the *auth* half of the BFF pattern —
ticket issuance, validation, and the ticket store. Endpoints that *consume*
tickets to stream data (e.g., run-event SSE) live in ``bff_runs.py`` and
import ``TicketPrincipal`` from here.

This module provides a secure auth gateway for scenarios where the browser
cannot use Authorization headers (e.g., SSE/EventSource, image loading).

Key features:
1. Token exchange: Access token → short-lived session ticket
2. Ticket validation: Query param authentication for SSE

Security design:
- Session tickets are short-lived (5 minutes default)
- Tickets are single-use (invalidated after first validation)
- Tickets are cryptographically random (256 bits)
- Original JWT claims are preserved (no privilege escalation)

Deployment note:
- Ticket storage is pluggable (see ``apps/api/services/ticket_store.py``).
  The default in-memory backend only works for single-instance deployments;
  set HEGEMONY_BFF_TICKET_STORE=valkey for load-balanced/multi-replica
  environments (see docs/architecture/auth.md and
  docs/deployment/production-hardening.md).
"""

import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from packages.core import get_settings
from packages.core.retry_after import retry_after_headers

from ..auth import CurrentPrincipal
from ..auth.principal import Principal
from ..schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from ..services.ticket_store import get_ticket_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/bff", tags=["auth-bff"])


# Ticket TTL (5 minutes default)
TICKET_TTL_SECONDS = 300

# Max tickets per user (prevent abuse)
MAX_TICKETS_PER_USER = 10

TICKET_STORE_ERROR_RESPONSES = {
    503: {
        "description": "Service unavailable - session ticket store temporarily unavailable",
        "model": ErrorDetail,
    }
}


def _ticket_store_backend_error_types() -> tuple[type[BaseException], ...]:
    error_types: list[type[BaseException]] = [OSError]
    try:
        from valkey.exceptions import ValkeyError
    except ImportError:
        return tuple(error_types)
    return (*error_types, ValkeyError)


TICKET_STORE_BACKEND_ERROR_TYPES = _ticket_store_backend_error_types()


def _ticket_store_unavailable(operation: str, exc: BaseException) -> HTTPException:
    logger.error("BFF ticket store unavailable during %s", operation, exc_info=exc)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Session ticket service temporarily unavailable",
        headers={"Retry-After": "30"},
    )


class TicketResponse(BaseModel):
    """Response for ticket creation."""

    ticket: str
    expires_at: datetime
    ttl_seconds: int


class TicketValidationResponse(BaseModel):
    """Response for ticket validation."""

    sub: str
    username: str
    email: str | None
    roles: list[str]


@router.post(
    "/ticket",
    response_model=TicketResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        **TICKET_STORE_ERROR_RESPONSES,
        400: {"description": "Auth disabled - BFF tickets not available", "model": ErrorDetail},
        429: {
            "description": "Rate limit exceeded - too many active tickets",
            "model": ErrorDetail,
            "headers": {
                "Retry-After": {
                    "description": "Seconds until the first active ticket expires.",
                    "schema": {"type": "string", "example": "120"},
                }
            },
        },
    },
)
async def create_session_ticket(
    principal: CurrentPrincipal,
) -> TicketResponse:
    """Exchange access token for a short-lived session ticket.

    The ticket can be used as a query parameter for SSE and other
    scenarios where Authorization header is not available.

    The ticket is:
    - Cryptographically random (256 bits)
    - Short-lived (5 minutes)
    - Single-use (invalidated after first validation)
    - Bound to the original principal's claims

    Usage:
        1. POST /auth/bff/ticket with Authorization header
        2. Use returned ticket as ?ticket=xxx in SSE URL
        3. Ticket is consumed on first use

    Returns:
        TicketResponse with ticket and expiration info
    """
    settings = get_settings()

    # Dev mode check
    if settings.auth_disabled:
        logger.warning("BFF tickets disabled when auth is disabled")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BFF tickets not available when auth is disabled",
        )

    # Generate cryptographically secure ticket
    ticket = secrets.token_urlsafe(32)  # 256 bits

    # Calculate expiration
    expires_at = datetime.now(UTC) + timedelta(seconds=TICKET_TTL_SECONDS)

    # Store ticket with principal while atomically enforcing the per-user cap
    try:
        store = get_ticket_store()
        within_limit = await store.put_if_below_limit(
            ticket,
            principal,
            TICKET_TTL_SECONDS,
            MAX_TICKETS_PER_USER,
        )
    except TICKET_STORE_BACKEND_ERROR_TYPES as exc:
        raise _ticket_store_unavailable("create_session_ticket", exc) from exc

    if not within_limit:
        try:
            wait = await store.seconds_until_expiry(principal.sub)
        except TICKET_STORE_BACKEND_ERROR_TYPES as exc:
            raise _ticket_store_unavailable("create_session_ticket", exc) from exc
        logger.warning(f"User {principal.username} exceeded max tickets ({MAX_TICKETS_PER_USER})")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many active tickets. Maximum: {MAX_TICKETS_PER_USER}",
            headers=retry_after_headers(wait if wait is not None else 1),
        )

    logger.debug(f"Created session ticket for {principal.username}, expires {expires_at}")

    return TicketResponse(
        ticket=ticket,
        expires_at=expires_at,
        ttl_seconds=TICKET_TTL_SECONDS,
    )


@router.get(
    "/validate",
    response_model=TicketValidationResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        **TICKET_STORE_ERROR_RESPONSES,
    },
)
async def validate_session_ticket(
    ticket: Annotated[str, Query(description="Session ticket from /auth/bff/ticket")],
) -> TicketValidationResponse:
    """Validate and consume a session ticket.

    This endpoint is for internal use by SSE handlers to validate
    tickets passed as query parameters.

    The ticket is CONSUMED (single-use) after validation.

    Returns:
        TicketValidationResponse with principal claims

    Raises:
        401: Invalid or expired ticket
    """
    # Atomically look up and CONSUME the ticket (single-use)
    try:
        principal = await get_ticket_store().consume(ticket)
    except TICKET_STORE_BACKEND_ERROR_TYPES as exc:
        raise _ticket_store_unavailable("validate_session_ticket", exc) from exc

    if principal is None:
        logger.warning("Invalid or expired session ticket")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session ticket",
        )

    logger.debug(f"Validated and consumed session ticket for {principal.username}")

    return TicketValidationResponse(
        sub=principal.sub,
        username=principal.username,
        email=principal.email,
        roles=principal.all_roles,
    )


async def get_principal_from_ticket(
    ticket: Annotated[str | None, Query(description="Session ticket for SSE auth")] = None,
) -> Principal | None:
    """FastAPI dependency to extract principal from ticket query param.

    Use this in SSE endpoints that can't use Authorization header.
    When auth is disabled (dev mode), returns a mock admin principal.

    Returns:
        Principal if valid ticket, None otherwise
    """
    settings = get_settings()
    if settings.auth_disabled:
        return Principal(
            sub="dev-user",
            username="dev",
            email="dev@localhost",
            realm_roles=["admin", "editor", "operator", "auditor"],
            client_roles=["admin"],
            groups=[],
            is_service_account=False,
        )

    if not ticket:
        return None

    # Atomically look up and CONSUME the ticket (single-use)
    try:
        principal = await get_ticket_store().consume(ticket)
    except TICKET_STORE_BACKEND_ERROR_TYPES as exc:
        raise _ticket_store_unavailable("get_principal_from_ticket", exc) from exc

    if principal is None:
        return None

    logger.debug(f"Authenticated SSE via ticket for {principal.username}")
    return principal


# Dependency alias for SSE endpoints
TicketPrincipal = Annotated[Principal | None, Depends(get_principal_from_ticket)]
