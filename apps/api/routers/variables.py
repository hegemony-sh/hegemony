# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Global variables management endpoints.

Variables are cleartext key-value pairs stored in DB and resolved by worker
via ``{{ vars.NAME }}`` Jinja references.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Variable as VariableModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    DeleteResponse,
    ErrorDetail,
    VariableCreate,
    VariableRead,
    VariableUpdate,
)
from ..soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter

router = APIRouter(prefix="/variables", tags=["variables"])

VARIABLE_AUDIT_FIELDS = [
    "id",
    "org_id",
    "name",
    "description",
    # Intentionally exclude `value` to avoid leaking cleartext in audit snapshots.
]


def _to_read(variable: VariableModel) -> VariableRead:
    read = VariableRead.model_validate(variable)
    read.shared = is_shared_org_row(variable)
    return read


@router.get(
    "",
    response_model=list[VariableRead],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_variables(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
) -> list[VariableRead]:
    """List variables in the active organization.

    By default returns active variables only. ``include_deleted=true`` adds
    deleted ones; ``deleted_only=true`` lists only them.
    Includes the designated shared org's variables (flagged ``shared``,
    read-only) when the deployment configures one.
    """
    query = (
        select(VariableModel)
        .where(org_read_filter(VariableModel, org))
        .order_by(VariableModel.name.asc())
    )
    query = query.where(
        *deleted_filter(
            VariableModel.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
        )
    )
    result = await db.execute(query)
    return [_to_read(v) for v in result.scalars().all()]


@router.get(
    "/{variable_id}",
    response_model=VariableRead,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Variable not found", "model": ErrorDetail},
    },
)
async def get_variable(
    variable_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> VariableRead:
    """Get a variable by ID (own org, or the shared org read-only)."""
    result = await db.execute(
        select(VariableModel).where(
            VariableModel.id == variable_id, org_read_filter(VariableModel, org)
        )
    )
    variable = result.scalar_one_or_none()
    if not variable or variable.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Variable not found")
    return _to_read(variable)


@router.post(
    "",
    response_model=VariableRead,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_variable(
    request: VariableCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> VariableRead:
    """Create a variable in the active organization."""
    existing = await db.execute(
        select(VariableModel).where(
            org_filter(VariableModel, org),
            VariableModel.name == request.name,
            VariableModel.deleted_at.is_(None),
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Variable with this name already exists")

    actor_sub, actor_username = get_actor_info(principal)
    variable = VariableModel(
        id=uuid4(),
        org_id=org.org_id,
        name=request.name,
        value=request.value,
        description=request.description,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(variable)

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="variable",
        resource_id=str(variable.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(variable, VARIABLE_AUDIT_FIELDS),
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Variable with this name already exists"
        ) from None

    await db.refresh(variable)
    return _to_read(variable)


@router.patch(
    "/{variable_id}",
    response_model=VariableRead,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Variable not found", "model": ErrorDetail},
    },
)
async def update_variable(
    variable_id: UUID,
    request: VariableUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> VariableRead:
    """Update variable value and/or description."""
    result = await db.execute(
        select(VariableModel).where(VariableModel.id == variable_id, org_filter(VariableModel, org))
    )
    variable = result.scalar_one_or_none()
    if not variable or variable.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Variable not found")

    if not request.model_fields_set:
        raise HTTPException(
            status_code=400,
            detail="No fields to update. Provide at least one of: value, description",
        )

    before_state = entity_to_dict(variable, VARIABLE_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    if "value" in request.model_fields_set:
        # Variable value cannot be set to null. Accept explicit updates only when
        # a non-null value is provided.
        if request.value is None:
            raise HTTPException(status_code=400, detail="Variable value cannot be null")
        variable.value = request.value
    if "description" in request.model_fields_set:
        variable.description = request.description

    variable.updated_at = datetime.now(UTC)
    variable.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="variable",
        resource_id=str(variable.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(variable, VARIABLE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(variable)
    return _to_read(variable)


@router.delete(
    "/{variable_id}",
    response_model=DeleteResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Variable not found", "model": ErrorDetail},
    },
)
async def delete_variable(
    variable_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> DeleteResponse:
    """Delete variable."""
    result = await db.execute(
        select(VariableModel).where(VariableModel.id == variable_id, org_filter(VariableModel, org))
    )
    variable = result.scalar_one_or_none()
    if not variable or variable.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Variable not found")

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(variable, VARIABLE_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="variable",
        resource_id=str(variable.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    now = datetime.now(UTC)
    variable.deleted_at = now
    variable.deleted_by = actor_sub
    variable.updated_at = now
    variable.updated_by = actor_sub
    await db.commit()
    return DeleteResponse(status="deleted", id=variable_id)


@router.post(
    "/{variable_id}/restore",
    response_model=VariableRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_variable(
    variable_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> VariableRead:
    """Restore a soft-deleted variable."""
    result = await db.execute(
        select(VariableModel).where(VariableModel.id == variable_id, org_filter(VariableModel, org))
    )
    variable = result.scalar_one_or_none()
    if not variable:
        raise HTTPException(status_code=404, detail="Variable not found")
    if variable.deleted_at is None:
        raise HTTPException(status_code=400, detail="Variable is not deleted")

    existing = await db.execute(
        select(VariableModel).where(
            VariableModel.org_id == variable.org_id,
            VariableModel.name == variable.name,
            VariableModel.deleted_at.is_(None),
            VariableModel.id != variable_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="Variable name conflict with an active variable. Rename before restoring.",
        )

    actor_sub, actor_username = get_actor_info(principal)
    variable.deleted_at = None
    variable.deleted_by = None
    variable.updated_at = datetime.now(UTC)
    variable.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="variable",
        resource_id=str(variable.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(variable, VARIABLE_AUDIT_FIELDS),
        entity=variable,
    )

    await db.commit()
    await db.refresh(variable)
    return _to_read(variable)


@router.delete(
    "/{variable_id}/permanent",
    response_model=DeleteResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def permanent_delete_variable(
    variable_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> DeleteResponse:
    """Permanently delete a soft-deleted variable."""
    result = await db.execute(
        select(VariableModel).where(VariableModel.id == variable_id, org_filter(VariableModel, org))
    )
    variable = result.scalar_one_or_none()
    if not variable:
        raise HTTPException(status_code=404, detail="Variable not found")
    if variable.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Variable must be soft-deleted first. Use DELETE /variables/{id}.",
        )

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(variable, VARIABLE_AUDIT_FIELDS)

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="variable",
        resource_id=str(variable.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(variable)
    await db.commit()
    return DeleteResponse(status="deleted", id=variable_id)
