# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Recording access decisions made by :class:`RBACMiddleware`.

A refused request never reaches a handler, so the middleware is the only
place that can record it. Three kinds of refusal are worth a row in the audit
table:

- an authorization failure (403): a known caller lacked the role, the org
  membership, or the platform standing the route requires;
- an authentication failure with an identity attached (401 on a revoked or
  expired personal access token): the token still names its owner;
- a route an administrator switched off (403 on the ``disabled`` policy).
  This one is refused before authentication, so it names the caller's address
  rather than a principal — but a kill switch firing is exactly what an
  auditor asks about, and an override had to be created for the policy to
  exist at all, so the volume is bounded.

Anonymous failures (no token, a malformed header, an unknown token, an
invalid or expired JWT, a bad internal token) carry no identity to attribute
and can arrive at any rate, so they go to the ``hegemony.audit`` structured
log only.

Rows are written through :func:`apps.api.audit.emit_audit_log_now` so a
denial is recorded whatever else the request does, and are throttled per
caller and route: within ``HEGEMONY_AUDIT_DENIAL_THROTTLE_SECONDS`` one row
stands for a burst, and the first row after the window carries the number of
denials it suppressed, so a scripted retry loop is one entry with a count
instead of a flood.
"""

import logging
import time
from dataclasses import replace
from typing import Any
from uuid import UUID

from fastapi import Request

from packages.core import get_settings
from packages.core.enums import AuditAction, AuditAuthMethod, AuditOutcome, AuditResourceType

from ..audit import audit_logger, emit_audit_log_now
from ..audit_context import AuditContext, audit_context_from_request
from ..path_redaction import mask_path_credentials
from .permissions import RoutePermission

logger = logging.getLogger(__name__)

# Reasons that describe a request without any credential at all. They are
# logged at INFO: a browser that has not signed in yet is not an incident, and
# neither is a worker that called before it had its service token. A credential that
# was presented and rejected stays at WARNING.
_ANONYMOUS_REASONS = frozenset(
    {"missing_token", "invalid_authorization_header", "service_token_missing"}
)

_MAX_WINDOWS = 50_000
_SWEEP_INTERVAL_SECONDS = 60.0

# (actor or client address, route key) -> (window start, denials suppressed in it)
_windows: dict[tuple[str, str], tuple[float, int]] = {}
# monotonic time of the last expiry sweep
_last_sweep: float = 0.0


def route_key(request: Request, rule: RoutePermission | None) -> str:
    """The audited object of a decision: the method and the matched route pattern.

    The pattern (``POST /orgs/{org_ref}/members``) rather than the concrete
    path keeps one object per route, so the per-resource history of a route
    lists every refusal it produced.
    """
    # No rule: the concrete path stands in, with any token it carries masked
    # (a download link asked for with the wrong method matches no route).
    pattern = rule.path_pattern if rule is not None else mask_path_credentials(request.url.path)
    return f"{request.method} {pattern}"


def _sweep(now: float, window: float) -> None:
    """Drop windows that have closed; hard-clear when still over the cap."""
    global _last_sweep
    if now - _last_sweep < _SWEEP_INTERVAL_SECONDS:
        return
    _last_sweep = now
    for key in [k for k, (started, _) in _windows.items() if now - started >= window]:
        _windows.pop(key, None)
    if len(_windows) > _MAX_WINDOWS:
        _windows.clear()


def _admit(key: tuple[str, str], now: float) -> int | None:
    """Decide whether this denial gets a row.

    Returns the number of denials suppressed in the previous window (0 when
    there was none) when a row should be written, or ``None`` when the
    denial falls inside the current window and is counted instead.
    """
    window = float(get_settings().audit_denial_throttle_seconds)
    _sweep(now, window)
    # _sweep only does work once per interval, so its cap check cannot bound
    # anything in between. A denial that runs before authentication keys on the
    # client address, so an unauthenticated caller with varying addresses adds
    # an entry per request. Enforce the cap where entries are actually created.
    if key not in _windows and len(_windows) >= _MAX_WINDOWS:
        _windows.clear()
    entry = _windows.get(key)
    if entry is not None:
        started, suppressed = entry
        if now - started < window:
            _windows[key] = (started, suppressed + 1)
            return None
        _windows[key] = (now, 0)
        return suppressed
    _windows[key] = (now, 0)
    return 0


def reset_denial_windows_for_tests() -> None:
    """Forget every throttle window (test isolation)."""
    global _last_sweep
    _windows.clear()
    _last_sweep = 0.0


def _context_for(
    request: Request,
    *,
    actor_sub: str | None,
    actor_username: str | None,
    auth_method: AuditAuthMethod | None,
) -> AuditContext:
    context = audit_context_from_request(request)
    if actor_sub is not None:
        context = replace(context, actor_sub=actor_sub, actor_username=actor_username)
    if auth_method is not None:
        context = replace(context, auth_method=auth_method)
    return context


async def record_access_denied(
    request: Request,
    rule: RoutePermission | None,
    *,
    status_code: int,
    reason: str,
    detail: str,
    org_id: UUID | None = None,
    required_roles: Any = (),
    effective_roles: Any = (),
    actor_sub: str | None = None,
    actor_username: str | None = None,
    auth_method: AuditAuthMethod | None = None,
    session_factory: Any | None = None,
) -> None:
    """Write the denial to the audit table (throttled); never raises.

    A 403 is ``authz.denied`` (action ``access``); a 401 that still names an
    identity is ``auth.failed`` (action ``authenticate``). The actor defaults
    to the request's principal; ``actor_sub``/``actor_username`` name the
    identity when no principal was established (a revoked token's owner).
    ``session_factory`` is the middleware's, so tests that redirect the
    middleware's sessions see these rows too.
    """
    context = _context_for(
        request, actor_sub=actor_sub, actor_username=actor_username, auth_method=auth_method
    )
    resource_id = route_key(request, rule)
    key = (context.actor_sub or context.client_ip or "-", resource_id)
    suppressed = _admit(key, time.monotonic())
    if suppressed is None:
        return

    details: dict[str, Any] = {
        "status_code": status_code,
        "reason": reason,
        "detail": detail,
        "policy": rule.policy if rule is not None else None,
        "required_roles": sorted(required_roles),
        "effective_roles": sorted(effective_roles),
    }
    if suppressed:
        details["suppressed_count"] = suppressed
    denied = status_code == 403
    await emit_audit_log_now(
        "authz.denied" if denied else "auth.failed",
        AuditAction.ACCESS if denied else AuditAction.AUTHENTICATE,
        AuditOutcome.DENIED,
        AuditResourceType.API_ROUTE,
        resource_id,
        extra_details=details,
        org_id=org_id,
        context=context,
        session_factory=session_factory,
    )


def log_auth_failure(
    request: Request,
    rule: RoutePermission | None,
    *,
    status_code: int,
    reason: str,
    detail: str,
) -> None:
    """Record an anonymous authentication failure in the structured log only."""
    context = audit_context_from_request(request)
    payload = {
        "event_type": "auth.failed",
        "outcome": AuditOutcome.DENIED.value,
        "resource_type": AuditResourceType.API_ROUTE.value,
        "resource_id": route_key(request, rule),
        "status_code": status_code,
        "reason": reason,
        "detail": detail,
        "client_ip": context.client_ip,
        "user_agent": context.user_agent,
    }
    level = logging.INFO if reason in _ANONYMOUS_REASONS else logging.WARNING
    audit_logger.log(level, "auth_failed", extra={"audit": payload})
