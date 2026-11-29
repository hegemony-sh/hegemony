# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Schedule helper functions."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from cronsim import CronSim
from cronsim.cronsim import CronSimError
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import ScheduleStatus, ScheduleType
from packages.core.enums import RunTriggerSource

from ..schemas import (
    _UNSUPPORTED_CRON_SHORTCUTS,
    CronValidationResponse,
    RunCreate,
    ScheduleTriggerResponse,
)
from .run_events import RunTriggerOrigin
from .runs import create_run_from_request

logger = logging.getLogger(__name__)

# A one-time schedule blocked by a transient run limit is retried instead of
# being dropped; long enough that a busy flow isn't polled every tick.
_ONE_TIME_LIMIT_RETRY_SECONDS = 300

# How soon a schedule is retried after a server-side failure (a workflow that
# failed to start, a lost connection). Short enough that a recovered engine
# picks the occurrence up promptly, long enough not to hammer one that is down.
_SERVER_ERROR_RETRY_SECONDS = 300

# Upper bound on the stored trigger-failure reason. Long enough for the API's
# own validation messages (which name every offending field), short enough that
# a schedule row stays small and the UI can show it without truncating twice.
SCHEDULE_LAST_ERROR_MAX_LENGTH = 1000

if TYPE_CHECKING:
    from ..models import Schedule as ScheduleModel


# Extended cron notation mapping to standard 5-field expressions
CRON_SHORTCUTS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}


def _expand_cron_shortcut(expression: str) -> str:
    """Expand extended cron notation to standard 5-field format."""
    return CRON_SHORTCUTS.get(expression.strip().lower(), expression)


def _ensure_tz_aware(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware, assuming UTC if naive."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def compute_next_run_at(
    schedule_type: ScheduleType,
    *,
    run_at: datetime | None,
    cron_expression: str | None,
    interval_seconds: int | None,
    base_time: datetime | None = None,
    last_run_at: datetime | None = None,
) -> datetime | None:
    """Compute the next run time for a schedule.

    All times are in UTC.

    Args:
        schedule_type: The schedule cadence type.
        run_at: Run time for one-time schedules.
        cron_expression: Cron expression for recurring schedules.
        interval_seconds: Interval in seconds for recurring schedules.
        base_time: Override for "now" (used in tests).
        last_run_at: Anchor time for interval schedules to avoid drift.
            When provided, next_run_at = last_run_at + interval_seconds.
    """
    now = base_time or datetime.now(UTC)

    if schedule_type == ScheduleType.ONE_TIME:
        if run_at:
            run_at_aware = _ensure_tz_aware(run_at)
            if run_at_aware > now:
                return run_at_aware.astimezone(UTC)
        return None

    if cron_expression:
        # Evaluate cron in UTC
        # Expand shortcuts like @daily, @hourly, etc. to standard 5-field format
        expanded_cron = _expand_cron_shortcut(cron_expression)
        try:
            cron = CronSim(expanded_cron, now)
            next_dt = next(cron)
            return next_dt.replace(tzinfo=UTC) if next_dt else None
        except (CronSimError, StopIteration):
            # Invalid cron expression or no more matches - return None
            return None

    if interval_seconds:
        anchor = _ensure_tz_aware(last_run_at) if last_run_at else now
        candidate = anchor + timedelta(seconds=interval_seconds)
        # If the computed time is already in the past (e.g. system was down),
        # fall back to now + interval to avoid immediately re-firing.
        return candidate if candidate > now else now + timedelta(seconds=interval_seconds)

    return None


def _advance_past_occurrence(
    schedule: "ScheduleModel", *, now: datetime, retry_one_time: bool
) -> None:
    """Move a claimed schedule to its next slot, skipping this occurrence.

    A schedule the trigger endpoint has claimed carries ``next_run_at = None``.
    Leaving it that way would either drop the schedule or — once the claim
    rolls back — make it due again on the very next poll, so every caller that
    ends an occurrence without a run advances the cadence here. A schedule no
    longer active (a deleted flow disables it) is never rescheduled.

    ``retry_one_time`` decides what a one-time schedule does, because it has no
    next slot to fall back on. A transient obstacle (the flow is at capacity)
    keeps its place and is retried shortly, so a busy flow cannot silently drop
    it. A refusal keeps recurring for the same reason on every retry, so it
    stops instead: the reason is recorded, and Run Now re-arms it once the
    operator has fixed the cause.
    """
    if schedule.status != ScheduleStatus.ACTIVE:
        schedule.next_run_at = None
        return
    if schedule.schedule_type == ScheduleType.ONE_TIME:
        schedule.next_run_at = (
            now + timedelta(seconds=_ONE_TIME_LIMIT_RETRY_SECONDS) if retry_one_time else None
        )
        return
    schedule.next_run_at = compute_next_run_at(
        schedule.schedule_type,
        run_at=schedule.run_at,
        cron_expression=schedule.cron_expression,
        interval_seconds=schedule.interval_seconds,
        last_run_at=now,
    )


def record_trigger_failure(schedule: "ScheduleModel", reason: str) -> None:
    """Record why this occurrence produced no run, and skip to the next slot.

    The reason is what the API refused the run with — invalid flow inputs, a
    deleted flow — none of which the next poll would resolve. Storing it on the
    schedule is what lets the API and the UI show the cause; advancing the
    cadence is what stops the scheduler retrying a rejected trigger on every
    tick. A one-time schedule stops rather than retrying: nothing about a retry
    would change the answer. Run-limit skips are deliberately not recorded here:
    they are routine, self-clearing, and already reported as skips.

    The caller commits: the schedule row is the only thing this touches.
    """
    now = datetime.now(UTC)
    schedule.last_error = reason.strip()[:SCHEDULE_LAST_ERROR_MAX_LENGTH] or "Trigger failed"
    schedule.last_error_at = now
    schedule.updated_at = now
    _advance_past_occurrence(schedule, now=now, retry_one_time=False)


def record_transient_failure(schedule: "ScheduleModel", reason: str) -> None:
    """Record a server-side failure and retry this occurrence shortly.

    Run creation commits the run row before it starts the workflow, and commits
    again when the start fails — and the trigger endpoint's claim
    (``next_run_at = None``) rides along in that same session. So by the time a
    5xx surfaces there is nothing left to roll back: without this the schedule
    would sit unclaimed and un-due forever, with no run and no reason. The
    occurrence is not skipped — the cause is transient — it is retried after a
    short delay, and the reason is stored so the wait is visible.

    The caller commits.
    """
    now = datetime.now(UTC)
    schedule.last_error = reason.strip()[:SCHEDULE_LAST_ERROR_MAX_LENGTH] or "Trigger failed"
    schedule.last_error_at = now
    schedule.updated_at = now
    if schedule.status == ScheduleStatus.ACTIVE:
        schedule.next_run_at = now + timedelta(seconds=_SERVER_ERROR_RETRY_SECONDS)


async def trigger_schedule_run(
    db: AsyncSession,
    schedule: "ScheduleModel",
    *,
    allow_inactive: bool = False,
    is_manual: bool = False,
    created_by: str | None = None,
) -> ScheduleTriggerResponse:
    """Trigger a schedule and update its timing metadata.

    Args:
        db: Database session.
        schedule: The schedule to trigger.
        allow_inactive: If True, allow triggering inactive schedules.
        is_manual: If True, this is a manual trigger (e.g., "Run Now" button)
            and the schedule cadence/timestamps should not be advanced.
        created_by: Optional actor sub for audit trail.
    """
    if not allow_inactive and schedule.status != ScheduleStatus.ACTIVE:
        raise ValueError("Schedule is not active")

    if schedule.flow_id is None:
        # Flow was deleted; disable schedule to prevent repeated trigger attempts
        schedule.status = ScheduleStatus.DISABLED
        schedule.updated_at = datetime.now(UTC)
        # Don't commit here — let the caller handle commit/rollback
        raise ValueError("Schedule flow has been deleted. Schedule has been disabled.")

    run_request = RunCreate(
        flow_id=schedule.flow_id,
        version=schedule.flow_definition_version,
        name=None,
        related_targets={
            role: [UUID(device_id) for device_id in ids]
            for role, ids in schedule.related_targets_json.items()
        },
        params=schedule.params_json,
    )

    # The run executes as the schedule's org (the consumer), which for a
    # shared-org flow differs from the flow's own org.
    try:
        create_response = await create_run_from_request(
            db,
            run_request,
            created_by=created_by,
            run_org_id=schedule.org_id,
            # "Run now" is a person pressing a button, but it is still this
            # schedule's trigger, so it keeps starting flows that refuse
            # hand-started runs.
            trigger_source=(RunTriggerSource.RUN_NOW if is_manual else RunTriggerSource.SCHEDULE),
            trigger_origin=RunTriggerOrigin(id=schedule.id, name=schedule.name),
        )
    except HTTPException as exc:
        if exc.status_code != 429 or is_manual:
            raise
        # The flow is at capacity (concurrency / rate / cooldown). Skip this
        # occurrence rather than retrying every scheduler tick: advance the
        # cadence as if it had fired, but leave last_run_at untouched — no run
        # happened. A one-time schedule keeps its slot and is retried shortly,
        # so a transient limit can't silently drop it.
        now = datetime.now(UTC)
        _advance_past_occurrence(schedule, now=now, retry_one_time=True)
        logger.info(
            json.dumps(
                {
                    "action": "schedule_run_skipped",
                    "reason": "run_limit",
                    "schedule_id": str(schedule.id),
                    "flow_id": str(schedule.flow_id),
                    "detail": str(exc.detail),
                    "next_run_at": schedule.next_run_at.isoformat()
                    if schedule.next_run_at
                    else None,
                }
            )
        )
        raise

    from ..models import Run as RunModel

    # A run started, so whatever the previous occurrence failed on no longer
    # holds: clear it for both automated and manual triggers.
    schedule.last_error = None
    schedule.last_error_at = None

    run = await db.get(RunModel, create_response.run_id)
    if run:
        # Preserve trigger provenance for both automated and manual schedule runs so
        # the Runs list/detail can show the originating schedule instead of falling
        # back to created_by (which may be an opaque actor UUID).
        run.schedule_id = schedule.id
        run.schedule_name = schedule.name

    # Update schedule timing metadata only for automated triggers. Manual
    # "Run Now" still links the run to the schedule above, but must not advance
    # last_run_at/next_run_at or alter one-time schedule status.
    if not is_manual:
        schedule.last_run_at = datetime.now(UTC)
        if schedule.schedule_type == ScheduleType.ONE_TIME:
            schedule.status = ScheduleStatus.COMPLETED
            schedule.next_run_at = None
        else:
            schedule.next_run_at = compute_next_run_at(
                schedule.schedule_type,
                run_at=schedule.run_at,
                cron_expression=schedule.cron_expression,
                interval_seconds=schedule.interval_seconds,
                last_run_at=schedule.last_run_at,
            )
        schedule.updated_at = datetime.now(UTC)

    return ScheduleTriggerResponse(
        schedule_id=schedule.id,
        schedule_name=schedule.name,
        flow_name=schedule.flow_name,
        run_id=create_response.run_id,
        workflow_id=create_response.workflow_id,
    )


def validate_cron(expression: str, count: int = 5) -> CronValidationResponse:
    """Validate a cron expression and return detailed information.

    Args:
        expression: Cron expression to validate (standard 5-field or shortcut).
        count: Number of next occurrences to compute.

    Returns:
        CronValidationResponse with validation results.
    """
    stripped = expression.strip().lower()

    # Reject unsupported shortcuts like @reboot
    if stripped in _UNSUPPORTED_CRON_SHORTCUTS:
        return CronValidationResponse(
            is_valid=False,
            error=f"'{stripped}' is not supported for scheduled jobs",
        )

    # Reject 6-field expressions (with seconds) - scheduler polls at minute granularity
    parts = stripped.split()
    if len(parts) == 6:
        return CronValidationResponse(
            is_valid=False,
            error="Second-level precision not supported. Use 5 fields: minute hour day month weekday",
        )

    # Reject ? character (cronstrue accepts but cronsim/scheduler does not)
    if "?" in stripped:
        return CronValidationResponse(
            is_valid=False,
            error="'?' is not supported. Use '*' for 'any value'",
        )

    # Expand shortcuts first
    normalized = _expand_cron_shortcut(stripped)

    try:
        now = datetime.now(UTC)
        cron = CronSim(normalized, now)

        # Compute next occurrences
        next_occurrences: list[str] = []
        for _ in range(count):
            try:
                next_dt = next(cron)
                next_occurrences.append(next_dt.isoformat())
            except StopIteration:
                break

        # Use cronsim's built-in explain method
        explanation = cron.explain()

        return CronValidationResponse(
            is_valid=True,
            normalized_expression=normalized,
            explain=explanation,
            next_occurrences_utc=next_occurrences,
        )
    except CronSimError as e:
        return CronValidationResponse(
            is_valid=False,
            error=str(e),
        )
