# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Internal endpoints for worker callbacks."""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import (
    ApprovalStatus,
    EventKind,
    RunStatus,
    ScheduleStatus,
    StepStatus,
)
from packages.core.enums import (
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    NotificationEvent,
    RunTriggerSource,
)
from packages.core.step_tags import MAX_TAG_VALUE_LENGTH, StepTagError, parse_step_tags

from ..audit import emit_audit_log
from ..db import get_db
from ..models import (
    ApprovalRequest,
    Device,
    FlowAttachment,
    FlowAttachmentVersion,
    FlowDefinition,
    FlowDefinitionVersion,
    FlowNotificationSubscription,
    NotificationDestination,
    Organization,
    RegistryCredential,
    Run,
    RunArtifact,
    RunEvent,
    RunSource,
    RunTarget,
    Schedule as ScheduleModel,
    SecretBackend,
    StepRun,
    WorkerHeartbeat,
)
from ..schemas import (
    ApprovalAlreadyDecidedDetail,
    ApprovalRequest as ApprovalRequestSchema,
    AttachmentContent,
    CreateApprovalPayload,
    CreateRunResponse,
    DueScheduleItem,
    DueSchedulesResponse,
    ErrorDetail,
    ExternalApprovalCheckPayload,
    ExternalApprovalCheckResponse,
    MaintenanceJobRunSummary,
    MaintenanceJobSkipSummary,
    MaintenanceTickResponse,
    PlatformSettingsOverridesInternal,
    RegistryCredentialInternal,
    RunCreate,
    RunSourceInfo,
    ScheduleTriggerResponse,
    UpdateApprovalPayload,
    WindowWaitSettleRequest,
)
from ..services.approval_decisions import dispatch_approval_notification, saved_decision
from ..services.approvals_audit import approval_snapshot, emit_approval_audit
from ..services.external_approvals import record_external_check
from ..services.flow_notification_templates import flow_notification_default_templates
from ..services.flow_outputs import FlowOutputError, evaluate_flow_outputs
from ..services.maintenance import run_due_jobs
from ..services.notifications import (
    build_approval_context,
    build_run_context,
    get_notification_destinations_for_event,
    load_flow_notification_override,
    trigger_notification_workflow,
)
from ..services.run_events import append_run_finished_event
from ..services.run_status_sync import close_dangling_rows
from ..services.run_tokens import end_run_access
from ..services.run_windows import settle_window_wait
from ..services.runs import create_run_from_request
from ..services.schedules import (
    record_transient_failure,
    record_trigger_failure,
    trigger_schedule_run,
)
from ..services.shared_org import load_org_variables, resolve_shared_org_id
from ..services.statuses import TERMINAL_RUN_STATUSES
from ..services.worker_build import note_worker_build
from ..temporal_client import get_temporal_client
from ..utils import sanitize_run_artifact_name

logger = logging.getLogger(__name__)

# Statuses a person set with a decision. The worker may not replace them.
_DECIDED_APPROVAL_STATUSES = frozenset(
    {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.DECIDED}
)


# ============================================================
# Response Models
# ============================================================


class RunInternalArtifact(BaseModel):
    """Artifact in internal run response."""

    id: str
    step_id: str | None
    name: str
    kind: str
    content_text: str | None
    content_json: dict[str, Any] | None
    created_at: str | None = None


class RunInternalResponse(BaseModel):
    """Response for internal run endpoint."""

    id: str
    status: str
    workflow_id: str
    flow_id: str | None = None
    flow_definition_version: int | None = None
    flow_name: str
    name: str | None
    error_message: str | None = None
    parent_run_id: str | None = None
    parent_step_run_id: str | None = None
    # When the run ended (ISO 8601), for the worker's sweep of step containers
    # left running by a run that ended; null while it runs.
    finished_at: str | None = None
    artifacts: list[RunInternalArtifact]


class CreateChildRunInternalRequest(BaseModel):
    """Worker request to create a child flow run."""

    flow_id: UUID | None = None
    flow_name: str | None = Field(
        None,
        max_length=255,
        description=(
            "Child flow name, resolved to the newest non-deleted flow at launch "
            "time — the portable alternative to flow_id for imported bundles. "
            "Provide exactly one of flow_id / flow_name."
        ),
    )
    version: int | None = Field(
        None,
        ge=1,
        description="Specific committed child flow version to run; omit to use latest.",
    )
    name: str | None = Field(None, max_length=255)
    related_targets: dict[str, list[UUID]] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    parent_run_id: UUID
    parent_step_run_id: UUID


class RunOutputsInternalResponse(BaseModel):
    """Evaluated flow outputs for a completed run."""

    run_id: str
    status: str
    outputs: dict[str, Any] = Field(default_factory=dict)


# Internal router: only the platform's services (worker, scheduler), by their Keycloak tokens
def _parse_phase(value: object) -> str | None:
    """Normalize the ``phase`` a worker sends on an event or artifact.

    It is the step's ``phase`` tag, free text: blank means none, and anything
    longer than a tag value may carry is refused rather than truncated.
    """
    if value is None:
        return None
    phase = str(value).strip()
    if not phase:
        return None
    if len(phase) > MAX_TAG_VALUE_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid phase: longer than {MAX_TAG_VALUE_LENGTH} characters",
        )
    return phase


router = APIRouter(
    prefix="/internal",
    tags=["internal"],
)


def _http_detail_text(detail: Any) -> str:
    """Render an HTTPException detail as the one line an operator should read."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        for key in ("detail", "message", "error"):
            value = detail.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return str(detail)


def _record_and_log_trigger_failure(
    schedule: ScheduleModel,
    *,
    status_code: int,
    reason: str,
    transient: bool = False,
) -> None:
    """Persist a failed trigger on the schedule and log why it failed.

    The scheduler only ever sees the status code, so this log line is where the
    reason lands for anyone reading the API's logs; the record helpers carry
    the same reason to the Schedules pages. A refusal skips the occurrence; a
    transient (server-side) failure keeps it and retries shortly.
    """
    if transient:
        record_transient_failure(schedule, reason)
    else:
        record_trigger_failure(schedule, reason)
    # Log what was stored, not the raw reason: the stored form is bounded, and a
    # log that disagreed with the schedule page would send readers hunting for a
    # difference that is not there.
    stored_reason = schedule.last_error
    logger.warning(
        "Schedule trigger refused for %s (%s): %s",
        schedule.name,
        schedule.id,
        stored_reason,
        extra={
            "action": "schedule_trigger_refused",
            "schedule_id": str(schedule.id),
            "schedule_name": schedule.name,
            "flow_name": schedule.flow_name,
            "status_code": status_code,
            "detail": stored_reason,
            "next_run_at": schedule.next_run_at.isoformat() if schedule.next_run_at else None,
        },
    )


# ============================================================
# Notification Event Mapping
# ============================================================


def _map_run_status_to_event(old_status: RunStatus | None, new_status: RunStatus) -> str | None:
    """Map run status transition to notification event."""
    # Only emit event if this is a real transition
    if old_status == new_status:
        return None

    # Special case: resuming from approval triggers RUN_RESUMED, not RUN_STARTED
    if old_status == RunStatus.WAITING_APPROVAL and new_status == RunStatus.RUNNING:
        return NotificationEvent.RUN_RESUMED.value

    # Special case: resuming from paused triggers RUN_RESUMED, not RUN_STARTED
    if old_status == RunStatus.PAUSED and new_status == RunStatus.RUNNING:
        return NotificationEvent.RUN_RESUMED.value

    # Special case: a maintenance window opening resumes the run too
    if old_status == RunStatus.WAITING_WINDOW and new_status == RunStatus.RUNNING:
        return NotificationEvent.RUN_RESUMED.value

    # Map final/transitional statuses to events
    # Note: WAITING_APPROVAL is not mapped here because approval.requested is dispatched separately.
    # WAITING_WINDOW is not mapped either: the run was approved or started on
    # purpose, and waiting for its window is the plan, not news.
    status_to_event = {
        RunStatus.RUNNING: NotificationEvent.RUN_STARTED.value,
        RunStatus.PAUSED: NotificationEvent.RUN_PAUSED.value,
        RunStatus.CANCELLED: NotificationEvent.RUN_CANCELLED.value,
        RunStatus.FAILED: NotificationEvent.RUN_FAILED.value,
        RunStatus.SUCCESS: NotificationEvent.RUN_COMPLETED.value,
    }

    return status_to_event.get(new_status)


@router.patch("/runs/{run_id}")
async def update_run_internal(
    run_id: UUID,
    update: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to update run status.

    Returns notification info that the worker should dispatch.
    The worker is responsible for calling dispatch_notification activity.

    When the update ends the run, the run's event log gets its finished line;
    ``terminal_node_id``/``terminal_node_name`` name the terminal node the run
    reached, when it reached one.
    """
    from sqlalchemy import update as sql_update

    # Locked: a status change a person makes at the same time (a resume)
    # commits first, and this one then reads and follows it.
    result = await db.execute(select(Run).where(Run.id == run_id).with_for_update())
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Track old status for notification
    old_status = run.status
    new_status = RunStatus(update["status"]) if "status" in update else None

    # A cancelled run is over and its cancel has been announced. A worker that
    # has not noticed yet (or an older one, which reported the cancel as a
    # failure) must not reopen it or end it another way. Only CANCELLED is
    # final here: a run may still report over its own FAILED, as an older
    # run does when a wired output takes it on.
    if old_status == RunStatus.CANCELLED and new_status not in (None, RunStatus.CANCELLED):
        logger.info(
            json.dumps(
                {
                    "action": "ignored_status_of_cancelled_run",
                    "run_id": str(run_id),
                    "status": new_status.value,
                }
            )
        )
        # Ends the transaction that holds the row lock.
        await db.rollback()
        return {"status": "ok", "notification": None}

    if "status" in update:
        run.status = RunStatus(update["status"])
        # Keep pause bookkeeping in sync so workflow-origin pauses (pause
        # steps) can be resumed via the resume endpoint, and stale pause
        # state is cleared when the run leaves PAUSED via signal/timeout
        if new_status == RunStatus.PAUSED:
            run.is_paused = True
            if run.paused_at is None:
                run.paused_at = datetime.now(UTC)
        else:
            run.is_paused = False
            run.paused_at = None
    if "error_message" in update and update["error_message"]:
        run.error_message = update["error_message"]
    if "failed_at_step_id" in update and update["failed_at_step_id"]:
        run.failed_at_step_id = update["failed_at_step_id"]
    if "started_at" in update and update["started_at"]:
        started = datetime.fromisoformat(update["started_at"])
        run.started_at = started.replace(tzinfo=None) if started.tzinfo else started
    if "finished_at" in update and update["finished_at"]:
        finished = datetime.fromisoformat(update["finished_at"])
        run.finished_at = finished.replace(tzinfo=None) if finished.tzinfo else finished

    # When run ends (FAILED or CANCELLED), cancel any pending approvals
    if new_status in (RunStatus.FAILED, RunStatus.CANCELLED):
        await db.execute(
            sql_update(ApprovalRequest)
            .where(ApprovalRequest.run_id == run_id)
            .where(ApprovalRequest.status == ApprovalStatus.PENDING)
            .values(status=ApprovalStatus.CANCELLED, decided_at=datetime.now(UTC))
        )
    # Any terminal status: the run's step tokens expire within the run-end
    # grace period (a step may still be stopping; see run_tokens.grace).
    if new_status in TERMINAL_RUN_STATUSES:
        # Only on the move into a terminal status: a run cancelled from the
        # API already has its finished line when the workflow reports back.
        if old_status not in TERMINAL_RUN_STATUSES:
            await append_run_finished_event(
                db,
                run,
                terminal_id=update.get("terminal_node_id"),
                terminal_name=update.get("terminal_node_name"),
                error=update.get("error_message"),
            )
        await end_run_access(db, run_id)

    await db.commit()

    # Determine if notification is needed for this status change
    notification_event = _map_run_status_to_event(old_status, run.status)
    notification_info = None

    if notification_event and run.flow_id:
        destinations, _ = await get_notification_destinations_for_event(
            db,
            run.flow_id,
            notification_event,
            org_id=run.org_id,
        )

        if destinations:
            notification_info = {
                "event": notification_event,
                "destinations": destinations,
                "run_context": build_run_context(run),
                "default_notification_templates": flow_notification_default_templates(),
                "notification_templates": await load_flow_notification_override(db, run.flow_id),
            }

    return {"status": "ok", "notification": notification_info}


# ============================================================
# Schedule Internal Endpoints
# ============================================================


@router.get(
    "/schedules/due",
    response_model=DueSchedulesResponse,
    responses={
        200: {
            "description": (
                "Due schedules as a 'schedules' array of objects containing "
                "schedule_id, schedule_name, and flow_name"
            )
        },
    },
)
async def list_due_schedules(
    limit: int = 25,
    db: AsyncSession = Depends(get_db),
) -> DueSchedulesResponse:
    """List due schedules with basic metadata."""
    now = datetime.now(UTC)
    result = await db.execute(
        select(ScheduleModel)
        .where(ScheduleModel.status == ScheduleStatus.ACTIVE)
        .where(ScheduleModel.deleted_at.is_(None))
        .where(ScheduleModel.next_run_at.is_not(None))
        .where(ScheduleModel.next_run_at <= now)
        .order_by(ScheduleModel.next_run_at.asc())
        .limit(limit)
    )
    schedules = result.scalars().all()
    return DueSchedulesResponse(
        schedules=[
            DueScheduleItem(
                schedule_id=schedule.id,
                schedule_name=schedule.name,
                flow_name=schedule.flow_name,
            )
            for schedule in schedules
        ],
    )


# Request-less actors: internal routes carry the worker's token, not a person.
WORKER_ACTOR = "system:worker"
SCHEDULER_ACTOR = "system:scheduler"


async def _record_schedule_skip(
    db: AsyncSession, schedule: ScheduleModel, *, reason: str, detail: str
) -> None:
    """Record a due schedule occurrence that produced no run."""
    await emit_audit_log(
        db=db,
        event_type="schedule.skipped",
        action=AuditAction.START,
        outcome=AuditOutcome.FAILURE,
        resource_type=AuditResourceType.SCHEDULE,
        entity=schedule,
        actor_sub=SCHEDULER_ACTOR,
        actor_username="scheduler",
        extra_details={
            "reason": reason,
            "detail": detail,
            "trigger_source": RunTriggerSource.SCHEDULE.value,
        },
    )


@router.post(
    "/schedules/{schedule_id}/trigger",
    response_model=ScheduleTriggerResponse,
    responses={
        404: {"description": "Schedule not found", "model": ErrorDetail},
        400: {"description": "Schedule is not active", "model": ErrorDetail},
        409: {"description": "Schedule not due yet or already claimed", "model": ErrorDetail},
    },
)
async def trigger_schedule_internal(
    schedule_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> ScheduleTriggerResponse:
    """Trigger a schedule run from worker.

    Uses atomic update with WHERE clause to prevent race conditions
    when multiple workers try to trigger the same schedule.
    """
    from sqlalchemy import update

    now = datetime.now(UTC)

    # Atomically claim the schedule: only succeeds if schedule is due and active
    result = await db.execute(
        update(ScheduleModel)
        .where(ScheduleModel.id == schedule_id)
        .where(ScheduleModel.status == ScheduleStatus.ACTIVE)
        .where(ScheduleModel.deleted_at.is_(None))
        .where(ScheduleModel.next_run_at.is_not(None))
        .where(ScheduleModel.next_run_at <= now)
        .values(next_run_at=None)  # Temporarily clear to claim
        .returning(ScheduleModel)
    )
    schedule = result.scalar_one_or_none()

    if not schedule:
        # Check why claim failed
        existing = await db.get(ScheduleModel, schedule_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Schedule not found")
        if existing.status != ScheduleStatus.ACTIVE:
            raise HTTPException(status_code=400, detail="Schedule is not active")
        # Schedule exists and is active but wasn't due or was already claimed
        raise HTTPException(status_code=409, detail="Schedule not due yet or already claimed")

    try:
        response = await trigger_schedule_run(db, schedule)
    except ValueError as e:
        # Commit status changes (e.g., DISABLED for deleted flows) before raising
        _record_and_log_trigger_failure(schedule, status_code=400, reason=str(e))
        await _record_schedule_skip(db, schedule, reason="flow_deleted", detail=str(e))
        await db.commit()
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException as e:
        if e.status_code == 429:
            # Flow at capacity: trigger_schedule_run already rescheduled this
            # occurrence, so commit that before surfacing the skip — otherwise the
            # rollback would restore the claim and the scheduler would retry on
            # every tick while the limit holds. The occurrence is deferred, not
            # failed, so it gets the audit entry without a failure on the row.
            await _record_schedule_skip(db, schedule, reason="capacity", detail=str(e.detail))
            await db.commit()
            raise
        if not 400 <= e.status_code < 500:
            # A server-side failure (the workflow engine refused to start the
            # run) may well be transient, but the claim cannot be rolled back:
            # run creation has already committed, with the claim in the same
            # session. Record the reason and retry the occurrence shortly.
            _record_and_log_trigger_failure(
                schedule,
                status_code=e.status_code,
                reason=_http_detail_text(e.detail),
                transient=True,
            )
            await _record_schedule_skip(
                db, schedule, reason="engine_error", detail=_http_detail_text(e.detail)
            )
            await db.commit()
            raise
        # The run request itself was refused (invalid flow inputs, an
        # uncommitted flow, unknown target devices). Nothing about the next
        # poll would change that, so record the reason and skip this
        # occurrence instead of retrying it every tick forever.
        _record_and_log_trigger_failure(
            schedule, status_code=e.status_code, reason=_http_detail_text(e.detail)
        )
        await _record_schedule_skip(
            db, schedule, reason="run_refused", detail=_http_detail_text(e.detail)
        )
        await db.commit()
        raise

    await emit_audit_log(
        db=db,
        event_type="run.started",
        action=AuditAction.START,
        outcome="success",
        resource_type="run",
        resource_id=str(response.run_id),
        # The internal route has no request org; the run belongs to the
        # schedule's organization.
        org_id=schedule.org_id,
        actor_sub=SCHEDULER_ACTOR,
        actor_username="scheduler",
        after_state={
            "run_id": str(response.run_id),
            "workflow_id": response.workflow_id,
            "schedule_id": str(schedule_id),
            "schedule_name": schedule.name,
            "flow_name": schedule.flow_name,
            "trigger_type": "schedule_tick",
        },
        extra_details={"trigger_source": RunTriggerSource.SCHEDULE.value},
    )

    await db.commit()
    return response


@router.post(
    "/maintenance/tick",
    response_model=MaintenanceTickResponse,
    responses={200: {"description": "Maintenance jobs that ran or were skipped"}},
)
async def run_maintenance_tick(
    db: AsyncSession = Depends(get_db),
) -> MaintenanceTickResponse:
    """Run all due internal maintenance jobs."""
    result = await run_due_jobs(db, now=datetime.now(UTC))
    return MaintenanceTickResponse(
        ran=[
            MaintenanceJobRunSummary(
                name=item.name,
                status=item.status,
                scanned=item.scanned,
                affected=item.affected,
                duration_ms=item.duration_ms,
                error=item.error,
                notes=item.notes,
            )
            for item in result.ran
        ],
        skipped=[
            MaintenanceJobSkipSummary(
                name=item.name,
                reason=item.reason,
                next_run_at=item.next_run_at,
            )
            for item in result.skipped
        ],
    )


@router.post(
    "/runs",
    response_model=CreateRunResponse,
    status_code=201,
    responses={
        201: {"description": "Child run created"},
        400: {"description": "Invalid child run request", "model": ErrorDetail},
        404: {"description": "Flow or parent run not found", "model": ErrorDetail},
        409: {"description": "Nested flow conflict", "model": ErrorDetail},
    },
)
async def create_child_run_internal(
    request: CreateChildRunInternalRequest,
    db: AsyncSession = Depends(get_db),
) -> CreateRunResponse:
    """Internal endpoint for workers to launch a child flow run."""
    flow_id = request.flow_id
    if (flow_id is None) == (request.flow_name is None):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of flow_id or flow_name",
        )
    if flow_id is None:
        # This is a worker callback: the tenancy ContextVar guards are inert
        # here, so the name lookup must scope explicitly. A child may only
        # execute from the parent run's own org or the designated shared org
        # (create_run_from_request fail-closes on anything else); constraining
        # the lookup keeps a same-named flow in an unrelated org from
        # shadowing the right one. Own-org matches win over shared-org ones.
        from apps.api.services.shared_org import resolve_shared_org_id

        parent_run = (
            await db.execute(select(Run).where(Run.id == request.parent_run_id))
        ).scalar_one_or_none()
        if parent_run is None:
            raise HTTPException(status_code=404, detail="Parent run not found")
        allowed_org_ids = [parent_run.org_id]
        shared_org_id = await resolve_shared_org_id(db, exclude_org_id=parent_run.org_id)
        if shared_org_id is not None:
            allowed_org_ids.append(shared_org_id)
        row = (
            await db.execute(
                select(FlowDefinition)
                .where(
                    FlowDefinition.name == request.flow_name,
                    FlowDefinition.deleted_at.is_(None),
                    FlowDefinition.org_id.in_(allowed_org_ids),
                )
                .order_by(
                    (FlowDefinition.org_id == parent_run.org_id).desc(),
                    FlowDefinition.version.desc(),
                    FlowDefinition.created_at.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=404,
                detail=f"Flow named '{request.flow_name}' not found",
            )
        flow_id = row.id
    return await create_run_from_request(
        db,
        RunCreate(
            flow_id=flow_id,
            version=request.version,
            name=request.name,
            related_targets=request.related_targets,
            params=request.params,
        ),
        created_by="flow",
        parent_run_id=request.parent_run_id,
        parent_step_run_id=request.parent_step_run_id,
        trigger_source=RunTriggerSource.FLOW,
    )


@router.post(
    "/runs/{run_id}/cancel",
    responses={
        404: {"description": "Run not found", "model": ErrorDetail},
        503: {"description": "Temporal cancellation request failed", "model": ErrorDetail},
    },
)
async def cancel_run_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Best-effort internal cancellation for child runs."""
    # Locked until the commit: a second cancel that comes meanwhile waits, then
    # finds the run cancelled, so run.cancelled is sent once.
    result = await db.execute(select(Run).where(Run.id == run_id).with_for_update())
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.status in (RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED):
        return {"status": run.status.value, "run_id": str(run.id)}

    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.cancel()
    except Exception as exc:
        logger.warning(
            json.dumps(
                {
                    "action": "cancel_child_run_failed",
                    "run_id": str(run_id),
                    "workflow_id": run.workflow_id,
                    "error": str(exc),
                }
            )
        )
        raise HTTPException(
            status_code=503,
            detail="Failed to request Temporal cancellation",
        ) from exc

    run.status = RunStatus.CANCELLED
    run.finished_at = datetime.now(UTC)
    run.is_paused = False
    run.paused_at = None
    # Only a parent run's Run Flow step cancels a run through this route.
    parent_name = (
        await db.scalar(select(Run.name).where(Run.id == run.parent_run_id))
        if run.parent_run_id
        else None
    )
    await append_run_finished_event(
        db, run, actor=f"parent run '{parent_name}'" if parent_name else "parent run"
    )
    await close_dangling_rows(db, run, "Run cancelled by its parent run")
    await db.commit()

    # The child's workflow reports no status of its own when it is cancelled,
    # so its run.cancelled is sent here. The cancel is already durable: a
    # notification that cannot be sent must not fail it.
    try:
        await trigger_notification_workflow(
            run=run, event=NotificationEvent.RUN_CANCELLED.value, db=db
        )
    except Exception as exc:
        logger.warning(
            json.dumps(
                {
                    "action": "cancel_child_run_notification_failed",
                    "run_id": str(run_id),
                    "error": str(exc),
                }
            )
        )
    return {"status": RunStatus.CANCELLED.value, "run_id": str(run.id)}


@router.get(
    "/runs/{run_id}",
    response_model=RunInternalResponse,
    responses={404: {"description": "Run not found", "model": ErrorDetail}},
)
async def get_run_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> RunInternalResponse:
    """Internal endpoint for worker to get run details.

    Returns a simplified run representation with artifacts for assertion handlers
    and other internal use cases.
    """
    from sqlalchemy.orm import selectinload

    result = await db.execute(
        select(Run)
        .where(Run.id == run_id)
        .options(
            selectinload(Run.run_artifacts),
        )
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Return simplified response for internal use, ordered oldest -> newest so
    # consumers picking "the latest matching artifact" (loop iterations and
    # retries reuse the same step_id + name) get a deterministic answer.
    artifacts = [
        RunInternalArtifact(
            id=str(a.id),
            step_id=a.step_id,
            name=a.name,
            kind=a.kind.value,
            content_text=a.content_text,
            content_json=a.content_json,
            created_at=a.created_at.isoformat() if a.created_at else None,
        )
        for a in sorted(run.run_artifacts, key=lambda a: (a.created_at, a.id))
    ]

    return RunInternalResponse(
        id=str(run.id),
        status=run.status.value,
        workflow_id=run.workflow_id,
        flow_id=str(run.flow_id) if run.flow_id else None,
        flow_definition_version=run.flow_definition_version,
        flow_name=run.flow_name,
        name=run.name,
        error_message=run.error_message,
        parent_run_id=str(run.parent_run_id) if run.parent_run_id else None,
        parent_step_run_id=str(run.parent_step_run_id) if run.parent_step_run_id else None,
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        artifacts=artifacts,
    )


@router.patch("/step-runs/{step_run_id}")
async def update_step_run_internal(
    step_run_id: UUID,
    update: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to update step run status.

    ``if_status_in`` (a list of step statuses) applies the update only while
    the step run has one of them, and otherwise changes nothing. The row is
    locked for that check, so a write racing this one lands before or after
    it, never in between.
    """
    if_status_in = update.get("if_status_in")
    known = {status.value for status in StepStatus}
    if if_status_in is not None and (
        not isinstance(if_status_in, list)
        or not all(isinstance(value, str) and value in known for value in if_status_in)
    ):
        raise HTTPException(status_code=422, detail="if_status_in must list step statuses")
    query = select(StepRun).where(StepRun.id == step_run_id)
    if if_status_in is not None:
        query = query.with_for_update()
    result = await db.execute(query)
    step_run = result.scalar_one_or_none()
    if not step_run:
        raise HTTPException(status_code=404, detail="StepRun not found")
    if if_status_in is not None and step_run.status.value not in if_status_in:
        return {"status": "unchanged", "step_status": step_run.status.value}

    if "status" in update:
        step_run.status = StepStatus(update["status"])
    if "worker_id" in update and update["worker_id"]:
        step_run.worker_id = str(update["worker_id"])[:255]
    if "error" in update:
        step_run.error = update["error"]
    if "result_json" in update:
        # Merge new result_json with existing, so metadata like stopped_by_join
        # is added to existing results rather than replacing them
        new_result = update["result_json"]
        if step_run.result_json and new_result:
            merged = {**step_run.result_json, **new_result}
            step_run.result_json = merged
        else:
            step_run.result_json = new_result
    if "finished_at" in update and update["finished_at"]:
        # Parse and convert to naive UTC datetime for DB consistency
        finished = datetime.fromisoformat(update["finished_at"])
        if finished.tzinfo is not None:
            finished = finished.replace(tzinfo=None)
        step_run.finished_at = finished
    if step_run.status == StepStatus.RUNNING and not step_run.started_at:
        step_run.started_at = datetime.now(UTC)

    await db.commit()
    return {"status": "ok"}


@router.post("/step-runs/{step_run_id}/window-wait/settle")
async def settle_window_wait_internal(
    step_run_id: UUID,
    payload: WindowWaitSettleRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for the worker to end a maintenance-window wait.

    Settles the wait only if its recorded window is the one the worker
    waited for; a moved window is returned instead and nothing changes (see
    ``services/run_windows.py``). Safe to retry.
    """
    try:
        result = await settle_window_wait(db, step_run_id, seen_window=payload.window)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await db.commit()
    return result


_MAX_RUN_VARS_BYTES = 64_000  # 64 KB per-run variable snapshot


class ReplaceRunVarsInternalRequest(BaseModel):
    """Worker request body carrying the run-scoped variables snapshot."""

    run_vars: dict[str, Any]


@router.put("/runs/{run_id}/run-vars")
async def replace_run_vars_internal(
    run_id: UUID,
    payload: ReplaceRunVarsInternalRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Persist the run's current run-scoped variables snapshot.

    The workflow holds the authoritative copy in memory (for deterministic
    replay); this endpoint stores the latest snapshot so the UI can display
    ``{{ run.vars.* }}`` values. Body: ``{"run_vars": {...}}``.
    """
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    # A finished run's snapshot is immutable evidence — only a live run's
    # workflow may refresh it (defense-in-depth inside the internal boundary).
    if run.status in (RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED):
        raise HTTPException(status_code=409, detail="Run has reached a terminal status")
    run_vars = payload.run_vars
    # Bound the persisted snapshot (the workflow copy stays authoritative); a
    # runaway accumulator must not bloat the run row.
    if len(json.dumps(run_vars, default=str).encode()) > _MAX_RUN_VARS_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"run_vars snapshot exceeds {_MAX_RUN_VARS_BYTES} bytes",
        )
    run.run_vars_json = run_vars
    await db.commit()
    return {"ok": True}


@router.post("/runs/{run_id}/events", status_code=201)
async def create_run_event_internal(
    run_id: UUID,
    event: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to emit run events."""
    # Validate required keys
    required_keys = {"kind", "message"}
    missing_keys = required_keys - event.keys()
    if missing_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required keys: {', '.join(sorted(missing_keys))}",
        )

    # Coerce enums from string values
    kind_value = event["kind"]
    try:
        kind = EventKind(kind_value) if isinstance(kind_value, str) else kind_value
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid event kind: {kind_value}") from None

    phase = _parse_phase(event.get("phase"))

    target_role_value = event.get("target_role")
    target_role = str(target_role_value) if target_role_value is not None else None

    # Parse UUIDs with validation
    step_run_id = None
    if event.get("step_run_id"):
        try:
            step_run_id = UUID(event["step_run_id"])
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid step_run_id: {e}") from None

    device_id = None
    if event.get("device_id"):
        try:
            device_id = UUID(event["device_id"])
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid device_id: {e}") from None

    # Assign monotonic per-run seq for cursor-based pagination
    run_lock = await db.execute(select(Run.id).where(Run.id == run_id).with_for_update())
    if run_lock.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Run not found")

    max_seq_result = await db.execute(
        select(func.coalesce(func.max(RunEvent.seq), 0)).where(RunEvent.run_id == run_id)
    )
    next_seq = max_seq_result.scalar_one() + 1

    provider_id: str | None = None
    external_id: str | None = None
    if device_id is not None:
        target_row = (
            await db.execute(
                select(RunTarget.provider_id, RunTarget.external_id)
                .where(RunTarget.run_id == run_id, RunTarget.device_id == device_id)
                .limit(1)
            )
        ).first()
        if target_row is not None:
            provider_id, external_id = target_row
        else:
            device_row = (
                await db.execute(
                    select(Device.provider_id, Device.external_id).where(Device.id == device_id)
                )
            ).first()
            if device_row is not None:
                provider_id, external_id = device_row

    run_event = RunEvent(
        id=uuid4(),
        run_id=run_id,
        step_run_id=step_run_id,
        ts=datetime.now(UTC),
        seq=next_seq,
        kind=kind,
        step_id=event.get("step_id"),
        phase=phase,
        message=event["message"],
        attrs=event.get("attrs", {}),
        target_role=target_role,
        device_id=device_id,
        provider_id=provider_id,
        external_id=external_id,
    )
    db.add(run_event)
    await db.commit()
    return {"status": "ok", "event_id": str(run_event.id)}


async def _artifact_producer(
    db: AsyncSession, run_id: UUID, step_run_id: UUID | None, step_id: str | None
) -> tuple[UUID | None, str | None]:
    """The step run and step an artifact belongs to, as the database knows them.

    The step id comes from the step run, not from the caller: a step run of
    another run is refused (404), and a ``step_id`` that is not the step
    run's is refused (422). A step id without a step run is refused too, so
    an artifact cannot be labelled as a step it was not written for (an
    evidence assertion selects artifacts by that label). Without a step run
    the artifact belongs to the run alone.
    """
    if step_run_id is None:
        if step_id:
            raise HTTPException(status_code=422, detail="step_id requires step_run_id")
        return None, None
    step_run = await db.get(StepRun, step_run_id)
    if step_run is None or step_run.run_id != run_id:
        raise HTTPException(status_code=404, detail="Step run not found in this run")
    if step_id and step_id != step_run.step_id:
        raise HTTPException(status_code=422, detail="step_id does not match the step run")
    return step_run.id, step_run.step_id


@router.post("/runs/{run_id}/artifacts", status_code=201)
async def create_run_artifact_internal(
    run_id: UUID,
    artifact: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to save run artifacts."""
    # Validate required keys
    required_keys = {"kind", "name"}
    missing_keys = required_keys - artifact.keys()
    if missing_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required keys: {', '.join(sorted(missing_keys))}",
        )

    # Parse UUIDs with validation
    step_run_id = None
    if artifact.get("step_run_id"):
        try:
            step_run_id = UUID(artifact["step_run_id"])
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid step_run_id: {e}") from None

    device_id = None
    if artifact.get("device_id"):
        try:
            device_id = UUID(artifact["device_id"])
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid device_id: {e}") from None

    step_run_id, step_id = await _artifact_producer(
        db, run_id, step_run_id, artifact.get("step_id") or None
    )
    run_artifact = RunArtifact(
        id=uuid4(),
        run_id=run_id,
        step_run_id=step_run_id,
        step_id=step_id,
        phase=_parse_phase(artifact.get("phase")),
        kind=artifact["kind"],
        name=artifact["name"],
        content_text=artifact.get("content_text"),
        content_json=artifact.get("content_json"),
        created_at=datetime.now(UTC),
        target_role=artifact.get("target_role"),
        device_id=device_id,
    )
    db.add(run_artifact)
    await db.commit()
    return {"status": "ok", "artifact_id": str(run_artifact.id)}


@router.post(
    "/runs/{run_id}/artifacts/upload",
    status_code=201,
    responses={
        401: {
            "description": "Unauthorized - missing or invalid internal token",
            "model": ErrorDetail,
        },
        403: {"description": "Forbidden - internal access required", "model": ErrorDetail},
        413: {"description": "Artifact exceeds configured size limit", "model": ErrorDetail},
        503: {"description": "Object storage is not configured", "model": ErrorDetail},
    },
)
async def upload_run_artifact_internal(
    run_id: UUID,
    file: UploadFile = File(...),
    name: str = Form(...),
    kind: str = Form("downloadable_file"),
    step_run_id: str | None = Form(None),
    step_id: str | None = Form(None),
    phase: str | None = Form(None),
    target_role: str | None = Form(None),
    device_id: str | None = Form(None),
    content_type: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for workers to upload a binary/downloadable artifact.

    Streams the uploaded file to object storage (S3) and records a
    ``RunArtifact`` row referencing the stored object. Used for non-text files
    that flows produce and users download from the UI.
    """
    import hashlib
    import tempfile
    from typing import BinaryIO, cast

    from packages.core.settings import get_settings

    from ..services.s3_client import (
        STORE_UNREACHABLE_ERRORS,
        delete_object,
        put_object_stream,
    )

    settings = get_settings()
    safe_name = sanitize_run_artifact_name(name)

    normalized_idempotency_key = idempotency_key if isinstance(idempotency_key, str) else None
    if normalized_idempotency_key is not None:
        normalized_idempotency_key = normalized_idempotency_key.strip()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", normalized_idempotency_key):
            raise HTTPException(status_code=400, detail="Invalid idempotency_key")
        normalized_idempotency_key = hashlib.sha256(
            f"{run_id}|{normalized_idempotency_key}".encode()
        ).hexdigest()

    if not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise HTTPException(
            status_code=503,
            detail="Object storage is not configured; cannot store downloadable artifacts.",
        )

    # Parse optional UUIDs
    parsed_step_run_id = None
    if step_run_id:
        try:
            parsed_step_run_id = UUID(step_run_id)
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid step_run_id: {e}") from None

    parsed_device_id = None
    if device_id:
        try:
            parsed_device_id = UUID(device_id)
        except (ValueError, TypeError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid device_id: {e}") from None

    parsed_phase = _parse_phase(phase)
    parsed_step_run_id, step_id = await _artifact_producer(
        db, run_id, parsed_step_run_id, step_id or None
    )

    max_size = settings.run_artifact_max_file_size_bytes
    hasher = hashlib.sha256()
    total_size = 0
    artifact_id = uuid4()

    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as temp_file:
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            total_size += len(chunk)
            if total_size > max_size:
                raise HTTPException(
                    status_code=413,
                    detail=f"Artifact exceeds maximum size of {max_size} bytes",
                )
            hasher.update(chunk)
            temp_file.write(chunk)

        computed_sha256 = hasher.hexdigest()
        bucket = settings.s3_bucket
        effective_idempotency_key = (
            normalized_idempotency_key
            or hashlib.sha256(
                "|".join(
                    [
                        str(run_id),
                        str(parsed_step_run_id or ""),
                        step_id or "",
                        parsed_phase or "",
                        target_role or "",
                        str(parsed_device_id or ""),
                        safe_name,
                        computed_sha256,
                    ]
                ).encode("utf-8")
            ).hexdigest()
        )

        existing_result = await db.execute(
            select(RunArtifact).where(RunArtifact.idempotency_key == effective_idempotency_key)
        )
        existing_artifact = existing_result.scalar_one_or_none()
        if existing_artifact is not None:
            return {"status": "ok", "artifact_id": str(existing_artifact.id)}

        object_key = f"{settings.s3_prefix}/run-artifacts/{run_id}/{artifact_id}/{safe_name}"

        temp_file.seek(0)
        resolved_content_type = content_type or file.content_type or "application/octet-stream"
        try:
            # Off the event loop: large artifacts and store retries must not
            # stall other requests.
            await asyncio.to_thread(
                put_object_stream,
                bucket=bucket,
                key=object_key,
                body=cast(BinaryIO, temp_file),
                content_type=resolved_content_type,
            )
        except STORE_UNREACHABLE_ERRORS as exc:
            logger.warning(
                "Object store unreachable during artifact upload: %s", type(exc).__name__
            )
            raise HTTPException(
                status_code=503, detail="Object store is unreachable; try again later."
            ) from exc

    run_artifact = RunArtifact(
        id=artifact_id,
        run_id=run_id,
        step_run_id=parsed_step_run_id,
        step_id=step_id,
        phase=parsed_phase,
        kind=kind,
        name=safe_name,
        content_object_key=object_key,
        content_bucket=bucket,
        content_type=resolved_content_type,
        size_bytes=total_size,
        sha256=computed_sha256,
        idempotency_key=effective_idempotency_key,
        created_at=datetime.now(UTC),
        target_role=target_role,
        device_id=parsed_device_id,
    )
    db.add(run_artifact)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        try:
            delete_object(bucket=bucket, key=object_key)
        except Exception as exc:  # noqa: BLE001 - best-effort orphan cleanup
            logger.warning(
                "Failed to clean up duplicate artifact object after idempotency race",
                extra={"run_id": str(run_id), "object_key": object_key, "error": str(exc)},
            )
        existing_result = await db.execute(
            select(RunArtifact).where(RunArtifact.idempotency_key == effective_idempotency_key)
        )
        existing_artifact = existing_result.scalar_one_or_none()
        if existing_artifact is not None:
            return {"status": "ok", "artifact_id": str(existing_artifact.id)}
        raise
    except Exception:
        await db.rollback()
        try:
            delete_object(bucket=bucket, key=object_key)
        except Exception as exc:  # noqa: BLE001 - best-effort orphan cleanup
            logger.warning(
                "Failed to clean up artifact object after DB commit failure",
                extra={"run_id": str(run_id), "object_key": object_key, "error": str(exc)},
            )
        raise

    logger.info(
        "Stored downloadable run artifact",
        extra={
            "run_id": str(run_id),
            "step_run_id": step_run_id,
            "step_id": step_id,
            "artifact_id": str(artifact_id),
            "size_bytes": total_size,
        },
    )
    return {"status": "ok", "artifact_id": str(artifact_id)}


@router.post("/runs/{run_id}/approvals", status_code=201, response_model=ApprovalRequestSchema)
async def create_approval_request_internal(
    run_id: UUID,
    payload: CreateApprovalPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApprovalRequest:
    """Internal endpoint for worker to create an approval request.

    This endpoint is idempotent - if an approval already exists for
    (run_id, step_run_id), it returns the existing one.
    """
    # Check if approval already exists (idempotent)
    result = await db.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.run_id == run_id,
            ApprovalRequest.step_run_id == payload.step_run_id,
        )
    )
    existing = result.scalar_one_or_none()
    if existing:
        return existing

    # The approval belongs to the run's organization (derived server-side;
    # worker input is never trusted for tenancy).
    run_org_id = await db.scalar(select(Run.org_id).where(Run.id == run_id))
    if run_org_id is None:
        raise HTTPException(status_code=404, detail="Run not found")

    # Create new approval request
    approval = ApprovalRequest(
        id=uuid4(),
        org_id=run_org_id,
        run_id=run_id,
        step_run_id=payload.step_run_id,
        step_id=payload.step_id,
        title=payload.title,
        message=payload.message,
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=payload.timeout_seconds,
        meta_json=payload.meta_json,
        kind=payload.kind.value,
        source=payload.source.value,
        external_provider=payload.external_provider,
    )
    db.add(approval)
    await emit_approval_audit(
        db,
        approval,
        before=None,
        event="approval.requested",
        action=AuditAction.REQUEST,
        actor_sub=WORKER_ACTOR,
        actor_username=WORKER_ACTOR,
    )
    await db.commit()
    await db.refresh(approval)

    # Trigger worker-based notification dispatch for approval.requested
    background_tasks.add_task(
        dispatch_approval_notification,
        run_id,
        NotificationEvent.APPROVAL_REQUESTED.value,
        build_approval_context(approval, status=ApprovalStatus.PENDING.value),
    )

    return approval


@router.patch(
    "/approvals/{approval_id}",
    response_model=ApprovalRequestSchema,
    responses={
        409: {
            "description": "Approval already decided; it keeps its decision",
            "model": ApprovalAlreadyDecidedDetail,
        }
    },
)
async def update_approval_request_internal(
    approval_id: UUID,
    payload: UpdateApprovalPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApprovalRequest | JSONResponse:
    """Internal endpoint for worker to update an approval request.

    Used primarily for timeout/expiry or cancellation. An approval already
    Approved, Rejected or Decided keeps its decision: a request to change its
    status gets 409, changes nothing, and carries the saved decision as the
    ``approval_decision`` signal, so a workflow that timed out without hearing
    it acts on it instead.
    """
    # The workflow can time out on a decision it never heard (its signal failed
    # after the decision was saved), and its Expired must not replace what the
    # approver decided. The row is locked first, so a decision being saved at the
    # same moment is either seen here or waits for this.
    result = await db.execute(
        select(ApprovalRequest).where(ApprovalRequest.id == approval_id).with_for_update()
    )
    approval = result.scalar_one_or_none()
    if not approval:
        raise HTTPException(status_code=404, detail="Approval request not found")

    old_status = approval.status
    if (
        old_status in _DECIDED_APPROVAL_STATUSES
        and payload.status is not None
        and payload.status != old_status
    ):
        logger.warning(
            "Refused to change decided approval %s from %s to %s",
            approval_id,
            old_status.value,
            payload.status.value,
        )
        saved = saved_decision(approval)
        return JSONResponse(
            status_code=409,
            content=ApprovalAlreadyDecidedDetail(
                detail=f"Approval is already decided (current status: {old_status.value})",
                decision=saved[0] if saved else None,
            ).model_dump(),
        )
    before_state = approval_snapshot(approval)

    if payload.status is not None:
        approval.status = payload.status
    if payload.decided_at is not None:
        decided = payload.decided_at
        approval.decided_at = decided.replace(tzinfo=None) if decided.tzinfo else decided
    if payload.decided_by is not None:
        approval.decided_by = payload.decided_by
    if payload.decision_comment is not None:
        approval.decision_comment = payload.decision_comment

    await emit_approval_audit(
        db, approval, before=before_state, actor_sub=WORKER_ACTOR, actor_username=WORKER_ACTOR
    )
    await db.commit()
    await db.refresh(approval)

    # Trigger worker-based notification dispatch for approval status change
    if old_status != approval.status:
        notification_event = None
        if approval.status == ApprovalStatus.APPROVED:
            notification_event = NotificationEvent.APPROVAL_APPROVED.value
        elif approval.status == ApprovalStatus.REJECTED:
            notification_event = NotificationEvent.APPROVAL_REJECTED.value
        elif approval.status == ApprovalStatus.DECIDED:
            notification_event = NotificationEvent.APPROVAL_DECIDED.value
        elif approval.status == ApprovalStatus.EXPIRED:
            notification_event = NotificationEvent.APPROVAL_EXPIRED.value

        if notification_event:
            background_tasks.add_task(
                dispatch_approval_notification,
                approval.run_id,
                notification_event,
                build_approval_context(approval),
            )

    return approval


@router.post(
    "/approvals/{approval_id}/external-check",
    response_model=ExternalApprovalCheckResponse,
)
async def report_external_approval_check(
    approval_id: UUID,
    payload: ExternalApprovalCheckPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ExternalApprovalCheckResponse:
    """The worker's watcher reports one check of an external approval.

    Records the ticket reference and link, when it was checked and the
    check's error, every time. With a verdict and the approval still pending,
    decides it as a person's decision would (audit entry, workflow signal,
    notification) and answers ``applied: true``. A verdict on an approval no
    longer pending changes nothing (``applied: false``). A verdict that does
    not fit its kind or options is not applied either: it is recorded as the
    check's permanent error (``applied: false``), so the approval shows why it
    still waits. 404 for an unknown approval, 409 for one decided in
    Hegemony, 403 for a report from a step run other than the approval's own.
    """
    approval = await db.get(ApprovalRequest, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    outcome = await record_external_check(db, approval, payload, background_tasks)
    return ExternalApprovalCheckResponse(
        approval_id=approval_id, status=outcome.status, applied=outcome.applied
    )


# ============================================================
# Dynamic StepRun Creation (v2 Graph Flows)
# ============================================================


@router.post("/runs/{run_id}/step-runs", status_code=201)
async def create_step_run_internal(
    run_id: UUID,
    payload: dict,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to create StepRun rows dynamically.

    This endpoint is used by the graph executor (v2 flows) to create
    StepRun rows when a node is scheduled for execution.

    IDEMPOTENT WHEN execution_key IS PROVIDED: StepRun identity is
    run_id + step_id + execution_key for retried node visits. If an
    execution_key is omitted, each call creates a new StepRun with the next
    sequence value, allowing multi-execution nodes to record repeated visits
    with the same step_id.

    Payload should contain:
    - step_id: str (node_id from graph)
    - name: str
    - tags: dict[str, str] (optional; the step's free-form key=value tags,
      ``phase``/``kind`` included when the step carries them — as keys of
      this map, there are no separate fields. A top-level ``phase``,
      ``kind`` or ``labels`` on the payload is ignored like any other
      unknown key.)
    - handler: str
    - node_type: str (optional, for tracking node type in UI)

    Returns:
    - id: UUID of created/existing StepRun
    - sequence: int (auto-assigned based on existing StepRuns)
    """
    # Lock the run row first to prevent race conditions in idempotency check and sequence allocation
    result = await db.execute(select(Run).where(Run.id == run_id).with_for_update())
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Check if StepRun already exists (idempotent) - keyed on execution_key for visit support
    execution_key = payload.get("execution_key")
    if execution_key:
        existing_result = await db.execute(
            select(StepRun).where(
                StepRun.run_id == run_id,
                StepRun.step_id == payload["step_id"],
                StepRun.execution_key == execution_key,
            )
        )
        existing_step_run = existing_result.scalar_one_or_none()
        if existing_step_run:
            logger.info(
                f"Returning existing StepRun (idempotent): run_id={run_id}, "
                f"step_id={payload['step_id']}, execution_key={execution_key}"
            )
            return {
                "id": str(existing_step_run.id),
                "sequence": existing_step_run.sequence,
            }

    # Get current max sequence for this run
    from sqlalchemy import func

    result = await db.execute(
        select(func.coalesce(func.max(StepRun.sequence), -1)).where(StepRun.run_id == run_id)
    )
    max_sequence = result.scalar_one()
    next_sequence = max_sequence + 1

    # The worker sends the node's tags verbatim. They were validated when the
    # flow was saved (migration 053 rewrote older definitions into the same
    # shape), so a malformed map here is a bug worth reporting, not something
    # to store; the author's limit applies unchanged.
    try:
        tags = parse_step_tags(payload.get("tags"))
    except StepTagError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid tags: {exc}") from None

    # Create StepRun
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id=payload["step_id"],
        name=payload["name"],
        tags_json=tags,
        handler=payload["handler"],
        sequence=next_sequence,
        status=StepStatus.PENDING,
        max_attempts=payload.get("max_attempts", 1),
    )
    db.add(step_run)
    await db.commit()
    await db.refresh(step_run)

    logger.info(
        f"Created StepRun: run_id={run_id}, step_id={payload['step_id']}, "
        f"step_run_id={step_run.id}, sequence={next_sequence}"
    )

    return {
        "id": str(step_run.id),
        "sequence": next_sequence,
    }


@router.get(
    "/flows/{flow_id}/attachments",
    response_model=list[AttachmentContent],
    responses={404: {"description": "Flow not found", "model": ErrorDetail}},
)
async def get_flow_attachments_internal(
    flow_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> list[AttachmentContent]:
    """Internal endpoint for worker to fetch flow attachments (includes content)."""
    flow_result = await db.execute(select(FlowDefinition.id).where(FlowDefinition.id == flow_id))
    if flow_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Flow not found")

    result = await db.execute(select(FlowAttachment).where(FlowAttachment.flow_id == flow_id))
    attachments = result.scalars().all()
    return [AttachmentContent(filename=a.filename, content=a.content) for a in attachments]


@router.get(
    "/runs/{run_id}/sources",
    response_model=list[RunSourceInfo],
    responses={404: {"description": "Run not found", "model": ErrorDetail}},
)
async def list_run_sources_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> list[RunSourceInfo]:
    """The sources the run pinned when it started, for the worker to match a step's.

    A file-repository source lists its pinned files, which a step takes by
    download link by their ids.
    """
    from ..services.run_sources import list_run_source_infos

    if await db.scalar(select(Run.id).where(Run.id == run_id)) is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return await list_run_source_infos(db, run_id)


@router.get(
    "/runs/{run_id}/sources/{source_id}/archive",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"application/x-tar": {}}, "description": "The source's tar archive"},
        404: {"description": "Run source not found", "model": ErrorDetail},
        503: {"description": "Object storage is not reachable", "model": ErrorDetail},
    },
)
async def download_run_source_internal(
    run_id: UUID,
    source_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream a run source's tar archive from object storage to the worker.

    The ``X-Hegemony-Sha256`` header carries the archive's SHA-256, which the
    worker checks before it gives the files to a step.
    """
    from ..services.s3_client import (
        STORE_UNREACHABLE_ERRORS,
        get_object_info,
        object_missing,
        stream_object,
    )

    source = await db.get(RunSource, source_id)
    if source is None or source.run_id != run_id:
        raise HTTPException(status_code=404, detail="Run source not found")
    if not source.object_key:
        # A file-repository source its steps take by download link only.
        raise HTTPException(status_code=404, detail="Run source has no archive")
    try:
        await asyncio.to_thread(get_object_info, source.object_bucket, source.object_key)
    except STORE_UNREACHABLE_ERRORS as exc:
        raise HTTPException(status_code=503, detail="Object storage is not reachable") from exc
    except ValueError as exc:
        # get_object_info wraps every storage error in ValueError; only a
        # missing key is a 404, anything else (store down, refused) is 503 so
        # the worker's download retries still apply.
        if not object_missing(exc):
            logger.warning(
                "Run source archive unavailable",
                extra={"run_id": str(run_id), "source_id": str(source_id), "error": str(exc)},
            )
            raise HTTPException(status_code=503, detail="Object storage is not reachable") from exc
        logger.error(
            "Run source archive missing",
            extra={"run_id": str(run_id), "source_id": str(source_id), "error": str(exc)},
        )
        raise HTTPException(status_code=404, detail="Run source archive not found") from exc
    return StreamingResponse(
        stream_object(source.object_bucket, source.object_key),
        media_type="application/x-tar",
        headers={
            "Content-Length": str(source.size_bytes),
            "X-Hegemony-Sha256": source.sha256,
        },
    )


@router.get(
    "/runs/{run_id}/attachments",
    response_model=list[AttachmentContent],
    responses={404: {"description": "Run not found", "model": ErrorDetail}},
)
async def get_run_attachments_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> list[AttachmentContent]:
    """Internal endpoint for worker to fetch the attachment set resolved for a run."""
    run_result = await db.execute(select(Run).where(Run.id == run_id))
    run = run_result.scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.flow_id is None:
        return []

    if run.flow_definition_version is None:
        result = await db.execute(
            select(FlowAttachment)
            .where(FlowAttachment.flow_id == run.flow_id)
            .order_by(FlowAttachment.filename.asc())
        )
        attachments = result.scalars().all()
    else:
        version_result = await db.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == run.flow_id,
                FlowDefinitionVersion.version == run.flow_definition_version,
            )
        )
        version_record = version_result.scalar_one_or_none()
        if version_record is None:
            raise HTTPException(status_code=404, detail="Flow version not found for run")

        result = await db.execute(
            select(FlowAttachmentVersion)
            .where(FlowAttachmentVersion.flow_definition_version_id == version_record.id)
            .order_by(FlowAttachmentVersion.filename.asc())
        )
        attachments = result.scalars().all()

    return [AttachmentContent(filename=a.filename, content=a.content) for a in attachments]


@router.get(
    "/runs/{run_id}/registry-credentials",
    response_model=list[RegistryCredentialInternal],
    responses={404: {"description": "Run not found", "model": ErrorDetail}},
)
async def get_run_registry_credentials_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> list[RegistryCredentialInternal]:
    """Internal endpoint for the worker: the run organization's registry logins.

    Returns secret *references*, never values: the worker resolves them in
    the run's organization namespace when it writes a container step's Docker
    configuration, so the password stays off this API.
    """
    run_org_id = await db.scalar(select(Run.org_id).where(Run.id == run_id))
    if run_org_id is None:
        raise HTTPException(status_code=404, detail="Run not found")
    result = await db.execute(
        select(RegistryCredential)
        .where(RegistryCredential.org_id == run_org_id)
        .order_by(RegistryCredential.host.asc())
    )
    return [
        RegistryCredentialInternal(
            host=row.host, username=row.username, password_ref=row.password_ref
        )
        for row in result.scalars().all()
    ]


# ============================================================
# Notification Destination Lookup Endpoints
# ============================================================


def _destination_payload(destination: NotificationDestination) -> dict:
    return {
        "id": str(destination.id),
        "name": destination.name,
        "type": destination.type,
        "config_json": destination.config_json,
    }


@router.get("/runs/{run_id}/notification-destinations/{destination_id}")
async def get_run_notification_destination_internal(
    run_id: UUID,
    destination_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """A notification destination a run's step may send to (``flow.notify``).

    Only an enabled destination of the run's own organization, or of the
    shared organization (whose destinations every organization may use, as
    for subscriptions). Any other destination answers 404 like an unknown
    one, so a run cannot learn another organization's destinations.
    """
    run_org_id = await db.scalar(select(Run.org_id).where(Run.id == run_id))
    if run_org_id is None:
        raise HTTPException(status_code=404, detail="Run not found")
    allowed = {run_org_id}
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=run_org_id)
    if shared_org_id is not None:
        allowed.add(shared_org_id)
    destination = await db.scalar(
        select(NotificationDestination).where(
            NotificationDestination.id == destination_id,
            NotificationDestination.org_id.in_(allowed),
            NotificationDestination.enabled.is_(True),
            NotificationDestination.deleted_at.is_(None),
        )
    )
    if destination is None:
        raise HTTPException(
            status_code=404, detail="Notification destination not found or disabled"
        )
    return _destination_payload(destination)


@router.get("/flows/{flow_id}/notification-subscriptions")
async def get_flow_notification_subscriptions_internal(
    flow_id: UUID,
    event: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Internal endpoint for worker to fetch flow notification subscriptions.

    Returns enabled subscriptions for a flow, optionally filtered by event.
    Includes destination details for each subscription.

    Args:
        flow_id: The flow ID
        event: Optional event filter (e.g., "run.completed")

    Returns:
        List of subscription info with destination details
    """
    from sqlalchemy.orm import selectinload

    query = (
        select(FlowNotificationSubscription)
        .options(selectinload(FlowNotificationSubscription.destination))
        .where(
            FlowNotificationSubscription.flow_id == flow_id,
            FlowNotificationSubscription.enabled.is_(True),
        )
    )

    if event:
        query = query.where(FlowNotificationSubscription.event == event)

    result = await db.execute(query)
    subscriptions = result.scalars().all()

    # Filter to only enabled destinations
    active_subs = []
    for sub in subscriptions:
        dest = sub.destination
        if dest and dest.enabled and dest.deleted_at is None:
            active_subs.append(
                {
                    "id": str(sub.id),
                    "event": sub.event,
                    "destination": {
                        "id": str(dest.id),
                        "name": dest.name,
                        "type": dest.type,
                        "config_json": dest.config_json,
                    },
                }
            )

    return {"subscriptions": active_subs}


# ============================================================
# Secrets Backends Internal Endpoint
# ============================================================


class SecretBackendInternal(BaseModel):
    """Backend config for worker (raw, with placeholders)."""

    tag: str
    scheme: str
    type: str
    config: dict[str, Any]


class SecretsBackendsResponse(BaseModel):
    """Response from internal secrets backends endpoint."""

    backends: dict[str, SecretBackendInternal]


class VariablesInternalResponse(BaseModel):
    """Response from internal variables endpoint."""

    variables: dict[str, Any] = Field(
        ...,
        description=(
            "Map of variable names to raw values used for {{ vars.NAME }} resolution. "
            "Expected shape: {'VAR_NAME': <any JSON value>}."
        ),
        examples=[
            {
                "API_BASE_URL": "https://api.example.com",
                "RETRIES": 3,
                "FEATURE_FLAGS": {"new_ui": True},
            }
        ],
    )


@router.get(
    "/secrets-backends",
    response_model=SecretsBackendsResponse,
    responses={
        200: {"description": "All secrets backends with raw config"},
    },
)
async def get_secrets_backends_internal(
    db: AsyncSession = Depends(get_db),
) -> SecretsBackendsResponse:
    """Get all secrets backends with raw config (placeholders not resolved).

    This endpoint is used by the worker to fetch backend configurations.
    Config values may contain Jinja template references like:
    - {{ env('VAR_NAME') }} - resolved from environment variable
    - {{ file('FILENAME') }} - resolved from Docker secrets directory

    The worker is responsible for resolving these templates JIT.
    """
    result = await db.execute(select(SecretBackend).where(SecretBackend.enabled.is_(True)))
    backends = result.scalars().all()

    backends_dict: dict[str, SecretBackendInternal] = {}
    for backend in backends:
        backends_dict[backend.scheme] = SecretBackendInternal(
            tag=backend.tag,
            scheme=backend.scheme,
            type=backend.type,
            config=backend.config or {},
        )

    return SecretsBackendsResponse(backends=backends_dict)


@router.get(
    "/variables",
    response_model=VariablesInternalResponse,
    responses={
        200: {"description": "Variables of the requested organization"},
    },
)
async def get_variables_internal(
    org_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
) -> VariablesInternalResponse:
    """Get an organization's variables for worker-side {{ vars.NAME }} resolution.

    The worker passes the run's ``org_id`` from its workflow input. When
    omitted (in-flight workflows started before multi-tenancy), variables of
    the default organization are returned — the org all pre-migration data
    was backfilled onto.

    When an active shared org is designated (organizations.is_shared), its
    variables are merged in underneath as read-only defaults: the run org's
    own variable always wins on a name collision.
    """
    if org_id is None:
        from packages.core import get_settings

        result = await db.execute(
            select(Organization.id).where(Organization.slug == get_settings().default_org_slug)
        )
        org_id = result.scalar_one_or_none()
        if org_id is None:
            return VariablesInternalResponse(variables={})

    variables = await load_org_variables(db, org_id)
    return VariablesInternalResponse(variables=variables)


# ============================================================
# Step Outputs Internal Endpoint
# ============================================================

_MAX_METRICS_BYTES = 10_000  # 10 KB per step
_MAX_RESPONSE_BYTES = 100_000  # 100 KB total


class StepOutputSummary(BaseModel):
    """Compact output summary for a single completed step."""

    success: bool
    status: str
    summary: str = ""
    metrics: dict[str, Any] = Field(default_factory=dict)
    metrics_truncated: bool = False
    output: dict[str, Any] = Field(default_factory=dict)
    output_truncated: bool = False
    error: str | None = None
    evidence_count: int = 0
    finished_at: datetime | None = None


class StepOutputsResponse(BaseModel):
    """Response from internal step-outputs endpoint."""

    step_outputs: dict[str, StepOutputSummary]


def _json_size(value: Any) -> int:
    """Bytes ``value`` takes when serialised the way the response budget counts it."""
    return len(json.dumps(value, default=str).encode())


def _truncate_metrics(metrics: dict[str, Any], max_bytes: int) -> tuple[dict[str, Any], bool]:
    """Truncate metrics dict to fit within max_bytes when serialised."""
    total = _json_size(metrics)
    if total <= max_bytes:
        return metrics, False
    # Drop keys from largest to smallest until within budget. Each entry is
    # measured once and subtracted from a running total.
    entry_sizes = {k: _json_size({k: v}) for k, v in metrics.items()}
    truncated = dict(metrics)
    for key in sorted(entry_sizes, key=entry_sizes.__getitem__, reverse=True):
        if total <= max_bytes:
            break
        del truncated[key]
        total -= entry_sizes[key]
    return truncated, True


def _fit_step_outputs_budget(outputs: dict[str, StepOutputSummary], run_id: UUID) -> None:
    """Shrink ``outputs`` in place until the response fits ``_MAX_RESPONSE_BYTES``.

    Each step is serialised once up front and again only when it is shrunk,
    and a running byte total is kept. Metrics go first, then outputs (largest output
    first, flagged with ``output_truncated``). If the remaining fields still do
    not fit, the request is refused with 413.
    """
    # Response shape: {"step_outputs": {"<id>": {...}, ...}} with json.dumps separators.
    sizes = {
        step_id: _json_size(step_id) + 2 + _json_size(summary.model_dump(mode="json"))
        for step_id, summary in outputs.items()
    }
    total = _json_size({"step_outputs": {}}) + sum(sizes.values()) + 2 * max(len(sizes) - 1, 0)

    def _shrink(step_id: str) -> None:
        nonlocal total
        new_size = _json_size(step_id) + 2 + _json_size(outputs[step_id].model_dump(mode="json"))
        total += new_size - sizes[step_id]
        sizes[step_id] = new_size

    if total <= _MAX_RESPONSE_BYTES:
        return
    for step_id, summary in outputs.items():
        if total <= _MAX_RESPONSE_BYTES:
            break
        if not summary.metrics:
            continue
        summary.metrics = {}
        summary.metrics_truncated = True
        _shrink(step_id)
    if total > _MAX_RESPONSE_BYTES:
        output_sizes = {
            step_id: _json_size(summary.output)
            for step_id, summary in outputs.items()
            if summary.output
        }
        for step_id in sorted(output_sizes, key=output_sizes.__getitem__, reverse=True):
            if total <= _MAX_RESPONSE_BYTES:
                break
            outputs[step_id].output = {}
            outputs[step_id].output_truncated = True
            _shrink(step_id)
    if total > _MAX_RESPONSE_BYTES:
        logger.warning(
            "Step outputs response over budget after dropping metrics and outputs "
            "(run_id=%s, bytes=%d)",
            run_id,
            total,
        )
        raise HTTPException(status_code=413, detail="Step outputs exceed the response size limit")
    logger.warning(
        "Step outputs response too large, dropped metrics or outputs to fit (run_id=%s)",
        run_id,
    )


@router.get(
    "/runs/{run_id}/step-outputs",
    response_model=StepOutputsResponse,
    responses={
        200: {"description": "Completed step outputs keyed by step_id"},
        404: {"description": "Run not found", "model": ErrorDetail},
        413: {"description": "Step outputs exceed the response size limit", "model": ErrorDetail},
    },
)
async def get_step_outputs_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> StepOutputsResponse:
    """Get completed step outputs for a run (worker step-chaining).

    Returns only completed (SUCCESS/FAILED) steps.
    For multi-execution nodes (same step_id), returns the most recent completed row.
    """
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Sub-query: evidence counts per step_run
    evidence_sq = (
        select(
            RunArtifact.step_run_id,
            func.count(RunArtifact.id).label("evidence_count"),
        )
        .group_by(RunArtifact.step_run_id)
        .subquery()
    )

    # Window function: pick most recent completed row per step_id
    row_num = (
        func.row_number()
        .over(
            partition_by=StepRun.step_id,
            order_by=[
                case(
                    (StepRun.finished_at.is_(None), 1),
                    else_=0,
                ).asc(),
                StepRun.finished_at.desc(),
                StepRun.sequence.desc(),
            ],
        )
        .label("rn")
    )

    inner = (
        select(
            StepRun.step_id,
            StepRun.status,
            StepRun.result_json,
            StepRun.error,
            StepRun.finished_at,
            func.coalesce(evidence_sq.c.evidence_count, 0).label("evidence_count"),
            row_num,
        )
        .outerjoin(evidence_sq, evidence_sq.c.step_run_id == StepRun.id)
        .where(
            StepRun.run_id == run_id,
            StepRun.status.in_([StepStatus.SUCCESS, StepStatus.FAILED]),
        )
        .subquery()
    )

    stmt = select(inner).where(inner.c.rn == 1)
    rows = (await db.execute(stmt)).all()

    outputs: dict[str, StepOutputSummary] = {}
    for row in rows:
        result_json = row.result_json or {}
        summary_val = result_json.get("summary", "")
        if not isinstance(summary_val, str):
            summary_val = str(summary_val)
        raw_metrics = result_json.get("metrics", {})
        if not isinstance(raw_metrics, dict):
            raw_metrics = {}

        metrics, truncated = _truncate_metrics(raw_metrics, _MAX_METRICS_BYTES)

        raw_output = result_json.get("output", {})
        if not isinstance(raw_output, dict):
            raw_output = {}

        status_str = row.status if isinstance(row.status, str) else row.status.value
        outputs[row.step_id] = StepOutputSummary(
            success=status_str == StepStatus.SUCCESS.value,
            status=status_str,
            summary=summary_val,
            metrics=metrics,
            metrics_truncated=truncated,
            output=raw_output,
            error=row.error,
            evidence_count=row.evidence_count,
            finished_at=row.finished_at,
        )

    _fit_step_outputs_budget(outputs, run_id)
    return StepOutputsResponse(step_outputs=outputs)


@router.get(
    "/runs/{run_id}/outputs",
    response_model=RunOutputsInternalResponse,
    responses={
        200: {"description": "Evaluated flow outputs"},
        404: {"description": "Run not found", "model": ErrorDetail},
        409: {"description": "Run is not terminal", "model": ErrorDetail},
        422: {"description": "Flow output evaluation failed", "model": ErrorDetail},
    },
)
async def get_run_outputs_internal(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> RunOutputsInternalResponse:
    """Evaluate named outputs for a completed run."""
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.status not in (RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED):
        raise HTTPException(status_code=409, detail="Run has not reached a terminal status")
    if run.flow_id is None or run.flow_definition_version is None:
        raise HTTPException(status_code=404, detail="Run flow version is unavailable")

    version_record = (
        await db.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == run.flow_id,
                FlowDefinitionVersion.version == run.flow_definition_version,
            )
        )
    ).scalar_one_or_none()
    if version_record is None:
        raise HTTPException(status_code=404, detail="Run flow version is unavailable")

    step_outputs_response = await get_step_outputs_internal(run_id, db)
    step_outputs = {
        step_id: summary.model_dump(mode="json")
        for step_id, summary in step_outputs_response.step_outputs.items()
    }

    try:
        outputs = evaluate_flow_outputs(
            run=run,
            definition_json=version_record.definition_json,
            step_outputs=step_outputs,
        )
    except FlowOutputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return RunOutputsInternalResponse(
        run_id=str(run.id),
        status=run.status.value,
        outputs=outputs,
    )


# ============================================================
# Worker heartbeat & shared-worker assignment
# ============================================================


#: Bounds on what a heartbeat may store about a worker's build. Longer or
#: more is trimmed, not refused: see WorkerHeartbeatPayload.
WORKER_BUILD_TEXT_MAX_LENGTH = 64
WORKER_HANDLER_ID_MAX_LENGTH = 255
WORKER_HANDLERS_MAX_COUNT = 2000


class WorkerHeartbeatPayload(BaseModel):
    """Worker liveness/capability heartbeat."""

    worker_id: str = Field(..., min_length=1, max_length=255)
    host_task_queue: str = Field(..., min_length=1, max_length=255)
    capabilities: list[str] = Field(default_factory=list)
    # Optional so that a worker from before these fields keeps heartbeating
    # through a rolling upgrade; what it leaves out is stored as "not said".
    #
    # What is sent is trimmed to fit, never refused. The heartbeat is the
    # worker's liveness: a 422 here would be retried with the same body
    # forever, the row would go stale, and a worker that is running would
    # drop out of assignment, all because of a field that only describes it.
    version: str | None = Field(None, description="Release number of the worker's build.")
    build_commit: str | None = Field(None, description="Commit the worker's image was built from.")
    handlers: list[str] | None = Field(
        None, description="Ids of the step handlers the worker carries."
    )

    @field_validator("version", "build_commit", mode="before")
    @classmethod
    def _trim_build_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value[:WORKER_BUILD_TEXT_MAX_LENGTH]
        return value

    @field_validator("handlers", mode="before")
    @classmethod
    def _trim_handlers(cls, value: object) -> object:
        """Keep the ids that fit; drop the rest.

        A dropped id is then a handler this worker is not known to carry, so
        the worker shows as out of step if the API offers it. That is the
        honest reading of an id the API could not store.
        """
        if not isinstance(value, list):
            return value
        kept = [
            item
            for item in value
            if isinstance(item, str) and 0 < len(item) <= WORKER_HANDLER_ID_MAX_LENGTH
        ]
        return kept[:WORKER_HANDLERS_MAX_COUNT]


class WorkerHeartbeatResponse(BaseModel):
    """Acknowledgement for a worker heartbeat."""

    worker_id: str
    last_seen_at: datetime


class AssignSharedWorkerPayload(BaseModel):
    """Request to pin a run to a shared worker."""

    requested_worker: str | None = Field(
        None,
        max_length=255,
        description="Explicit worker id to pin to; None lets the API pick the least-loaded worker.",
    )
    required_capability: str | None = Field(
        None,
        max_length=255,
        description="Capability the chosen worker must advertise (e.g. 'containers').",
    )


class AssignSharedWorkerResponse(BaseModel):
    """Result of a shared-worker assignment."""

    shared_worker_id: str
    shared_task_queue: str


@router.get(
    "/platform-configuration/overrides",
    response_model=PlatformSettingsOverridesInternal,
)
async def platform_setting_overrides_internal(
    db: AsyncSession = Depends(get_db),
) -> PlatformSettingsOverridesInternal:
    """The platform settings stored in the UI, for workers and the scheduler to apply.

    Only editable settings are ever stored, never a secret.
    """
    from packages.core.settings_overrides import overrides_fingerprint

    from ..services.platform_configuration import stored_overrides

    values = {key: row.value for key, row in (await stored_overrides(db)).items()}
    return PlatformSettingsOverridesInternal(
        overrides=values, fingerprint=overrides_fingerprint(values)
    )


@router.post(
    "/workers/heartbeat",
    response_model=WorkerHeartbeatResponse,
    responses={200: {"description": "Heartbeat recorded"}},
)
async def worker_heartbeat_internal(
    payload: WorkerHeartbeatPayload,
    db: AsyncSession = Depends(get_db),
) -> WorkerHeartbeatResponse:
    """Upsert a worker heartbeat row (liveness + capability registry)."""
    now = datetime.now(UTC)
    existing = (
        await db.execute(
            select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == payload.worker_id)
        )
    ).scalar_one_or_none()

    handlers = sorted(set(payload.handlers)) if payload.handlers is not None else None
    if existing is None:
        db.add(
            WorkerHeartbeat(
                worker_id=payload.worker_id,
                host_task_queue=payload.host_task_queue,
                capabilities_json=list(payload.capabilities),
                assigned_runs=0,
                last_seen_at=now,
                version=payload.version,
                build_commit=payload.build_commit,
                handlers_json=handlers,
            )
        )
    else:
        existing.host_task_queue = payload.host_task_queue
        existing.capabilities_json = list(payload.capabilities)
        existing.last_seen_at = now
        existing.version = payload.version
        existing.build_commit = payload.build_commit
        existing.handlers_json = handlers

    await db.commit()
    note_worker_build(payload.worker_id, payload.version, payload.build_commit, handlers)
    return WorkerHeartbeatResponse(worker_id=payload.worker_id, last_seen_at=now)


@router.post(
    "/runs/{run_id}/assign-shared-worker",
    response_model=AssignSharedWorkerResponse,
    responses={
        200: {"description": "Run pinned to a shared worker"},
        404: {"description": "Run not found", "model": ErrorDetail},
        409: {"description": "No eligible worker available", "model": ErrorDetail},
    },
)
async def assign_shared_worker_internal(
    run_id: UUID,
    payload: AssignSharedWorkerPayload,
    db: AsyncSession = Depends(get_db),
) -> AssignSharedWorkerResponse:
    """Idempotently pin a run to a single shared worker.

    If the run is already assigned, the existing assignment is returned
    unchanged. Otherwise a worker is chosen (the explicit one when requested,
    else the least-loaded non-stale worker advertising the required capability)
    and the run is pinned to its host task queue.
    """
    from packages.core import get_settings

    settings = get_settings()

    run = (
        await db.execute(select(Run).where(Run.id == run_id).with_for_update())
    ).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Idempotent: already assigned.
    if run.shared_worker_id and run.shared_task_queue:
        return AssignSharedWorkerResponse(
            shared_worker_id=run.shared_worker_id,
            shared_task_queue=run.shared_task_queue,
        )

    stale_cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_heartbeat_stale_seconds)

    if payload.requested_worker:
        worker = (
            await db.execute(
                select(WorkerHeartbeat)
                .where(WorkerHeartbeat.worker_id == payload.requested_worker)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if worker is None:
            raise HTTPException(
                status_code=409,
                detail=f"Requested worker '{payload.requested_worker}' is unknown or stale",
            )
        last_seen = worker.last_seen_at
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        if last_seen < stale_cutoff:
            raise HTTPException(
                status_code=409,
                detail=f"Requested worker '{payload.requested_worker}' is unknown or stale",
            )
        if payload.required_capability and payload.required_capability not in (
            worker.capabilities_json or []
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Requested worker '{payload.requested_worker}' lacks required "
                    f"capability '{payload.required_capability}'"
                ),
            )
    else:
        stmt = select(WorkerHeartbeat).where(WorkerHeartbeat.last_seen_at >= stale_cutoff)
        if payload.required_capability:
            if db.get_bind().dialect.name == "sqlite":
                capability = (
                    func.json_each(WorkerHeartbeat.capabilities_json)
                    .table_valued("value")
                    .alias("capability")
                )
                stmt = stmt.where(
                    select(1)
                    .select_from(capability)
                    .where(capability.c.value == payload.required_capability)
                    .exists()
                )
            else:
                stmt = stmt.where(
                    WorkerHeartbeat.capabilities_json.contains([payload.required_capability])
                )
        stmt = (
            stmt.order_by(WorkerHeartbeat.assigned_runs.asc(), WorkerHeartbeat.worker_id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        worker = (await db.execute(stmt)).scalar_one_or_none()
        if worker is None:
            # Name the capability: a worker can be online and still not
            # advertise it (one whose sandbox is not attested yet sends none).
            detail = "No eligible (non-stale) worker available for shared assignment"
            if payload.required_capability:
                detail = (
                    "No eligible (non-stale) worker advertising capability "
                    f"'{payload.required_capability}' is available for shared assignment"
                )
            raise HTTPException(status_code=409, detail=detail)

    run.shared_worker_id = worker.worker_id
    run.shared_task_queue = worker.host_task_queue
    worker.assigned_runs = (worker.assigned_runs or 0) + 1
    await db.commit()

    return AssignSharedWorkerResponse(
        shared_worker_id=worker.worker_id,
        shared_task_queue=worker.host_task_queue,
    )
