# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Until-join monitors are tracked, and stopped, per step run.

A monitor node that runs more than once in a run (a pass of a loop) starts a
monitor each time; each must be stopped by its own join, by its own step run,
so the stop reaches the right monitor on whichever worker runs it. Runs that
tracked a monitor before the change replay with node keys (a workflow patch).

The engine waits for a monitor's start: one that did not start fails its step
and routes its failure outcome, and no join records it as a success. Runs that
started a monitor before that change replay without reading the start (a
second workflow patch). A join that finds its monitor had already ended (its
worker shut down) leaves the step as the monitor recorded it (a third).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from temporalio.exceptions import (
    ActivityError,
    CancelledError as TemporalCancelledError,
    RetryState,
)

import apps.worker.graph_engine.engine as engine_mod
from apps.worker.flow_activities import CreateStepRunOutput, StepOutput
from apps.worker.flow_graph_runtime import GraphRuntime
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine.engine import (
    _PATCH_JOIN_KEEPS_ENDED_MONITOR_STATUS,
    _PATCH_UNTIL_JOIN_MONITOR_START_RESULT,
    _PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN,
    GraphExecutionEngine,
)
from apps.worker.graph_engine.state import GraphExecutionState


def _output(*, success: bool = True, error: str | None = None) -> StepOutput:
    return StepOutput(
        success=success,
        summary="ok" if success else "Missing target devices",
        error=error,
        metrics={},
        evidence_count=0,
        output={},
    )


class _DoneHandle:
    """Activity handle that is already complete: with a result, or failed."""

    def __init__(self, result: StepOutput | Exception | None = None) -> None:
        self._result = _output() if result is None else result

    def __await__(self):
        async def _result():
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

        return _result().__await__()

    def done(self) -> bool:
        return True

    def cancelled(self) -> bool:
        return False

    def exception(self) -> BaseException | None:
        return self._result if isinstance(self._result, Exception) else None

    def result(self) -> StepOutput:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result

    def cancel(self) -> None:
        pass


class _Workflow:
    """Stand-in for temporalio.workflow and the workflow host the engine calls."""

    _is_paused = False

    def __init__(
        self,
        *,
        patched: bool | set[str] = True,
        start_results: dict[str, StepOutput | Exception] | None = None,
        stop_result: bool = True,
        cancelled: bool = False,
    ) -> None:
        self._run_vars: dict = {}
        self._cancelled = cancelled
        # True/False answers every patch alike; a set names the patches present.
        self._patched = patched
        # What execute_step answers, by step id (success when not named).
        self._start_results = start_results or {}
        # What stop_monitor_by_id answers: False when nothing was left to stop.
        self._stop_result = stop_result
        self.patch_calls: list[str] = []
        self.activity_calls: list[tuple[str, list]] = []
        self.started: list[str] = []
        self._ids = iter(range(1000))
        self.logger = SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )

    def patched(self, patch_id: str) -> bool:
        self.patch_calls.append(patch_id)
        if isinstance(self._patched, bool):
            return self._patched
        return patch_id in self._patched

    def cancellation_reason(self) -> str | None:
        return "" if self._cancelled else None

    def now(self):
        from datetime import UTC, datetime

        return datetime(2026, 10, 5, 12, 0, 0, tzinfo=UTC)

    async def sleep(self, duration):
        return None

    async def execute_activity(self, activity_fn, *args, **kwargs):
        name = getattr(activity_fn, "__name__", str(activity_fn))
        self.activity_calls.append((name, list(kwargs.get("args") or args)))
        if name == "create_step_run":
            return CreateStepRunOutput(step_run_id=f"sr-{next(self._ids)}", sequence=0)
        if name == "update_run_status":
            return SimpleNamespace(notification=None)
        if name == "stop_monitor_by_id":
            return self._stop_result
        return True

    def start_activity(self, activity_fn, step_input, **kwargs):
        self.started.append(step_input.step_id)
        return _DoneHandle(self._start_results.get(step_input.step_id))

    async def wait(self, tasks, return_when=None, timeout=None):
        return await asyncio.wait(
            tasks, return_when=return_when or asyncio.FIRST_COMPLETED, timeout=timeout
        )

    async def wait_condition(self, predicate, timeout=None):
        await asyncio.Event().wait()

    def info(self):
        return SimpleNamespace(
            is_continue_as_new_suggested=lambda: False,
            get_current_history_length=lambda: 0,
        )

    async def _wait_if_paused(self, run_id):
        return None

    async def _wait_for_activity(self, *args, **kwargs):
        return None

    async def _stop_monitors(self, run_id):
        return None

    async def _dispatch_notifications_if_needed(self, run_id, notification):
        return None

    def stops(self) -> list[list]:
        return [args for name, args in self.activity_calls if name == "stop_monitor_by_id"]

    def statuses(self) -> list[tuple[str, str | None, dict | None]]:
        """(status, error, result_json) of every step status update, in order."""
        return [
            (args[1], args[2], args[3])
            for name, args in self.activity_calls
            if name == "update_step_status"
        ]

    def events(self, kind: str) -> list[str]:
        return [
            args[5]
            for name, args in self.activity_calls
            if name == "emit_run_event" and args[4] == kind
        ]


def _engine(graph: dict, wf: _Workflow, monkeypatch: pytest.MonkeyPatch) -> GraphExecutionEngine:
    monkeypatch.setattr(engine_mod, "workflow", wf)
    return GraphExecutionEngine(
        wf=wf,  # type: ignore[arg-type]
        runtime=GraphRuntime.compile(graph),
        flow_input=FlowInput(
            run_id="run-1",
            flow_name="flow",
            target_devices_by_role={},
            params={},
            graph=graph,
        ),
    )


def _monitor(node_id: str) -> dict:
    return {
        "id": node_id,
        "type": "step",
        "name": node_id,
        "handler": "monitor.connectivity",
        "params": {"schedule_mode": "until_join"},
    }


def _loop_graph() -> dict:
    """Each of two passes forks a monitor beside a step; the join stops the monitor.

    The monitor's edge into the join keeps it inside the loop body (a body is
    what reaches the loop end); it never routes a token, so the join is
    any-mode and fires on the step.
    """
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {"id": "loop", "type": "loop", "name": "L", "loop_mode": "count", "count": 2},
            {"id": "fork", "type": "fork", "name": "F"},
            _monitor("mon"),
            {"id": "work", "type": "step", "name": "W", "handler": "x.y"},
            {
                "id": "join",
                "type": "join",
                "name": "J",
                "join_mode": "any",
                "cancel_policy": "wait",
            },
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "fork"},
            {"id": "e3", "source": "fork", "source_outcome": "fork", "target": "mon"},
            {"id": "e4", "source": "fork", "source_outcome": "fork", "target": "work"},
            {"id": "e5", "source": "work", "source_outcome": "success", "target": "join"},
            {"id": "e8", "source": "mon", "source_outcome": "success", "target": "join"},
            {"id": "e6", "source": "join", "source_outcome": "joined", "target": "le"},
            {"id": "e7", "source": "loop", "source_outcome": "done", "target": "end"},
            {"id": "t1", "source": "mon", "target": "join", "type": "termination"},
        ],
    }


@pytest.mark.asyncio
async def test_each_pass_of_a_loop_stops_its_own_monitor(monkeypatch):
    wf = _Workflow()
    engine = _engine(_loop_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("loop", None)

    result = await asyncio.wait_for(engine.run(state), timeout=15)

    assert result["success"] is True, result.get("error")
    assert wf.started.count("mon") == 2
    stops = wf.stops()
    assert len(stops) == 2
    # Each stop names its pass's step run, so it reaches that pass's monitor
    # (and only it) on whichever worker runs it.
    assert [stop[1] for stop in stops] == ["mon", "mon"]
    assert all(stop[2] == "join_fired:join" for stop in stops)
    step_runs = [stop[3] for stop in stops]
    assert len(set(step_runs)) == 2 and all(sr.startswith("sr-") for sr in step_runs)
    # ...and each pass's step is closed as stopped by the join.
    closed = [
        args[0]
        for name, args in wf.activity_calls
        if name == "update_step_status" and args[3] == {"stopped_by_join": "join"}
    ]
    assert closed == step_runs
    assert state.until_join_monitors == {}
    assert set(wf.patch_calls) == {
        _PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN,
        _PATCH_UNTIL_JOIN_MONITOR_START_RESULT,
    }


def _two_monitor_state(engine: GraphExecutionEngine) -> GraphExecutionState:
    state = GraphExecutionState()
    for node_id, step_run_id in (("mon-a", "sr-a"), ("mon-b", "sr-b")):
        step = {"step_id": node_id, "step_run_id": step_run_id, "name": node_id, "tags": {}}
        state.track_until_join_monitor(
            engine._until_join_monitor_key(node_id, step_run_id), _DoneHandle(), step, ["join"]
        )
    return state


def _join_graph() -> dict:
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            _monitor("mon-a"),
            _monitor("mon-b"),
            {"id": "join", "type": "join", "name": "J"},
        ],
        "edges": [
            {"id": "t1", "source": "mon-a", "target": "join", "type": "termination"},
            {"id": "t2", "source": "mon-b", "target": "join", "type": "termination"},
        ],
    }


@pytest.mark.asyncio
async def test_a_join_stops_every_monitor_attached_to_it(monkeypatch):
    wf = _Workflow()
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = _two_monitor_state(engine)
    assert set(state.until_join_monitors) == {"sr-a", "sr-b"}

    await engine._stop_monitors_for_join(state, "join")

    assert [stop[3] for stop in wf.stops()] == ["sr-a", "sr-b"]
    assert state.until_join_monitors == {}


@pytest.mark.asyncio
async def test_a_run_tracked_before_the_patch_replays_its_recorded_stops(monkeypatch):
    """Replay of a pre-patch history: node keys, and the stops it recorded.

    The old tracking iterated the join's live list while popping from it, so
    a join with two monitors scheduled one stop; a replay must schedule
    exactly that one again, or Temporal fails the run as nondeterministic.
    """
    wf = _Workflow(patched=False)
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = _two_monitor_state(engine)
    assert set(state.until_join_monitors) == {"mon-a", "mon-b"}

    await engine._stop_monitors_for_join(state, "join")

    # Still one stop, by node id as recorded: a run that old started its
    # monitors on workers that recorded no step run on their rows, so a stop
    # by step run would match none of them.
    assert wf.stops() == [["run-1", "mon-a", "join_fired:join"]]


@pytest.mark.asyncio
async def test_a_join_without_monitors_records_no_patch_marker(monkeypatch):
    wf = _Workflow()
    engine = _engine(_join_graph(), wf, monkeypatch)

    await engine._stop_monitors_for_join(GraphExecutionState(), "join")

    assert wf.patch_calls == []
    assert wf.stops() == []


# ---------------------------------------------------------------------------
# A monitor that did not start fails its step
# ---------------------------------------------------------------------------

_NO_TARGETS = _output(success=False, error="No target devices configured")


def _sequential_graph() -> dict:
    """The monitor runs on the run's own token (not in a fork branch)."""
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            _monitor("mon"),
            {"id": "failed", "type": "terminal", "name": "F", "terminal_status": "failure"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "mon"},
            {"id": "e2", "source": "mon", "source_outcome": "failure", "target": "failed"},
        ],
    }


def _fork_graph() -> dict:
    """A monitor forked beside a step, stopped by the join the step reaches.

    The monitor's failure outcome leads to an alert step.
    """
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {"id": "fork", "type": "fork", "name": "F"},
            _monitor("mon"),
            {"id": "work", "type": "step", "name": "W", "handler": "x.y"},
            {"id": "alert", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "join", "type": "join", "name": "J"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "fork"},
            {"id": "e2", "source": "fork", "source_outcome": "fork", "target": "mon"},
            {"id": "e3", "source": "fork", "source_outcome": "fork", "target": "work"},
            {"id": "e4", "source": "work", "source_outcome": "success", "target": "join"},
            {"id": "e5", "source": "mon", "source_outcome": "failure", "target": "alert"},
            {"id": "e6", "source": "join", "source_outcome": "joined", "target": "end"},
            {"id": "t1", "source": "mon", "target": "join", "type": "termination"},
        ],
    }


@pytest.mark.asyncio
async def test_a_monitor_that_did_not_start_fails_and_routes_its_failure(monkeypatch):
    wf = _Workflow(start_results={"mon": _NO_TARGETS})
    engine = _engine(_sequential_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("mon", None)

    result = await asyncio.wait_for(engine.run(state), timeout=15)

    # The failure edge was taken: the run ended at its failure terminal.
    assert result == {"success": False, "terminal_node": "failed"}
    assert wf.statuses()[-1][:2] == ("FAILED", "No target devices configured")
    assert wf.events("error") == ["Step 'mon' failed: No target devices configured"]
    assert state.until_join_monitors == {}


@pytest.mark.asyncio
async def test_a_forked_monitor_that_did_not_start_is_not_recorded_by_its_join(monkeypatch):
    wf = _Workflow(start_results={"mon": _NO_TARGETS})
    engine = _engine(_fork_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("fork", None)

    result = await asyncio.wait_for(engine.run(state), timeout=15)

    assert result["success"] is True, result.get("error")
    # Its failure outcome ran the alert step...
    assert "alert" in wf.started
    # ...its step failed with the handler's error, and the join neither
    # stopped it nor recorded it as a success.
    assert ("FAILED", "No target devices configured") in [s[:2] for s in wf.statuses()]
    assert not [s for s in wf.statuses() if s[2] == {"stopped_by_join": "join"}]
    assert wf.stops() == []
    assert wf.events("error") == ["Step 'mon' failed: No target devices configured"]


@pytest.mark.asyncio
async def test_a_monitor_whose_start_activity_failed_fails_its_step(monkeypatch):
    wf = _Workflow(start_results={"mon": RuntimeError("start_monitor: API unreachable")})
    engine = _engine(_fork_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("fork", None)

    result = await asyncio.wait_for(engine.run(state), timeout=15)

    assert result["success"] is True, result.get("error")
    assert "alert" in wf.started
    assert ("FAILED", "start_monitor: API unreachable") in [s[:2] for s in wf.statuses()]
    assert wf.stops() == []


@pytest.mark.asyncio
async def test_a_cancelled_monitor_start_takes_no_failure_edge(monkeypatch):
    """Cancelling the run during the start ends it cancelled; the step did not fail."""
    cancelled = ActivityError(
        "Activity task cancelled",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="execute_step",
        activity_id="1",
        retry_state=RetryState.CANCEL_REQUESTED,
    )
    cancelled.__cause__ = TemporalCancelledError("cancelled")
    wf = _Workflow(start_results={"mon": cancelled}, cancelled=True)
    engine = _engine(_fork_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("fork", None)

    with pytest.raises(TemporalCancelledError):
        await asyncio.wait_for(engine.run(state), timeout=15)

    assert "update_run_status" not in [name for name, _ in wf.activity_calls]
    assert "alert" not in wf.started
    assert not [event for event in wf.events("error") if event.startswith("Step 'mon'")]


@pytest.mark.asyncio
async def test_a_run_started_before_the_patch_replays_without_reading_the_start(monkeypatch):
    """Replay of a pre-patch history: the start's result is not read.

    The old engine never waited for the start, so it scheduled nothing on a
    failed one, and the join stopped the monitor and recorded its step as a
    success. A replay must schedule exactly that again.
    """
    wf = _Workflow(
        patched={_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN},
        start_results={"mon": _NO_TARGETS},
    )
    engine = _engine(_fork_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    state.enqueue("fork", None)

    result = await asyncio.wait_for(engine.run(state), timeout=15)

    assert result["success"] is True, result.get("error")
    assert "alert" not in wf.started
    assert "FAILED" not in [s[0] for s in wf.statuses()]
    assert len(wf.stops()) == 1
    assert [s for s in wf.statuses() if s[2] == {"stopped_by_join": "join"}]
    assert wf.events("error") == []


# ---------------------------------------------------------------------------
# A monitor that had ended before its join fired keeps its step's status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_join_leaves_the_step_of_a_monitor_that_had_already_ended(monkeypatch):
    """Its worker shut down: the monitor failed its step, which stays failed."""
    wf = _Workflow(stop_result=False)
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = _two_monitor_state(engine)

    await engine._stop_monitors_for_join(state, "join")

    assert len(wf.stops()) == 2
    assert wf.statuses() == []
    assert wf.events("log") == [
        "Monitor 'mon-a' had already ended when join 'join' fired",
        "Monitor 'mon-b' had already ended when join 'join' fired",
    ]
    assert state.until_join_monitors == {}


@pytest.mark.asyncio
async def test_a_join_that_stopped_its_monitor_marks_the_step_successful(monkeypatch):
    wf = _Workflow()
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = _two_monitor_state(engine)

    await engine._stop_monitors_for_join(state, "join")

    assert wf.statuses() == [("SUCCESS", None, {"stopped_by_join": "join"})] * 2
    assert _PATCH_JOIN_KEEPS_ENDED_MONITOR_STATUS not in wf.patch_calls


@pytest.mark.asyncio
async def test_a_join_before_the_patch_replays_marking_an_ended_monitor_successful(
    monkeypatch,
):
    wf = _Workflow(patched={_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN}, stop_result=False)
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = _two_monitor_state(engine)

    await engine._stop_monitors_for_join(state, "join")

    assert wf.statuses() == [("SUCCESS", None, {"stopped_by_join": "join"})] * 2
    assert wf.events("log") == [
        "Monitor 'mon-a' stopped by join 'join'",
        "Monitor 'mon-b' stopped by join 'join'",
    ]


@pytest.mark.asyncio
async def test_a_monitor_that_never_started_is_still_closed_by_its_join(monkeypatch):
    """A run from before the start was read: nothing ended, nothing recorded a status."""
    wf = _Workflow(stop_result=False)
    engine = _engine(_join_graph(), wf, monkeypatch)
    state = GraphExecutionState()
    step = {"step_id": "mon-a", "step_run_id": "sr-a", "name": "mon-a", "tags": {}}
    state.track_until_join_monitor("sr-a", _DoneHandle(_NO_TARGETS), step, ["join"])

    await engine._stop_monitors_for_join(state, "join")

    assert wf.statuses() == [("SUCCESS", None, {"stopped_by_join": "join"})]
    assert _PATCH_JOIN_KEEPS_ENDED_MONITOR_STATUS not in wf.patch_calls
