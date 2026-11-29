# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance-window waits of a run: what the API knows about them.

While a ``wait_window`` node waits, its step run is ``RUNNING`` and its
``result_json`` carries the wait under :data:`WINDOW_WAIT_KEY`::

    {"window_wait": {"input": "mw", "message": "Change CHG-1",
                     "window": {"start": "...Z", "end": "...Z", "timezone": "..."},
                     "start_now": false}}

That record is the authority on the window, not the workflow's memory. Moving
the window and "start now" change it here, under the run's row lock, and then
signal the workflow. Before the worker lets the run continue (or fails it as
missed) it *settles* the wait through :func:`settle_window_wait`, under the
same lock: a wait whose record no longer matches what the worker saw is not
settled, and the worker waits for the window the record holds. So a move the
API accepted is never lost to a race with the window opening, and a move that
comes too late is refused, because the step run is no longer waiting.
"""

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import StepStatus
from packages.core.time_window import TimeWindowError, parse_time_window

from ..models import Run as RunModel, StepRun as StepRunModel
from ..schemas import RunMaintenanceWindow

#: Handler id of a ``wait_window`` node's step run.
WINDOW_WAIT_HANDLER = "control.wait_window"
#: Key of the pending wait in the step run's ``result_json``.
WINDOW_WAIT_KEY = "window_wait"
#: Error a wait that reached the end of its window is settled with.
WINDOW_MISSED_ERROR = "Maintenance window missed"

SettleOutcome = Literal["open", "missed", "early", "cancelled"]


def window_wait_of(step_run: StepRunModel) -> dict[str, Any] | None:
    """The pending wait a step run records, or ``None`` when it is not waiting."""
    if step_run.status != StepStatus.RUNNING or step_run.handler != WINDOW_WAIT_HANDLER:
        return None
    result = step_run.result_json
    wait = result.get(WINDOW_WAIT_KEY) if isinstance(result, dict) else None
    return wait if isinstance(wait, dict) else None


def _window_of(wait: dict[str, Any]) -> dict[str, str] | None:
    window = wait.get("window")
    if not isinstance(window, dict):
        return None
    start, end = window.get("start"), window.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    timezone = window.get("timezone")
    return {
        "start": start,
        "end": end,
        "timezone": timezone if isinstance(timezone, str) and timezone else "UTC",
    }


def describe_wait(step_run: StepRunModel) -> RunMaintenanceWindow | None:
    """A pending wait as the run list and the run page show it."""
    wait = window_wait_of(step_run)
    window = _window_of(wait) if wait is not None else None
    if wait is None or window is None:
        return None
    message = wait.get("message")
    input_name = wait.get("input")
    return RunMaintenanceWindow(
        start=window["start"],
        end=window["end"],
        timezone=window["timezone"],
        message=message if isinstance(message, str) and message else None,
        input=input_name if isinstance(input_name, str) and input_name else None,
        step_id=step_run.step_id,
        start_now=wait.get("start_now") is True,
    )


async def pending_window_waits(db: AsyncSession, run_id: UUID) -> list[StepRunModel]:
    """The run's step runs that wait for a maintenance window, oldest first."""
    rows = await db.scalars(
        select(StepRunModel)
        .where(
            StepRunModel.run_id == run_id,
            StepRunModel.handler == WINDOW_WAIT_HANDLER,
            StepRunModel.status == StepStatus.RUNNING,
        )
        .order_by(StepRunModel.sequence)
    )
    return [step_run for step_run in rows if window_wait_of(step_run) is not None]


async def load_waiting_windows(
    db: AsyncSession, run_ids: Collection[UUID]
) -> dict[UUID, RunMaintenanceWindow]:
    """The window each of ``run_ids`` waits for, by run id (one query).

    Read from the waiting step runs, not from the run's events, so a run with
    a long event log costs no more than any other. A run with several waits
    shows the one that opens first.
    """
    if not run_ids:
        return {}
    rows = await db.scalars(
        select(StepRunModel).where(
            StepRunModel.run_id.in_(list(run_ids)),
            StepRunModel.handler == WINDOW_WAIT_HANDLER,
            StepRunModel.status == StepStatus.RUNNING,
        )
    )
    windows: dict[UUID, RunMaintenanceWindow] = {}
    for step_run in rows:
        described = describe_wait(step_run)
        if described is None:
            continue
        current = windows.get(step_run.run_id)
        if current is None or described.start < current.start:
            windows[step_run.run_id] = described
    return windows


async def lock_run(db: AsyncSession, run_id: UUID) -> RunModel | None:
    """The run, with its row locked until the transaction ends.

    Every change to a pending wait takes this lock first, so a move and a
    settle of the same wait never interleave.
    """
    return (
        await db.execute(select(RunModel).where(RunModel.id == run_id).with_for_update())
    ).scalar_one_or_none()


def set_wait_window(
    run: RunModel, step_run: StepRunModel, input_name: str | None, window: dict[str, str]
) -> None:
    """Record a moved window on the wait and in the run's inputs.

    Later steps read the input, a re-run copies it, and the run page shows it:
    all of them have to see the window the run really waits for.
    """
    wait = dict(window_wait_of(step_run) or {})
    wait["window"] = dict(window)
    step_run.result_json = {**(step_run.result_json or {}), WINDOW_WAIT_KEY: wait}
    if not input_name:
        return
    if isinstance(run.resolved_inputs_json, dict) and input_name in run.resolved_inputs_json:
        run.resolved_inputs_json = {**run.resolved_inputs_json, input_name: dict(window)}
    if isinstance(run.params_json, dict) and input_name in run.params_json:
        run.params_json = {**run.params_json, input_name: dict(window)}


def request_start_now(step_run: StepRunModel) -> None:
    """Mark a pending wait to be settled as started early, whatever the time."""
    wait = dict(window_wait_of(step_run) or {})
    wait["start_now"] = True
    step_run.result_json = {**(step_run.result_json or {}), WINDOW_WAIT_KEY: wait}


def _open_or_missed(window: dict[str, Any], now: datetime | None) -> SettleOutcome:
    """``missed`` when the window is over at ``now``, else ``open``."""
    try:
        parsed = parse_time_window(window)
    except TimeWindowError:
        # No readable end to hold the run to: the worker saw it open.
        return "open"
    return "missed" if parsed.has_ended(now or datetime.now(UTC)) else "open"


def _settled_outcome(step_run: StepRunModel) -> SettleOutcome:
    """How a step run that no longer waits ended (for a retried settle)."""
    if step_run.status == StepStatus.SUCCESS:
        output = (step_run.result_json or {}).get("output")
        early = isinstance(output, dict) and output.get("started_early") is True
        return "early" if early else "open"
    if step_run.status == StepStatus.FAILED:
        return "missed"
    return "cancelled"


async def settle_window_wait(
    db: AsyncSession,
    step_run_id: UUID,
    *,
    seen_window: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """End a pending wait, if it still is what the worker saw.

    ``seen_window`` is the window the worker waited for; the worker calls
    when that window has started by its clock. Whether the window is already
    over is decided here, at ``now`` (the API's clock): the worker retries
    this call for as long as the API is unreachable, and a window that ended
    meanwhile must not let the run continue. Returns:

    * ``{"settled": True, "outcome": ...}`` when the step run is now finished
      (``open`` or ``early``: success; ``missed``: failed). "Start now",
      recorded on the wait, wins over a window that is over. Calling again
      returns the same answer, so the worker's activity can retry.
    * ``{"settled": False, "window": {...}}`` when the wait's window is not
      the one the worker saw: it was moved. Nothing changes, and the worker
      waits for the window returned.

    The caller commits.
    """
    step_run = await db.get(StepRunModel, step_run_id)
    if step_run is None:
        raise LookupError("StepRun not found")
    if await lock_run(db, step_run.run_id) is None:
        raise LookupError("Run not found")
    await db.refresh(step_run)

    wait = window_wait_of(step_run)
    if wait is None:
        return {"settled": True, "outcome": _settled_outcome(step_run)}

    recorded = _window_of(wait)
    start_now = wait.get("start_now") is True
    if not start_now and recorded is not None and recorded != _window_of({"window": seen_window}):
        return {"settled": False, "window": recorded}

    window = recorded or _window_of({"window": seen_window}) or {}
    final: SettleOutcome = "early" if start_now else _open_or_missed(window, now)
    message = wait.get("message")
    output: dict[str, Any] = {"window": window, "started_early": final == "early"}
    if isinstance(message, str) and message:
        output["message"] = message
    if final == "missed":
        step_run.status = StepStatus.FAILED
        step_run.error = WINDOW_MISSED_ERROR
        summary = WINDOW_MISSED_ERROR
        output["error"] = WINDOW_MISSED_ERROR
    else:
        step_run.status = StepStatus.SUCCESS
        step_run.error = None
        summary = (
            "Started before the maintenance window by an operator"
            if final == "early"
            else "Maintenance window open"
        )
    # Replaces the record of the pending wait: the step run no longer waits.
    step_run.result_json = {"summary": summary, "metrics": {}, "output": output}
    step_run.finished_at = datetime.now(UTC).replace(tzinfo=None)
    return {"settled": True, "outcome": final, "summary": summary, "output": output}
