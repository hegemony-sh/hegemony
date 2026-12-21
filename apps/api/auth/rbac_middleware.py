# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""RBAC Middleware for centralized route protection.

This middleware enforces all API route permissions from the centralized registry.
It replaces scattered `dependencies=[Require...]` decorators with a single
enforcement point.

Key features:
1. Single source of truth: All permissions from auth/permissions.py
2. Consistent behavior: Same error responses across all endpoints
3. Principal caching: Parse tokens once, store in request.state
4. Fail closed: Unmatched routes require authentication

Security design:
- OPTIONS requests are always allowed (CORS preflight)
- HEAD requests are treated as GET for permission matching
- Internal token validation uses constant-time comparison
- Denials are recorded: 403s and identity-bearing 401s in the audit log,
  anonymous failures in the structured log (see ``access_audit``)
"""

import asyncio
import base64
import binascii
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import jwt
from fastapi import Request
from fastapi.responses import JSONResponse
from jwt import PyJWKClientError
from sqlalchemy import select

from packages.core import get_settings
from packages.core.enums import AuditAuthMethod

from ..audit_context import audit_context_from_request, current_audit_context
from ..db import async_session_factory
from ..models import PersonalAccessToken
from ..path_redaction import mask_path_credentials
from ..services.api_tokens import (
    TOKEN_PREFIX,
    move_to_current_pepper,
    token_hash_candidates,
    touch_last_used,
)
from ..services.run_tokens import (
    RUN_TOKEN_PREFIX,
    RunTokenRefusal,
    run_step_ref,
    validate_run_token,
)
from ..tenancy import (
    DEFAULT_ORG_ID,
    DEFAULT_ORG_NAME,
    DEFAULT_ORG_SLUG,
    OrgContext,
    current_org_id,
    platform_request_org_id,
    shared_org_id,
)
from .access_audit import log_auth_failure, record_access_denied
from .jwt_validator import get_jwt_validator
from .org_cache import (
    get_membership_role,
    get_org_by_ref,
    get_shared_org,
    should_attempt_provisioning,
)
from .org_resolution import (
    ORG_HEADER,
    PLATFORM_AUDITOR_ACTIONS,
    OrgResolutionError,
    effective_org_roles,
    is_platform_admin,
    is_platform_auditor_token,
    resolve_org_context,
)
from .org_scope import classify_route
from .permissions import RoutePermission, extract_path_param, lookup_permission
from .principal import Principal
from .service_identity import (
    ServiceAuthUnavailable,
    ServiceTokenRejected,
    identify_service,
    service_may_call,
)
from .step_up import (
    STEP_UP_CODE,
    step_up_challenge,
    step_up_refusal,
)

logger = logging.getLogger(__name__)

#: The Terraform/OpenTofu http backend's two addresses, the only routes that
#: accept Basic authentication and run step tokens.
_STATE_BACKEND_PATH_RE = re.compile(r"^/tf-states/[^/]+/(state|lock)$")
STATE_BACKEND_CHALLENGE = 'Basic realm="hegemony-tf-state"'


def is_state_backend_path(path: str) -> bool:
    """Whether ``path`` is one of the state backend's two addresses."""
    return bool(_STATE_BACKEND_PATH_RE.match(path))


def basic_auth_token(encoded: str) -> str | None:
    """The access token carried in a Basic credential, or None.

    The tools put it where Basic has a password field (the username is
    ignored). It is never a person's password: only a value with a PAT or
    run-token prefix is looked up, and those are 256-bit random tokens, for
    which the fast keyed digest of :func:`hash_token` is the right lookup
    hash (a slow password hash would add nothing but per-request cost).
    """
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    _, sep, token = decoded.partition(":")
    return token if sep else None


ASGIApp = Callable[
    [Any, Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]],
    Awaitable[None],
]


class RBACMiddleware:
    """Middleware that enforces RBAC permissions from the centralized registry.

    This middleware:
    1. Looks up the permission rule for each request
    2. Enforces the appropriate policy (public, authenticated, roles, service)
    3. Stores the principal in request.state for downstream use
    4. Returns consistent 401/403 responses for access violations

    Request.state after middleware:
        request.state.principal: Principal | None - The authenticated principal
        request.state.rbac_rule: RoutePermission | None - The matched permission rule
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Any,
        receive: Callable[[], Awaitable[Any]],
        send: Callable[[Any], Awaitable[None]],
    ) -> None:
        """Process request through RBAC enforcement."""
        # Only enforce RBAC on HTTP requests
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)

        # Skip OPTIONS (CORS preflight)
        if request.method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        path = request.url.path
        method = request.method

        # Look up permission rule
        rule = lookup_permission(method, path)

        # Store rule for potential downstream use
        request.state.rbac_rule = rule

        # Initialize principal and org context to None
        request.state.principal = None
        request.state.org = None

        # Handle unmatched routes (fail closed)
        if rule is None:
            logger.warning(
                f"No permission rule for {method} {mask_path_credentials(path)} "
                "- treating as authenticated"
            )
            # Fail closed: treat unmatched as requiring authentication
            result = await self._get_principal_or_error(request)
            if isinstance(result, JSONResponse):
                await result(scope, receive, send)
                return
            request.state.principal = result
            await self._finish_with_org(scope, receive, send, request, None)
            return

        # Enforce policy
        response = await self._enforce_policy(request, rule)
        if response is not None:
            await response(scope, receive, send)
            return

        await self._finish_with_org(scope, receive, send, request, rule)

    async def _finish_with_org(
        self,
        scope: Any,
        receive: Callable[[], Awaitable[Any]],
        send: Callable[[Any], Awaitable[None]],
        request: Request,
        rule: RoutePermission | None,
    ) -> None:
        """Bind the request-scoped audit context, then continue with org enforcement.

        Every request that reaches a handler passes through here (denied
        requests never do), so binding once covers login-time provisioning,
        org enforcement, and the handler itself: ``emit_audit_log`` reads the
        actor, authentication method, client address, user agent, and route
        from it. Public routes record a masked client address because nothing
        authenticated the caller. The token is always reset afterwards.
        """
        mask_ip = rule is not None and rule.policy == "public"
        token = current_audit_context.set(audit_context_from_request(request, mask_ip=mask_ip))
        try:
            await self._finish_with_org_bound(scope, receive, send, request, rule)
        finally:
            current_audit_context.reset(token)

    async def _finish_with_org_bound(
        self,
        scope: Any,
        receive: Callable[[], Awaitable[Any]],
        send: Callable[[Any], Awaitable[None]],
        request: Request,
        rule: RoutePermission | None,
    ) -> None:
        """Attach the active-org context, enforce org scope, then invoke the app.

        Routes classified as org-scoped (see ``org_scope.classify_route``)
        whose policy is role-based or ``authenticated`` require a resolved
        active organization: resolution failures become the mapped 4xx
        response, and role policies are evaluated against the caller's
        *effective org roles* (membership role expansion / PAT scopes /
        platform admin) instead of raw realm roles.

        Platform-scoped routes keep realm-role semantics; org attachment
        stays best-effort there (``/auth/me`` and ticket issuance still see
        it when available). ``public``/``service``/``custom`` policies
        never reach this method with a principal and are never org-enforced.

        The resolved org id is mirrored into the ``current_org_id``
        ContextVar for the duration of the request so ORM-level scoping
        guards see it; on platform routes it is also recorded in
        ``platform_request_org_id``. The tokens are always reset afterwards.
        """
        result = await self._attach_org_context(request)

        # The rule under org enforcement, or None when this request is not
        # org-enforced (platform route, no principal, or non-role policy).
        org_rule = (
            rule
            if (
                rule is not None
                and rule.policy in ("roles", "authenticated")
                and getattr(request.state, "principal", None) is not None
                and classify_route(request.url.path) == "org"
            )
            else None
        )

        if org_rule is not None:
            if isinstance(result, OrgResolutionError):
                if result.status_code == 403:
                    response = await self._deny(
                        request, org_rule, 403, result.detail, reason="org_resolution"
                    )
                else:
                    response = self._create_error_response(result.status_code, result.detail)
                await response(scope, receive, send)
                return
            if result is None:
                response = self._create_error_response(503, "Organization resolution unavailable")
                await response(scope, receive, send)
                return
            if result.is_platform_auditor and org_rule.action not in PLATFORM_AUDITOR_ACTIONS:
                # A platform auditor token reads the audit log of every
                # organization; it may not use the placeholder org for more.
                response = await self._deny(
                    request,
                    org_rule,
                    403,
                    "A platform auditor token may only read the audit log",
                    reason="platform_auditor_scope",
                    org_id=result.org_id,
                )
                await response(scope, receive, send)
                return
            if org_rule.policy == "roles":
                principal = request.state.principal
                effective = effective_org_roles(principal, result)
                if not (set(effective) & set(org_rule.required_roles)):
                    logger.warning(
                        f"Access denied: {principal.username} lacks org role for "
                        f"{request.method} {request.url.path} in org "
                        f"'{result.org_slug}' (effective: {sorted(effective)}, "
                        f"required: {sorted(org_rule.required_roles)})"
                    )
                    roles_str = " or ".join(sorted(org_rule.required_roles))
                    response = await self._deny(
                        request,
                        org_rule,
                        403,
                        f"Insufficient permissions. Required role: {roles_str}",
                        reason="org_role",
                        org_id=result.org_id,
                        required_roles=org_rule.required_roles,
                        effective_roles=effective,
                    )
                    await response(scope, receive, send)
                    return

        # Last, so only a caller the policy admits is asked to sign in again.
        step_up_response = await self._enforce_step_up(request, rule)
        if step_up_response is not None:
            await step_up_response(scope, receive, send)
            return

        org_ctx = result if not isinstance(result, OrgResolutionError) else None
        token = None
        shared_token = None
        platform_token = None
        if org_ctx is not None:
            token = current_org_id.set(org_ctx.org_id)
            if classify_route(request.url.path) == "platform":
                # A platform route acts platform-wide; mark the org so audit
                # entries do not take it as theirs (see emit_audit_log).
                platform_token = platform_request_org_id.set(org_ctx.org_id)
            if org_rule is not None:
                # Shared-org read fallback: interactive org-scoped requests
                # only. Platform routes (config exchange, platform sync,
                # org admin, ...) never get it, so platform-level org
                # bindings stay strictly single-org.
                shared_id = await self._resolve_shared_org_id(org_ctx)
                if shared_id is not None:
                    shared_token = shared_org_id.set(shared_id)
        try:
            await self.app(scope, receive, send)
        finally:
            if shared_token is not None:
                shared_org_id.reset(shared_token)
            if platform_token is not None:
                platform_request_org_id.reset(platform_token)
            if token is not None:
                current_org_id.reset(token)

    async def _attach_org_context(self, request: Request) -> OrgContext | OrgResolutionError | None:
        """Resolve and attach the active organization for this request.

        Returns the resolved OrgContext, an OrgResolutionError describing
        why resolution failed (enforced for org-scoped routes, logged
        otherwise), or None when no principal was established / the org
        lookup infrastructure was unavailable. In dev mode
        (``auth_disabled``) a default-org platform-admin context is
        synthesized without touching the database.
        """
        principal = getattr(request.state, "principal", None)
        if principal is None:
            return None

        settings = get_settings()
        if settings.auth_disabled:
            # Dev mode: default-org platform-admin context without touching
            # the DB — unless an explicit X-Org-Id header selects another org
            # (membership is not checked; the mock principal is a platform
            # admin), which keeps multi-org flows testable in dev.
            org_ctx = OrgContext(
                org_id=DEFAULT_ORG_ID,
                org_slug=DEFAULT_ORG_SLUG,
                org_name=DEFAULT_ORG_NAME,
                role="admin",
                is_platform_admin=True,
            )
            org_ref = request.headers.get(ORG_HEADER)
            if org_ref:
                try:
                    from .org_cache import get_org_by_ref

                    dev_org = await get_org_by_ref(org_ref, async_session_factory)
                    if dev_org is not None:
                        org_ctx = OrgContext(
                            org_id=dev_org.id,
                            org_slug=dev_org.slug,
                            org_name=dev_org.name,
                            role="admin",
                            is_platform_admin=True,
                        )
                except Exception as e:
                    logger.debug(f"Dev-mode org header lookup failed: {e}")
            request.state.org = org_ctx
            return org_ctx

        # Login-time user provisioning: JWT principals only (never PATs or
        # run tokens), throttled per subject, and never allowed to fail the request.
        is_pat = getattr(request.state, "auth_method", None) in ("pat", "run_token")
        if not is_pat and should_attempt_provisioning(principal.sub):
            try:
                from ..services.org_provisioning import (
                    ensure_user_provisioned,
                    maybe_auto_join_default_org,
                    reconcile_idp_memberships,
                )

                async with async_session_factory() as db:
                    user = await ensure_user_provisioned(db, principal)
                    # IdP-driven membership sync first; auto-join is the
                    # fallback only when the user still has no memberships.
                    await reconcile_idp_memberships(db, user, principal)
                    await maybe_auto_join_default_org(db, user, principal)
                    await db.commit()
            except Exception as e:
                logger.warning(f"User provisioning failed for {principal.username}: {e}")

        org_ref = request.headers.get(ORG_HEADER)
        pat_org_id = getattr(request.state, "pat_org_id", None)
        try:
            result = await resolve_org_context(
                principal,
                org_ref=org_ref,
                pat_org_id=pat_org_id,
                session_factory=async_session_factory,
            )
        except Exception as e:
            logger.debug(f"Org resolution unavailable for {principal.username}: {e}")
            return None

        if isinstance(result, OrgResolutionError):
            logger.debug(
                f"Org resolution failed for {principal.username}: "
                f"{result.status_code} {result.detail}"
            )
            # Stash the specific failure so a CurrentOrg dependency on a
            # platform-classified route surfaces the real 403/404/400 detail
            # instead of the generic "provide X-Org-Id" 400.
            request.state.org_error = result
            return result

        request.state.org = result
        return result

    async def _resolve_shared_org_id(self, org_ctx: OrgContext):
        """Resolve the designated shared org for the read fallback, or None.

        Returns the shared org's id only when some org carries the
        ``is_shared`` flag, that org is active, and it is not the caller's
        own active org (members of the shared org keep their normal
        single-org view with full role-based write access). Lookup failures
        disable the fallback for the request — never the request itself.
        """
        try:
            shared = await get_shared_org(async_session_factory)
        except Exception as e:
            logger.debug(f"Shared org lookup failed: {e}")
            return None
        if shared is None or shared.id == org_ctx.org_id:
            return None
        return shared.id

    async def _enforce_policy(
        self,
        request: Request,
        rule: RoutePermission,
    ) -> JSONResponse | None:
        """Enforce the appropriate policy based on the rule."""
        policy = rule.policy

        if policy == "disabled":
            # Kill switch set by an override: no caller passes, platform admins
            # included. The editor and the console's identity lookups refuse
            # this policy (PINNED_ACTIONS / UNDISABLEABLE_ACTIONS), so an admin
            # can always get back in and reallocate it.
            #
            # Recorded like every other 403. The check runs before
            # authentication, so the entry names the caller's address rather
            # than a principal — an endpoint an administrator switched off is
            # exactly the refusal an auditor asks about.
            logger.info(
                "Disabled by permission override: "
                f"{request.method} {mask_path_credentials(request.url.path)}"
            )
            return await self._deny(
                request,
                rule,
                403,
                "This endpoint is disabled by a permission override",
                reason="policy_disabled",
            )

        if policy == "public":
            request.state.auth_method = "public"
            return None

        if policy == "service":
            response = await self._enforce_service_identity(request, rule)
            if response is None:
                request.state.auth_method = "internal"
            return response

        if policy == "authenticated":
            result = await self._get_principal_or_error(request)
            if isinstance(result, JSONResponse):
                return result
            request.state.principal = result
            return None

        if policy == "roles":
            return await self._enforce_roles(request, rule)

        if policy == "target_org_roles":
            return await self._enforce_target_org_roles(request, rule)

        if policy == "custom":
            # Custom auth handled by the endpoint itself (e.g., SSE with TicketPrincipal)
            return None

        # Unknown policy - fail closed
        logger.error(f"Unknown policy '{policy}' for {request.method} {request.url.path}")
        return await self._deny(request, rule, 403, "Access denied", reason="unknown_policy")

    async def _enforce_service_identity(
        self,
        request: Request,
        rule: RoutePermission,
    ) -> JSONResponse | None:
        """Internal routes: a platform service's Keycloak token, for its own routes.

        See :mod:`apps.api.auth.service_identity`. A missing or bad token is
        refused without an identity to name (log only); a valid service
        calling a route of the other kind is refused and audited under it.
        """
        settings = get_settings()

        # Dev mode: allow all
        if settings.auth_disabled:
            logger.debug("Auth disabled, allowing internal request")
            return None

        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            logger.info(f"Missing service token: {request.method} {request.url.path}")
            return self._refuse_anonymous(
                request,
                401,
                "Missing service token",
                reason="service_token_missing",
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            # Off the event loop: a JWKS refresh is a blocking request to Keycloak.
            identity = await asyncio.to_thread(identify_service, token)
        except ServiceAuthUnavailable:
            return self._create_error_response(
                503,
                "Authentication service temporarily unavailable",
                headers={"Retry-After": "30"},
            )
        except ServiceTokenRejected as exc:
            logger.warning(
                f"Service token refused ({exc.reason}): {request.method} {request.url.path}"
            )
            return self._refuse_anonymous(
                request,
                401,
                exc.detail,
                reason=exc.reason,
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not service_may_call(identity.kind, request.method, rule.path_pattern):
            logger.warning(
                f"Service '{identity.kind}' may not call {request.method} {request.url.path}"
            )
            return await self._deny(
                request,
                rule,
                403,
                "This service may not call this route",
                reason="service_route_forbidden",
                actor_sub=identity.actor_sub,
                actor_username=identity.client_id,
                auth_method=AuditAuthMethod.INTERNAL,
            )

        request.state.service_identity = identity
        return None

    async def _enforce_target_org_roles(
        self,
        request: Request,
        rule: RoutePermission,
    ) -> JSONResponse | None:
        """Authorize against the org named by the route's ``{org_ref}`` parameter.

        Unlike org-scoped routes (which evaluate the caller's *active* org),
        organization-administration routes name their target in the path — an
        admin of org A must administer A regardless of which org is active, and
        being active in A must never grant B. Platform admins always pass;
        everyone else needs a membership in the target org (with the ``admin``
        role when the rule requires it). Unknown org refs fall through so the
        handler returns its 404 instead of leaking existence via 403.
        """
        result = await self._get_principal_or_error(request)
        if isinstance(result, JSONResponse):
            return result
        request.state.principal = result

        if is_platform_admin(result):
            return None

        org_ref = extract_path_param(rule.path_pattern, request.url.path, "org_ref")
        if org_ref is None:
            # A target-org rule without an {org_ref} parameter is a registry
            # misconfiguration — fail closed.
            logger.error(
                "target_org rule without org_ref parameter: %s %s",
                request.method,
                request.url.path,
            )
            return await self._deny(
                request, rule, 403, "Access denied", reason="target_org_rule_misconfigured"
            )

        org = await get_org_by_ref(org_ref, async_session_factory)
        if org is None:
            return None

        role = await get_membership_role(result.sub, org.id, async_session_factory)
        if role is None:
            return await self._deny(
                request,
                rule,
                403,
                "Not a member of this organization",
                reason="not_a_member",
                org_id=org.id,
                required_roles=rule.required_roles,
            )
        if rule.required_roles and role not in rule.required_roles:
            return await self._deny(
                request,
                rule,
                403,
                "Organization admin role required",
                reason="org_role",
                org_id=org.id,
                required_roles=rule.required_roles,
                effective_roles=[role],
            )
        return None

    async def _enforce_roles(
        self,
        request: Request,
        rule: RoutePermission,
    ) -> JSONResponse | None:
        """Enforce role-based access control."""
        result = await self._get_principal_or_error(request)

        if isinstance(result, JSONResponse):
            return result

        request.state.principal = result

        # Org-scoped routes defer the role decision to _finish_with_org,
        # where the caller's *effective org roles* (membership expansion /
        # PAT scopes / platform admin) are evaluated instead of realm roles.
        # Authentication has already succeeded at this point.
        if classify_route(request.url.path) == "org":
            return None

        # Bound PAT scopes are organization-local. In particular, their
        # ``admin`` scope must not satisfy an admin policy on a platform route.
        # Org routes returned above and evaluate those scopes against the
        # active organization in ``_finish_with_org``.
        available_roles = set(result.all_roles)
        if "admin" in available_roles and not is_platform_admin(result):
            available_roles.remove("admin")

        if not (available_roles & set(rule.required_roles)):
            logger.warning(
                f"Access denied: {result.username} lacks required roles {rule.required_roles} "
                f"(has platform roles: {sorted(available_roles)}) for "
                f"{request.method} {request.url.path}"
            )
            roles_str = " or ".join(sorted(rule.required_roles))
            return await self._deny(
                request,
                rule,
                403,
                f"Insufficient permissions. Required role: {roles_str}",
                reason="platform_role",
                required_roles=rule.required_roles,
                effective_roles=available_roles,
            )

        return None

    async def _enforce_step_up(
        self,
        request: Request,
        rule: RoutePermission | None,
    ) -> JSONResponse | None:
        """Refuse a route that needs step-up authentication unless the sign-in is recent.

        Runs after every role and organization check, for the routes the
        registry marks ``step_up``. A person must have signed in within
        ``HEGEMONY_STEP_UP_MAX_AGE_SECONDS`` (the token's ``auth_time``);
        otherwise the answer is 401 with the ``insufficient_user_authentication``
        challenge of RFC 9470, naming the ``max_age`` to sign in again with.
        The web app does that and repeats the request.

        A personal access token or a service account cannot sign in again, so
        it is refused with 403 unless ``HEGEMONY_STEP_UP_ALLOW_TOKENS`` is set.
        The 403 is recorded like any other; the 401 is the ordinary first half
        of a step-up, so it is logged and not audited. Dev mode
        (``HEGEMONY_AUTH_DISABLED``) has no sign-in and passes.
        """
        if rule is None or not rule.step_up:
            return None
        principal = getattr(request.state, "principal", None)
        refusal = step_up_refusal(principal, getattr(request.state, "auth_method", None))
        if refusal is None:
            return None
        if refusal == "no_principal":
            # The registry refuses step_up on policies that establish no
            # principal, so this is a misconfigured ad-hoc rule: fail closed.
            logger.error(
                "step-up rule without a principal: %s %s", request.method, request.url.path
            )
            return await self._deny(
                request, rule, 403, "Access denied", reason="step_up_rule_misconfigured"
            )
        assert principal is not None
        if refusal == "token":
            logger.warning(
                f"Step-up refused: {principal.username} called "
                f"{request.method} {request.url.path} with a token or service account"
            )
            return await self._deny(
                request,
                rule,
                403,
                "This action needs a fresh sign-in, which an access token or a "
                "service account cannot give",
                reason="step_up_token",
            )

        max_age = get_settings().step_up_max_age_seconds
        if refusal == "no_auth_time":
            logger.warning(
                f"Step-up required: the token of {principal.username} carries no auth_time "
                f"claim for {request.method} {request.url.path}"
            )
        elif refusal == "future_auth_time":
            logger.warning(
                f"Step-up required: the token of {principal.username} carries an auth_time "
                f"in the future for {request.method} {request.url.path}"
            )
        else:
            logger.info(
                f"Step-up required: {principal.username} signed in more than {max_age}s ago "
                f"for {request.method} {request.url.path}"
            )
        response = JSONResponse(
            status_code=401,
            content={
                "detail": "This action needs a fresh sign-in",
                "code": STEP_UP_CODE,
                "max_age": max_age,
            },
        )
        response.headers["WWW-Authenticate"] = step_up_challenge(max_age)
        return response

    async def _get_principal_or_error(self, request: Request) -> Principal | JSONResponse:
        """Extract and validate the principal from the request.

        Returns explicit error responses for different failure modes to maintain
        consistency with get_current_principal dependency behavior:
        - 503 + Retry-After for JWKS/infrastructure errors
        - 401 with specific messages for expired/invalid tokens
        - 401 generic for missing token

        Returns:
            Principal if valid auth present, or error Response
        """
        settings = get_settings()

        # Dev mode: return mock principal
        if settings.auth_disabled:
            logger.debug("Auth disabled, returning mock principal")
            request.state.auth_method = "dev_bypass"
            return Principal(
                sub="dev-user",
                username="dev",
                email="dev@localhost",
                realm_roles=["admin", "editor", "operator", "auditor"],
                client_roles=["admin"],
                groups=[],
                is_service_account=False,
            )

        # Get Authorization header
        auth_header = request.headers.get("Authorization")
        if not auth_header:
            return self._refuse_anonymous(
                request,
                401,
                "Missing authentication token",
                reason="missing_token",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Parse the token: Bearer everywhere; Basic only on the Terraform/OpenTofu
        # state backend paths, because the tools' http backend can send nothing
        # else. There the credential carries a PAT or a run step's token.
        parts = auth_header.split()
        state_backend = is_state_backend_path(request.url.path)
        challenge = STATE_BACKEND_CHALLENGE if state_backend else "Bearer"
        basic = len(parts) == 2 and parts[0].lower() == "basic" and state_backend
        if not basic and (len(parts) != 2 or parts[0].lower() != "bearer"):
            return self._refuse_anonymous(
                request,
                401,
                "Invalid authorization header format",
                reason="invalid_authorization_header",
                headers={"WWW-Authenticate": challenge},
            )

        token = basic_auth_token(parts[1]) if basic else parts[1]
        if not token:
            return self._refuse_anonymous(
                request,
                401,
                "Invalid authorization header format",
                reason="invalid_authorization_header",
                headers={"WWW-Authenticate": challenge},
            )

        # Run step token branch: a tf.* step's container, on its one state only.
        if token.startswith(RUN_TOKEN_PREFIX):
            if not state_backend:
                return self._refuse_anonymous(
                    request,
                    401,
                    "Run tokens are only accepted by the state backend",
                    reason="run_token_wrong_route",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await self._validate_run_token(request, token)

        # Personal Access Token branch (opaque, server-issued)
        if token.startswith(TOKEN_PREFIX):
            return await self._validate_pat(request, token)

        if basic:
            return self._refuse_anonymous(
                request,
                401,
                "Basic authentication needs an access token as the password",
                reason="invalid_authorization_header",
                headers={"WWW-Authenticate": challenge},
            )

        # Get validator
        validator = get_jwt_validator()
        if validator is None:
            logger.error("JWT validator not configured")
            return self._create_error_response(
                503,
                "Authentication service not configured",
                headers={"Retry-After": "30"},
            )

        # Validate token
        try:
            principal = validator.validate_token(token)
            logger.debug(f"Authenticated: {principal.username} (roles: {principal.all_roles})")
            request.state.auth_method = "jwt"
            return principal

        except PyJWKClientError as e:
            # Network/infrastructure error - Keycloak unreachable, DNS failure, etc.
            logger.error(f"JWKS fetch failed (Keycloak unreachable?): {e}")
            return self._create_error_response(
                503,
                "Authentication service temporarily unavailable",
                headers={"Retry-After": "30"},
            )

        except jwt.exceptions.ExpiredSignatureError:
            logger.debug("Token expired")
            return self._refuse_anonymous(
                request,
                401,
                "Token expired",
                reason="jwt_expired",
                headers={"WWW-Authenticate": "Bearer"},
            )

        except jwt.exceptions.InvalidTokenError as e:
            # Covers InvalidAudienceError, InvalidIssuerError, DecodeError, etc.
            logger.warning(f"Token validation failed: {e}")
            return self._refuse_anonymous(
                request,
                401,
                "Invalid or expired token",
                reason="jwt_invalid",
                headers={"WWW-Authenticate": "Bearer"},
            )

    async def _validate_pat(self, request: Request, token: str) -> Principal | JSONResponse:
        """Validate a Personal Access Token (PAT) bearer token.

        Looks up the token by HMAC-SHA-256 digest, verifies it is not revoked
        or expired, and returns a Principal whose realm_roles are the token's
        scopes. Marks ``request.state.auth_method = "pat"`` so PAT-management
        endpoints can refuse PAT-authenticated callers. A revoked or expired
        token still names its owner, so that refusal is recorded in the
        audit log attributed to the token; an unknown token is log-only.
        """
        from datetime import UTC, datetime

        rule = getattr(request.state, "rbac_rule", None)
        candidates = token_hash_candidates(token)
        token_hash = candidates[0]

        async with async_session_factory() as db:
            result = await db.execute(
                select(PersonalAccessToken).where(PersonalAccessToken.token_hash.in_(candidates))
            )
            pat = result.scalar_one_or_none()

            if pat is None:
                logger.warning("PAT not found")
                return self._refuse_anonymous(
                    request,
                    401,
                    "Invalid or expired token",
                    reason="pat_unknown",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            if pat.revoked_at is not None:
                logger.warning(f"PAT {pat.id} is revoked")
                return await self._deny(
                    request,
                    rule,
                    401,
                    "Invalid or expired token",
                    reason="pat_revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                    org_id=pat.org_id,
                    actor_sub=f"pat:{pat.id}",
                    actor_username=pat.user_username,
                    auth_method=AuditAuthMethod.PAT,
                )

            if pat.expires_at is not None:
                expires_at = pat.expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
                if expires_at <= datetime.now(UTC):
                    logger.debug(f"PAT {pat.id} expired")
                    return await self._deny(
                        request,
                        rule,
                        401,
                        "Token expired",
                        reason="pat_expired",
                        headers={"WWW-Authenticate": "Bearer"},
                        org_id=pat.org_id,
                        actor_sub=f"pat:{pat.id}",
                        actor_username=pat.user_username,
                        auth_method=AuditAuthMethod.PAT,
                    )

            scopes = list(pat.scopes or [])
            principal = Principal(
                sub=f"pat:{pat.id}",
                username=pat.user_username,
                email=None,
                realm_roles=scopes,
                client_roles=[],
                groups=[],
                is_service_account=False,
                platform_admin=pat.org_id is None and "admin" in scopes,
                platform_auditor=is_platform_auditor_token(pat.org_id, scopes),
            )
            request.state.auth_method = "pat"
            request.state.pat_id = pat.id
            # Org binding: a bound PAT locks the request to its org; NULL =
            # platform PAT (X-Org-Id selects). Consumed by resolve_org_context.
            request.state.pat_org_id = pat.org_id

            if pat.token_hash != token_hash:
                # Stored under the pepper being rotated out.
                await move_to_current_pepper(db, pat.id, token_hash)
            await touch_last_used(db, token_hash)
            return principal

    async def _validate_run_token(self, request: Request, token: str) -> Principal | JSONResponse:
        """Validate a run step's token (``hgm_run_…``) on a state backend path.

        The token acts for its run's organization (bound like an org PAT) with
        the editor role, which tf_state:read and tf_state:write default to, and
        the state router limits it to its one state.
        An unknown, revoked or expired token, or one whose run ended longer
        ago than the run-end grace period, is refused. A known token still
        names its run and step, so that refusal is recorded in the audit log
        attributed to them, as for a PAT; an unknown token is log-only.
        """
        async with async_session_factory() as db:
            result = await validate_run_token(
                db, token, run_end_grace_seconds=get_settings().run_token_end_grace_seconds
            )
        if isinstance(result, RunTokenRefusal):
            headers = {"WWW-Authenticate": STATE_BACKEND_CHALLENGE}
            if result.run_id is None or result.step_id is None:
                # Semgrep FP: logs a fixed refusal code, never the token.
                # nosemgrep: python-logger-credential-disclosure
                logger.warning("Run token refused: %s", result.reason)
                return self._refuse_anonymous(
                    request, 401, "Invalid or expired token", reason=result.reason, headers=headers
                )
            # Semgrep FP: logs the token's row id and a fixed refusal code, never the token.
            logger.warning(  # nosemgrep: python-logger-credential-disclosure
                "Run token %s of %s (%s) refused on %s %s: %s",
                result.token_id,
                run_step_ref(result.run_id, result.step_id),
                result.scope,
                request.method,
                request.url.path,
                result.reason,
                extra={
                    "reason": result.reason,
                    "token_id": str(result.token_id),
                    "run_id": str(result.run_id),
                    "step_id": result.step_id,
                    "scope": result.scope,
                },
            )
            return await self._deny(
                request,
                getattr(request.state, "rbac_rule", None),
                401,
                "Invalid or expired token",
                reason=result.reason,
                headers=headers,
                org_id=result.org_id,
                actor_sub=f"run:{result.run_id}",
                actor_username=run_step_ref(result.run_id, result.step_id),
                auth_method=AuditAuthMethod.RUN_TOKEN,
            )
        request.state.auth_method = "run_token"
        request.state.run_token = result
        # Org binding, exactly as for an org-bound PAT (consumed by resolve_org_context).
        request.state.pat_org_id = result.org_id
        return Principal(
            sub=f"run:{result.run_id}",
            username=run_step_ref(result.run_id, result.step_id),
            email=None,
            realm_roles=["editor"],
            client_roles=[],
            groups=[],
            is_service_account=True,
            platform_admin=False,
        )

    async def _deny(
        self,
        request: Request,
        rule: RoutePermission | None,
        status_code: int,
        detail: str,
        *,
        reason: str,
        headers: dict[str, str] | None = None,
        org_id: UUID | None = None,
        required_roles: Any = (),
        effective_roles: Any = (),
        actor_sub: str | None = None,
        actor_username: str | None = None,
        auth_method: AuditAuthMethod | None = None,
    ) -> JSONResponse:
        """Record the refusal in the audit log, then build its response.

        See :mod:`apps.api.auth.access_audit`. The module's session factory
        is handed over explicitly so a test that redirects the middleware's
        sessions sees the denial rows too.
        """
        await record_access_denied(
            request,
            rule,
            status_code=status_code,
            reason=reason,
            detail=detail,
            org_id=org_id,
            required_roles=required_roles,
            effective_roles=effective_roles,
            actor_sub=actor_sub,
            actor_username=actor_username,
            auth_method=auth_method,
            session_factory=async_session_factory,
        )
        return self._create_error_response(status_code, detail, headers)

    def _refuse_anonymous(
        self,
        request: Request,
        status_code: int,
        detail: str,
        *,
        reason: str,
        headers: dict[str, str] | None = None,
    ) -> JSONResponse:
        """An authentication failure with no identity to attribute: log-only."""
        log_auth_failure(
            request,
            getattr(request.state, "rbac_rule", None),
            status_code=status_code,
            reason=reason,
            detail=detail,
        )
        return self._create_error_response(status_code, detail, headers)

    def _create_error_response(
        self,
        status_code: int,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> JSONResponse:
        """Create a consistent error response."""
        response = JSONResponse(
            status_code=status_code,
            content={"detail": detail},
        )
        if headers:
            for key, value in headers.items():
                response.headers[key] = value
        return response
