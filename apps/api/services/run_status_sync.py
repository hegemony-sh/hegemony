# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run status reconciliation with Temporal workflow state."""

import logging
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError, RPCStatusCode

from packages.core.enums import ApprovalStatus, RunStatus, StepStatus

from ..models import (
    ApprovalRequest as ApprovalRequestModel,
    Run as RunModel,
    StepRun as StepRunModel,
)
from ..temporal_client import get_temporal_client
from .run_events import append_run_finished_event
from .run_tokens import end_run_access
from .statuses import SYNCABLE_RUN_STATUSES

logger = logging.getLogger(__name__)

TEMPORAL_WORKFLOW_NOT_FOUND_MARKERS = (
    "not found",
    "no rows in result set",
)


def _clear_pause_state(run: RunModel) -> None:
    """Clear pause metadata when a run reaches a terminal state."""
    run.is_paused = False
    run.paused_at = None


async def _commit_if_requested(db: AsyncSession, run: RunModel, *, commit: bool) -> None:
    if commit:
        await db.commit()
        await db.refresh(run)
    else:
        await db.flush()


async def close_dangling_rows(db: AsyncSession, run: RunModel, reason: str) -> None:
    """Close dangling child rows for a run that just reached a terminal state.

    A terminal workflow can no longer consume approval decisions or finish
    its steps, so leaving approvals PENDING keeps dead approval gates
    actionable in the UI forever, and leaving step runs RUNNING shows a
    permanently in-flight step on a finished run — e.g. after Temporal
    force-terminates a parked run over its history limits. A parent run's
    cancel of its child uses it too; the explicit cancel path (routers/runs.py
    cancel_run) does the same and more. Rides the caller's
    transaction; _commit_if_requested decides whether it commits.
    """
    now = datetime.now(UTC)
    result = await db.execute(
        update(ApprovalRequestModel)
        .where(ApprovalRequestModel.run_id == run.id)
        .where(ApprovalRequestModel.status == ApprovalStatus.PENDING)
        .values(
            status=ApprovalStatus.CANCELLED,
            decided_at=now,
            decided_by="system",
            decision_comment=reason,
        )
    )
    cancelled = getattr(result, "rowcount", 0) or 0
    if cancelled:
        logger.info(
            "Cancelled %d dangling approval(s) for terminal run %s (%s)",
            cancelled,
            run.id,
            reason,
        )

    # RUNNING steps were interrupted; PENDING ones never started.
    await db.execute(
        update(StepRunModel)
        .where(StepRunModel.run_id == run.id)
        .where(StepRunModel.status == StepStatus.RUNNING)
        .values(status=StepStatus.CANCELLED, finished_at=now)
    )
    await db.execute(
        update(StepRunModel)
        .where(StepRunModel.run_id == run.id)
        .where(StepRunModel.status == StepStatus.PENDING)
        .values(status=StepStatus.SKIPPED, finished_at=now)
    )
    # The run's step tokens expire within the run-end grace period, and
    # managed state ends the run's holds.
    await end_run_access(db, run.id)


def _is_workflow_not_found_error(exc: Exception) -> bool:
    """Return true when Temporal reports that the workflow execution is missing."""
    if isinstance(exc, RPCError):
        return exc.status == RPCStatusCode.NOT_FOUND
    message = str(exc).lower()
    return any(marker in message for marker in TEMPORAL_WORKFLOW_NOT_FOUND_MARKERS)


async def sync_run_status_from_temporal(
    run: RunModel,
    db: AsyncSession,
    *,
    commit: bool = True,
) -> RunModel:
    """Sync a non-terminal run with its Temporal workflow status."""
    if run.status not in SYNCABLE_RUN_STATUSES:
        return run

    try:
        client = await get_temporal_client()
    except Exception as e:
        logger.error("Failed to connect to Temporal for status sync: %s", e, exc_info=True)
        raise

    workflow_id = run.workflow_id or str(run.id)
    try:
        handle = client.get_workflow_handle(workflow_id)
        description = await handle.describe()
        if description.status is None:
            raise ValueError("Workflow status is None")
        temporal_status = description.status.name

        status_map = {
            "RUNNING": None,
            "FAILED": RunStatus.FAILED,
            "CANCELED": RunStatus.CANCELLED,
            "TERMINATED": RunStatus.CANCELLED,
            "TIMED_OUT": RunStatus.FAILED,
        }

        if temporal_status == "COMPLETED":
            try:
                result = await handle.result()
                if isinstance(result, dict):
                    if result.get("success"):
                        new_status = RunStatus.SUCCESS
                    else:
                        new_status = RunStatus.FAILED
                        run.error_message = result.get("error", "Step failed")
                        run.failed_at_step_id = result.get("failed_at_step_id")
                else:
                    new_status = RunStatus.SUCCESS
            except Exception as e:
                if isinstance(e, RPCError) and e.status != RPCStatusCode.NOT_FOUND:
                    raise
                logger.warning(
                    "Could not get workflow result for %s: %s",
                    run.id,
                    e,
                    exc_info=True,
                )
                new_status = RunStatus.FAILED
                run.error_message = f"Could not read completed workflow result: {e}"

            run.status = new_status
            run.finished_at = datetime.now(UTC)
            _clear_pause_state(run)
            await append_run_finished_event(
                db, run, error=run.error_message if new_status == RunStatus.FAILED else None
            )
            await close_dangling_rows(db, run, "Run ended: workflow completed in Temporal")
            await _commit_if_requested(db, run, commit=commit)
            logger.info("Synced completed workflow %s to status %s", run.id, new_status.value)
            return run

        new_status = status_map.get(temporal_status)
        if new_status and run.status != new_status:
            logger.warning(
                "Run %s status mismatch: DB=%s, Temporal=%s. Updating to %s",
                run.id,
                run.status.value,
                temporal_status,
                new_status.value,
            )
            run.status = new_status
            run.error_message = f"Workflow {temporal_status.lower()} in Temporal"
            run.finished_at = datetime.now(UTC)
            _clear_pause_state(run)
            await append_run_finished_event(db, run, error=run.error_message)
            await close_dangling_rows(
                db, run, f"Run ended: workflow {temporal_status.lower()} in Temporal"
            )
            await _commit_if_requested(db, run, commit=commit)

    except Exception as e:
        if _is_workflow_not_found_error(e):
            logger.warning(
                "Workflow %s not found in Temporal, marking run as failed",
                workflow_id,
            )
            run.status = RunStatus.FAILED
            run.error_message = "Workflow not found in Temporal"
            run.finished_at = datetime.now(UTC)
            _clear_pause_state(run)
            await append_run_finished_event(db, run, error=run.error_message)
            await close_dangling_rows(db, run, "Run ended: workflow not found in Temporal")
            await _commit_if_requested(db, run, commit=commit)
        else:
            logger.error(
                "Error checking Temporal status for run %s: %s",
                run.id,
                e,
                exc_info=True,
            )
            raise

    return run
