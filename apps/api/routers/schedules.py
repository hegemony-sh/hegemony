# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Schedule management endpoints."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import ScheduleStatus, ScheduleType
from packages.core.enums import AuditAction, RunTriggerSource

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import FlowDefinition, FlowDefinitionVersion, Schedule as ScheduleModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    CronValidationRequest,
    CronValidationResponse,
    Schedule,
    ScheduleCreate,
    ScheduleListItem,
    ScheduleTriggerResponse,
    ScheduleUpdate,
)
from ..services.run_input_templates import may_template_run_inputs, refuse_unpermitted_templates
from ..services.schedules import (
    _ensure_tz_aware,
    compute_next_run_at,
    trigger_schedule_run,
    validate_cron,
)
from ..soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter
from ..tenancy import OrgContext
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter

router = APIRouter(prefix="/schedules", tags=["schedules"])


async def _get_schedule_in_org(
    db: AsyncSession, schedule_id: UUID, org: OrgContext, *, readable: bool = False
) -> "ScheduleModel | None":
    """Fetch a schedule by id within the active org (db.get would bypass scoping).

    ``readable`` additionally admits the designated shared org's schedules
    (view endpoints only; mutations and manual triggers stay strict).
    """
    criterion = org_read_filter(ScheduleModel, org) if readable else org_filter(ScheduleModel, org)
    result = await db.execute(
        select(ScheduleModel).where(ScheduleModel.id == schedule_id, criterion)
    )
    return result.scalar_one_or_none()


# Fields to include in audit log snapshots
SCHEDULE_AUDIT_FIELDS = [
    "id",
    "name",
    "flow_id",
    "flow_name",
    "flow_definition_version",
    "schedule_type",
    "status",
    "run_at",
    "cron_expression",
    "interval_seconds",
]


@router.get(
    "",
    response_model=list[ScheduleListItem],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_schedules(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
) -> list[ScheduleListItem]:
    """List the active organization's schedules.

    By default, soft-deleted schedules are hidden. ``include_deleted=true`` adds
    them; ``deleted_only=true`` lists only them (the "Deleted" tab).
    """
    query = (
        select(ScheduleModel)
        .where(org_read_filter(ScheduleModel, org))
        .order_by(ScheduleModel.created_at.desc())
    )

    query = query.where(
        *deleted_filter(
            ScheduleModel.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
        )
    )

    result = await db.execute(query)
    schedules = result.scalars().all()
    items = []
    for schedule in schedules:
        item = ScheduleListItem.model_validate(schedule)
        item.shared = is_shared_org_row(schedule)
        items.append(item)
    return items


@router.get(
    "/{schedule_id}",
    response_model=Schedule,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_schedule(
    schedule_id: UUID, org: CurrentOrg, db: AsyncSession = Depends(get_db)
) -> Schedule:
    """Get a schedule by ID (own org, or the shared org view-only)."""
    schedule = await _get_schedule_in_org(db, schedule_id, org, readable=True)
    if not schedule or schedule.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    response = Schedule.model_validate(schedule)
    response.shared = is_shared_org_row(schedule)
    return response


@router.post(
    "",
    response_model=Schedule,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_schedule(
    request: ScheduleCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Schedule:
    """Create a new schedule for a flow.

    Schedules can be one-time (run_at) or recurring (cron_expression or interval_seconds).

    A parameter value may hold a template only if the caller may edit the flow
    (403 otherwise), and the template may not use `secret()`, `env()` or
    `file()` (400).
    """
    actor_sub, actor_username = get_actor_info(principal)
    refuse_unpermitted_templates(
        request.params, may_template=may_template_run_inputs(principal, org, request.flow_id)
    )

    # Schedules may target the caller's own flows and — read-only — the
    # designated shared org's flows; the schedule row itself always belongs
    # to the caller's org, so runs execute as this org.
    result = await db.execute(
        select(FlowDefinition)
        .where(FlowDefinition.id == request.flow_id, org_read_filter(FlowDefinition, org))
        .with_for_update()
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    if flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow has been deleted")

    version_to_run = request.version or flow.committed_version
    if version_to_run is None:
        raise HTTPException(
            status_code=400, detail="Flow has no committed version. Commit the flow first."
        )
    if request.version:
        version_result = await db.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == flow.id,
                FlowDefinitionVersion.version == request.version,
            )
        )
        if not version_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Requested flow version not found")

    status = ScheduleStatus.ACTIVE if request.enabled else ScheduleStatus.DISABLED
    # Ensure run_at is timezone-aware for comparison (assume UTC if naive)
    run_at_aware = _ensure_tz_aware(request.run_at) if request.run_at else None
    if (
        request.schedule_type == ScheduleType.ONE_TIME
        and run_at_aware
        and run_at_aware <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=400, detail="run_at must be in the future")

    next_run = compute_next_run_at(
        request.schedule_type,
        run_at=run_at_aware,
        cron_expression=request.cron_expression,
        interval_seconds=request.interval_seconds,
    )

    # Reject active schedules that will never fire
    if status == ScheduleStatus.ACTIVE and next_run is None:
        raise HTTPException(
            status_code=400,
            detail="Schedule would never fire: could not compute a valid next run time. "
            "Check your cron expression or interval.",
        )

    schedule = ScheduleModel(
        name=request.name,
        org_id=org.org_id,
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=version_to_run,
        schedule_type=request.schedule_type,
        status=status,
        run_at=run_at_aware,
        cron_expression=request.cron_expression,
        interval_seconds=request.interval_seconds,
        timezone=request.timezone,
        related_targets_json={
            role: [str(device_id) for device_id in ids]
            for role, ids in request.related_targets.items()
        },
        params_json=request.params,
        next_run_at=next_run,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )

    db.add(schedule)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="schedule",
        resource_id=str(schedule.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(schedule)
    return Schedule.model_validate(schedule)


@router.patch(
    "/{schedule_id}",
    response_model=Schedule,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_schedule(
    schedule_id: UUID,
    request: ScheduleUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Schedule:
    """Update an existing schedule.

    Allows modifying schedule name, timing, parameters, and enabled state.
    New parameters follow the same template rules as on create.
    """
    schedule = await _get_schedule_in_org(db, schedule_id, org)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Don't allow updating soft-deleted schedules
    if schedule.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Capture before state for audit
    before_state = entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    if schedule.status == ScheduleStatus.COMPLETED and request.enabled is not None:
        raise HTTPException(status_code=400, detail="Completed schedules cannot be re-enabled")

    if request.name is not None:
        schedule.name = request.name
    if request.version is not None:
        version_result = await db.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == schedule.flow_id,
                FlowDefinitionVersion.version == request.version,
            )
        )
        if not version_result.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Requested flow version not found")
        schedule.flow_definition_version = request.version

    # Track whether schedule-affecting fields changed (for next_run_at recalc)
    cadence_changed = False

    if request.run_at is not None:
        # Reject run_at on recurring schedules
        if schedule.schedule_type == ScheduleType.RECURRING:
            raise HTTPException(
                status_code=400, detail="run_at is not applicable for recurring schedules"
            )
        schedule.run_at = request.run_at
        cadence_changed = True
    if request.cron_expression is not None:
        # Reject cron on one-time schedules
        if schedule.schedule_type == ScheduleType.ONE_TIME:
            raise HTTPException(
                status_code=400,
                detail="cron_expression is not applicable for one-time schedules",
            )
        schedule.cron_expression = request.cron_expression
        cadence_changed = True
    if request.interval_seconds is not None:
        # Reject interval on one-time schedules
        if schedule.schedule_type == ScheduleType.ONE_TIME:
            raise HTTPException(
                status_code=400,
                detail="interval_seconds is not applicable for one-time schedules",
            )
        schedule.interval_seconds = request.interval_seconds
        cadence_changed = True
    if request.related_targets is not None:
        schedule.related_targets_json = {
            role: [str(device_id) for device_id in ids]
            for role, ids in request.related_targets.items()
        }
    if request.params is not None:
        refuse_unpermitted_templates(
            request.params,
            may_template=schedule.flow_id is not None
            and may_template_run_inputs(principal, org, schedule.flow_id),
        )
        schedule.params_json = request.params
    if request.enabled is not None:
        schedule.status = ScheduleStatus.ACTIVE if request.enabled else ScheduleStatus.DISABLED
        cadence_changed = True  # Re-enabling may need a fresh next_run_at

    # Only recalculate next_run_at when schedule-affecting fields changed
    if cadence_changed:
        # Guard: reject re-enabling a one-time schedule whose run_at is in the past
        if (
            schedule.schedule_type == ScheduleType.ONE_TIME
            and schedule.status == ScheduleStatus.ACTIVE
            and schedule.run_at
        ):
            run_at_aware = _ensure_tz_aware(schedule.run_at)
            if run_at_aware <= datetime.now(UTC):
                raise HTTPException(
                    status_code=400,
                    detail="run_at is in the past. Update run_at to a future time.",
                )

        schedule.next_run_at = compute_next_run_at(
            schedule.schedule_type,
            run_at=schedule.run_at,
            cron_expression=schedule.cron_expression,
            interval_seconds=schedule.interval_seconds,
            last_run_at=schedule.last_run_at,
        )

        # Guard: reject active schedules that will never fire
        if schedule.status == ScheduleStatus.ACTIVE and schedule.next_run_at is None:
            raise HTTPException(
                status_code=400,
                detail="Schedule would never fire: could not compute a valid next run time. "
                "Check your cron expression or interval.",
            )
    schedule.updated_at = datetime.now(UTC)
    schedule.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="schedule",
        resource_id=str(schedule.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(schedule)
    return Schedule.model_validate(schedule)


@router.post(
    "/{schedule_id}/run",
    response_model=ScheduleTriggerResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def trigger_schedule(
    schedule_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> ScheduleTriggerResponse:
    """Trigger a schedule to run immediately (manual run)."""
    schedule = await _get_schedule_in_org(db, schedule_id, org)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    if schedule.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    if schedule.status != ScheduleStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Schedule is not active")

    actor_sub, actor_username = get_actor_info(principal)
    try:
        response = await trigger_schedule_run(
            db,
            schedule,
            is_manual=True,
            created_by=actor_username or actor_sub,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # Emit audit log for schedule-triggered run
    await emit_audit_log(
        db=db,
        event_type="run.started",
        action=AuditAction.START,
        outcome="success",
        resource_type="run",
        resource_id=str(response.run_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "run_id": str(response.run_id),
            "workflow_id": response.workflow_id,
            "schedule_id": str(schedule_id),
            "schedule_name": schedule.name,
            "flow_name": schedule.flow_name,
            "trigger_type": "schedule_run_now",
        },
        extra_details={"trigger_source": RunTriggerSource.RUN_NOW.value},
    )

    await db.commit()
    return response


@router.delete(
    "/{schedule_id}",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_schedule(
    schedule_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a schedule."""
    schedule = await _get_schedule_in_org(db, schedule_id, org)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Already soft-deleted
    if schedule.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Schedule not found")

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before deletion
    before_state = entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS)

    # Soft delete
    schedule.deleted_at = datetime.now(UTC)
    schedule.deleted_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="schedule",
        resource_id=str(schedule.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()


@router.post(
    "/{schedule_id}/restore",
    response_model=Schedule,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_schedule(
    schedule_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Schedule:
    """Restore a soft-deleted schedule."""
    schedule = await _get_schedule_in_org(db, schedule_id, org)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    if schedule.deleted_at is None:
        raise HTTPException(status_code=400, detail="Schedule is not deleted")

    actor_sub, actor_username = get_actor_info(principal)

    schedule.deleted_at = None
    schedule.deleted_by = None
    schedule.updated_at = datetime.now(UTC)
    schedule.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="schedule",
        resource_id=str(schedule.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS),
        entity=schedule,
    )

    await db.commit()
    await db.refresh(schedule)
    return Schedule.model_validate(schedule)


@router.delete(
    "/{schedule_id}/permanent",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def permanent_delete_schedule(
    schedule_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted schedule.

    This action is irreversible. Admin role required.
    Schedule must be soft-deleted first.
    """
    schedule = await _get_schedule_in_org(db, schedule_id, org)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    # Must be soft-deleted first
    if schedule.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Schedule must be soft-deleted first. Use DELETE /{id} to soft-delete.",
        )

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before permanent deletion
    before_state = entity_to_dict(schedule, SCHEDULE_AUDIT_FIELDS)

    # Emit audit log before deletion
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="schedule",
        resource_id=str(schedule.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(schedule)
    await db.commit()


@router.post(
    "/validate-cron",
    response_model=CronValidationResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def validate_cron_expression(request: CronValidationRequest) -> CronValidationResponse:
    """Validate a cron expression and return detailed information.

    Returns validation status, normalized expression, human-readable explanation,
    and next scheduled occurrences.
    """
    result = validate_cron(request.expression, request.count)
    return result
