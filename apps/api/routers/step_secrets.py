# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's calls for a step's secret-store services, and the organization's policy.

The internal routes serve ``services.read_secret``, ``write_secret`` and
``delete_secret`` of a running step whose handler declares ``writes_secrets``
(worker callbacks, the internal token). The ``/secrets/step-writes`` routes
let the organization's admins switch step writes on and name the prefixes
steps may use. :mod:`apps.api.services.step_secrets` decides and does the work.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..internal_idempotency import no_store
from ..models import Organization, SecretBackend
from ..schemas import AUTH_ERROR_RESPONSES
from ..services import step_secrets as service

internal_router = APIRouter(prefix="/internal", tags=["internal"])
router = APIRouter(prefix="/secrets", tags=["secrets"])

_STEP_SECRET_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"description": "The step may not use this path"},
    404: {"description": "Run or step run not found"},
    409: {"description": "The run or the step has ended"},
    413: {"description": "The values are too large"},
    422: {"description": "Malformed path or values"},
    503: {"description": "The secrets backend is not available"},
}


def _http(exc: service.StepSecretError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


# ---------------------------------------------------------------------------
# Internal: the services of a running step
# ---------------------------------------------------------------------------


class StepSecretPathRequest(BaseModel):
    """A step's read or delete: the step run calling and the path it names."""

    step_run_id: UUID
    # Validated by the service, so a refusal names the path rule it breaks.
    path: str = Field(max_length=1000)


class StepSecretWriteRequest(StepSecretPathRequest):
    """A step's write. Values are checked by the service, which never echoes them."""

    values: dict[str, Any]
    merge: bool = False


class StepSecretReadResponse(BaseModel):
    """The secret's keys and values; ``values`` is null when no secret exists there."""

    values: dict[str, str] | None


class StepSecretWriteResponse(BaseModel):
    """What a write stored, never the values."""

    path: str
    reference: str = Field(description="The secret without a key: append '/<key>' to read one")
    keys: list[str]
    created: bool


class StepSecretDeleteResponse(BaseModel):
    """Whether a secret existed at the path and is now gone."""

    deleted: bool


@internal_router.post(
    "/runs/{run_id}/secrets/read",
    dependencies=[Depends(no_store)],  # the answer holds a credential
    response_model=StepSecretReadResponse,
    responses=_STEP_SECRET_RESPONSES,
)
async def read_step_secret(
    run_id: UUID, payload: StepSecretPathRequest, db: AsyncSession = Depends(get_db)
) -> StepSecretReadResponse:
    """Read a secret for a running step (``services.read_secret``)."""
    try:
        values = await service.read_secret(db, run_id, payload.step_run_id, payload.path)
    except service.StepSecretError as exc:
        raise _http(exc) from exc
    return StepSecretReadResponse(values=values)


@internal_router.post(
    "/runs/{run_id}/secrets/write",
    response_model=StepSecretWriteResponse,
    responses=_STEP_SECRET_RESPONSES,
)
async def write_step_secret(
    run_id: UUID, payload: StepSecretWriteRequest, db: AsyncSession = Depends(get_db)
) -> StepSecretWriteResponse:
    """Write a secret for a running step (``services.write_secret``)."""
    try:
        outcome = await service.write_secret(
            db, run_id, payload.step_run_id, payload.path, payload.values, merge=payload.merge
        )
    except service.StepSecretError as exc:
        raise _http(exc) from exc
    return StepSecretWriteResponse(
        path=outcome.path,
        reference=outcome.reference,
        keys=list(outcome.keys),
        created=outcome.created,
    )


@internal_router.post(
    "/runs/{run_id}/secrets/delete",
    response_model=StepSecretDeleteResponse,
    responses=_STEP_SECRET_RESPONSES,
)
async def delete_step_secret(
    run_id: UUID, payload: StepSecretPathRequest, db: AsyncSession = Depends(get_db)
) -> StepSecretDeleteResponse:
    """Delete a secret for a running step (``services.delete_secret``)."""
    try:
        deleted = await service.delete_secret(db, run_id, payload.step_run_id, payload.path)
    except service.StepSecretError as exc:
        raise _http(exc) from exc
    return StepSecretDeleteResponse(deleted=deleted)


# ---------------------------------------------------------------------------
# The organization's policy
# ---------------------------------------------------------------------------


class StepSecretWritePolicyRead(BaseModel):
    """Whether steps of the active organization may write secrets, and where."""

    enabled: bool
    prefixes: list[str] = Field(
        description="Paths relative to the organization's secret root that steps may use, "
        "with everything below them"
    )
    root: str = Field(description="Where the paths live in the default backend")
    reference_root: str | None = Field(
        description="How a later step references what a step wrote: append '<path>/<key>'. "
        "Null when no default secrets backend is configured."
    )
    shared_organization: bool = Field(
        description="The organization is the shared one: its steps never write secrets"
    )


class StepSecretWritePolicyUpdate(BaseModel):
    """An admin's new policy for the active organization."""

    enabled: bool
    prefixes: list[str] = Field(default_factory=list, max_length=service.MAX_PREFIXES)


async def _active_org(db: AsyncSession, org_id: UUID) -> Organization:
    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return org


async def _policy_read(db: AsyncSession, org: Organization) -> StepSecretWritePolicyRead:
    policy = service.policy_of(org)
    backend = (
        await db.execute(
            select(SecretBackend)
            .where(SecretBackend.is_default.is_(True), SecretBackend.enabled.is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    root = f"orgs/{org.slug}/secrets/"
    return StepSecretWritePolicyRead(
        enabled=policy.enabled,
        prefixes=list(policy.prefixes),
        root=root,
        reference_root=f"{backend.scheme}://{root}" if backend is not None else None,
        shared_organization=org.is_shared,
    )


@router.get(
    "/step-writes",
    response_model=StepSecretWritePolicyRead,
    responses=AUTH_ERROR_RESPONSES,
    summary="Read where steps may write secrets",
)
async def get_step_write_policy(
    org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> StepSecretWritePolicyRead:
    """Whether steps of the active organization may write secrets, and under which paths."""
    return await _policy_read(db, await _active_org(db, org.org_id))


@router.put(
    "/step-writes",
    response_model=StepSecretWritePolicyRead,
    responses=AUTH_ERROR_RESPONSES,
    summary="Set where steps may write secrets",
)
async def update_step_write_policy(
    body: StepSecretWritePolicyUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StepSecretWritePolicyRead:
    """Switch secret writes by steps on or off and name the prefixes they may use.

    Steps whose handler declares that it writes secrets (``secret.write``) may
    then read, write and delete secrets at paths equal to or below a prefix.
    Turning it on for the shared organization is refused: every organization
    reads its secrets.
    """
    row = await _active_org(db, org.org_id)
    try:
        policy = service.build_policy(body.enabled, body.prefixes)
    except service.StepSecretError as exc:
        raise _http(exc) from exc
    if policy.enabled and row.is_shared:
        raise HTTPException(
            status_code=409,
            detail="The shared organization cannot let its steps write secrets: every "
            "organization reads them",
        )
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
    await db.refresh(row)
    return await _policy_read(db, row)
