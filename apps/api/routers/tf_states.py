# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Managed Terraform/OpenTofu state: the tools' HTTP backend and its management API.

Tool-facing (the ``http`` backend, configured with ``lock_method=POST`` and
``unlock_method=DELETE``):

- ``GET  /tf-states/{name}/state``   latest state, or 204 when none is stored
- ``POST /tf-states/{name}/state``   store a new version (``?ID=<lock id>`` when locked)
- ``POST /tf-states/{name}/lock``    take the lock; 423 with the holder's lock info
- ``DELETE /tf-states/{name}/lock``  release it; an empty or ID-only body is a force unlock

These two paths also accept HTTP Basic authentication, because that is all
the tools can send: the password is a personal access token or a run step's
token (``hgm_run_…``), which is limited to one state.

Management (people): list states and versions, import a state file as a
new state, download a version, roll back, force-unlock, delete. Internal
(the worker): issue and revoke a run step's token, and end a run's hold
early when its apply has nothing to apply.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from packages.core.enums import (
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    TfStateEventKind,
    TfStateEventOperation,
)
from packages.core.settings import get_settings

from ..audit import emit_audit_log, emit_audit_log_now, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal, lookup_permission
from ..auth.org_resolution import effective_org_roles
from ..db import get_db
from ..internal_idempotency import no_store
from ..models import Run, TfState, TfStateEvent, TfStateVersion
from ..schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from ..services.run_tokens import (
    RunTokenPrincipal,
    lock_run_for_token,
    mint_run_token,
    run_step_ref,
)
from ..services.statuses import TERMINAL_RUN_STATUSES
from ..services.tf_state import events as state_events, store
from ..services.tf_state.keys import PlatformKeyResolver, key_source
from ..services.tf_state.lifecycle import end_hold_early, end_step_state_access
from ..services.tf_state.store import StateActor, StateLimits, TfStateError, state_scope
from ..utils.request_body import read_bounded_body

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tf-states", tags=["tf-states"])
internal_router = APIRouter(prefix="/internal", tags=["internal"])

#: Username the platform gives run steps for Basic authentication (any
#: non-empty value works; the tools send no credentials without one).
RUN_TOKEN_USERNAME = "hegemony-run"

_STATE_AUDIT_FIELDS = ("name", "latest_version", "serial", "lineage", "client_encrypted")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class TfStateLock(BaseModel):
    """The current lock: the tool's lock info and who took it."""

    id: str
    operation: str | None = None
    who: str | None = None
    created: str | None = None
    locked_at: datetime | None = None
    locked_by: str | None = None
    locked_by_run_id: UUID | None = None


class TfStateHold(BaseModel):
    """A run holding the state from its plan until its apply."""

    id: str = Field(description="The ID a force unlock of the hold names (`hold-<run id>`).")
    run_id: UUID
    step_id: str | None = Field(default=None, description="The plan step that took the hold.")
    held_at: datetime | None = None


class TfStateRead(BaseModel):
    """A managed state's metadata (never its content)."""

    id: UUID = Field(description="What the audit log records the state as (`resource_id`).")
    name: str
    latest_version: int
    serial: int | None
    lineage: str | None
    client_encrypted: bool = Field(
        description="OpenTofu encrypted the state itself; its serial and lineage are unreadable."
    )
    size_bytes: int | None
    created_at: datetime
    updated_at: datetime | None
    lock: TfStateLock | None
    hold: TfStateHold | None = Field(
        default=None,
        description=(
            "A run holding the state from its plan until its apply: meanwhile only that "
            "run's steps may lock or write it."
        ),
    )


class TfStateEventRead(BaseModel):
    """One entry of a state's lock activity: a lock taken, released or refused."""

    id: UUID
    ts: datetime
    kind: TfStateEventKind = Field(
        description=(
            "`locked`, `unlocked` (by a caller), `released` (by the platform: the step's "
            "container is gone, the run ended, a dead step's lock was taken over) or "
            "`refused` (a lock, unlock, write or read the state turned down)."
        )
    )
    operation: TfStateEventOperation = Field(
        description="What the entry is about: `lock`, `hold`, `unlock`, `write` or `read`."
    )
    tool_operation: str | None = Field(
        default=None,
        description="The tool's own operation from the lock document (`OperationTypeApply`).",
    )
    actor: str | None = Field(
        default=None, description="`run:<id>/<step>` or a username; none for the platform itself."
    )
    run_id: UUID | None = None
    step_id: str | None = None
    lock_id: str | None = None
    forced: bool
    status_code: int | None = Field(default=None, description="A refusal's HTTP status.")
    reason: str | None = Field(
        default=None,
        description=(
            "Why the platform released a lock or hold, why a run ended its own hold before "
            "applying (`nothing to apply`), or a refusal's reason."
        ),
    )
    holder: str | None = Field(
        default=None, description="Who held the state when it was released by force or refused."
    )
    holder_run_id: UUID | None = None
    suppressed_count: int = Field(
        description=(
            "Refusals of the same kind by the same caller counted, not listed, before this "
            "entry (the refusal window)."
        )
    )
    details: dict[str, Any]


class TfStateVersionRead(BaseModel):
    """One stored version's metadata."""

    version: int
    serial: int | None
    lineage: str | None
    sha256: str
    size_bytes: int
    source: str
    created_by: str | None
    run_id: UUID | None
    step_id: str | None
    created_at: datetime
    updated_at: datetime | None
    key_source: str = Field(
        description=(
            "Which key wrapped this version's data key: `transit` (a secret backend's "
            "Transit engine) or `platform` (HEGEMONY_TF_STATE_ENCRYPTION_KEY). Reading "
            "the version needs that key."
        )
    )


class TfStateRollbackRequest(BaseModel):
    """Which version to make current again."""

    version: int = Field(ge=1, description="The version to make current again.")


class TfStateAccessRequest(BaseModel):
    """A worker's request for a step's token for one state."""

    step_id: str = Field(min_length=1, max_length=100)
    state_name: str = Field(min_length=1, max_length=128)
    ttl_seconds: int = Field(
        default=3600,
        ge=1,
        description=(
            "How long the token should last. The platform clamps it to its own "
            "bounds (1 minute to 24 hours); `expires_at` in the answer says what was granted."
        ),
    )
    hold_until_apply: bool = Field(
        default=False,
        description=(
            "When the step takes the state's lock, also hold the state for the run until "
            'the run applies or ends (a tf.plan step\'s "Hold the state until apply").'
        ),
    )


class TfStateAccessResponse(BaseModel):
    """A step's token and the backend paths it is for."""

    token_id: UUID
    token: str
    username: str
    state_path: str
    lock_path: str
    expires_at: datetime = Field(description="When the token stops working.")


class TfStateHoldReleaseRequest(BaseModel):
    """A worker's request to end its run's hold on one state before the run applies."""

    step_id: str = Field(min_length=1, max_length=100)
    state_name: str = Field(min_length=1, max_length=128)
    taken_by: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description=(
            "End the hold only when this step of the run took it (its lock took the hold); "
            "a hold another step took is left alone. Without it, the run's hold ends "
            "whichever step took it."
        ),
    )


class TfStateHoldReleaseResponse(BaseModel):
    """Whether the run's hold ended."""

    released: bool = Field(
        description=(
            "The run held the state and no longer does. False when the state is not held, "
            "is held for another run or was taken by a step other than `taken_by`, or does "
            "not exist: nothing changed."
        )
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _limits() -> StateLimits:
    settings = get_settings()
    return StateLimits(
        max_bytes=settings.tf_state_max_bytes, keep_versions=settings.tf_state_keep_versions
    )


def _run_token(request: Request) -> RunTokenPrincipal | None:
    token = getattr(request.state, "run_token", None)
    return token if isinstance(token, RunTokenPrincipal) else None


def _actor(request: Request, principal: Any) -> StateActor:
    token = _run_token(request)
    if token is not None:
        return StateActor(
            ref=run_step_ref(token.run_id, token.step_id),
            run_id=token.run_id,
            step_id=token.step_id,
            token_id=token.token_id,
            hold_until_apply=token.hold_until_apply,
        )
    return StateActor(ref=str(principal.username or principal.sub))


def _may_force(request: Request, principal: Any, org: Any, name: str) -> bool:
    """Whether the caller may release another holder's lock through the backend.

    The same permission as the force-unlock route (``tf_state:manage``),
    resolved through the registry so an allocation of that action moves
    ``tofu force-unlock`` with it. A run step never forces.
    """
    if _run_token(request) is not None:
        return False
    rule = lookup_permission("POST", f"/tf-states/{name}/force-unlock")
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    return rule.policy == "roles" and bool(
        effective_org_roles(principal, org) & rule.required_roles
    )


def _backend_name(request: Request, name: str) -> str:
    """The state name, checked against a run token's scope."""
    store.validate_name(name)
    token = _run_token(request)
    if token is not None and token.scope != state_scope(name):
        raise TfStateError(403, "This token is limited to another state")
    return name


async def _lock_body(request: Request) -> bytes:
    """A lock request's body, read no further than the lock document's size limit."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > store.MAX_LOCK_INFO_BYTES:
            raise TfStateError(
                413, f"The lock info is larger than {store.MAX_LOCK_INFO_BYTES} bytes"
            )
    return bytes(body)


_REFUSAL_ACTIONS = {
    state_events.LOCK: AuditAction.LOCK,
    state_events.UNLOCK: AuditAction.UNLOCK,
    state_events.WRITE: AuditAction.UPDATE,
    state_events.READ: AuditAction.ACCESS,
}


async def _refused(
    request: Request,
    principal: Any,
    db: AsyncSession,
    org_id: UUID,
    name: str,
    exc: TfStateError,
    *,
    operation: TfStateEventOperation,
    lock_id: str | None = None,
    tool_operation: str | None = None,
) -> JSONResponse:
    """Record a backend refusal (log, the state's activity, the run's events, the
    audit log), then answer it.

    The tools show only the status code of most refusals (``HTTP error: 409``),
    so the log line is where the reason (a stale serial, another lineage, a
    token limited to another state, the Transit error) can be found. The
    request's transaction is rolled back by now, so the entries go through
    sessions of their own, throttled per caller: a tool retrying a refused lock
    every few seconds gets one entry per refusal window, carrying the count.
    """
    token = _run_token(request)
    holder = exc.lock_info or {}
    actor = _actor(request, principal)
    logger.warning(
        "Managed state request %s %s refused with %d: %s",
        request.method,
        request.url.path,
        exc.status_code,
        exc.detail,
        extra={
            "tf_state": name,
            "method": request.method,
            "status_code": exc.status_code,
            "detail": exc.detail,
            "actor": _actor(request, principal).ref,
            "run_id": str(token.run_id) if token else None,
            "step_id": token.step_id if token else None,
            "token_id": str(token.token_id) if token else None,
            "lock_id": lock_id,
            "holder_lock_id": holder.get("ID"),
        },
    )
    recorded = await state_events.record_refusal(
        db,
        org_id=org_id,
        name=name,
        operation=operation,
        actor=actor.ref,
        run_id=actor.run_id,
        step_id=actor.step_id,
        status_code=exc.status_code,
        reason=exc.detail,
        lock_id=lock_id,
        holder=_text(holder.get("Info")) or _text(holder.get("Who")),
        # The requester's own operation; the holder's goes in the details.
        tool_operation=tool_operation,
        details={"holder_operation": _text(holder.get("Operation"))},
    )
    if recorded is not None:
        actor_sub, actor_username = get_actor_info(principal)
        conflict = exc.status_code in (409, 423)
        denied = exc.status_code in (401, 403)
        details: dict[str, Any] = {
            "status_code": exc.status_code,
            "reason": exc.detail,
            "operation": operation.value,
            "tool_operation": tool_operation,
            "lock_id": lock_id,
            "holder_lock_id": holder.get("ID"),
            "holder_operation": _text(holder.get("Operation")),
        }
        if token is not None:
            details |= {"run_id": str(token.run_id), "step_id": token.step_id}
        if recorded.suppressed_count:
            details["suppressed_count"] = recorded.suppressed_count
        await emit_audit_log_now(
            event_type="authz.denied" if denied else "entity.updated",
            action=_REFUSAL_ACTIONS.get(operation, AuditAction.UPDATE),
            outcome=AuditOutcome.CONFLICT
            if conflict
            else AuditOutcome.DENIED
            if denied
            else AuditOutcome.FAILURE,
            resource_type=AuditResourceType.TF_STATE,
            resource_id=str(recorded.state_id) if recorded.state_id else name,
            resource_name=name,
            actor_sub=actor_sub,
            actor_username=actor_username,
            extra_details=details,
            org_id=org_id,
            db=db,
        )
    if exc.lock_info is not None and exc.status_code in (409, 423):
        # The tools read the current holder's lock info from the body.
        return JSONResponse(exc.lock_info, status_code=exc.status_code)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


async def _commit(db: AsyncSession) -> None:
    """Commit, then append the run events the state's activity noted, on their own.

    The notes are written after the commit so the state's transaction never
    waits for a run row (see ``services.tf_state.events``). A failure here
    loses the run's lines, not the state change, and is logged.
    """
    await db.commit()
    try:
        if await state_events.flush_run_notes(db):
            await db.commit()
    except Exception:
        logger.exception("The run events about a managed state could not be written")
        await db.rollback()


def _http_error(exc: TfStateError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


async def _state_or_404(db: AsyncSession, org_id: UUID, name: str) -> TfState:
    state = await store.get_state(db, org_id, name)
    if state is None:
        raise HTTPException(status_code=404, detail="State not found")
    return state


async def _locked_state_or_404(db: AsyncSession, org_id: UUID, name: str) -> TfState:
    """The state, locked for this transaction (for actions that check its lock first)."""
    state = await store.lock_row(db, org_id, name)
    if state is None:
        raise HTTPException(status_code=404, detail="State not found")
    return state


async def _audit_state(
    db: AsyncSession,
    request: Request,
    principal: Any,
    state: TfState,
    *,
    event_type: str,
    action: AuditAction,
    details: dict[str, Any],
    before: dict[str, Any] | None = None,
) -> None:
    actor_sub, actor_username = get_actor_info(principal)
    token = _run_token(request)
    if token is not None:
        details = {**details, "run_id": str(token.run_id), "step_id": token.step_id}
    await emit_audit_log(
        db=db,
        event_type=event_type,
        action=action,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.TF_STATE,
        resource_id=str(state.id),
        resource_name=state.name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before,
        after_state={field: getattr(state, field) for field in _STATE_AUDIT_FIELDS},
        extra_details=details,
        org_id=state.org_id,
    )


def _version_read(version: TfStateVersion) -> TfStateVersionRead:
    return TfStateVersionRead(
        version=version.version,
        serial=version.serial,
        lineage=version.lineage,
        sha256=version.sha256,
        size_bytes=version.size_bytes,
        source=version.source,
        created_by=version.created_by,
        run_id=version.run_id,
        step_id=version.step_id,
        created_at=version.created_at,
        updated_at=version.updated_at,
        key_source=key_source(version.key_ref),
    )


def _text(value: Any) -> str | None:
    # A lock document stored before its fields were checked may hold anything.
    return value if isinstance(value, str) else None


def _state_read(
    state: TfState, size_bytes: int | None, *, lock_ended: bool = False, hold_ended: bool = False
) -> TfStateRead:
    """``lock_ended``: the lock's run step token is dead, so the next locker takes it over.

    ``hold_ended``: the holding run has ended, so the hold no longer holds anything back.
    """
    lock = None
    if state.lock_id is not None and not lock_ended:
        info = state.lock_info or {}
        lock = TfStateLock(
            id=state.lock_id,
            operation=_text(info.get("Operation")),
            who=_text(info.get("Who")),
            created=_text(info.get("Created")),
            locked_at=state.locked_at,
            locked_by=state.locked_by,
            locked_by_run_id=state.locked_by_run_id,
        )
    hold = None
    if state.held_by_run_id is not None and not hold_ended:
        hold = TfStateHold(
            id=store.hold_id(state) or "",
            run_id=state.held_by_run_id,
            step_id=state.held_by_step_id,
            held_at=state.held_at,
        )
    return TfStateRead(
        id=state.id,
        name=state.name,
        latest_version=state.latest_version,
        serial=state.serial,
        lineage=state.lineage,
        client_encrypted=state.client_encrypted,
        size_bytes=size_bytes,
        created_at=state.created_at,
        updated_at=state.updated_at,
        lock=lock,
        hold=hold,
    )


# ---------------------------------------------------------------------------
# The tools' HTTP backend
# ---------------------------------------------------------------------------


@router.get(
    "/{name}/state",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "The latest state document", "content": {"application/json": {}}},
        204: {"description": "No state stored yet"},
    },
)
async def get_state_document(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Return the latest state (the HTTP backend's read)."""
    try:
        _backend_name(request, name)
        content = await store.read_latest(db, org.org_id, name, PlatformKeyResolver(db), _limits())
    except TfStateError as exc:
        return await _refused(
            request, principal, db, org.org_id, name, exc, operation=state_events.READ
        )
    if content is None:
        return Response(status_code=204)
    return Response(content=content, media_type="application/json")


@router.post(
    "/{name}/state",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Stored"},
        409: {"description": "Lock mismatch, stale serial, or another lineage"},
        413: {"description": "Larger than the configured limit"},
        423: {"description": "Locked by someone else; the body is the holder's lock info"},
    },
)
async def put_state_document(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    lock_id: str | None = Query(default=None, alias="ID", max_length=255),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Store a new state version (the HTTP backend's write)."""
    limits = _limits()
    try:
        _backend_name(request, name)
        # Refused as it arrives, so a chunked upload is never buffered past the limit.
        body = await read_bounded_body(
            request,
            limits.max_bytes,
            detail=f"The state is larger than the {limits.max_bytes}-byte limit",
        )
        version = await store.write_state(
            db,
            org.org_id,
            name,
            body,
            lock_id=lock_id or None,
            actor=_actor(request, principal),
            keys=PlatformKeyResolver(db),
            limits=limits,
            source="run" if _run_token(request) else "user",
        )
        if version is not None and version.updated_at is None:
            state = await store.get_state(db, org.org_id, name)
            if state is not None:
                await _audit_state(
                    db,
                    request,
                    principal,
                    state,
                    event_type="entity.updated",
                    action=AuditAction.UPDATE,
                    details={
                        "version": version.version,
                        "sha256": version.sha256,
                        "key_source": key_source(version.key_ref),
                    },
                )
        await _commit(db)
    except TfStateError as exc:
        await db.rollback()
        state_events.discard_run_notes(db)
        return await _refused(
            request,
            principal,
            db,
            org.org_id,
            name,
            exc,
            operation=state_events.WRITE,
            lock_id=lock_id,
        )
    return Response(status_code=200)


@router.post(
    "/{name}/lock",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Locked"},
        423: {"description": "Locked by someone else; the body is the holder's lock info"},
    },
)
async def lock_state(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Take the state lock (the HTTP backend's lock)."""
    info: dict[str, Any] = {}
    try:
        _backend_name(request, name)
        info = store.parse_lock_info(await _lock_body(request), required=True) or {}
        locked = await store.lock_state(
            db, org.org_id, name, info, actor=_actor(request, principal)
        )
        if locked.taken or locked.hold_taken:
            await _audit_state(
                db,
                request,
                principal,
                locked.state,
                event_type="entity.updated",
                action=AuditAction.LOCK,
                details={
                    "lock_id": info.get("ID"),
                    "operation": state_events.operation_label(_text(info.get("Operation"))),
                    "hold_taken": locked.hold_taken,
                    "refused_before": locked.refused_before,
                },
            )
        await _commit(db)
    except TfStateError as exc:
        await db.rollback()
        state_events.discard_run_notes(db)
        return await _refused(
            request,
            principal,
            db,
            org.org_id,
            name,
            exc,
            operation=state_events.LOCK,
            lock_id=info.get("ID"),
            tool_operation=_text(info.get("Operation")),
        )
    return JSONResponse(info, status_code=200)


@router.delete(
    "/{name}/lock",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "Unlocked (or was not locked)"},
        409: {"description": "Another lock ID holds the state; the body is its lock info"},
    },
)
async def unlock_state(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Release the lock (the HTTP backend's unlock).

    Releasing another holder's lock, or an empty or ID-only body (``force-unlock``),
    is a force unlock: it needs the force-unlock route's permission. Every
    release is audited, with whether it was forced.
    """
    info: dict[str, Any] | None = None
    try:
        _backend_name(request, name)
        info = store.parse_lock_info(await _lock_body(request), required=False)
        may_force = _may_force(request, principal, org, name)
        unlocked = await store.unlock_state(
            db, org.org_id, name, info, actor=_actor(request, principal), may_force=may_force
        )
        if unlocked.state is not None and (
            unlocked.released is not None or unlocked.released_hold is not None
        ):
            await _audit_state(
                db,
                request,
                principal,
                unlocked.state,
                event_type="entity.updated",
                action=AuditAction.UNLOCK,
                details={
                    "force": unlocked.forced,
                    "released_lock": unlocked.released,
                    "released_hold": unlocked.released_hold,
                },
            )
        await _commit(db)
    except TfStateError as exc:
        await db.rollback()
        state_events.discard_run_notes(db)
        return await _refused(
            request,
            principal,
            db,
            org.org_id,
            name,
            exc,
            operation=state_events.UNLOCK,
            lock_id=(info or {}).get("ID"),
            tool_operation=_text((info or {}).get("Operation")),
        )
    return Response(status_code=200)


# ---------------------------------------------------------------------------
# Management
# ---------------------------------------------------------------------------


@router.get("", response_model=list[TfStateRead], responses=AUTH_ERROR_RESPONSES)
async def list_states(org: CurrentOrg, db: AsyncSession = Depends(get_db)) -> list[TfStateRead]:
    """List the organization's managed states."""
    states = list(
        (
            await db.execute(
                select(TfState).where(TfState.org_id == org.org_id).order_by(TfState.name)
            )
        ).scalars()
    )
    sizes = await _version_sizes(db, states)
    ended = await store.ended_run_step_locks(db, states)
    ended_holds = await store.ended_holds(db, states)
    return [
        _state_read(
            state,
            sizes.get(state.id),
            lock_ended=state.id in ended,
            hold_ended=state.id in ended_holds,
        )
        for state in states
    ]


@router.get("/{name}", response_model=TfStateRead, responses=AUTH_ERROR_RESPONSES)
async def get_state(name: str, org: CurrentOrg, db: AsyncSession = Depends(get_db)) -> TfStateRead:
    """One state: latest version, serial, lineage, the current lock, and a run's hold."""
    state = await _state_or_404(db, org.org_id, name)
    sizes = await _version_sizes(db, [state])
    ended = await store.ended_run_step_locks(db, [state])
    ended_holds = await store.ended_holds(db, [state])
    return _state_read(
        state,
        sizes.get(state.id),
        lock_ended=state.id in ended,
        hold_ended=state.id in ended_holds,
    )


@router.get(
    "/{name}/versions", response_model=list[TfStateVersionRead], responses=AUTH_ERROR_RESPONSES
)
async def list_state_versions(
    name: str, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> list[TfStateVersionRead]:
    """The state's stored versions, newest first (metadata only)."""
    state = await _state_or_404(db, org.org_id, name)
    rows = await db.execute(
        select(TfStateVersion)
        .where(TfStateVersion.state_id == state.id)
        .order_by(TfStateVersion.version.desc())
        # The encrypted blobs can be tens of MiB each; the listing never shows them.
        .options(defer(TfStateVersion.content), defer(TfStateVersion.wrapped_key))
    )
    return [_version_read(v) for v in rows.scalars()]


@router.get("/{name}/events", response_model=list[TfStateEventRead], responses=AUTH_ERROR_RESPONSES)
async def list_state_events(
    name: str,
    org: CurrentOrg,
    limit: int = Query(default=100, ge=1, le=500),
    before: datetime | None = Query(
        default=None,
        description=(
            "Paging backwards: only entries older than the last one of the previous page, "
            "whose `ts` this is. Pass its `id` as `before_id` too, so entries that share "
            "the timestamp are not skipped."
        ),
    ),
    before_id: UUID | None = Query(
        default=None, description="The `id` of the entry `before` is the `ts` of."
    ),
    db: AsyncSession = Depends(get_db),
) -> list[TfStateEventRead]:
    """The state's lock activity, newest first: locks taken, released and refused.

    Every caller who may view the state sees it; the audit log, which is
    admin-only, records the same operations with their actor. Pages follow
    the ``(ts, id)`` order the entries are sorted by.
    """
    state = await _state_or_404(db, org.org_id, name)
    stmt = select(TfStateEvent).where(TfStateEvent.state_id == state.id)
    if before is not None and before_id is not None:
        stmt = stmt.where(
            or_(
                TfStateEvent.ts < before,
                and_(TfStateEvent.ts == before, TfStateEvent.id < before_id),
            )
        )
    elif before is not None:
        stmt = stmt.where(TfStateEvent.ts < before)
    rows = await db.execute(
        stmt.order_by(TfStateEvent.ts.desc(), TfStateEvent.id.desc()).limit(limit)
    )
    return [TfStateEventRead.model_validate(row, from_attributes=True) for row in rows.scalars()]


@router.get(
    "/{name}/versions/{version}/content",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {"description": "The state document", "content": {"application/json": {}}},
    },
)
async def download_state_version(
    name: str,
    version: int,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download one version's state document. It may contain secrets, so it is audited."""
    state = await _state_or_404(db, org.org_id, name)
    row = await store.get_version(db, state, version)
    if row is None:
        raise HTTPException(status_code=404, detail="Version not found")
    try:
        content = await store.read_version_content(state, row, PlatformKeyResolver(db), _limits())
    except TfStateError as exc:
        raise _http_error(exc) from exc
    await _audit_state(
        db,
        request,
        principal,
        state,
        event_type="entity.exported",
        action=AuditAction.EXPORT,
        details={"version": row.version, "sha256": row.sha256},
    )
    await db.commit()
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{name}.v{version}.tfstate"'},
    )


@router.post(
    "/{name}/import",
    response_model=TfStateRead,
    status_code=201,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: {
            "description": "Not a valid state name, or not a state document",
            "model": ErrorDetail,
        },
        409: {"description": "A state with this name already exists", "model": ErrorDetail},
        413: {"description": "Larger than the configured limit", "model": ErrorDetail},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "description": "The state file (`terraform.tfstate`) as the tool wrote it.",
            "content": {
                "application/json": {"schema": {"type": "object", "additionalProperties": True}}
            },
        }
    },
)
async def import_state(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> TfStateRead:
    """Create a state from an existing state file, to move a configuration into Hegemony.

    The file becomes the new state's first version. A name that is already
    taken is refused, so an import never changes an existing state.
    """
    limits = _limits()
    try:
        store.validate_name(name)
        body = await read_bounded_body(
            request,
            limits.max_bytes,
            detail=f"The state is larger than the {limits.max_bytes}-byte limit",
        )
        version = await store.write_state(
            db,
            org.org_id,
            name,
            body,
            lock_id=None,
            actor=_actor(request, principal),
            keys=PlatformKeyResolver(db),
            limits=limits,
            source="import",
            new_state=True,
        )
    except TfStateError as exc:
        await db.rollback()
        raise _http_error(exc) from exc
    if version is None:  # pragma: no cover - a state with no version stores every body
        raise HTTPException(status_code=409, detail=f"A state called {name!r} already exists")
    state = await _state_or_404(db, org.org_id, name)
    await _audit_state(
        db,
        request,
        principal,
        state,
        event_type="entity.imported",
        action=AuditAction.IMPORT,
        details={
            "version": version.version,
            "sha256": version.sha256,
            "key_source": key_source(version.key_ref),
        },
    )
    await db.commit()
    return _state_read(state, version.size_bytes)


@router.post(
    "/{name}/rollback",
    response_model=TfStateVersionRead,
    responses={**AUTH_ERROR_RESPONSES, 423: {"description": "The state is locked"}},
)
async def rollback_state(
    name: str,
    payload: TfStateRollbackRequest,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> TfStateVersionRead:
    """Make an older version current again, as a new version."""
    state = await _locked_state_or_404(db, org.org_id, name)
    before = {field: getattr(state, field) for field in _STATE_AUDIT_FIELDS}
    try:
        version = await store.rollback_state(
            db,
            state,
            payload.version,
            actor=_actor(request, principal),
            keys=PlatformKeyResolver(db),
            limits=_limits(),
        )
    except TfStateError as exc:
        await db.rollback()
        raise _http_error(exc) from exc
    await _audit_state(
        db,
        request,
        principal,
        state,
        event_type="entity.updated",
        action=AuditAction.ROLLBACK,
        details={
            "restored_version": payload.version,
            "version": version.version,
            "key_source": key_source(version.key_ref),
        },
        before=before,
    )
    await _commit(db)
    return _version_read(version)


@router.post(
    "/{name}/force-unlock",
    response_model=TfStateRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def force_unlock_state(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> TfStateRead:
    """Release the lock and a run's hold, whoever holds them.

    For a lock left by a crashed client, or to end a run's hold before it applies.
    """
    state = await _state_or_404(db, org.org_id, name)
    unlocked = await store.unlock_state(
        db, org.org_id, name, None, actor=_actor(request, principal), may_force=True
    )
    if unlocked.released is not None or unlocked.released_hold is not None:
        await _audit_state(
            db,
            request,
            principal,
            state,
            event_type="entity.updated",
            action=AuditAction.UNLOCK,
            details={
                "force": True,
                "released_lock": unlocked.released,
                "released_hold": unlocked.released_hold,
            },
        )
    await _commit(db)
    sizes = await _version_sizes(db, [state])
    return _state_read(state, sizes.get(state.id))


@router.delete("/{name}", status_code=204, responses=AUTH_ERROR_RESPONSES)
async def delete_state(
    name: str,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a state and all its versions. Refused while it is locked or held for a run."""
    state = await _locked_state_or_404(db, org.org_id, name)
    if state.lock_id is not None:
        raise HTTPException(status_code=423, detail="The state is locked")
    if state.held_by_run_id is not None:
        raise HTTPException(status_code=423, detail="The state is held for a run until it applies")
    before = {field: getattr(state, field) for field in _STATE_AUDIT_FIELDS}
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.TF_STATE,
        resource_id=str(state.id),
        resource_name=state.name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before,
        org_id=state.org_id,
    )
    await db.delete(state)
    await _commit(db)
    return Response(status_code=204)


async def _version_sizes(db: AsyncSession, states: list[TfState]) -> dict[UUID, int]:
    """Plaintext size of each state's latest version."""
    ids = [s.id for s in states if s.latest_version]
    if not ids:
        return {}
    rows = await db.execute(
        select(TfStateVersion.state_id, TfStateVersion.size_bytes)
        .join(
            TfState,
            and_(
                TfState.id == TfStateVersion.state_id,
                TfState.latest_version == TfStateVersion.version,
            ),
        )
        .where(TfStateVersion.state_id.in_(ids))
    )
    return dict(rows.tuples().all())


# ---------------------------------------------------------------------------
# Internal: run step tokens and holds
# ---------------------------------------------------------------------------


@internal_router.post(
    "/runs/{run_id}/tf-state-access",
    dependencies=[Depends(no_store)],  # the answer holds a credential
    response_model=TfStateAccessResponse,
    responses={404: {"description": "Run not found"}, 409: {"description": "Run has ended"}},
)
async def open_tf_state_access(
    run_id: UUID, payload: TfStateAccessRequest, db: AsyncSession = Depends(get_db)
) -> TfStateAccessResponse:
    """Issue a run step's token for one managed state of the run's organization."""
    try:
        name = store.validate_name(payload.state_name)
    except TfStateError as exc:
        raise _http_error(exc) from exc
    run = await lock_run_for_token(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="The run has ended")
    try:
        # Fail the step up front, with the reason, rather than on its first write.
        await (await PlatformKeyResolver(db).for_new_version(run.org_id)).new_data_key()
    except TfStateError as exc:
        raise _http_error(exc) from exc
    token, row = await mint_run_token(
        db,
        run,
        step_id=payload.step_id,
        scope=state_scope(name),
        ttl_seconds=payload.ttl_seconds,
        hold_until_apply=payload.hold_until_apply,
    )
    await db.commit()
    # Semgrep FP: logs the token's row id, never the token.
    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "Managed state %r: token %s issued to step %s of run %s, expiring %s",
        name,
        row.id,
        payload.step_id,
        run_id,
        row.expires_at.isoformat(),
        extra={
            "tf_state": name,
            "token_id": str(row.id),
            "run_id": str(run_id),
            "step_id": payload.step_id,
            "expires_at": row.expires_at.isoformat(),
            "hold_until_apply": payload.hold_until_apply,
        },
    )
    return TfStateAccessResponse(
        token_id=row.id,
        token=token,
        username=RUN_TOKEN_USERNAME,
        state_path=f"/tf-states/{name}/state",
        lock_path=f"/tf-states/{name}/lock",
        expires_at=row.expires_at,
    )


@internal_router.delete(
    "/runs/{run_id}/tf-state-access/{token_id}",
    status_code=204,
    responses={204: {"description": "Revoked (or already revoked)"}},
)
async def close_tf_state_access(
    run_id: UUID, token_id: UUID, db: AsyncSession = Depends(get_db)
) -> Response:
    """End a run step's access once its container is gone: revoke the token, free its locks.

    Only now is it certain that nothing is still writing under those locks;
    the run's end alone does not release them (a step can outlive it briefly).
    """
    await end_step_state_access(db, run_id, token_id)
    await db.commit()
    return Response(status_code=204)


@internal_router.post(
    "/runs/{run_id}/tf-state-hold/release",
    response_model=TfStateHoldReleaseResponse,
    responses={404: {"description": "Run not found"}},
)
async def release_tf_state_hold(
    run_id: UUID, payload: TfStateHoldReleaseRequest, db: AsyncSession = Depends(get_db)
) -> TfStateHoldReleaseResponse:
    """End the run's hold on one managed state of its organization before the run applies.

    For a ``tf.plan`` that failed or has nothing to apply, or a ``tf.apply``
    whose plan has nothing to apply: no apply lock will be taken and
    released, which would otherwise end the hold, so other runs and people
    would wait for the whole run to end. Only the run that holds the state
    releases it, and with ``taken_by`` only when that step took the hold, so
    one plan does not end the hold another plan of the run still needs.
    """
    try:
        name = store.validate_name(payload.state_name)
    except TfStateError as exc:
        raise _http_error(exc) from exc
    run = await db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    released = await end_hold_early(
        db, run_id, run.org_id, name, payload.step_id, taken_by=payload.taken_by
    )
    await db.commit()
    return TfStateHoldReleaseResponse(released=released)
