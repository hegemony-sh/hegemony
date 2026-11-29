# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Trusted CAs: CA certificates an organization trusts for TLS, beyond the system store.

Steps of the organization's runs that verify TLS (``probe.tls``,
``probe.http``, ``http.request``, the ``netbox.*`` steps, and ``container.run``
when asked) trust the worker's system store plus these certificates. Each
entry is one certificate with a name; the subject, SHA-256 fingerprint and
validity dates are derived from it. Certificates are public, so the PEM is
returned as stored; every change is audited.

Only the active organization's own entries are listed and applied: the
shared organization's never apply to another organization's runs, so they
are not shown here either.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Run, TrustedCa as TrustedCaModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ErrorDetail,
    TrustedCa,
    TrustedCaBundleInternal,
    TrustedCaCreate,
    TrustedCaUpdate,
)
from ..services.trusted_cas import parse_trusted_ca, run_org_bundle
from ..tenancy import OrgContext
from ..tenancy_orm import org_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/trusted-cas", tags=["trusted-cas"])
internal_router = APIRouter(prefix="/internal", tags=["internal"])

# The fingerprint names the certificate; the PEM itself is public but long.
TRUSTED_CA_AUDIT_FIELDS = [
    "id",
    "name",
    "subject",
    "fingerprint_sha256",
    "not_before",
    "not_after",
]


async def _get_in_org(db: AsyncSession, ca_id: UUID, org: OrgContext) -> TrustedCaModel | None:
    result = await db.execute(
        select(TrustedCaModel).where(TrustedCaModel.id == ca_id, org_filter(TrustedCaModel, org))
    )
    return result.scalar_one_or_none()


async def _with_fingerprint(
    db: AsyncSession, org: OrgContext, fingerprint: str
) -> TrustedCaModel | None:
    result = await db.execute(
        select(TrustedCaModel).where(
            org_filter(TrustedCaModel, org), TrustedCaModel.fingerprint_sha256 == fingerprint
        )
    )
    return result.scalar_one_or_none()


def _duplicate(existing_name: str | None) -> HTTPException:
    named = f" as {existing_name!r}" if existing_name else ""
    return HTTPException(status_code=409, detail=f"This certificate is trusted already{named}")


@router.get("", response_model=list[TrustedCa], responses=AUTH_ERROR_RESPONSES)
async def list_trusted_cas(org: CurrentOrg, db: AsyncSession = Depends(get_db)) -> list[TrustedCa]:
    """List the CA certificates the organization trusts, by name."""
    result = await db.execute(
        select(TrustedCaModel)
        .where(org_filter(TrustedCaModel, org))
        .order_by(TrustedCaModel.name.asc(), TrustedCaModel.created_at.asc())
    )
    return [TrustedCa.model_validate(row) for row in result.scalars().all()]


@router.get(
    "/{ca_id}",
    response_model=TrustedCa,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def get_trusted_ca(
    ca_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> TrustedCa:
    """Get one trusted CA."""
    row = await _get_in_org(db, ca_id, org)
    if row is None:
        raise HTTPException(status_code=404, detail="Trusted CA not found")
    return TrustedCa.model_validate(row)


@router.post(
    "",
    response_model=TrustedCa,
    status_code=201,
    responses={
        400: {"description": "Invalid certificate", "model": ErrorDetail},
        409: {"description": "Already trusted", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def create_trusted_ca(
    request: TrustedCaCreate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> TrustedCa:
    """Trust one more CA certificate; a certificate the organization trusts already is refused."""
    try:
        facts = parse_trusted_ca(request.pem)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid CA certificate: {exc}") from exc
    existing = await _with_fingerprint(db, org, facts.fingerprint_sha256)
    if existing is not None:
        raise _duplicate(existing.name)
    actor_sub, actor_username = get_actor_info(principal)
    row = TrustedCaModel(
        id=uuid4(),
        org_id=org.org_id,
        name=request.name,
        pem=facts.pem,
        subject=facts.subject,
        fingerprint_sha256=facts.fingerprint_sha256,
        not_before=facts.not_before,
        not_after=facts.not_after,
        created_by=actor_username or actor_sub,
        created_at=datetime.now(UTC),
    )
    db.add(row)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.TRUST_ANCHOR,
        resource_id=str(row.id),
        resource_name=row.name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(row, TRUSTED_CA_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _duplicate(None) from exc
    await db.refresh(row)
    logger.info(
        "create_trusted_ca",
        extra={"trusted_ca_id": str(row.id), "fingerprint": row.fingerprint_sha256},
    )
    return TrustedCa.model_validate(row)


@router.patch(
    "/{ca_id}",
    response_model=TrustedCa,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def update_trusted_ca(
    ca_id: UUID,
    request: TrustedCaUpdate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> TrustedCa:
    """Rename a trusted CA. A different certificate is a new entry."""
    row = await _get_in_org(db, ca_id, org)
    if row is None:
        raise HTTPException(status_code=404, detail="Trusted CA not found")
    before_state = entity_to_dict(row, TRUSTED_CA_AUDIT_FIELDS)
    row.name = request.name
    row.updated_at = datetime.now(UTC)
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.TRUST_ANCHOR,
        resource_id=str(row.id),
        resource_name=row.name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(row, TRUSTED_CA_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    await db.commit()
    await db.refresh(row)
    return TrustedCa.model_validate(row)


@router.delete(
    "/{ca_id}",
    status_code=204,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def delete_trusted_ca(
    ca_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Stop trusting a CA; steps that start afterwards no longer trust it."""
    row = await _get_in_org(db, ca_id, org)
    if row is None:
        raise HTTPException(status_code=404, detail="Trusted CA not found")
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.TRUST_ANCHOR,
        resource_id=str(row.id),
        resource_name=row.name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=entity_to_dict(row, TRUSTED_CA_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    deleted_id = str(row.id)
    await db.delete(row)
    await db.commit()
    logger.info("delete_trusted_ca", extra={"trusted_ca_id": deleted_id})


@internal_router.get(
    "/runs/{run_id}/trusted-cas",
    response_model=TrustedCaBundleInternal,
    responses={404: {"description": "Run not found", "model": ErrorDetail}},
)
async def get_run_trusted_cas_internal(
    run_id: UUID, db: AsyncSession = Depends(get_db)
) -> TrustedCaBundleInternal:
    """Internal endpoint for the worker: the CAs a run's steps trust beyond the system store.

    The organization is the run's own, looked up here from the run, never
    named by the caller: for a flow shared from the shared organization it is
    the organization that runs it. The shared organization's list never
    applies to another organization's run, and lists are never combined.
    """
    run_org_id = await db.scalar(select(Run.org_id).where(Run.id == run_id))
    if run_org_id is None:
        raise HTTPException(status_code=404, detail="Run not found")
    pem, count = await run_org_bundle(db, run_org_id)
    return TrustedCaBundleInternal(pem=pem, count=count)
