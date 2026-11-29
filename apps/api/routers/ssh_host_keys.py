# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Trusted SSH host keys: the worker's checks, and the organization's admin routes.

The internal routes serve a running step's SSH connection (worker callbacks,
the internal token): the keys to check a host against, learning a key on
first contact, and reporting a key that did not match. The ``/ssh-host-keys``
routes let the organization list, pin and forget keys, accept the key a host
was refused for after it changed, exempt hosts whose key may change, and
choose how steps check them. :mod:`apps.api.services.ssh_host_keys` decides
and does the work.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log
from ..auth import CurrentOrg, CurrentPrincipal, lookup_permission
from ..auth.org_resolution import effective_org_roles
from ..db import get_db
from ..models import Organization
from ..schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from ..services import ssh_host_keys as service

internal_router = APIRouter(prefix="/internal", tags=["internal"])
router = APIRouter(prefix="/ssh-host-keys", tags=["ssh-host-keys"])

Mode = Literal["accept_new", "strict", "off"]

_STEP_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"description": "Run or step run not found"},
    409: {
        "description": "The run or the step has ended, the key conflicts with a trusted "
        "one, or the organization does not learn keys"
    },
    422: {"description": "Malformed host or key"},
}


def _http(exc: service.HostKeyError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


# ---------------------------------------------------------------------------
# Internal: a running step's SSH connection
# ---------------------------------------------------------------------------


class HostKeyTargetRequest(BaseModel):
    """The step run connecting, and the host and port it dials."""

    step_run_id: UUID
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)


class HostKeyLearnRequest(HostKeyTargetRequest):
    """The key the host presented on first contact (OpenSSH public key form)."""

    public_key: str = Field(min_length=1, max_length=service.MAX_KEY_LENGTH)


class HostKeyMismatchRequest(HostKeyTargetRequest):
    """A refused connection, with the key the host presented when the worker has it."""

    presented_key: str | None = Field(default=None, max_length=service.MAX_KEY_LENGTH)


class TrustedHostKey(BaseModel):
    """One key a host is trusted with."""

    key_type: str
    public_key: str = Field(description="OpenSSH form without comment: '<type> <base64>'")
    fingerprint: str = Field(description="SHA-256 fingerprint as ssh-keygen prints it")


class HostKeyTrustResponse(BaseModel):
    """How to check the host: the organization's mode and the keys it trusts there."""

    mode: Mode
    host: str = Field(description="The host as keys are stored under it")
    port: int
    keys: list[TrustedHostKey]
    exempt: bool = Field(
        default=False,
        description="The host may change its key: the step stores whatever key it presents "
        "(learn) instead of checking it",
    )


class HostKeyLearnResponse(BaseModel):
    """Whether the key was stored now, was already trusted, or replaced an exempt host's keys."""

    status: Literal["learned", "known", "changed"]
    fingerprint: str
    replaced: list[str] = Field(
        default_factory=list, description="The fingerprints a changed key replaced"
    )


class HostKeyMismatchResponse(BaseModel):
    """The message the step fails with."""

    detail: str


@internal_router.post(
    "/runs/{run_id}/ssh-host-keys/trust",
    response_model=HostKeyTrustResponse,
    responses=_STEP_RESPONSES,
)
async def get_host_key_trust(
    run_id: UUID, payload: HostKeyTargetRequest, db: AsyncSession = Depends(get_db)
) -> HostKeyTrustResponse:
    """The keys a step checks ``host:port`` against, and the organization's mode."""
    try:
        trust = await service.trust_for(db, run_id, payload.step_run_id, payload.host, payload.port)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return HostKeyTrustResponse(
        mode=cast(Mode, trust.mode),
        host=trust.host,
        port=trust.port,
        keys=[
            TrustedHostKey(
                key_type=key.key_type, public_key=key.public_key, fingerprint=key.fingerprint
            )
            for key in trust.keys
        ],
        exempt=trust.exempt,
    )


@internal_router.post(
    "/runs/{run_id}/ssh-host-keys/learn",
    response_model=HostKeyLearnResponse,
    responses=_STEP_RESPONSES,
)
async def learn_host_key(
    run_id: UUID, payload: HostKeyLearnRequest, db: AsyncSession = Depends(get_db)
) -> HostKeyLearnResponse:
    """Trust the key a host presented the first time a step of the organization connected,
    or the new key of an exempt host."""
    try:
        outcome = await service.learn(
            db, run_id, payload.step_run_id, payload.host, payload.port, payload.public_key
        )
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return HostKeyLearnResponse(
        status=cast(Literal["learned", "known", "changed"], outcome.status),
        fingerprint=outcome.key.fingerprint,
        replaced=list(outcome.replaced),
    )


@internal_router.post(
    "/runs/{run_id}/ssh-host-keys/mismatch",
    response_model=HostKeyMismatchResponse,
    responses=_STEP_RESPONSES,
)
async def report_host_key_mismatch(
    run_id: UUID, payload: HostKeyMismatchRequest, db: AsyncSession = Depends(get_db)
) -> HostKeyMismatchResponse:
    """Record a connection the worker refused because the host's key was not trusted."""
    try:
        detail = await service.report_mismatch(
            db, run_id, payload.step_run_id, payload.host, payload.port, payload.presented_key
        )
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return HostKeyMismatchResponse(detail=detail)


# ---------------------------------------------------------------------------
# The organization's trusted keys and mode
# ---------------------------------------------------------------------------


class SshHostKeyRead(BaseModel):
    """A key the organization trusts for one host and port."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    host: str
    port: int
    key_type: str
    public_key: str
    fingerprint: str
    source: Literal["learned", "pinned", "accepted"] = Field(
        description="learned: the key the host presented the first time a step connected; "
        "pinned: added by an admin; accepted: the key the host presented after a change, "
        "accepted by a member"
    )
    comment: str | None = None
    learned_run_id: UUID | None = Field(
        default=None, description="The run whose step learned the key, or was refused for it"
    )
    created_by: str | None = None
    created_at: datetime


class SshHostKeyPin(BaseModel):
    """A key an admin checked out of band (``ssh-keygen -lf`` on the host)."""

    host: str = Field(min_length=1, max_length=255, description="As devices name it")
    port: int = Field(default=22, ge=1, le=65535)
    public_key: str = Field(
        min_length=1,
        max_length=service.MAX_KEY_LENGTH,
        description="'<type> <base64> [comment]', as in /etc/ssh/ssh_host_*_key.pub",
    )
    comment: str | None = Field(default=None, max_length=service.MAX_COMMENT_LENGTH)


class SshHostKeyRefusalRead(BaseModel):
    """The last key a host was refused for, which a member may accept."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    host: str
    port: int
    key_type: str
    public_key: str
    fingerprint: str
    run_id: UUID | None = Field(default=None, description="The run that was refused")
    step_id: str | None = Field(default=None, description="The step that was refused")
    refused_at: datetime


class SshHostKeyAccept(BaseModel):
    """Accept the key a host was last refused for, as the member saw it."""

    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    fingerprint: str = Field(
        min_length=1,
        max_length=100,
        description="The refused key's fingerprint: nothing is accepted when the host was "
        "refused for another key since",
    )


class SshHostKeyExemptionRead(BaseModel):
    """A host whose key may change: steps store whatever key it presents."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    host: str
    port: int
    comment: str | None = None
    created_by: str | None = None
    created_at: datetime


class SshHostKeyExemptionCreate(BaseModel):
    """A host to exempt, as devices name it."""

    host: str = Field(min_length=1, max_length=255, description="As devices name it")
    port: int = Field(default=22, ge=1, le=65535)
    comment: str | None = Field(default=None, max_length=service.MAX_COMMENT_LENGTH)


class SshHostKeyPolicyRead(BaseModel):
    """How the active organization's steps check SSH host keys."""

    mode: Mode = Field(
        description="accept_new: trust a host's key on first contact and refuse any other "
        "later; strict: connect only to hosts with a pinned or learned key; off: no check"
    )


class SshHostKeyPolicyUpdate(BaseModel):
    """An admin's new mode for the active organization."""

    mode: Mode


_NOT_FOUND = {404: {"description": "Not Found", "model": ErrorDetail}}
_CONFLICT = {409: {"description": "The host already trusts this key", "model": ErrorDetail}}
_NOT_REFUSED = {
    409: {
        "description": "The host was not last refused for this key: it was accepted already, "
        "or the host presented another key since",
        "model": ErrorDetail,
    }
}
_EXEMPT_ALREADY = {409: {"description": "The host is exempt already", "model": ErrorDetail}}


@router.get("", response_model=list[SshHostKeyRead], responses=AUTH_ERROR_RESPONSES)
async def list_ssh_host_keys(
    org: CurrentOrg,
    host: str | None = Query(default=None, max_length=255, description="Only this host's keys"),
    db: AsyncSession = Depends(get_db),
) -> list[SshHostKeyRead]:
    """List the SSH host keys the organization trusts, by host and port."""
    try:
        rows = await service.list_keys(db, org.org_id, host)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return [SshHostKeyRead.model_validate(row) for row in rows]


@router.post(
    "",
    response_model=SshHostKeyRead,
    status_code=201,
    responses={**_CONFLICT, **AUTH_ERROR_RESPONSES},
)
async def pin_ssh_host_key(
    body: SshHostKeyPin,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SshHostKeyRead:
    """Trust a host key an admin checked; steps then accept it for that host and port."""
    try:
        row = await service.pin(
            db, org.org_id, body.host, body.port, body.public_key, body.comment, actor=principal
        )
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return SshHostKeyRead.model_validate(row)


@router.get("/refused", response_model=list[SshHostKeyRefusalRead], responses=AUTH_ERROR_RESPONSES)
async def list_refused_ssh_host_keys(
    org: CurrentOrg,
    host: str | None = Query(default=None, max_length=255, description="Only this host's"),
    db: AsyncSession = Depends(get_db),
) -> list[SshHostKeyRefusalRead]:
    """List the last key each host was refused for, most recent first."""
    try:
        rows = await service.list_refusals(db, org.org_id, host)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return [SshHostKeyRefusalRead.model_validate(row) for row in rows]


def _may_pin(principal: Any, org: Any) -> bool:
    """Whether the caller may pin keys, which accepting one in ``strict`` mode needs.

    Resolved through the registry, so an allocation of ``ssh_host_key:manage``
    moves this with it.
    """
    rule = lookup_permission("POST", "/ssh-host-keys")
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    return rule.policy == "roles" and bool(
        effective_org_roles(principal, org) & rule.required_roles
    )


@router.post(
    "/accept",
    response_model=SshHostKeyRead,
    responses={**_NOT_REFUSED, **AUTH_ERROR_RESPONSES},
)
async def accept_ssh_host_key(
    body: SshHostKeyAccept,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SshHostKeyRead:
    """Trust the key a host was last refused for, in place of the keys it had.

    For a host whose key changed on purpose (reinstalled, keys rotated). The
    key is the one the host presented to the refused step, never one sent
    here. In ``strict`` mode only a member who may pin keys accepts one.
    """
    row_org = await _active_org(db, org.org_id)
    try:
        row = await service.accept(
            db,
            row_org,
            body.host,
            body.port,
            body.fingerprint,
            actor=principal,
            may_pin=_may_pin(principal, org),
        )
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return SshHostKeyRead.model_validate(row)


@router.get(
    "/exemptions", response_model=list[SshHostKeyExemptionRead], responses=AUTH_ERROR_RESPONSES
)
async def list_ssh_host_key_exemptions(
    org: CurrentOrg,
    host: str | None = Query(default=None, max_length=255, description="Only this host's"),
    db: AsyncSession = Depends(get_db),
) -> list[SshHostKeyExemptionRead]:
    """List the hosts whose SSH key may change, by host and port."""
    try:
        rows = await service.list_exemptions(db, org.org_id, host)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return [SshHostKeyExemptionRead.model_validate(row) for row in rows]


@router.post(
    "/exemptions",
    response_model=SshHostKeyExemptionRead,
    status_code=201,
    responses={**_EXEMPT_ALREADY, **AUTH_ERROR_RESPONSES},
)
async def exempt_ssh_host(
    body: SshHostKeyExemptionCreate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SshHostKeyExemptionRead:
    """Let a host change its key: steps store whatever key it presents, and say so.

    For hosts that are rebuilt often, such as a lab. Audited.
    """
    try:
        row = await service.exempt(
            db, org.org_id, body.host, body.port, body.comment, actor=principal
        )
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    return SshHostKeyExemptionRead.model_validate(row)


@router.delete(
    "/exemptions/{exemption_id}",
    status_code=204,
    responses={**_NOT_FOUND, **AUTH_ERROR_RESPONSES},
)
async def unexempt_ssh_host(
    exemption_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Check the host's key again, against the key a step stored last."""
    try:
        await service.unexempt(db, org.org_id, exemption_id, actor=principal)
    except service.HostKeyError as exc:
        raise _http(exc) from exc


async def _active_org(db: AsyncSession, org_id: UUID) -> Organization:
    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return org


@router.get("/policy", response_model=SshHostKeyPolicyRead, responses=AUTH_ERROR_RESPONSES)
async def get_ssh_host_key_policy(
    org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> SshHostKeyPolicyRead:
    """How the active organization's steps check SSH host keys."""
    row = await _active_org(db, org.org_id)
    return SshHostKeyPolicyRead(mode=cast(Mode, service.policy_of(row).mode))


@router.put("/policy", response_model=SshHostKeyPolicyRead, responses=AUTH_ERROR_RESPONSES)
async def update_ssh_host_key_policy(
    body: SshHostKeyPolicyUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> SshHostKeyPolicyRead:
    """Choose how steps check SSH host keys; ``off`` switches the check off and is audited."""
    row = await _active_org(db, org.org_id)
    try:
        policy = service.build_policy(body.mode)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
    before = service.policy_of(row).as_settings()
    service.store_policy(row, policy)
    await emit_audit_log(
        db,
        event_type="org.updated",
        action="update",
        outcome="success",
        resource_type="organization",
        resource_id=str(row.id),
        resource_name=row.name,
        actor=principal,
        org_id=row.id,
        before_state={service.SETTINGS_KEY: before},
        after_state={service.SETTINGS_KEY: policy.as_settings()},
    )
    await db.commit()
    return SshHostKeyPolicyRead(mode=cast(Mode, policy.mode))


@router.delete("/{key_id}", status_code=204, responses={**_NOT_FOUND, **AUTH_ERROR_RESPONSES})
async def forget_ssh_host_key(
    key_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Stop trusting a key. The next step that connects to the host learns its key again
    (``accept_new``) or is refused until a key is pinned (``strict``)."""
    try:
        await service.forget(db, org.org_id, key_id, actor=principal)
    except service.HostKeyError as exc:
        raise _http(exc) from exc
