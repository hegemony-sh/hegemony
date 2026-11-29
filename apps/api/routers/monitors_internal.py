# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Internal monitor endpoints (worker-only).

These endpoints are for worker ingestion and MUST be protected by internal token.
Split from the public monitors router to reduce risk of accidental exposure.
"""

import json
import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import MonitorStatus

from ..db import get_db
from ..models import Monitor as MonitorModel, MonitorSample as MonitorSampleModel
from ..schemas import (
    BatchMonitorSamplesPayload,
    CreateMonitorPayload,
    ErrorDetail,
    SetRunMonitorsStatusPayload,
    UpdateMonitorPayload,
)

logger = logging.getLogger(__name__)


# OpenAPI responses for internal auth errors
INTERNAL_AUTH_ERROR_RESPONSES = {
    401: {
        "description": "Invalid or missing internal token",
        "model": ErrorDetail,
    },
    503: {
        "description": "Internal auth not configured",
        "model": ErrorDetail,
    },
}


# ============================================================
# Response Models
# ============================================================


class MonitorCreatedResponse(BaseModel):
    """Response for monitor creation."""

    id: str
    monitor_id: str


class MonitorUpdatedResponse(BaseModel):
    """Response for monitor update."""

    id: str
    status: MonitorStatus


class MonitorStatusResponse(BaseModel):
    """Response for monitor status lookup."""

    id: UUID
    status: MonitorStatus


class BatchInsertResponse(BaseModel):
    """Response for batch sample insertion."""

    created: int


class MonitorsFinalizedResponse(BaseModel):
    """Response for finalizing all monitors for a run."""

    stopped: int


class MonitorsStatusSetResponse(BaseModel):
    """Response for stopping, pausing or resuming a run's monitors."""

    updated: int


# Statuses a monitor never leaves once it has reached one.
_ENDED_STATUSES = (MonitorStatus.STOPPED, MonitorStatus.COMPLETED, MonitorStatus.FAILED)


def _requested_no_later_than(requested_at: datetime):
    """Rows whose newest recorded pause or resume is not later than ``requested_at``."""
    return or_(
        MonitorModel.control_requested_at.is_(None),
        MonitorModel.control_requested_at <= requested_at,
    )


# Which statuses each requested status moves monitors out of.
_STATUS_SOURCES: dict[MonitorStatus, tuple[MonitorStatus, ...]] = {
    MonitorStatus.STOPPED: (MonitorStatus.PENDING, MonitorStatus.RUNNING, MonitorStatus.PAUSED),
    MonitorStatus.PAUSED: (MonitorStatus.RUNNING,),
    MonitorStatus.RUNNING: (MonitorStatus.PAUSED,),
}


# ============================================================
# Helper Functions
# ============================================================


def to_naive_utc(dt: datetime | None) -> datetime | None:
    """Convert timezone-aware datetime to naive UTC for DB storage.

    DB uses TIMESTAMP WITHOUT TIME ZONE but stores UTC.
    """
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


# Internal router - all endpoints require internal token
router = APIRouter(
    prefix="/api/v1",
    tags=["monitors-internal"],
)


@router.post(
    "/monitors", response_model=MonitorCreatedResponse, responses=INTERNAL_AUTH_ERROR_RESPONSES
)
async def create_monitor(
    payload: CreateMonitorPayload,
    db: AsyncSession = Depends(get_db),
) -> MonitorCreatedResponse:
    """Create a new monitor record (called by worker)."""
    monitor = MonitorModel(
        id=uuid4(),
        run_id=payload.run_id,
        step_id=payload.step_id,
        step_run_id=payload.step_run_id,
        monitor_id=payload.monitor_id,
        check_id=payload.check_id,
        status=payload.status,
        config_json=payload.config_json,
        resolved_targets_json=[t.model_dump(mode="json") for t in payload.resolved_targets_json],
        labels=payload.labels,
        created_at=datetime.now(UTC),
    )
    db.add(monitor)
    await db.commit()
    await db.refresh(monitor)

    logger.info(
        json.dumps(
            {
                "action": "monitor_created",
                "monitor_id": payload.monitor_id,
                "monitor_db_id": str(monitor.id),
                "run_id": str(payload.run_id),
            }
        )
    )

    return MonitorCreatedResponse(id=str(monitor.id), monitor_id=monitor.monitor_id)


@router.get(
    "/monitors/{monitor_db_id}",
    response_model=MonitorStatusResponse,
    responses={
        **INTERNAL_AUTH_ERROR_RESPONSES,
        404: {"description": "Monitor not found", "model": ErrorDetail},
    },
)
async def get_monitor_status(
    monitor_db_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> MonitorStatusResponse:
    """Get monitor status by DB ID (called by worker to check external stop)."""
    result = await db.execute(select(MonitorModel).where(MonitorModel.id == monitor_db_id))
    monitor = result.scalar_one_or_none()
    if not monitor:
        raise HTTPException(status_code=404, detail="Monitor not found")

    return MonitorStatusResponse(id=monitor.id, status=monitor.status)


@router.patch(
    "/monitors/{monitor_db_id}",
    response_model=MonitorUpdatedResponse,
    responses=INTERNAL_AUTH_ERROR_RESPONSES,
)
async def update_monitor(
    monitor_db_id: UUID,
    payload: UpdateMonitorPayload,
    db: AsyncSession = Depends(get_db),
) -> MonitorUpdatedResponse:
    """Update monitor status/stats (called by worker).

    One conditional UPDATE, so a concurrent stop cannot be overwritten: a
    monitor that has ended is never moved back to pending, running or paused
    (a stop written by another worker, or by the run's end, stands), and
    ``if_status_in`` limits the update to the statuses it names. A skipped
    update is not an error; the response carries the monitor's status, which
    tells the worker whether its change applied.
    """
    values: dict = {}
    if payload.status is not None:
        values["status"] = payload.status
    if payload.started_at is not None:
        values["started_at"] = to_naive_utc(payload.started_at)
    if payload.stopped_at is not None:
        values["stopped_at"] = to_naive_utc(payload.stopped_at)
    if payload.total_ticks is not None:
        values["total_ticks"] = payload.total_ticks
    if payload.total_samples is not None:
        values["total_samples"] = payload.total_samples

    if values:
        stmt = update(MonitorModel).where(MonitorModel.id == monitor_db_id)
        if payload.status is not None and payload.status not in _ENDED_STATUSES:
            stmt = stmt.where(MonitorModel.status.not_in(_ENDED_STATUSES))
        if payload.if_status_in is not None:
            stmt = stmt.where(MonitorModel.status.in_(payload.if_status_in))
        requested_at = to_naive_utc(payload.control_requested_at)
        if requested_at is not None:
            stmt = stmt.where(_requested_no_later_than(requested_at))
            values["control_requested_at"] = requested_at
        await db.execute(stmt.values(**values).execution_options(synchronize_session=False))
        await db.commit()

    result = await db.execute(
        select(MonitorModel)
        .where(MonitorModel.id == monitor_db_id)
        .execution_options(populate_existing=True)
    )
    monitor = result.scalar_one_or_none()
    if not monitor:
        raise HTTPException(status_code=404, detail="Monitor not found")

    logger.debug(f"Monitor {monitor.monitor_id} updated: status={monitor.status}")

    return MonitorUpdatedResponse(id=str(monitor.id), status=monitor.status)


@router.post(
    "/monitor-samples/batch",
    response_model=BatchInsertResponse,
    responses=INTERNAL_AUTH_ERROR_RESPONSES,
)
async def create_monitor_samples_batch(
    payload: BatchMonitorSamplesPayload,
    db: AsyncSession = Depends(get_db),
) -> BatchInsertResponse:
    """Create monitor samples in batch (called by worker).

    Uses bulk insert for performance. ON CONFLICT DO NOTHING makes retries safe.
    """
    from sqlalchemy.dialects.postgresql import insert

    # Build list of sample dicts for bulk insert
    sample_values = []
    for sample in payload.samples:
        # Convert timestamp to naive (DB uses TIMESTAMP WITHOUT TIME ZONE but stores UTC)
        ts_naive = to_naive_utc(sample.ts)

        sample_values.append(
            {
                "id": sample.id,
                "run_id": sample.run_id,
                "monitor_db_id": sample.monitor_db_id,
                "step_id": sample.step_id,
                "monitor_id": sample.monitor_id,
                "check_id": sample.check_id,
                "ts": ts_naive,
                "target_instance_id": sample.target_instance_id,
                "selector_index": sample.selector_index,
                "selector_type": sample.selector_type,
                "role": sample.role,
                "device_id": sample.device_id,
                "address": sample.address,
                "ok": sample.ok,
                "metrics_json": sample.metrics_json,
                "error_kind": sample.error_kind,
                "error_detail": sample.error_detail,
                "raw_text": sample.raw_text,
            }
        )

    # Bulk insert with ON CONFLICT DO NOTHING for idempotent retries
    stmt = (
        insert(MonitorSampleModel)
        .values(sample_values)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    result: CursorResult = await db.execute(stmt)  # type: ignore[assignment]
    await db.commit()

    # Use rowcount to get actual inserted rows (not len(sample_values) which overcounts on conflicts)
    inserted_count = result.rowcount
    if inserted_count is None:
        # rowcount is None when the driver doesn't support it - log warning and fallback
        logger.warning(
            f"Database driver returned None for rowcount; falling back to submitted count ({len(sample_values)})"
        )
        inserted_count = len(sample_values)
    logger.debug(
        f"Bulk inserted {inserted_count} monitor samples (submitted: {len(sample_values)})"
    )

    return BatchInsertResponse(created=inserted_count)


@router.post(
    "/monitors/finalize-for-run/{run_id}",
    response_model=MonitorsFinalizedResponse,
    responses=INTERNAL_AUTH_ERROR_RESPONSES,
)
async def finalize_monitors_for_run(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> MonitorsFinalizedResponse:
    """Force-finalize all non-terminal monitors for a run.

    Called by the worker at run completion to guarantee that no monitor
    remains in a RUNNING / PAUSED / PENDING state once the run ends.
    In-memory monitor loops on other workers read their row every few seconds
    and exit once they see it stopped.
    """
    now_naive = to_naive_utc(datetime.now(UTC))
    stmt = (
        update(MonitorModel)
        .where(
            MonitorModel.run_id == run_id,
            MonitorModel.status.in_(
                [MonitorStatus.RUNNING, MonitorStatus.PAUSED, MonitorStatus.PENDING]
            ),
        )
        .values(status=MonitorStatus.STOPPED, stopped_at=now_naive)
    )
    result: CursorResult = await db.execute(stmt)  # type: ignore[assignment]
    await db.commit()
    stopped = result.rowcount or 0
    if stopped:
        logger.info(f"Finalized {stopped} monitor(s) for run {run_id}")
    return MonitorsFinalizedResponse(stopped=stopped)


@router.post(
    "/monitors/set-status-for-run/{run_id}",
    response_model=MonitorsStatusSetResponse,
    responses=INTERNAL_AUTH_ERROR_RESPONSES,
)
async def set_run_monitors_status(
    run_id: UUID,
    payload: SetRunMonitorsStatusPayload,
    db: AsyncSession = Depends(get_db),
) -> MonitorsStatusSetResponse:
    """Stop, pause or resume a run's monitors, optionally only one step run's.

    A monitor's loop lives in the memory of the worker that started it, while
    the activity asking for the change can run on any worker. That activity
    changes what it can reach locally and calls this for the rest: the worker
    running each monitor reads its row every few seconds and follows it.
    """
    matching = [MonitorModel.run_id == run_id]
    if payload.step_run_id is not None:
        matching.append(MonitorModel.step_run_id == payload.step_run_id)
    if payload.without_step_run:
        matching.append(MonitorModel.step_run_id.is_(None))
    if payload.monitor_id is not None:
        matching.append(MonitorModel.monitor_id == payload.monitor_id)
    values: dict = {"status": payload.status}
    if payload.status == MonitorStatus.STOPPED:
        values["stopped_at"] = to_naive_utc(datetime.now(UTC))
    requested_at = to_naive_utc(payload.requested_at)
    if requested_at is not None:
        # Record the request on every monitor still going whose newest one is
        # not later, including one it will not move: a pause or resume a
        # worker could not write at the time is older, and must not override
        # it later. Recorded first, so these rows stay locked until the status
        # change below commits and no such write slips in between.
        await db.execute(
            update(MonitorModel)
            .where(
                *matching,
                MonitorModel.status.not_in(_ENDED_STATUSES),
                _requested_no_later_than(requested_at),
            )
            .values(control_requested_at=requested_at)
        )
        # Only the monitors that recorded it move; a stale request moves none.
        matching.append(MonitorModel.control_requested_at == requested_at)
    result: CursorResult = await db.execute(  # type: ignore[assignment]
        update(MonitorModel)
        .where(*matching, MonitorModel.status.in_(_STATUS_SOURCES[payload.status]))
        .values(**values)
    )
    await db.commit()
    updated = result.rowcount or 0
    if updated:
        logger.info(
            json.dumps(
                {
                    "action": "monitors_status_set",
                    "run_id": str(run_id),
                    "status": payload.status.value,
                    "step_run_id": str(payload.step_run_id) if payload.step_run_id else None,
                    "monitor_id": payload.monitor_id,
                    "updated": updated,
                }
            )
        )
    return MonitorsStatusSetResponse(updated=updated)
