# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform container registry: its token endpoint and the steps' grants.

The platform registry (zot, see the ``registry`` compose overlay) has no
users of its own. It runs with bearer authentication from the Docker token
specification and names ``GET /registry/token`` as its token endpoint: a
client without a token gets a 401 from zot whose challenge says where to
fetch one and for which scope, fetches it here with its own credential
(HTTP Basic, the password being a run step's token), and repeats its
request with the signed token. zot verifies the signature with the public
key the API writes for it when the extension starts and checks the token's
``access`` claim against the repository and action of every request; this
route decides what goes into that claim
(:mod:`hegemony_registry.services.registry_tokens` holds the policy). Insufficient scope is zot's 401 with a fresh challenge,
not an answer of this API.

The credential is a run step's token (``hgm_run_…``, a platform run token:
:mod:`apps.api.services.run_tokens`) with scope ``registry:step:<org slug>``,
minted when the worker asks for a container step's access (``POST
/internal/runs/{run_id}/step-access``, which calls this extension's step-access
hook, :func:`registry_step_access`) before the step starts, and revoked when
the step ends. It may pull from the
organization's own namespace (``orgs/<slug>/…``), from the shared
organization's and from ``global/…``, and push only into the organization's
cache: ``orgs/<slug>/<upstream host>/…``, the copies the step keeps of the
images it pulls. A step that builds an image (``container.build``) asks for
the build scope instead, ``registry:build:<org slug>`` (``"builds_images":
true`` in the request): everything above, plus push on the organization's own image
names, ``orgs/<slug>/<name>``. Nothing else is granted to a step: never a
delete, never the catalog, never another organization or ``global``.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.openapi.models import HTTPBase as HTTPBaseModel
from fastapi.responses import JSONResponse
from fastapi.security.base import SecurityBase
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.access_audit import log_auth_failure, record_access_denied
from apps.api.db import get_db
from apps.api.models import Organization
from apps.api.services.run_tokens import (
    RunTokenPrincipal,
    RunTokenRefusal,
    lock_run_for_token,
    mint_run_token,
    revoke_run_token,
    run_step_ref,
    validate_run_token,
)
from apps.api.services.statuses import TERMINAL_RUN_STATUSES
from packages.core.enums import AuditAuthMethod
from packages.core.extensions import (
    ExtensionContext,
    ImageBuildAccess,
    ImageCacheAccess,
    RegistryLogin,
    StepAccess,
    StepAccessRefused,
    StepAccessRequest,
)
from packages.core.settings import get_settings

from ..services.registry_tokens import (
    GLOBAL_NAMESPACE,
    REGISTRY_REALM,
    REGISTRY_SERVICE,
    Access,
    RegistryTokenKeyError,
    TokenSigner,
    build_scope,
    grant,
    is_registry_scope,
    org_namespace,
    parse_scope,
    signer_for,
    step_scope,
)
from ..settings import RegistrySettings, registry_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/registry", tags=["registry"])

CHALLENGE = f'Basic realm="{REGISTRY_REALM}"'
#: The OpenAPI security scheme of the token endpoint: HTTP Basic, the run token as password.
REGISTRY_RUN_TOKEN_SCHEME = "RegistryRunToken"
#: The user name a step sends with its token (any name works; this one reads well in logs).
RUN_TOKEN_USERNAME = "hegemony-run"


class _RunTokenCredential(SecurityBase):
    """Names the token endpoint's credential in the API contract; the handler checks it.

    Not one of the API's bearer-token routes: the credential is a run token
    as the HTTP Basic password, so the contract names that scheme instead of
    the default one. It reads nothing itself: a request without the
    credential gets the registry's own challenge from the handler.
    """

    def __init__(self) -> None:
        self.model = HTTPBaseModel(
            scheme="basic",
            description=(
                "A container step's registry run token as the password; the user name is not read."
            ),
        )
        self.scheme_name = REGISTRY_RUN_TOKEN_SCHEME

    async def __call__(self) -> None:
        return None


_RUN_TOKEN_CREDENTIAL = _RunTokenCredential()


# ---------------------------------------------------------------------------
# Request shapes
# ---------------------------------------------------------------------------


class RegistryTokenResponse(BaseModel):
    """A bearer token for the registry, as the Docker token specification lays it out."""

    token: str
    access_token: str = Field(description="The same token, under the OAuth2 name.")
    expires_in: int = Field(description="Seconds until the token expires.")
    issued_at: str = Field(description="When the token was issued (RFC 3339).")


@dataclass(frozen=True, slots=True)
class TokenHolder:
    """Whose credential the token endpoint saw: a subject for the token and its scope."""

    subject: str
    scope: str
    run_id: UUID | None = None
    step_id: str | None = None


def _basic_token(header: str) -> str | None:
    """The password field of a Basic credential (a run token), or None when the header is not one."""
    scheme, _, value = header.strip().partition(" ")
    if scheme.lower() != "basic" or not value:
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    _user, separator, token = decoded.partition(":")
    if not separator or not token:
        return None
    return token


async def shared_org_slug(db: AsyncSession) -> str | None:
    """The active shared organization's slug, if one is designated."""
    return await db.scalar(
        select(Organization.slug).where(
            Organization.is_shared.is_(True), Organization.is_active.is_(True)
        )
    )


def _errors(status_code: int, code: str, message: str, **headers: str) -> JSONResponse:
    """An error in the distribution API's shape, which registry clients read."""
    return JSONResponse(
        status_code=status_code,
        content={"errors": [{"code": code, "message": message}]},
        headers=headers,
    )


def _challenge() -> JSONResponse:
    return _errors(
        401, "UNAUTHORIZED", "a live run token is required", **{"WWW-Authenticate": CHALLENGE}
    )


async def _record_refusal(
    request: Request, refused: RunTokenPrincipal | RunTokenRefusal, reason: str
) -> None:
    """Record a refused credential as the RBAC middleware does for the routes it checks.

    The route has the ``custom`` policy, so the middleware leaves the
    credential, and with it the record of a failed login, to this endpoint. A
    token that names a run step gets an audit entry; an unknown one names
    nobody and goes to the audit log stream only.
    """
    rule = getattr(request.state, "rbac_rule", None)
    detail = "a live run token is required"
    if refused.run_id is None or refused.step_id is None:
        log_auth_failure(request, rule, status_code=401, reason=reason, detail=detail)
        return
    await record_access_denied(
        request,
        rule,
        status_code=401,
        reason=reason,
        detail=detail,
        org_id=refused.org_id,
        actor_sub=f"run:{refused.run_id}",
        actor_username=run_step_ref(refused.run_id, refused.step_id),
        auth_method=AuditAuthMethod.RUN_TOKEN,
    )


async def evaluate_token_request(
    *,
    authorization: str,
    service: str | None,
    scopes: Sequence[str],
    signer: TokenSigner,
    holder_of: Callable[[str], Awaitable[TokenHolder | None]],
    shared_slug: Callable[[], Awaitable[str | None]],
) -> Response:
    """The token endpoint's answer, given the request and two lookups.

    ``holder_of`` maps the Basic credential's password field, a run token,
    to whose it is and its scope (None: unknown, revoked or expired);
    ``shared_slug`` names the shared organization. The route binds both to
    the database; the CI round trip's stub binds them to a fixed table, so
    zot is exercised against the same grant policy.
    """
    if service is not None and service != REGISTRY_SERVICE:
        return _errors(
            400,
            "UNSUPPORTED",
            f"unknown service {service!r}; this endpoint serves {REGISTRY_SERVICE}",
        )
    token = _basic_token(authorization)
    if token is None:
        return _challenge()
    holder = await holder_of(token)
    if holder is None:
        return _challenge()
    granted: list[Access] = []
    denied: list[str] = []
    shared: str | None = None
    shared_known = False
    for raw in scopes:
        requested = parse_scope(raw)
        if requested is None:
            denied.append(raw)
            continue
        if not shared_known:
            shared = await shared_slug()
            shared_known = True
        allowed = grant(holder.scope, requested, shared_slug=shared)
        if allowed is None:
            denied.append(raw)
            continue
        if allowed.actions != requested.actions:
            denied.append(f"{raw} (granted {','.join(allowed.actions)})")
        granted.append(allowed)
    if denied:
        # Semgrep FP: logs the holder and the scopes left out, never the token.
        logger.info(  # nosemgrep: python-logger-credential-disclosure
            "Registry token for %s leaves out %s (scope %s)",
            holder.subject,
            ", ".join(denied),
            holder.scope,
            extra={
                "run_id": str(holder.run_id or ""),
                "step_id": holder.step_id or "",
                "scope": holder.scope,
                "denied": denied,
            },
        )
    return JSONResponse(signer.token_response(subject=holder.subject, access=granted))


# ---------------------------------------------------------------------------
# The token endpoint
# ---------------------------------------------------------------------------


@router.get(
    "/token",
    response_model=RegistryTokenResponse,
    responses={
        200: {"description": "A bearer token carrying the granted part of the requested scopes"},
        400: {"description": "Not this registry's service name"},
        401: {"description": "No live run token in the Basic credential; carries the challenge"},
        404: {"description": "The registry extension is not enabled"},
        503: {"description": "The registry's token signing key is not set up"},
    },
    dependencies=[Depends(_RUN_TOKEN_CREDENTIAL)],
)
async def issue_registry_token(
    request: Request,
    service: str | None = Query(default=None, description="Must name this registry."),
    scope: list[str] = Query(
        default=[],
        description=(
            "`repository:<name>:<actions>` from zot's challenge, repeatable. The token "
            "carries the part each scope the credential is entitled to; a scope it is "
            "not is left out and zot refuses the request."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Issue a registry bearer token to a container step.

    The registry (zot) sends clients here. The credential is a run step's
    registry token as the Basic password; the version check needs no scope
    and gets a token with none, pulls need a readable namespace, pushes are
    limited to the organization's cache (and, for a build step's token, its
    own image names), and deletes are never granted.
    """
    try:
        signer = signer_for(registry_settings().token_key)
    except RegistryTokenKeyError:
        logger.error("Platform registry: no token signing key; set HEGEMONY_REGISTRY_TOKEN_KEY")
        return _errors(503, "UNAVAILABLE", "the registry's token signing key is not set up")
    grace_seconds = get_settings().run_token_end_grace_seconds

    shared: list[str | None] = []

    async def shared_slug() -> str | None:
        if not shared:
            shared.append(await shared_org_slug(db))
        return shared[0]

    async def holder_of(token: str) -> TokenHolder | None:
        result = await validate_run_token(db, token, run_end_grace_seconds=grace_seconds)
        if isinstance(result, RunTokenRefusal):
            # Semgrep FP: logs a fixed refusal code and ids, never the token.
            logger.info(  # nosemgrep: python-logger-credential-disclosure
                "Registry token refused: %s",
                result.reason,
                extra={"reason": result.reason, "token_id": str(result.token_id or "")},
            )
            await _record_refusal(request, result, result.reason)
            return None
        if not is_registry_scope(result.scope):
            # A live run token of another kind (a managed-state step's) is
            # not a registry credential.
            # Semgrep FP: logs the run and step and the kind of token held, never the token.
            logger.info(  # nosemgrep: python-logger-credential-disclosure
                "Registry token refused: %s holds a %s token, not a registry one",
                run_step_ref(result.run_id, result.step_id),
                result.scope.partition(":")[0],
                extra={"run_id": str(result.run_id), "step_id": result.step_id},
            )
            await _record_refusal(request, result, "run_token_wrong_route")
            return None
        return TokenHolder(
            subject=run_step_ref(result.run_id, result.step_id),
            scope=result.scope,
            run_id=result.run_id,
            step_id=result.step_id,
        )

    authorization = request.headers.get("Authorization", "")
    # Another registry's service name is answered 400 before the credential is read.
    ours = service is None or service == REGISTRY_SERVICE
    if ours and authorization and _basic_token(authorization) is None:
        log_auth_failure(
            request,
            getattr(request.state, "rbac_rule", None),
            status_code=401,
            reason="invalid_authorization_header",
            detail="not a Basic credential with a password",
        )
    return await evaluate_token_request(
        authorization=authorization,
        service=service,
        scopes=scope,
        signer=signer,
        holder_of=holder_of,
        shared_slug=shared_slug,
    )


@router.post("/token", include_in_schema=False)
async def oauth2_token_not_offered() -> Response:
    """Tell a client that this token endpoint has no OAuth2 form, so it uses GET.

    containerd and BuildKit first POST a login here (the optional OAuth2 form
    of the Docker token specification). The specification's answer of a server
    without it is 404 to the POST, on which they repeat the request as GET.
    The login in the form is not read: only GET checks one and issues a token.
    """
    return _errors(404, "UNSUPPORTED", "no OAuth2 token requests here; use GET")


# ---------------------------------------------------------------------------
# A container step's access: the extension's step-access hooks
# ---------------------------------------------------------------------------


async def registry_step_access(
    context: ExtensionContext, db: AsyncSession, request: StepAccessRequest
) -> StepAccess | None:
    """Issue a container step's token for the platform registry, with what it reaches.

    A step that builds an image gets the build scope: push on the
    organization's own image names too, and the build target. The platform
    commits.
    """
    settings: RegistrySettings = context.extension_settings or registry_settings()
    run = await lock_run_for_token(db, UUID(request.run_id))
    if run is None or run.status in TERMINAL_RUN_STATUSES:
        raise StepAccessRefused("the run has ended")
    shared = await shared_org_slug(db)
    scope = build_scope(request.org_slug) if request.builds_images else step_scope(request.org_slug)
    token, row = await mint_run_token(
        db,
        run,
        step_id=request.step_id,
        scope=scope,
        ttl_seconds=request.ttl_seconds,
    )
    read_namespaces = [org_namespace(shared)] if shared and shared != request.org_slug else []
    read_namespaces.append(GLOBAL_NAMESPACE)
    # Semgrep FP: logs the token's row id, never the token.
    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "Platform registry: token %s (%s) issued to step %s of run %s, expiring %s",
        row.id,
        scope,
        request.step_id,
        request.run_id,
        row.expires_at.isoformat(),
        extra={
            "token_id": str(row.id),
            "run_id": request.run_id,
            "step_id": request.step_id,
            "org_slug": request.org_slug,
            "scope": scope,
            "expires_at": row.expires_at.isoformat(),
        },
    )
    host = context.settings.registry_host.strip()
    namespace = org_namespace(request.org_slug)
    return StepAccess(
        handle=str(row.id),
        logins=(RegistryLogin(registry=host, username=RUN_TOKEN_USERNAME, password=token),),
        image_cache=ImageCacheAccess(
            registry=host,
            api_url=settings.url,
            namespace=namespace,
            read_namespaces=tuple(read_namespaces),
        ),
        image_build=(
            ImageBuildAccess(registry=host, namespace=namespace, push=True)
            if request.builds_images
            else None
        ),
    )


async def registry_revoke_step_access(
    context: ExtensionContext, db: AsyncSession, run_id: str, handle: str
) -> None:
    """Revoke a container step's registry token once the step has ended; the platform commits."""
    await revoke_run_token(db, UUID(run_id), UUID(handle))
