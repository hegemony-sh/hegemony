# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run cancelled while it does something, through the real workflow and engine.

The API has marked the run CANCELLED and sent ``run.cancelled`` by the time the
workflow notices, so the workflow only stops the monitors and ends cancelled.
Any run status it reported would replace CANCELLED, and FAILED would send a
false ``run.failed``.

Runs against Temporal's time-skipping test server; the platform API is faked by
one dynamic activity that records what it was asked. See
``test_durable_sleep_workflow.py`` for how the server is found.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError, WorkflowHandle
from temporalio.common import RawValue
from temporalio.exceptions import ActivityError, CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine import engine
from packages.core.step_handlers import registry as step_handler_registry
from tests.worker.flow.test_durable_sleep_workflow import (  # noqa: F401 (fixture)
    _replay,
    env,
)

_NOTIFICATION = {
    "event": "run.started",
    "destinations": [{"id": "d1", "name": "Ops", "type": "webhook", "config_json": {}}],
}


class _Platform:
    """Answers every activity; ``hold`` picks the one that runs until it is cancelled."""

    def __init__(self, hold: Callable[[str, list[Any]], bool]) -> None:
        self.hold = hold
        self.reached = asyncio.Event()
        self.calls: list[tuple[str, list[Any]]] = []

    async def settled(self) -> None:
        """Return once the run only waits.

        The test server stalls a run that cancels an activity just as it
        completes (a real one lets the workflow task retry).
        """
        await self.reached.wait()
        seen = -1
        while seen != len(self.calls):
            seen = len(self.calls)
            await asyncio.sleep(0.3)

    def run_statuses(self) -> list[str]:
        return [
            args[1]
            for name, args in self.calls
            if name in ("update_run_status", "set_run_status_strict")
        ]

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)

    @activity.defn(dynamic=True)
    async def any_activity(self, args: Sequence[RawValue]) -> Any:
        name = activity.info().activity_type
        values = [activity.payload_converter().from_payload(arg.payload) for arg in args]
        self.calls.append((name, values))
        number = len(self.calls)
        if self.hold(name, values):
            self.reached.set()
            while True:
                activity.heartbeat()
                await asyncio.sleep(0.05)
        if name == "create_step_run":
            return {"step_run_id": f"sr-{number}", "sequence": number}
        if name == "create_approval_request":
            return {"approval_id": f"appr-{number}", "status": "PENDING"}
        if name in ("update_run_status", "set_run_status_strict"):
            if values[1] in ("WAITING_APPROVAL", "PAUSED", "WAITING_WINDOW"):
                self.reached.set()
            return {
                "success": True,
                "notification": _NOTIFICATION if number == 1 else None,
            }
        if name == "dispatch_notification":
            return {"sent": 1, "failed": 0, "failures": []}
        if name == "execute_step":
            return {
                "success": True,
                "summary": "ok",
                "error": None,
                "metrics": {},
                "evidence_count": 0,
            }
        return True if name != "stop_run_monitors" else 0


def _holds_step(name: str, args: list[Any]) -> bool:
    return name == "execute_step" and args[0]["step_id"] == "slow"


def _holds(activity_name: str) -> Callable[[str, list[Any]], bool]:
    return lambda name, _args: name == activity_name


_SLOW = {"id": "slow", "type": "step", "name": "Slow", "handler": "test.slow"}
_FORK = {"id": "fork", "type": "fork"}
_WINDOW_START = datetime.now(UTC) + timedelta(days=30)


def _flow(nodes: list[dict[str, Any]], edges: list[tuple[str, str, str]]) -> FlowInput:
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Cancelled",
        target_devices_by_role={},
        params={},
        resolved_inputs={
            "mw": {
                "start": _WINDOW_START.isoformat(),
                "end": (_WINDOW_START + timedelta(hours=2)).isoformat(),
                "timezone": "Europe/Prague",
            }
        },
        graph={
            "nodes": [
                {"id": "start", "type": "start"},
                *nodes,
                {"id": "end", "type": "terminal", "terminal_status": "success"},
            ],
            "edges": [
                {"source": source, "source_outcome": outcome, "target": target}
                for source, outcome, target in edges
            ],
            "start_node_id": "start",
        },
    )


def _single(node: dict[str, Any], outcome: str = "success") -> FlowInput:
    return _flow([node], [("start", "start", node["id"]), (node["id"], outcome, "end")])


def _branch() -> FlowInput:
    return _flow(
        [_FORK, _SLOW, {"id": "fast", "type": "step", "handler": "test.fast"}],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "slow"),
            ("fork", "fork", "fast"),
            ("slow", "success", "end"),
        ],
    )


def _loop(**settings: Any) -> FlowInput:
    loop = {"id": "loop", "type": "loop", "loop_mode": "count", "count": 3, **settings}
    return _flow(
        [loop, _SLOW, {"id": "loop_end", "type": "loop_end", "loop_ref": "loop"}],
        [
            ("start", "start", "loop"),
            ("loop", "iterate", "slow"),
            ("slow", "success", "loop_end"),
            ("loop", "done", "end"),
        ],
    )


def _left_loop(after: dict[str, Any], outcome: str) -> FlowInput:
    """``fast`` leaves the loop in its first iteration, straight to ``after``."""
    return _flow(
        [
            {"id": "loop", "type": "loop", "loop_mode": "count", "count": 3},
            {"id": "fast", "type": "step", "handler": "test.fast"},
            {"id": "loop_end", "type": "loop_end", "loop_ref": "loop"},
            after,
        ],
        [
            ("start", "start", "loop"),
            ("loop", "iterate", "fast"),
            ("fast", "failure", "loop_end"),
            ("fast", "success", after["id"]),
            (after["id"], outcome, "end"),
            ("loop", "done", "end"),
        ],
    )


def _monitored(slow: dict[str, Any]) -> FlowInput:
    """An until-join monitor runs beside ``slow`` until the join stops it."""
    monitor = {
        "id": "watch",
        "type": "step",
        "handler": "monitor.connectivity",
        "config": {"schedule_mode": "until_join"},
    }
    flow_input = _flow(
        [_FORK, monitor, slow, {"id": "join", "type": "join", "join_mode": "any"}],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "watch"),
            ("fork", "fork", slow["id"]),
            (slow["id"], "success", "join"),
            ("join", "joined", "end"),
        ],
    )
    flow_input.graph["edges"].append(
        {
            "source": "watch",
            "source_outcome": "termination",
            "target": "join",
            "type": "termination",
        }
    )
    return flow_input


async def _run(
    env: WorkflowEnvironment,  # noqa: F811
    platform: _Platform,
    flow_input: FlowInput,
    *,
    cancel: bool = True,
) -> tuple[dict[str, Any] | None, WorkflowHandle]:
    """Run the flow, cancelling it once it only waits; the result is None if it ended cancelled."""
    step_handler_registry.ensure_handlers_loaded()
    task_queue = f"tq-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=task_queue,
        workflows=[FlowExecutionWorkflow],
        activities=[platform.any_activity],
    ):
        handle = await env.client.start_workflow(
            FlowExecutionWorkflow.run,
            flow_input,
            id=f"wf-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        if cancel:
            await asyncio.wait_for(platform.settled(), timeout=20)
            await handle.cancel()
        # Nothing here waits for a timer, and the test server can stall a run
        # whose timer is cancelled while it skips time.
        with env.auto_time_skipping_disabled():
            try:
                return await handle.result(), handle
            except WorkflowFailureError as ended:
                assert isinstance(ended.cause, CancelledError)
                return None, handle


_GATE = {"id": "gate", "type": "approval", "handler": "control.approval"}
_CHOICE = {
    "id": "gate",
    "type": "decision",
    "handler": "control.decision",
    "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
}
_PAUSE = {"id": "hold", "type": "pause", "handler": "control.pause"}
_WAIT = {
    "id": "wait",
    "type": "wait_window",
    "name": "Wait",
    "handler": "control.wait_window",
    "params": {"window_input": "mw"},
}


@pytest.mark.parametrize(
    ("flow_input", "hold"),
    [
        pytest.param(_single(_SLOW), _holds_step, id="step"),
        pytest.param(
            _single({**_SLOW, "handler": "container.run"}), _holds_step, id="container-step"
        ),
        pytest.param(_branch(), _holds_step, id="parallel-branch"),
        pytest.param(
            _loop(max_parallel_iterations=2, parallel_failure_policy="continue"),
            _holds_step,
            id="parallel-loop",
        ),
        pytest.param(_monitored(_SLOW), _holds_step, id="beside-a-monitor"),
        pytest.param(_single(_GATE, "approved"), _holds("-"), id="approval"),
        pytest.param(_single(_CHOICE, "case:a"), _holds("-"), id="decision"),
        pytest.param(_single(_PAUSE), _holds("-"), id="pause"),
        pytest.param(_single(_WAIT), _holds("-"), id="maintenance-window"),
        # The cancel lands on a short platform call, not on the step.
        pytest.param(_single(_SLOW), _holds("create_step_run"), id="platform-call"),
        # These calls tolerate their own failure; the cancel must get through.
        pytest.param(_single(_SLOW), _holds("dispatch_notification"), id="notification"),
        pytest.param(
            _monitored({**_SLOW, "id": "quick"}),
            _holds("stop_monitor_by_id"),
            id="join-stops-monitor",
        ),
    ],
)
async def test_cancelled_run_reports_no_status_of_its_own(
    env: WorkflowEnvironment,  # noqa: F811
    flow_input: FlowInput,
    hold: Callable[[str, list[Any]], bool],
) -> None:
    platform = _Platform(hold)
    result, handle = await _run(env, platform, flow_input)

    assert result is None
    assert set(platform.run_statuses()) <= {
        "RUNNING",
        "WAITING_APPROVAL",
        "PAUSED",
        "WAITING_WINDOW",
    }
    # Before its first step the run has no monitor to stop.
    assert platform.count("stop_run_monitors") == min(1, platform.count("create_step_run"))
    await _replay(handle)


def _holds_display_update(summary: str) -> Callable[[str, list[Any]], bool]:
    def hold(name: str, args: list[Any]) -> bool:
        return name == "update_step_status" and summary in str((args[3] or {}).get("summary"))

    return hold


@pytest.mark.parametrize(
    ("flow_input", "hold", "steps_before"),
    [
        pytest.param(_loop(), _holds_display_update("Loop iteration 1"), 0, id="loop"),
        pytest.param(
            _loop(max_parallel_iterations=2, parallel_failure_policy="continue"),
            _holds_display_update("iteration(s) running"),
            0,
            id="parallel-loop",
        ),
        pytest.param(
            _loop(iteration_delay_sec=3600),
            _holds_display_update("Waiting 3600s"),
            1,
            id="delay-between-iterations",
        ),
        pytest.param(
            _left_loop(_SLOW, "success"),
            _holds_display_update("Loop exited via break"),
            1,
            id="step-after-a-loop",
        ),
        pytest.param(
            _left_loop(_GATE, "approved"),
            _holds_display_update("Loop exited via break"),
            1,
            id="approval-after-a-loop",
        ),
    ],
)
async def test_cancel_that_lands_on_a_tolerated_update_starts_no_step(
    env: WorkflowEnvironment,  # noqa: F811
    flow_input: FlowInput,
    hold: Callable[[str, list[Any]], bool],
    steps_before: int,
) -> None:
    """A display update may fail without failing the run, but must not swallow the cancel."""
    platform = _Platform(hold)
    result, handle = await _run(env, platform, flow_input)

    assert result is None
    assert platform.count("execute_step") == steps_before
    assert platform.run_statuses() == ["RUNNING"]
    await _replay(handle)


async def test_history_of_a_lost_cancel_recorded_before_the_patch_replays(
    env: WorkflowEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old code ran the loop to its end; that history replays as it ran."""
    platform = _Platform(_holds_display_update("Loop iteration 1"))
    with monkeypatch.context() as old_code:
        old_code.setattr(engine, "raise_if_run_cancelled", lambda: None)
        result, handle = await _run(env, platform, _loop())

    assert result is not None
    assert platform.count("execute_step") == 3
    await _replay(handle)


async def test_history_of_a_cancel_recorded_before_the_patch_replays(
    env: WorkflowEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old code marked the cancelled run FAILED; that history replays as it ran."""
    platform = _Platform(_holds_step)
    with monkeypatch.context() as old_code:
        old_code.setattr(engine, "run_is_cancelled", lambda: False)
        _, handle = await _run(env, platform, _single(_SLOW))

    assert platform.run_statuses()[-1] == "FAILED"
    await _replay(handle)


@pytest.mark.parametrize("wired", [True, False])
async def test_activity_cancelled_while_the_run_is_not_fails_its_step(
    env: WorkflowEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    wired: bool,
) -> None:
    """Only the run's own cancel ends the run cancelled."""

    async def cancelled_activity(self: Any, *_args: Any) -> Any:
        raise ActivityError(
            "Activity cancelled",
            scheduled_event_id=1,
            started_event_id=2,
            identity="",
            activity_type="execute_step",
            activity_id="1",
            retry_state=None,
        ) from CancelledError("Cancelled")

    monkeypatch.setattr(engine.GraphExecutionEngine, "_run_durable_sleep", cancelled_activity)
    platform = _Platform(_holds("-"))
    flow_input = _single({**_SLOW, "handler": "general.sleep"})
    if wired:
        flow_input.graph["edges"].append(
            {"source": "slow", "source_outcome": "failure", "target": "end"}
        )
    result, handle = await _run(env, platform, flow_input, cancel=False)

    assert result is not None
    assert result["success"] is wired
    assert platform.run_statuses()[-1] == ("SUCCESS" if wired else "FAILED")
    step_statuses = [args for name, args in platform.calls if name == "update_step_status"]
    assert step_statuses[-1][1:3] == ["FAILED", "Activity cancelled: Cancelled"]
    await _replay(handle)


def test_patch_ids_are_stable() -> None:
    """Renaming a patch would make every run that recorded it nondeterministic."""
    assert engine._PATCH_CANCELLED_RUN_STAYS_CANCELLED == "cancelled-run-stays-cancelled"
    assert engine._PATCH_CANCELLED_RUN_STARTS_NOTHING == "cancelled-run-starts-nothing"
