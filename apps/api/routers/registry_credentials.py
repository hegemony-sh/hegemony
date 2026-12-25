# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Registry credentials: per-organization logins for external container registries.

A credential is a registry host, a username and a password stored as a
secret reference. Container steps in the organization use it automatically
when their image lives on that host (the worker writes it into the step's
Docker configuration). The password value never reaches the API: the test
endpoint resolves the reference in the owning organization's namespace for
the duration of one probe and drops it.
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
from ..models import RegistryCredential as RegistryCredentialModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ErrorDetail,
    RegistryCredential,
    RegistryCredentialCreate,
    RegistryCredentialTestResult,
    RegistryCredentialUpdate,
)
from ..services.registry_credentials import probe_registry_login
from ..services.storage.connections import build_org_scoped_resolver
from ..tenancy import OrgContext
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter
from .repositories import validate_url_for_ssrf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/registry-credentials", tags=["registry-credentials"])

# The reference is a secret path, not a value, and the audit log is the
# record of which path a credential pointed at when it changed.
REGISTRY_CREDENTIAL_AUDIT_FIELDS = ["id", "host", "username", "password_ref", "description"]


def _response(credential: RegistryCredentialModel) -> RegistryCredential:
    """Build the response, dropping the secret path on shared-organization rows."""
    response = RegistryCredential.model_validate(credential)
    response.password_ref_set = bool(credential.password_ref)
    response.shared = is_shared_org_row(credential)
    if response.shared:
        response.password_ref = None
    return response


async def _get_credential_in_org(
    db: AsyncSession, credential_id: UUID, org: OrgContext, *, readable: bool = False
) -> RegistryCredentialModel | None:
    """Fetch a credential by id within the active organization.

    ``readable`` additionally admits the shared organization's rows (view
    endpoints only); mutations and the login test stay strict.
    """
    criterion = (
        org_read_filter(RegistryCredentialModel, org)
        if readable
        else org_filter(RegistryCredentialModel, org)
    )
    result = await db.execute(
        select(RegistryCredentialModel).where(
            RegistryCredentialModel.id == credential_id, criterion
        )
    )
    return result.scalar_one_or_none()


async def _host_taken(
    db: AsyncSession, org: OrgContext, host: str, *, exclude: UUID | None
) -> bool:
    stmt = select(RegistryCredentialModel.id).where(
        org_filter(RegistryCredentialModel, org), RegistryCredentialModel.host == host
    )
    if exclude is not None:
        stmt = stmt.where(RegistryCredentialModel.id != exclude)
    return (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None


@router.get("", response_model=list[RegistryCredential], responses=AUTH_ERROR_RESPONSES)
async def list_registry_credentials(
    org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> list[RegistryCredential]:
    """List the organization's registry credentials (plus shared read-only ones)."""
    result = await db.execute(
        select(RegistryCredentialModel)
        .where(org_read_filter(RegistryCredentialModel, org))
        .order_by(RegistryCredentialModel.host.asc())
    )
    return [_response(row) for row in result.scalars().all()]


@router.get(
    "/{credential_id}",
    response_model=RegistryCredential,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def get_registry_credential(
    credential_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> RegistryCredential:
    """Get one registry credential."""
    credential = await _get_credential_in_org(db, credential_id, org, readable=True)
    if credential is None:
        raise HTTPException(status_code=404, detail="Registry credential not found")
    return _response(credential)


@router.post(
    "",
    response_model=RegistryCredential,
    status_code=201,
    responses={409: {"description": "Conflict", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def create_registry_credential(
    request: RegistryCredentialCreate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> RegistryCredential:
    """Add a login for a registry host (one per host per organization)."""
    if await _host_taken(db, org, request.host, exclude=None):
        raise HTTPException(
            status_code=409, detail=f"A credential for {request.host} already exists"
        )
    actor_sub, actor_username = get_actor_info(principal)
    credential = RegistryCredentialModel(
        id=uuid4(),
        org_id=org.org_id,
        host=request.host,
        username=request.username,
        password_ref=request.password_ref,
        description=request.description,
        created_at=datetime.now(UTC),
    )
    db.add(credential)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.REGISTRY_CREDENTIAL,
        resource_id=str(credential.id),
        resource_name=credential.host,
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(credential, REGISTRY_CREDENTIAL_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"A credential for {request.host} already exists"
        ) from exc
    await db.refresh(credential)
    logger.info(
        "create_registry_credential",
        extra={"registry_credential_id": str(credential.id), "host": credential.host},
    )
    return _response(credential)


@router.patch(
    "/{credential_id}",
    response_model=RegistryCredential,
    responses={
        404: {"description": "Not Found", "model": ErrorDetail},
        409: {"description": "Conflict", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def update_registry_credential(
    credential_id: UUID,
    request: RegistryCredentialUpdate,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> RegistryCredential:
    """Change a credential's host, username, password reference or note."""
    credential = await _get_credential_in_org(db, credential_id, org)
    if credential is None:
        raise HTTPException(status_code=404, detail="Registry credential not found")
    update_data = request.model_dump(exclude_unset=True)
    for field in ("host", "username", "password_ref"):
        if field in update_data and update_data[field] is None:
            raise HTTPException(status_code=400, detail=f"{field} must not be null")
    new_host = update_data.get("host", credential.host)
    if new_host != credential.host and await _host_taken(db, org, new_host, exclude=credential.id):
        raise HTTPException(status_code=409, detail=f"A credential for {new_host} already exists")

    before_state = entity_to_dict(credential, REGISTRY_CREDENTIAL_AUDIT_FIELDS)
    for field, value in update_data.items():
        setattr(credential, field, value)
    if (
        new_host != before_state["host"]
        or "username" in update_data
        or "password_ref" in update_data
    ):
        # A different login is untested until proven otherwise.
        credential.last_connected_at = None
    credential.updated_at = datetime.now(UTC)

    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.REGISTRY_CREDENTIAL,
        resource_id=str(credential.id),
        resource_name=credential.host,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(credential, REGISTRY_CREDENTIAL_AUDIT_FIELDS),
        org_id=org.org_id,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"A credential for {new_host} already exists"
        ) from exc
    await db.refresh(credential)
    logger.info(
        "update_registry_credential",
        extra={"registry_credential_id": str(credential.id), "host": credential.host},
    )
    return _response(credential)


@router.delete(
    "/{credential_id}",
    status_code=204,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def delete_registry_credential(
    credential_id: UUID,
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Remove a credential; steps pulling from that host go anonymous again."""
    credential = await _get_credential_in_org(db, credential_id, org)
    if credential is None:
        raise HTTPException(status_code=404, detail="Registry credential not found")
    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(credential, REGISTRY_CREDENTIAL_AUDIT_FIELDS)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.REGISTRY_CREDENTIAL,
        resource_id=str(credential.id),
        resource_name=credential.host,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        org_id=org.org_id,
    )
    host = credential.host
    await db.delete(credential)
    await db.commit()
    logger.info(
        "delete_registry_credential",
        extra={"registry_credential_id": str(credential_id), "host": host},
    )


@router.post(
    "/{credential_id}/test",
    response_model=RegistryCredentialTestResult,
    responses={404: {"description": "Not Found", "model": ErrorDetail}, **AUTH_ERROR_RESPONSES},
)
async def test_registry_credential(
    credential_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> RegistryCredentialTestResult:
    """Try the login against the registry.

    Always returns HTTP 200; failures are encoded in ``ok``/``error_kind``.
    Shared-organization rows 404 like other mutations: tenants must not be
    able to probe the owning organization's credentials. The probe runs the
    API's SSRF guard on every URL it calls (the registry and the token realm
    the registry names) and connects only to addresses the guard returned;
    a credential for a registry on a private network is still used by steps,
    only this test is refused for it.
    """
    credential = await _get_credential_in_org(db, credential_id, org)
    if credential is None:
        raise HTTPException(status_code=404, detail="Registry credential not found")

    host = credential.host
    try:
        resolver = await build_org_scoped_resolver(db, credential.org_id, [credential.password_ref])
        password = resolver.resolve_string(credential.password_ref)
    except Exception as exc:
        # Class name only: the message could carry the secret path or the
        # backend's own error text.
        logger.warning(
            "test_registry_credential_resolve_failed",
            extra={"registry_credential_id": str(credential.id), "error": type(exc).__name__},
        )
        return RegistryCredentialTestResult(
            ok=False,
            host=host,
            message=f"The password reference could not be resolved ({type(exc).__name__})",
            error_kind="auth",
        )
    if not isinstance(password, str) or not password:
        return RegistryCredentialTestResult(
            ok=False,
            host=host,
            message="The password reference resolved to an empty value",
            error_kind="auth",
        )
    # The value lives in this frame only for the probe; it is never logged
    # or stored.
    outcome = await probe_registry_login(
        host, credential.username, password, url_guard=validate_url_for_ssrf
    )

    if outcome.ok:
        credential.last_connected_at = datetime.now(UTC)
        await db.commit()
    logger.info(
        "test_registry_credential",
        extra={
            "registry_credential_id": str(credential.id),
            "host": host,
            "ok": outcome.ok,
            "error_kind": outcome.error_kind,
        },
    )
    return RegistryCredentialTestResult(
        ok=outcome.ok, host=host, message=outcome.message, error_kind=outcome.error_kind
    )
