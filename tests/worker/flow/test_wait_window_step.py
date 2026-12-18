# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ``wait_window`` node holds a branch until its maintenance window opens.

Three layers:

* ``WindowWaits`` (the wait logic) against a fake workflow clock and a fake
  API that keeps the wait's record the way the real one does: no server.
* The engine's status and scheduling around parked waits, with the same fakes.
* End to end: the real ``FlowExecutionWorkflow`` against Temporal's
  time-skipping test server (see ``test_durable_sleep_workflow``, whose fake
  platform and fixtures these share), so a window hours away opens in
  moments. These skip when no test server can be started.
"""

# The shared fixtures (env, platform) are imported, so ruff reads the test
# parameters that request them as redefinitions.
# ruff: noqa: F811

from __future__ import annotations

import importlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.testing import WorkflowEnvironment
from temporalio.worker.workflow_sandbox._importer import Importer
from temporalio.worker.workflow_sandbox._restrictions import (
    RestrictionContext,
    SandboxRestrictions,
)

from apps.worker import wait_window_step
from apps.worker.flow_activities import (
    RecordWindowWaitInput,
    SettleWindowWaitInput,
    SettleWindowWaitOutput,
    UpdateRunStatusOutput,
)
from apps.worker.flow_graph_runtime import Token
from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine import engine as engine_module
from apps.worker.graph_engine.engine import GraphExecutionEngine
from apps.worker.graph_engine.state import GraphExecutionState
from apps.worker.wait_window_step import (
    WINDOW_MISSED_ERROR,
    WindowWait,
    WindowWaits,
    read_node_window,
)
from packages.core.enums import RunStatus, StepStatus
from packages.core.time_window import TimeWindowError, parse_time_window
from tests.worker.flow.test_durable_sleep_workflow import (  # noqa: F401 (fixtures)
    _events,
    _FakePlatform,
    _replay,
    _start,
    _wait_for_timer,
    _worker,
    env,
    platform,
)
from tests.worker.graph.test_workflow_sandbox_imports import _drop_cached, _modules_restored


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _window(start_in: timedelta, length: timedelta = timedelta(hours=2)) -> dict[str, str]:
    start = datetime.now(UTC) + start_in
    return {"start": _iso(start), "end": _iso(start + length), "timezone": "Europe/Prague"}


def _wait_node(node_id: str = "wait", **params: Any) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "wait_window",
        "name": node_id.capitalize(),
        "handler": "control.wait_window",
        "params": {"window_input": "mw", **params},
    }


def _wait_flow(window: dict[str, Any] | None, **inputs: Any) -> FlowInput:
    """Start, one wait node, and a terminal for each of its outcomes."""
    resolved = {"mw": window} if window is not None else {}
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Window",
        target_devices_by_role={},
        params={},
        resolved_inputs={**resolved, **inputs},
        graph={
            "nodes": [
                {"id": "start", "type": "start"},
                _wait_node(),
                {"id": "end", "type": "terminal", "terminal_status": "success"},
                {"id": "missed", "type": "terminal", "terminal_status": "failure"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "wait"},
                {"source": "wait", "source_outcome": "success", "target": "end"},
                {"source": "wait", "source_outcome": "failure", "target": "missed"},
            ],
            "start_node_id": "start",
        },
    )


def _step(**params: Any) -> dict[str, Any]:
    return {
        "step_id": "wait",
        "step_run_id": "sr-wait",
        "name": "Wait",
        "handler": "control.wait_window",
        "params": {"window_input": "mw", **params},
    }


# ============================================================
# Reading the window (no server)
# ============================================================


def test_read_node_window_reads_the_named_input():
    flow_input = _wait_flow(_window(timedelta(hours=1)))

    input_name, window = read_node_window(_step(), flow_input)

    assert input_name == "mw"
    assert window.timezone == "Europe/Prague"
    assert window.end - window.start == timedelta(hours=2)


@pytest.mark.parametrize(
    ("params", "window", "message"),
    [
        ({"window_input": ""}, {"start": "x"}, "names no maintenance-window input"),
        ({}, None, "the input 'mw' was left empty"),
        ({}, {"start": "2026-11-15T02:00", "end": "x"}, "no UTC offset"),
    ],
)
def test_read_node_window_refuses_missing_or_bad_values(params, window, message):
    with pytest.raises(TimeWindowError, match=message):
        read_node_window(_step(**params), _wait_flow(window))


def test_read_node_window_ignores_raw_params():
    """Only the checked run input counts: a raw param was never normalised."""
    flow_input = _wait_flow(None)
    flow_input.params = {"mw": _window(timedelta(hours=1))}

    with pytest.raises(TimeWindowError, match="left empty"):
        read_node_window(_step(), flow_input)


def test_wait_window_step_imports_and_reads_windows_in_the_sandbox():
    """A fresh sandbox import of the workflow reaches the step module, and the
    window reader runs at workflow runtime (no time-zone database needed)."""
    ctx = RestrictionContext()
    importer = Importer(SandboxRestrictions.default, ctx)
    with _modules_restored("packages.core.step_handlers", "apps.worker"), importer.applied():
        _drop_cached("apps.worker")
        importlib.import_module("apps.worker.flow_workflow")
        step_module = importlib.import_module("apps.worker.wait_window_step")
        ctx.is_runtime = True
        try:
            flow_input = _wait_flow(_window(timedelta(hours=1)))
            _name, window = step_module.read_node_window(_step(), flow_input)
            assert window.timezone == "Europe/Prague"
        finally:
            ctx.is_runtime = False


# ============================================================
# The wait logic against a fake clock and a fake API (no server)
# ============================================================

_T0 = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)


def _at(**delta: float) -> datetime:
    return _T0 + timedelta(**delta)


def _fixed_window(start: datetime, end: datetime) -> dict[str, str]:
    return {"start": _iso(start), "end": _iso(end), "timezone": "UTC"}


class _FakeApi:
    """Stands in for ``temporalio.workflow`` and for the platform API behind it.

    The clock only moves when an activity runs (by ``activity_takes``) or a
    test moves it. ``records`` is what the real API keeps on the waiting step
    run; ``settle_window_wait`` answers from it the way the API does. A test
    changes a record directly to play "the API accepted a move" without the
    signal having arrived, and sets ``api_down`` to make the strict calls
    take long.
    """

    def __init__(self, start: datetime = _T0, activity_takes: timedelta = timedelta(0)) -> None:
        self.clock = start
        self.activity_takes = activity_takes
        self.calls: list[tuple[str, Any]] = []
        self.records: dict[str, dict[str, Any]] = {}
        self.run_statuses: list[str] = []
        self.on_activity: Any = None
        self.logger = self

    def warning(self, *_args: Any) -> None:
        return None

    info = warning

    def now(self) -> datetime:
        return self.clock

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def events(self, **match: Any) -> list[dict[str, Any]]:
        found = []
        for name, args in self.calls:
            if name != "emit_run_event" or not isinstance(args[6], dict):
                continue
            if all(args[6].get(key) == value for key, value in match.items()):
                found.append(args[6])
        return found

    async def execute_activity(self, fn: Any, *positional: Any, **kwargs: Any) -> Any:
        name = fn.__name__
        args = kwargs.get("args") or list(positional)
        self.clock += self.activity_takes
        self.calls.append((name, args[0] if positional else args))
        if self.on_activity is not None:
            self.on_activity(name, args)
        if name in ("set_run_status_strict", "update_run_status"):
            self.run_statuses.append(args[1])
            return UpdateRunStatusOutput(success=True)
        if name == "record_window_wait":
            wait_input: RecordWindowWaitInput = args[0]
            self.records[wait_input.step_run_id] = {
                "window": dict(wait_input.window),
                "start_now": False,
            }
            return True
        if name == "settle_window_wait":
            return self._settle(args[0])
        if name == "render_wait_window_message":
            message_input = args[0]
            ticket = (message_input.resolved_inputs or {}).get("change_ticket", "?")
            return message_input.message.replace("{{ inputs.change_ticket }}", str(ticket))
        return True

    def _settle(self, settle_input: SettleWindowWaitInput) -> SettleWindowWaitOutput:
        record = self.records.get(settle_input.step_run_id)
        if record is None:
            return SettleWindowWaitOutput(settled=True, outcome="cancelled")
        if record["start_now"]:
            del self.records[settle_input.step_run_id]
            return SettleWindowWaitOutput(settled=True, outcome="early")
        if record["window"] != settle_input.window:
            return SettleWindowWaitOutput(settled=False, window=dict(record["window"]))
        del self.records[settle_input.step_run_id]
        over = self.clock >= parse_time_window(record["window"]).end
        return SettleWindowWaitOutput(settled=True, outcome="missed" if over else "open")


class _FakeWorkflow:
    def __init__(self) -> None:
        self._window_moves: list[dict[str, Any]] = []
        self._window_start_now = False
        self._run_vars: dict[str, Any] = {}
        self._is_paused = False
        self.notifications: list[Any] = []

    async def _dispatch_notifications_if_needed(self, _run_id: str, notification: Any) -> None:
        self.notifications.append(notification)


@dataclass
class _Harness:
    api: _FakeApi
    wf: _FakeWorkflow
    flow_input: FlowInput
    waits: WindowWaits
    pending: dict[str, WindowWait] = field(default_factory=dict)
    prepared: int = 0

    async def before_settle(self) -> None:
        self.prepared += 1

    async def settle(self) -> list[tuple[WindowWait, str]]:
        await self.waits.apply_signals(self.pending)
        return await self.waits.settle_due(self.pending, self.before_settle)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    def build(window: dict[str, Any] | None, *, takes: timedelta = timedelta(0), **inputs: Any):
        api = _FakeApi(activity_takes=takes)
        monkeypatch.setattr(wait_window_step, "workflow", api)
        monkeypatch.setattr(engine_module, "workflow", api)
        wf = _FakeWorkflow()
        flow_input = _wait_flow(window, **inputs)
        return _Harness(api, wf, flow_input, WindowWaits(wf, flow_input))  # type: ignore[arg-type]

    return build


_W = _fixed_window(_at(hours=2), _at(hours=4))


async def test_a_window_ahead_parks_the_wait_and_records_it(harness):
    h = harness(_W)

    outcome = await h.waits.begin(h.pending, _step(message="CHG-1"), None)

    assert outcome is None
    assert list(h.pending) == ["sr-wait"]
    # The record is what the API moves and settles, and what the UI shows.
    assert h.api.records["sr-wait"]["window"] == _W
    recorded = next(args for name, args in h.api.calls if name == "record_window_wait")
    assert (recorded.input_name, recorded.message) == ("mw", "CHG-1")
    announced = h.api.events(milestone="window_wait")
    assert announced == [
        {
            "milestone": "window_wait",
            "window": _W,
            "input": "mw",
            "message": "CHG-1",
            "moved": False,
        }
    ]
    assert h.waits.next_wake(h.pending) == timedelta(hours=2)
    assert h.waits.is_due(h.pending) is False


async def test_a_window_that_is_open_or_over_is_decided_at_once(harness):
    open_now = harness(_fixed_window(_at(hours=-1), _at(hours=1)))
    assert await open_now.waits.begin(open_now.pending, _step(), None) == "success"
    assert open_now.pending == {}
    assert "record_window_wait" not in open_now.api.names()

    over = harness(_fixed_window(_at(hours=-3), _at(hours=-1)))
    assert await over.waits.begin(over.pending, _step(), None) == "failure"
    failed = [args for name, args in over.api.calls if name == "update_step_status"][-1]
    assert (failed[1], failed[2]) == (StepStatus.FAILED.value, WINDOW_MISSED_ERROR)

    none = harness(None)
    assert await none.waits.begin(none.pending, _step(), None) == "failure"
    failed = [args for name, args in none.api.calls if name == "update_step_status"][-1]
    assert "left empty" in failed[2]


async def test_the_wait_ends_when_its_window_opens(harness):
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)

    assert await h.settle() == []  # not due: nothing is settled, no status change
    assert h.prepared == 0

    h.api.clock = _at(hours=2)
    assert h.waits.is_due(h.pending) is True
    finished = await h.settle()

    assert [(wait.step["step_id"], outcome) for wait, outcome in finished] == [("wait", "success")]
    assert h.pending == {}
    # The run is put back to RUNNING before the wait is settled, not after.
    assert h.prepared == 1
    assert h.api.names().index("settle_window_wait") > 0


async def test_a_signalled_move_takes_effect_and_replaces_the_run_input(harness):
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)
    later = _fixed_window(_at(days=1), _at(days=1, hours=2))
    h.api.records["sr-wait"]["window"] = later  # what the API records before it signals
    h.wf._window_moves.append({"input": "mw", "window": later})
    assert h.waits.has_signal() is True

    h.api.clock = _at(hours=2)  # the original start passes
    assert await h.settle() == []

    assert h.waits.has_signal() is False
    assert h.pending["sr-wait"].window == parse_time_window(later)
    # Later steps, and a later wait on the same input, read the moved window.
    assert h.flow_input.resolved_inputs["mw"] == later
    assert len(h.api.events(moved=True)) == 1
    assert "settle_window_wait" not in h.api.names()

    h.api.clock = _at(days=1)
    assert [outcome for _wait, outcome in await h.settle()] == ["success"]


async def test_a_move_the_api_accepted_wins_even_when_its_signal_is_late(harness):
    """The window opens for the workflow just as someone postpones it. The API
    recorded the move; the signal has not arrived. Settling finds the recorded
    window and the wait goes on: an accepted move is never dropped."""
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)
    later = _fixed_window(_at(days=1), _at(days=1, hours=2))
    h.api.records["sr-wait"]["window"] = later

    h.api.clock = _at(hours=2)
    assert await h.settle() == []

    assert h.pending["sr-wait"].window == parse_time_window(later)
    assert h.flow_input.resolved_inputs["mw"] == later
    assert len(h.api.events(moved=True)) == 1
    assert h.waits.is_due(h.pending) is False

    h.api.clock = _at(days=1, minutes=1)
    assert [outcome for _wait, outcome in await h.settle()] == ["success"]


async def test_a_move_only_reaches_waits_on_its_input(harness):
    h = harness(_W, mw2=_W)
    await h.waits.begin(h.pending, _step(), None)
    second = {**_step(window_input="mw2"), "step_id": "wait2", "step_run_id": "sr-wait2"}
    await h.waits.begin(h.pending, second, None)
    later = _fixed_window(_at(days=1), _at(days=1, hours=2))

    h.wf._window_moves.append({"input": "mw2", "window": later})
    await h.waits.apply_signals(h.pending)

    assert h.pending["sr-wait"].window == parse_time_window(_W)
    assert h.pending["sr-wait2"].window == parse_time_window(later)


async def test_start_now_ends_the_wait_before_its_window(harness):
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)
    h.api.records["sr-wait"]["start_now"] = True  # recorded by the API
    h.wf._window_start_now = True

    finished = await h.settle()

    assert [outcome for _wait, outcome in finished] == ["success"]
    done = h.api.events(started_early=True)
    assert len(done) == 1


async def test_a_window_that_ends_before_the_wait_is_settled_is_missed(harness):
    """The API was unreachable while the window was open (the strict calls are
    retried all that time): the wait is missed, the work does not start late."""
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)
    h.api.clock = _at(hours=2)

    def api_comes_back_after_the_window(name: str, _args: Any) -> None:
        if name == "settle_window_wait":
            h.api.clock = _at(hours=5)

    h.api.on_activity = api_comes_back_after_the_window
    finished = await h.settle()

    assert [outcome for _wait, outcome in finished] == ["failure"]
    assert h.api.events(error=WINDOW_MISSED_ERROR)


async def test_a_templated_message_is_rendered_once_and_shown_everywhere(harness):
    h = harness(_W, change_ticket="CHG-0042")
    await h.waits.begin(h.pending, _step(message="Change {{ inputs.change_ticket }}"), None)
    h.api.clock = _at(hours=2)
    await h.settle()

    assert h.api.names().count("render_wait_window_message") == 1
    assert h.api.events(milestone="window_wait")[0]["message"] == "Change CHG-0042"
    recorded = next(args for name, args in h.api.calls if name == "record_window_wait")
    assert recorded.message == "Change CHG-0042"
    assert h.api.events(started_early=False)[0]["message"] == "Change CHG-0042"


async def test_a_plain_message_needs_no_render_activity(harness):
    h = harness(_W)
    await h.waits.begin(h.pending, _step(message="Change CHG-1"), None)

    assert "render_wait_window_message" not in h.api.names()


async def test_pending_waits_are_cancelled_when_the_run_ends(harness):
    h = harness(_W)
    await h.waits.begin(h.pending, _step(), None)

    await h.waits.cancel_all(h.pending, "Run reached terminal node")

    assert h.pending == {}
    cancelled = [args for name, args in h.api.calls if name == "update_step_status"][-1]
    assert cancelled[1] == StepStatus.CANCELLED.value


# ============================================================
# The engine around parked waits (no server)
# ============================================================


class _Runtime:
    """The two things the engine asks the graph runtime when a wait ends."""

    def get_trigger_limit(self, _node_id: str) -> int:
        return 1

    def parallel_loop_frame(self, _token: Any) -> None:
        return None

    def get_next_nodes_with_tokens(self, node_id: str, outcome: str, token: Any):
        return [(f"{node_id}:{outcome}", token)]


def _engine(h: _Harness) -> tuple[GraphExecutionEngine, GraphExecutionState]:
    engine = GraphExecutionEngine(wf=h.wf, runtime=_Runtime(), flow_input=h.flow_input)  # type: ignore[arg-type]
    state = GraphExecutionState()
    return engine, state


async def _reconcile(engine: GraphExecutionEngine, state: GraphExecutionState) -> None:
    only_windows = (
        bool(state.pending_window_waits)
        and not state.pending_approval_branches
        and not state.has_ready_nodes()
        and not state.pending_parallel
    )
    await engine._reconcile_waiting_window_status(only_windows)


async def test_the_run_waits_only_while_the_window_is_all_that_is_left(harness):
    h = harness(_W)
    engine, state = _engine(h)
    token = Token.create("fork", "wait")
    await engine._windows.begin(state.pending_window_waits, _step(), token)

    # Another branch still has work: the run stays RUNNING and keeps its slot.
    state.enqueue("other-branch", None)
    await _reconcile(engine, state)
    assert h.api.run_statuses == []

    state.dequeue()
    await _reconcile(engine, state)
    await _reconcile(engine, state)  # reported once, however often it is checked
    assert h.api.run_statuses == [RunStatus.WAITING_WINDOW.value]
    assert state.has_pending_work() and not state.is_idle()

    # The window opens: RUNNING is recorded before the wait is settled, and
    # the node's successor is queued with the branch's token.
    h.api.clock = _at(hours=2)
    assert engine._window_waits_need_attention(state) is True
    await engine._process_window_waits(state)

    assert h.api.run_statuses == [RunStatus.WAITING_WINDOW.value, RunStatus.RUNNING.value]
    names = h.api.names()
    assert names.index("settle_window_wait") > len(names) - 1 - names[::-1].index(
        "set_run_status_strict"
    )
    assert state.dequeue() == ("wait:success", token)
    assert state.pending_window_waits == {}
    assert state.trigger_outcomes


async def test_a_paused_run_keeps_its_own_status(harness):
    h = harness(_W)
    engine, state = _engine(h)
    await engine._windows.begin(state.pending_window_waits, _step(), None)
    h.wf._is_paused = True

    await _reconcile(engine, state)

    assert h.api.run_statuses == []


async def test_a_signal_with_no_wait_to_act_on_is_dropped(harness):
    h = harness(_W)
    engine, state = _engine(h)
    h.wf._window_moves.append({"input": "mw", "window": _W})
    h.wf._window_start_now = True

    assert engine._window_waits_need_attention(state) is False
    await engine._process_window_waits(state)

    assert h.wf._window_moves == [] and h.wf._window_start_now is False


def test_the_park_wakes_for_the_earliest_of_window_and_approval(harness):
    h = harness(_W)
    engine, state = _engine(h)
    state.pending_window_waits["sr"] = WindowWait(
        step=_step(), token=None, window=parse_time_window(_W), input_name="mw"
    )

    assert engine._next_park_timeout(state) == timedelta(hours=2)

    state.pending_approval_branches["a1"] = ({"step_id": "gate"}, None, 600)
    state.approval_deadlines["a1"] = _at(minutes=10)
    assert engine._next_park_timeout(state) == timedelta(minutes=10)


# ============================================================
# End to end (time-skipping test server)
# ============================================================


@dataclass
class _WindowPlatform:
    """The window activities of the worker, answered the way the API would.

    Everything else goes to the shared fake platform. The record of each
    waiting step run is kept here; a test plays the API's side of "move" and
    "start now" by changing it (and then signals the workflow, as the API
    does), and reads the run statuses the workflow reported.
    """

    base: _FakePlatform
    env: WorkflowEnvironment
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    run_statuses: list[str] = field(default_factory=list)
    settled: list[str] = field(default_factory=list)

    @activity.defn(name="set_run_status_strict")
    async def set_status(self, run_id: str, status: str) -> UpdateRunStatusOutput:
        self.run_statuses.append(status)
        return UpdateRunStatusOutput(success=True)

    @activity.defn(name="record_window_wait")
    async def record(self, wait_input: RecordWindowWaitInput) -> bool:
        self.records[wait_input.step_run_id] = {
            "window": dict(wait_input.window),
            "start_now": False,
        }
        return True

    @activity.defn(name="settle_window_wait")
    async def settle(self, settle_input: SettleWindowWaitInput) -> SettleWindowWaitOutput:
        record = self.records.get(settle_input.step_run_id)
        if record is None:
            return SettleWindowWaitOutput(settled=True, outcome="cancelled")
        if record["start_now"]:
            outcome = "early"
        elif record["window"] != settle_input.window:
            return SettleWindowWaitOutput(settled=False, window=dict(record["window"]))
        else:
            now = await self.env.get_current_time()
            over = now >= parse_time_window(record["window"]).end
            outcome = "missed" if over else "open"
        del self.records[settle_input.step_run_id]
        self.settled.append(outcome)
        return SettleWindowWaitOutput(settled=True, outcome=outcome)

    def activities(self) -> list[Any]:
        return [*self.base.activities(), self.set_status, self.record, self.settle]

    async def waiting(self, count: int = 1) -> None:
        """Return once ``count`` waits are recorded (polled, no time skipped)."""
        import asyncio

        for _ in range(300):
            if len(self.records) >= count:
                return
            await asyncio.sleep(0.1)
        raise AssertionError("the wait was never recorded")


@pytest.fixture
def windows(platform: _FakePlatform, env: WorkflowEnvironment) -> _WindowPlatform:
    return _WindowPlatform(platform, env)


def _milestones(platform: _FakePlatform, **match: Any) -> list[dict[str, Any]]:
    found = []
    for name, args in platform.calls:
        if name != "emit_run_event" or not isinstance(args[6], dict):
            continue
        if all(args[6].get(key) == value for key, value in match.items()):
            found.append(args[6])
    return found


async def test_run_waits_for_the_window_then_continues(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(_window(timedelta(hours=6))))
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    # Nothing else to do while it waits: WAITING_WINDOW, then RUNNING before
    # the wait is settled.
    assert windows.run_statuses == [RunStatus.WAITING_WINDOW.value, RunStatus.RUNNING.value]
    assert windows.settled == ["open"]
    assert len(_milestones(platform, milestone="window_wait")) == 1
    assert len(await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)) >= 1
    await _replay(handle)


async def test_window_already_open_continues_without_waiting(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(_window(timedelta(hours=-1))))
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    assert windows.run_statuses == []
    assert windows.records == {} and windows.settled == []


async def test_missed_window_fails_the_step(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    window = _window(timedelta(hours=-3), timedelta(hours=1))
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(window))
        result = await handle.result()

    assert result["terminal_node"] == "missed"
    failed = platform.step_statuses()[-1]
    assert failed[1] == StepStatus.FAILED.value
    assert failed[2] == WINDOW_MISSED_ERROR
    assert windows.run_statuses == []


async def test_start_now_ends_the_wait_early(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(_window(timedelta(days=3))))
        await windows.waiting()
        await _wait_for_timer(handle)
        # The API records "start now" on the wait, then signals.
        windows.records["sr-wait"]["start_now"] = True
        await handle.signal(FlowExecutionWorkflow.window_start_now)
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    assert windows.settled == ["early"]
    assert len(_milestones(platform, started_early=True)) == 1
    await _replay(handle)


async def test_moved_window_restarts_the_wait(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(_window(timedelta(days=3))))
        await windows.waiting()
        await _wait_for_timer(handle)
        moved = _window(timedelta(hours=1))
        windows.records["sr-wait"]["window"] = moved
        await handle.signal(FlowExecutionWorkflow.window_update, {"input": "mw", "window": moved})
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    assert len(_milestones(platform, moved=True)) == 1
    done = _milestones(platform, started_early=False)
    assert done[0]["window"]["start"] == moved["start"]
    await _replay(handle)


async def test_a_move_recorded_without_its_signal_still_takes_effect(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    """The move reaches the workflow through settling alone: the window opens,
    the settle finds the later window recorded, and the run waits for that."""
    task_queue = f"tq-{uuid.uuid4()}"
    first = _window(timedelta(hours=1))
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, _wait_flow(first))
        await windows.waiting()
        later = _window(timedelta(hours=30))
        windows.records["sr-wait"]["window"] = later
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    assert len(_milestones(platform, moved=True)) == 1
    assert _milestones(platform, started_early=False)[0]["window"]["start"] == later["start"]
    # Back to waiting after the settle that found the move.
    assert windows.run_statuses == [
        RunStatus.WAITING_WINDOW.value,
        RunStatus.RUNNING.value,
        RunStatus.WAITING_WINDOW.value,
        RunStatus.RUNNING.value,
    ]
    await _replay(handle)


def _fork_flow(window: dict[str, Any], sleep_seconds: int) -> FlowInput:
    """A fork: one branch waits for the window, the other sleeps; both join."""
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Window in a branch",
        target_devices_by_role={},
        params={},
        resolved_inputs={"mw": window},
        graph={
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "fork", "type": "fork"},
                _wait_node(),
                {
                    "id": "nap",
                    "type": "step",
                    "name": "Nap",
                    "handler": "general.sleep",
                    "config": {"duration_seconds": sleep_seconds},
                },
                {
                    "id": "after",
                    "type": "step",
                    "name": "After",
                    "handler": "general.sleep",
                    "config": {"duration_seconds": 7},
                },
                {"id": "join", "type": "join", "join_mode": "all"},
                {"id": "end", "type": "terminal", "terminal_status": "success"},
                {"id": "end_fail", "type": "terminal", "terminal_status": "failure"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork"},
                {"source": "fork", "source_outcome": "fork", "target": "wait"},
                {"source": "fork", "source_outcome": "fork", "target": "nap"},
                {"source": "nap", "source_outcome": "success", "target": "after"},
                {"source": "after", "source_outcome": "success", "target": "join"},
                {"source": "wait", "source_outcome": "success", "target": "join"},
                {"source": "wait", "source_outcome": "failure", "target": "end_fail"},
                {"source": "join", "source_outcome": "joined", "target": "end"},
            ],
            "start_node_id": "start",
        },
    )


async def test_a_wait_in_one_branch_does_not_hold_the_other(
    env: WorkflowEnvironment, platform: _FakePlatform, windows: _WindowPlatform
) -> None:
    """The other branch runs to its end, step after step, while the wait is
    parked; the run only reports WAITING_WINDOW once that branch is done."""
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _fork_flow(_window(timedelta(hours=6)), sleep_seconds=47)
    async with _worker(env.client, task_queue, windows):  # type: ignore[arg-type]
        handle = await _start(env.client, task_queue, flow_input)
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    names = platform.names()
    # Both steps of the other branch finished before the window was settled.
    assert names.count("finish_sleep_step") == 2
    finished = [args[0] for name, args in platform.calls if name == "finish_sleep_step"]
    assert finished == ["nap", "after"]
    assert windows.settled == ["open"]
    # WAITING_WINDOW only after the other branch had nothing left to do.
    assert windows.run_statuses == [RunStatus.WAITING_WINDOW.value, RunStatus.RUNNING.value]
    await _replay(handle)


class _DeadEndRuntime(_Runtime):
    """A wait node with no edge for any outcome."""

    def get_next_nodes_with_tokens(self, node_id: str, outcome: str, token: Any):
        return []


@pytest.mark.parametrize(("outcome", "noted"), [("failure", "wait"), ("success", None)])
async def test_a_wait_that_fails_with_no_edge_is_the_step_the_run_failed_at(
    harness, outcome, noted
):
    """A missed or cancelled window with no failure edge names the wait as the
    failed step; a window that opened with no edge names nothing."""
    h = harness(_W)
    engine = GraphExecutionEngine(wf=h.wf, runtime=_DeadEndRuntime(), flow_input=h.flow_input)  # type: ignore[arg-type]
    state = GraphExecutionState()
    wait = SimpleNamespace(step={"step_id": "wait"}, token=None)
    state.pending_window_waits["sr-1"] = wait

    async def no_signals(_pending: Any) -> None:
        return None

    async def settle_due(_pending: Any, _before: Any) -> list[tuple[Any, str]]:
        return [(wait, outcome)]

    engine._windows.apply_signals = no_signals  # type: ignore[method-assign]
    engine._windows.settle_due = settle_due  # type: ignore[method-assign]

    await engine._process_window_waits(state)

    assert state.unrouted_failure_step_id == noted
