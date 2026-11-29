# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ``wait_window`` node: hold a branch until its maintenance window opens.

A run is started, and approved, ahead of a maintenance window. When a branch
reaches this node it waits until the window starts, and then carries on. The
window is a run input of the form field type ``core.time_window`` that the
node names in its ``window_input`` param.

* Arriving inside the window, the node succeeds at once.
* Arriving after the window ended, or waking after it ended (the platform was
  down when it opened), the node fails with "Maintenance window missed". The
  branch then follows the node's ``failure`` edge like any failed step.
* The wait does not hold the rest of the run: the engine parks it, like an
  approval on a branch, and keeps handling the other branches. The run's
  status is ``WAITING_WINDOW`` only while a window wait is all that is left
  to do (the engine reconciles that; see ``graph_engine/engine.py``).
* The wait is a Temporal timer, so it survives a worker restart.

The API holds the authority on the window (``apps/api/services/run_windows.py``):
the wait is recorded on its step run, "move window" and "start now" change
that record and signal the workflow, and before a wait ends the workflow
*settles* it through the API. A settle that finds another window recorded
than the one the workflow waited for does not end the wait: the workflow
takes the recorded window and waits on. So a move the API accepted always
takes effect, and one that comes too late is refused by the API. A moved
window also replaces the run input, so later steps read the new one.

Runs in the workflow sandbox: it reads windows with
:func:`packages.core.time_window.parse_time_window`, which needs no time-zone
database, and takes the time from ``workflow.now()``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from packages.core.enums import StepStatus
    from packages.core.step_tags import node_tags
    from packages.core.time_window import (
        WAIT_WINDOW_HANDLER,
        WINDOW_INPUT_PARAM,
        TimeWindow,
        TimeWindowError,
        parse_time_window,
    )

    from .flow_activities import (
        RecordWindowWaitInput,
        SettleWindowWaitInput,
        SettleWindowWaitOutput,
        WaitWindowMessageInput,
        emit_run_event,
        record_window_wait,
        render_wait_window_message,
        settle_window_wait,
        update_step_status,
    )
    from .flow_graph_runtime import OUTCOME_FAILURE, OUTCOME_SUCCESS

if TYPE_CHECKING:
    from .flow_workflow import FlowExecutionWorkflow, FlowInput

#: Handler id a ``wait_window`` node carries.
WAIT_WINDOW_HANDLER_ID = WAIT_WINDOW_HANDLER

#: Error a node that reaches, or wakes after, the end of its window fails with.
WINDOW_MISSED_ERROR = "Maintenance window missed"

_ACTIVITY_TIMEOUT = timedelta(seconds=20)
_ACTIVITY_RETRY = RetryPolicy(maximum_attempts=3)
#: For the calls a wait cannot go on without (its record, its settling, the
#: run's status): retried until the API answers, however long it is away. The
#: activities fail for good only on an answer no retry would change.
STRICT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=0,
)
#: The shortest timer a wait sets, so a window due "now" does not spin.
_MIN_WAKE = timedelta(seconds=1)


@dataclass
class WindowWait:
    """One ``wait_window`` node that waits: its step, token and window."""

    step: dict[str, Any]
    token: Any
    window: TimeWindow
    input_name: str
    message: str = ""
    start_now: bool = False


def read_node_window(step: dict[str, Any], flow_input: FlowInput) -> tuple[str, TimeWindow]:
    """The input a ``wait_window`` node names, and the window it holds.

    Raises:
        TimeWindowError: When the node names no input, the run has no value
            for it, or the value is not a window.
    """
    params = {**(step.get("config") or {}), **(step.get("params") or {})}
    input_name = params.get(WINDOW_INPUT_PARAM)
    if not isinstance(input_name, str) or not input_name:
        raise TimeWindowError(
            f"The node names no maintenance-window input (param '{WINDOW_INPUT_PARAM}')"
        )
    value = (flow_input.resolved_inputs or {}).get(input_name)
    if value is None:
        raise TimeWindowError(
            f"The run has no maintenance window: the input '{input_name}' was left empty"
        )
    return input_name, parse_time_window(value)


class WindowWaits:
    """The window waits of one run: starting, moving, settling and cancelling them.

    The engine owns the scheduling (tokens, successors, the run's status) and
    calls in here; ``pending`` is the engine state's map of parked waits, by
    step run id.
    """

    def __init__(self, wf: FlowExecutionWorkflow, flow_input: FlowInput) -> None:
        self.wf = wf
        self.flow_input = flow_input
        self.run_id = flow_input.run_id

    # ------------------------------------------------------------------
    # Activities
    # ------------------------------------------------------------------

    async def _event(
        self, step: dict[str, Any], kind: str, message: str, attrs: dict[str, Any]
    ) -> None:
        await workflow.execute_activity(
            emit_run_event,
            args=[
                self.run_id,
                step["step_run_id"],
                step["step_id"],
                node_tags(step).get("phase"),
                kind,
                message,
                attrs,
                None,
                None,
            ],
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY,
        )

    async def _step_status(
        self,
        step: dict[str, Any],
        status: StepStatus,
        error: str | None,
        result: dict[str, Any] | None,
    ) -> None:
        await workflow.execute_activity(
            update_step_status,
            args=[step["step_run_id"], status.value, error, result],
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY,
        )

    async def _rendered_message(self, step: dict[str, Any]) -> str:
        """The node's message, with its templates filled from the run.

        Rendered once, before the wait starts, so every announcement and the
        step's record say the same; plain text needs no activity.
        """
        params = {**(step.get("config") or {}), **(step.get("params") or {})}
        raw = params.get("message")
        message = raw if isinstance(raw, str) and raw else ""
        if "{{" not in message and "{%" not in message:
            return message
        flow_input = self.flow_input
        return await workflow.execute_activity(
            render_wait_window_message,
            WaitWindowMessageInput(
                run_id=self.run_id,
                step_id=step["step_id"],
                message=message,
                resolved_inputs=flow_input.resolved_inputs,
                run_vars=dict(self.wf._run_vars),
                targets=flow_input.target_devices_by_role,
                flow_name=flow_input.flow_name,
                run_name=flow_input.run_name,
                org_id=flow_input.org_id or "",
                org_slug=flow_input.org_slug or "",
            ),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY,
        )

    async def _announce(self, wait: WindowWait, *, moved: bool = False) -> None:
        """Record the window on the run's event log."""
        described = wait.window.as_value()
        lead = "Maintenance window moved" if moved else "Waiting for maintenance window"
        text = f"{lead}: {described['start']} to {described['end']}"
        if wait.message:
            text = f"{text} ({wait.message})"
        await self._event(
            wait.step,
            "log",
            text,
            {
                "milestone": "window_wait",
                "window": described,
                "input": wait.input_name,
                "message": wait.message or None,
                "moved": moved,
            },
        )

    async def _fail_now(
        self, step: dict[str, Any], error: str, window: TimeWindow | None, message: str
    ) -> str:
        """Fail a node that never started to wait (no window, or one already over)."""
        workflow.logger.warning(f"wait_window step {step['step_id']} failed: {error}")
        output: dict[str, Any] = {"error": error}
        if window is not None:
            output["window"] = window.as_value()
        if message:
            output["message"] = message
        await self._step_status(
            step, StepStatus.FAILED, error, {"summary": error, "metrics": {}, "output": output}
        )
        await self._event(step, "error", f"Step '{step['name']}' failed: {error}", output)
        return OUTCOME_FAILURE

    # ------------------------------------------------------------------
    # Starting a wait
    # ------------------------------------------------------------------

    async def begin(
        self, pending: dict[str, WindowWait], step: dict[str, Any], token: Any
    ) -> str | None:
        """Run a ``wait_window`` node as far as it goes without waiting.

        Returns the node's outcome when it is decided at once (the window is
        open, or over, or there is none), or ``None`` when the node now waits:
        it is then in ``pending`` and :meth:`settle_due` ends it later.
        """
        await self._event(
            step,
            "stage_change",
            f"Step '{step['name']}' started (waiting for maintenance window)",
            {"handler": step.get("handler"), "kind": node_tags(step).get("kind")},
        )
        await self._step_status(step, StepStatus.RUNNING, None, None)

        try:
            input_name, window = read_node_window(step, self.flow_input)
        except TimeWindowError as exc:
            return await self._fail_now(step, str(exc), None, "")
        message = await self._rendered_message(step)

        now = workflow.now()
        if window.has_ended(now):
            return await self._fail_now(step, WINDOW_MISSED_ERROR, window, message)
        if window.has_started(now):
            summary = "Maintenance window open"
            output: dict[str, Any] = {"window": window.as_value(), "started_early": False}
            if message:
                output["message"] = message
            await self._step_status(
                step,
                StepStatus.SUCCESS,
                None,
                {"summary": summary, "metrics": {}, "output": output},
            )
            await self._event(step, "log", f"Step '{step['name']}' completed: {summary}", output)
            return OUTCOME_SUCCESS

        wait = WindowWait(
            step=step, token=token, window=window, input_name=input_name, message=message
        )
        # The record the API moves and settles; nothing may depend on the wait
        # before it exists, so this is retried until it is written.
        await workflow.execute_activity(
            record_window_wait,
            RecordWindowWaitInput(
                step_run_id=step["step_run_id"],
                input_name=input_name,
                window=window.as_value(),
                message=message,
            ),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=STRICT_RETRY,
        )
        pending[step["step_run_id"]] = wait
        await self._announce(wait)
        return None

    # ------------------------------------------------------------------
    # While waits are pending
    # ------------------------------------------------------------------

    def has_signal(self) -> bool:
        """Whether a move or "start now" arrived that :meth:`apply_signals` has not read."""
        return bool(self.wf._window_moves) or self.wf._window_start_now

    def is_due(self, pending: dict[str, WindowWait]) -> bool:
        """Whether a pending wait can be settled now (its window started, or "start now")."""
        if not pending:
            return False
        now = workflow.now()
        return any(wait.start_now or wait.window.has_started(now) for wait in pending.values())

    def next_wake(self, pending: dict[str, WindowWait]) -> timedelta | None:
        """Time until the earliest pending window starts; ``None`` with nothing pending."""
        if not pending:
            return None
        now = workflow.now()
        return max(min(wait.window.start for wait in pending.values()) - now, _MIN_WAKE)

    def _take_window(self, wait: WindowWait, window: TimeWindow) -> bool:
        """Make ``window`` the one ``wait`` waits for; False when it already is."""
        if window == wait.window:
            return False
        wait.window = window
        # Later steps, and a later wait on the same input, read the input.
        inputs = self.flow_input.resolved_inputs
        if isinstance(inputs, dict):
            inputs[wait.input_name] = window.as_value()
        return True

    async def apply_signals(self, pending: dict[str, WindowWait]) -> None:
        """Take in the moves and "start now" requests signalled since the last call.

        The buffers are emptied before anything is awaited, so a signal that
        lands during the awaits below is kept for the next call.
        """
        wf = self.wf
        moves, wf._window_moves = wf._window_moves, []
        start_now, wf._window_start_now = wf._window_start_now, False
        for move in moves:
            target = move.get("input") if isinstance(move, dict) else None
            try:
                window = parse_time_window(move.get("window") if isinstance(move, dict) else None)
            except TimeWindowError as exc:
                # The API checks a window before it signals, so this is a raw
                # signal with a bad value: the waits keep their windows.
                workflow.logger.warning(f"Ignoring an invalid window update: {exc}")
                continue
            for wait in list(pending.values()):
                if (target is None or target == wait.input_name) and self._take_window(
                    wait, window
                ):
                    await self._announce(wait, moved=True)
        if start_now:
            for wait in pending.values():
                wait.start_now = True

    async def settle_due(
        self,
        pending: dict[str, WindowWait],
        before_settle: Callable[[], Awaitable[None]],
    ) -> list[tuple[WindowWait, str]]:
        """End every pending wait that is due; returns them with their outcomes.

        ``before_settle`` runs before the first wait is settled: the engine
        puts the run back to ``RUNNING`` there, so a run never works under the
        status of one that waits. A wait whose window was moved meanwhile is
        not ended: it takes the recorded window and stays pending.
        """
        finished: list[tuple[WindowWait, str]] = []
        prepared = False
        for key, wait in list(pending.items()):
            if not (wait.start_now or wait.window.has_started(workflow.now())):
                continue
            if not prepared:
                await before_settle()
                prepared = True
            outcome = await self._settle(wait)
            if outcome is None:
                continue
            pending.pop(key, None)
            finished.append((wait, outcome))
        return finished

    async def _settle(self, wait: WindowWait) -> str | None:
        result: SettleWindowWaitOutput = await workflow.execute_activity(
            settle_window_wait,
            SettleWindowWaitInput(
                step_run_id=wait.step["step_run_id"], window=wait.window.as_value()
            ),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=STRICT_RETRY,
        )
        step_name = wait.step["name"]
        if not result.settled:
            # Moved while the workflow was about to end the wait: the recorded
            # window is the one to wait for.
            try:
                moved = self._take_window(wait, parse_time_window(result.window))
            except TimeWindowError as exc:
                raise RuntimeError(
                    f"The API holds an unreadable window for step '{step_name}': {exc}"
                ) from exc
            wait.start_now = False
            if moved:
                await self._announce(wait, moved=True)
            return None

        output: dict[str, Any] = {"window": wait.window.as_value()}
        if wait.message:
            output["message"] = wait.message
        if result.outcome in ("open", "early"):
            early = result.outcome == "early"
            summary = (
                "Started before the maintenance window by an operator"
                if early
                else "Maintenance window open"
            )
            output["started_early"] = early
            await self._event(wait.step, "log", f"Step '{step_name}' completed: {summary}", output)
            return OUTCOME_SUCCESS
        error = WINDOW_MISSED_ERROR if result.outcome == "missed" else "Wait cancelled"
        output["error"] = error
        workflow.logger.warning(f"wait_window step {wait.step['step_id']} failed: {error}")
        await self._event(wait.step, "error", f"Step '{step_name}' failed: {error}", output)
        return OUTCOME_FAILURE

    # ------------------------------------------------------------------
    # Ending the run
    # ------------------------------------------------------------------

    async def cancel_all(self, pending: dict[str, WindowWait], reason: str) -> None:
        """Cancel the waits still pending when the run ends."""
        for wait in list(pending.values()):
            await self._step_status(
                wait.step, StepStatus.CANCELLED, "Cancelled at run termination", None
            )
            await self._event(
                wait.step,
                "warning",
                f"Wait '{wait.step['name']}' cancelled at run termination",
                {"reason": reason},
            )
        pending.clear()
