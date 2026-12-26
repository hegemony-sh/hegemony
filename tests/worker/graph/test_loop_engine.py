# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Engine-level tests for loop head/end handling, driving the real handlers
with Temporal activities mocked. Focuses on the max_iterations boundary
(count == max_iterations must exit 'done', not spuriously fail)."""

from types import SimpleNamespace

import pytest

import apps.worker.graph_engine.engine as engine_mod
from apps.worker.flow_activities import CreateStepRunOutput, LoopEvalOutput
from apps.worker.flow_graph_runtime import (
    OUTCOME_DONE,
    OUTCOME_ITERATE,
    OUTCOME_MAX_ITERATIONS,
    GraphRuntime,
)
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine.engine import GraphExecutionEngine
from apps.worker.graph_engine.state import GraphExecutionState


class _FakeWorkflow:
    """Minimal stand-in for temporalio.workflow used by the engine handlers."""

    def __init__(self, activity_results):
        self._results = activity_results
        self._run_vars: dict = {}
        self.sleeps: list[float] = []
        self.activity_calls: list[tuple[str, tuple, dict]] = []
        self.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )

    def now(self):
        from datetime import UTC, datetime

        return datetime(2026, 7, 27, 12, 0, 0, tzinfo=UTC)

    def cancellation_reason(self) -> str | None:
        return None

    async def sleep(self, duration):
        self.sleeps.append(duration)

    async def execute_activity(self, activity_fn, *args, **kwargs):
        name = getattr(activity_fn, "__name__", str(activity_fn))
        self.activity_calls.append((name, args, kwargs))
        result = self._results.get(name)
        return result(args, kwargs) if callable(result) else result

    async def _stop_monitors(self, run_id):
        """No-op stand-in for FlowExecutionWorkflow._stop_monitors."""

    async def _dispatch_notifications_if_needed(self, run_id, notification):
        """No-op stand-in for FlowExecutionWorkflow notification dispatch."""


def _count_loop_runtime(
    count: int, max_iterations: int, iteration_delay_sec: int | None = None
) -> GraphRuntime:
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "loop",
                "type": "loop",
                "name": "L",
                "loop_mode": "count",
                "count": count,
                "max_iterations": max_iterations,
                **(
                    {"iteration_delay_sec": iteration_delay_sec}
                    if iteration_delay_sec is not None
                    else {}
                ),
            },
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
            {"id": "e4", "source": "loop", "source_outcome": "done", "target": "end"},
            # Wired so a capped exit routes normally; the UNWIRED-max case
            # (which fails the run) is covered in test_control_flow_error_paths.
            {"id": "e5", "source": "loop", "source_outcome": "max_iterations", "target": "end"},
        ],
    }
    return GraphRuntime.compile(graph)


def _make_engine(runtime, activity_results, wf=None):
    """Build an engine; pass the fake returned by patched_workflow so the
    module-level `workflow` the handlers call and `engine.wf` are the SAME
    object (state read off self.wf must be visible to the assertions)."""
    flow_input = FlowInput(
        run_id="run-1",
        flow_name="flow",
        target_devices_by_role={},
        params={},
        graph={},
    )
    wf = wf or _FakeWorkflow(activity_results)
    engine = GraphExecutionEngine(wf=wf, runtime=runtime, flow_input=flow_input)  # type: ignore[arg-type]
    return engine


def _node(runtime: GraphRuntime, node_id: str) -> dict:
    """get_node narrowed: the test graphs always contain the requested id."""
    node = runtime.get_node(node_id)
    assert node is not None
    return node


async def _loop_head(engine, state, runtime, node_id, token):
    """_handle_loop_head narrowed to its (outcome, token) tuple: none of the
    driven graphs hit the fatal-failure dict path."""
    result = await engine._handle_loop_head(state, _node(runtime, node_id), node_id, token)
    assert isinstance(result, tuple)
    return result


@pytest.fixture
def patched_workflow(monkeypatch):
    def install(activity_results):
        fake = _FakeWorkflow(activity_results)
        monkeypatch.setattr(engine_mod, "workflow", fake)
        return fake

    return install


async def _drive_loop(engine, runtime, max_passes=20):
    """Drive head/loop_end cycles (graph node ids "loop"/"le") until a
    non-iterate outcome; return (iterations, final_outcome)."""
    state = GraphExecutionState()
    token = None
    iterations = 0
    final_outcome = None
    for _ in range(max_passes):
        outcome, token = await _loop_head(engine, state, runtime, "loop", token)
        if outcome == OUTCOME_ITERATE:
            iterations += 1
            # Simulate the body reaching loop_end: it bumps the loop index.
            await engine._handle_loop_end(state, _node(runtime, "le"), "le", token)
            # loop_end enqueues the head; drain the queue for this harness.
            state.ready_queue.clear()
        else:
            final_outcome = outcome
            break
    return iterations, final_outcome


async def _drive_count_loop(count, max_iterations, patched_workflow):
    """Drive a full count loop through the real handlers; return (iterations, final_outcome)."""
    runtime = _count_loop_runtime(count, max_iterations)
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)
    return await _drive_loop(engine, runtime, max_passes=count + max_iterations + 10)


@pytest.mark.asyncio
class TestLoopMaxIterationsBoundary:
    async def test_count_equal_to_max_iterations_exits_done(self, patched_workflow):
        # Regression: count == max_iterations must run all iterations and exit
        # 'done', not be capped/failed at the boundary.
        iterations, outcome = await _drive_count_loop(5, 5, patched_workflow)
        assert iterations == 5
        assert outcome == OUTCOME_DONE

    async def test_count_below_max_runs_count(self, patched_workflow):
        iterations, outcome = await _drive_count_loop(3, 100, patched_workflow)
        assert iterations == 3
        assert outcome == OUTCOME_DONE

    async def test_count_above_max_caps_at_max(self, patched_workflow):
        # count wants 10 but max_iterations is 4 -> exits via max_iterations.
        iterations, outcome = await _drive_count_loop(10, 4, patched_workflow)
        assert iterations == 4
        assert outcome == OUTCOME_MAX_ITERATIONS


@pytest.mark.asyncio
async def test_while_condition_sees_current_index(patched_workflow, monkeypatch):
    # The while condition must observe loop.index for the iteration it decides.
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "loop",
                "type": "loop",
                "name": "L",
                "loop_mode": "while",
                "condition": "loop.index < 3",
                "max_iterations": 100,
            },
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
            {"id": "e4", "source": "loop", "source_outcome": "done", "target": "end"},
        ],
    }
    runtime = GraphRuntime.compile(graph)

    # evaluate_loop returns condition based on the staged frame index.
    def eval_loop(args, kwargs):
        loop_input = args[0]
        frames = loop_input.loop_frames or []
        idx = frames[-1]["index"] if frames else -1
        return LoopEvalOutput(ok=True, value=(idx < 3))

    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
        "evaluate_loop": eval_loop,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    iterations, _final = await _drive_loop(engine, runtime)
    # index 0,1,2 -> iterate (3 times); index 3 -> done.
    assert iterations == 3


@pytest.mark.asyncio
async def test_count_mode_defaults_max_iterations_to_count(patched_workflow):
    # Regression: a count loop with no explicit max_iterations must complete its
    # full count (mode-aware default), not silently truncate at the flat 100.
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {"id": "loop", "type": "loop", "name": "L", "loop_mode": "count", "count": 150},
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
            {"id": "e4", "source": "loop", "source_outcome": "done", "target": "end"},
        ],
    }
    runtime = GraphRuntime.compile(graph)
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    iterations, final_outcome = await _drive_loop(engine, runtime, max_passes=200)
    assert iterations == 150
    assert final_outcome == OUTCOME_DONE


@pytest.mark.asyncio
async def test_loop_end_fatal_error_returns_failure_dict(patched_workflow):
    # Regression: loop_end fatal paths must RETURN the failure dict so the
    # dispatcher terminates the run (previously swallowed -> run kept going and
    # could overwrite FAILED with SUCCESS).
    runtime = _count_loop_runtime(2, 10)
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
        "update_run_status": SimpleNamespace(notification=None),
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    # No active loop state for the head -> loop_end must fail the run.
    result = await engine._handle_loop_end(state, _node(runtime, "le"), "le", None)
    assert isinstance(result, dict)
    assert result.get("success") is False


@pytest.mark.asyncio
async def test_any_join_fires_once_and_absorbs_late_arrivals(patched_workflow):
    # Regression: an any-mode join must fire exactly once; late branch arrivals
    # are absorbed instead of re-routing successors (which duplicated all
    # downstream work once per remaining branch).
    from apps.worker.flow_graph_runtime import Token

    graph = {
        "nodes": [
            {"id": "fork", "type": "fork", "name": "F"},
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "s2", "type": "step", "name": "B", "handler": "x.y"},
            {
                "id": "join",
                "type": "join",
                "name": "J",
                "join_mode": "any",
                "cancel_policy": "wait",
            },
            {"id": "after", "type": "step", "name": "C", "handler": "x.y"},
        ],
        "edges": [
            {"id": "e1", "source": "fork", "source_outcome": "fork", "target": "s1"},
            {"id": "e2", "source": "fork", "source_outcome": "fork", "target": "s2"},
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "join"},
            {"id": "e4", "source": "s2", "source_outcome": "success", "target": "join"},
            {"id": "e5", "source": "join", "source_outcome": "joined", "target": "after"},
        ],
    }
    runtime = GraphRuntime.compile(graph)
    results = {
        "emit_run_event": True,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()

    def make_completed_token():
        tok = Token.create("fork", "join")
        tok.result = {"outcome": "success"}
        from apps.worker.flow_graph_runtime import TokenState

        tok.state = TokenState.COMPLETED
        return tok

    # First arrival: any-mode join fires and routes its successor.
    await engine._handle_join_node(state, _node(runtime, "join"), "join", make_completed_token())
    assert "join" in state.fired_joins
    first_routes = len(state.ready_queue)
    assert first_routes == 1

    # Late second arrival: absorbed, no re-fire, no extra routing.
    await engine._handle_join_node(state, _node(runtime, "join"), "join", make_completed_token())
    assert len(state.ready_queue) == first_routes


# ============================================================
# Break (body -> outside edge) finalization
# ============================================================


def _recording_results(step_run_ids=("sr-loop",)):
    """Activity results with distinct step_run ids and recorded status updates."""
    ids = list(step_run_ids)
    updates: list = []

    def create(args, kwargs):
        return CreateStepRunOutput(step_run_id=ids.pop(0), sequence=0)

    def update(args, kwargs):
        updates.append(kwargs.get("args") or list(args))
        return True

    results = {
        "create_step_run": create,
        "update_step_status": update,
        "emit_run_event": True,
    }
    return results, updates


def _break_updates(updates):
    """Filter recorded update_step_status calls down to break finalizations."""
    out = []
    for args in updates:
        result_json = args[3] if len(args) > 3 else None
        if isinstance(result_json, dict):
            output = result_json.get("output") or {}
            if output.get("exit_reason") == "break":
                out.append(args)
    return out


@pytest.mark.asyncio
async def test_break_finalizes_loop_and_pops_frame(patched_workflow):
    runtime = _count_loop_runtime(3, 10)
    results, updates = _recording_results()
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    outcome, token = await _loop_head(engine, state, runtime, "loop", None)
    assert outcome == OUTCOME_ITERATE
    assert token is not None and token.loop_frames

    # The body routed the token to the terminal 'end' (outside the body).
    failure = await engine._finalize_broken_loops(state, "end", token)
    assert failure is None
    assert token.loop_frames == []
    assert "loop" not in state.loop_states

    breaks = _break_updates(updates)
    assert len(breaks) == 1
    step_run_id, status, _error, result_json = breaks[0][:4]
    assert step_run_id == "sr-loop"
    assert status == "SUCCESS"
    assert result_json["output"]["iterations"] == 0
    assert "break" in result_json["summary"]


@pytest.mark.asyncio
async def test_no_break_while_inside_body(patched_workflow):
    runtime = _count_loop_runtime(3, 10)
    results, updates = _recording_results()
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    outcome, token = await _loop_head(engine, state, runtime, "loop", None)
    assert outcome == OUTCOME_ITERATE

    # Dequeued at a body node (s1) and back at the head: not a break.
    assert await engine._finalize_broken_loops(state, "s1", token) is None
    assert await engine._finalize_broken_loops(state, "loop", token) is None
    assert token.loop_frames
    assert "loop" in state.loop_states
    assert _break_updates(updates) == []


@pytest.mark.asyncio
async def test_break_out_of_nested_loops_finalizes_innermost_first(patched_workflow):
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {"id": "outer", "type": "loop", "name": "O", "loop_mode": "count", "count": 3},
            {"id": "inner", "type": "loop", "name": "I", "loop_mode": "count", "count": 3},
            {"id": "b", "type": "step", "name": "B", "handler": "x.y"},
            {"id": "ie", "type": "loop_end", "name": "IE", "loop_ref": "inner"},
            {"id": "oe", "type": "loop_end", "name": "OE", "loop_ref": "outer"},
            {"id": "done", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "outer"},
            {"id": "e2", "source": "outer", "source_outcome": "iterate", "target": "inner"},
            {"id": "e3", "source": "inner", "source_outcome": "iterate", "target": "b"},
            {"id": "e4", "source": "b", "source_outcome": "success", "target": "ie"},
            {"id": "e5", "source": "inner", "source_outcome": "done", "target": "oe"},
            {"id": "e6", "source": "outer", "source_outcome": "done", "target": "done"},
        ],
    }
    runtime = GraphRuntime.compile(graph)
    results, updates = _recording_results(step_run_ids=("sr-outer", "sr-inner"))
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    outcome, token = await _loop_head(engine, state, runtime, "outer", None)
    assert outcome == OUTCOME_ITERATE
    outcome, token = await _loop_head(engine, state, runtime, "inner", token)
    assert outcome == OUTCOME_ITERATE
    assert len(token.loop_frames) == 2

    # A break edge from the inner body straight to the terminal exits both.
    failure = await engine._finalize_broken_loops(state, "done", token)
    assert failure is None
    assert token.loop_frames == []
    assert "outer" not in state.loop_states
    assert "inner" not in state.loop_states

    breaks = _break_updates(updates)
    assert [args[0] for args in breaks] == ["sr-inner", "sr-outer"]


@pytest.mark.asyncio
async def test_break_with_inflight_body_work_fails_run(patched_workflow):
    # Defense in depth: validation forbids breaks out of fork-containing
    # bodies, but if body work is somehow still in flight when a token breaks
    # out, the engine must fail the run instead of silently finalizing.
    runtime = _count_loop_runtime(3, 10)
    results, updates = _recording_results()
    results["update_run_status"] = SimpleNamespace(notification=None)
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    outcome, token = await _loop_head(engine, state, runtime, "loop", None)
    assert outcome == OUTCOME_ITERATE

    # Simulate a sibling branch still queued inside the body.
    state.enqueue("s1", None)
    result = await engine._finalize_broken_loops(state, "end", token)
    assert isinstance(result, dict)
    assert result.get("success") is False
    assert _break_updates(updates) == []


@pytest.mark.asyncio
async def test_iteration_delay_sleeps_between_iterations_only(patched_workflow):
    """iteration_delay_sec fires a durable sleep before iterations 2+ — never
    ahead of the first pass, never on the exit decision."""
    runtime = _count_loop_runtime(3, 100, iteration_delay_sec=5)
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    iterations, _final = await _drive_loop(engine, runtime)
    assert iterations == 3
    assert fake.sleeps == [5.0, 5.0]

    # The wait is surfaced on the loop's StepRun for the run-view countdown.
    # Filter on the structured payload (args=[step_run_id, status, error,
    # result_json]), not on repr formatting.
    waiting_updates = [
        call_args
        for name, _args, kwargs in fake.activity_calls
        if name == "update_step_status"
        for call_args in [kwargs.get("args") or []]
        if len(call_args) > 3
        and isinstance(call_args[3], dict)
        and "waiting_until" in (call_args[3].get("output") or {})
    ]
    assert len(waiting_updates) == 2
    payload = waiting_updates[0][3]
    assert payload["output"]["waiting_until"] == "2026-07-27T12:00:05+00:00"
    assert payload["output"]["iteration_delay_sec"] == 5.0

    # A run event announces each wait too — SSE listeners refresh on events,
    # so the countdown reaches the run view at the start of the wait. The
    # event's data dict (args[6]) carries waiting_until/delay_sec.
    waiting_events = [
        call_args
        for name, _args, kwargs in fake.activity_calls
        if name == "emit_run_event"
        for call_args in [kwargs.get("args") or []]
        if len(call_args) > 6 and isinstance(call_args[6], dict) and "waiting_until" in call_args[6]
    ]
    assert len(waiting_events) == 2
    assert waiting_events[0][6]["delay_sec"] == 5.0


@pytest.mark.asyncio
async def test_no_delay_configured_never_sleeps(patched_workflow):
    runtime = _count_loop_runtime(2, 100)
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
    }
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    token = None
    for _ in range(20):
        outcome, token = await _loop_head(engine, state, runtime, "loop", token)
        if outcome != OUTCOME_ITERATE:
            break
        await engine._handle_loop_end(state, _node(runtime, "le"), "le", token)
        state.ready_queue.clear()

    assert fake.sleeps == []


def test_iteration_name_suffixes_loop_frames():
    from apps.worker.graph_engine.engine import _iteration_name
    from apps.worker.graph_engine.state import Token

    assert _iteration_name("Apply baseline", None) == "Apply baseline"

    token = Token.create(None, "loop")
    assert _iteration_name("Apply baseline", token) == "Apply baseline"

    token.set_loop_frame("loop", 1, "host-b")
    assert _iteration_name("Apply baseline", token) == "Apply baseline #2"

    token.set_loop_frame("inner", 0, None)
    assert _iteration_name("Apply baseline", token) == "Apply baseline #2.1"


# ============================================================
# Parallel iterations (max_parallel_iterations > 1)
# ============================================================


def _parallel_runtime(
    *,
    mode: str = "count",
    count: int = 5,
    items_expr: str | None = None,
    max_parallel_iterations: int = 3,
    max_iterations: int | None = None,
    collect: str | None = None,
    failure_policy: str | None = None,
    failure_edge: bool = False,
) -> GraphRuntime:
    """A loop whose body is a single step, configured to run iterations at once."""
    head: dict = {
        "id": "loop",
        "type": "loop",
        "name": "L",
        "loop_mode": mode,
        "max_parallel_iterations": max_parallel_iterations,
    }
    if mode == "count":
        head["count"] = count
    else:
        head["items_expr"] = items_expr or "items"
    if max_iterations is not None:
        head["max_iterations"] = max_iterations
    if collect is not None:
        head["collect"] = collect
    if failure_policy is not None:
        head["parallel_failure_policy"] = failure_policy

    edges = [
        {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
        {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
        {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
        {"id": "e4", "source": "loop", "source_outcome": "done", "target": "end"},
        {"id": "e5", "source": "loop", "source_outcome": "max_iterations", "target": "end"},
    ]
    if failure_edge:
        edges.append({"id": "e6", "source": "s1", "source_outcome": "failure", "target": "le"})
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            head,
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": edges,
    }
    return GraphRuntime.compile(graph)


def _parallel_engine(runtime, patched_workflow, *, items=None):
    results = {
        "create_step_run": CreateStepRunOutput(step_run_id="sr-loop", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
        "update_run_status": SimpleNamespace(notification=None),
    }
    if items is not None:
        results["evaluate_loop"] = lambda args, kwargs: LoopEvalOutput(ok=True, value=items)
    fake = patched_workflow(results)
    return _make_engine(runtime, results, wf=fake), fake


async def _head(engine, state, runtime, token=None):
    """One head visit; returns the raw dispatch result."""
    return await engine._handle_loop_head(state, _node(runtime, "loop"), "loop", token)


async def _retire(engine, state, runtime, token):
    """Run an iteration's token through loop_end."""
    return await engine._handle_loop_end(state, _node(runtime, "le"), "le", token)


async def _dispatch_all(engine, state, runtime, token=None, max_passes=40):
    """Drain head dispatches until the window is full or the loop is exhausted.

    Returns the iteration tokens produced by this burst.
    """
    tokens = []
    for _ in range(max_passes):
        result = await _head(engine, state, runtime, token)
        token = None  # only the first visit carries the entry token
        if isinstance(result, tuple) and result[0] == OUTCOME_ITERATE:
            tokens.append(result[1])
            continue
        return tokens, result
    raise AssertionError("dispatch did not settle")


@pytest.mark.asyncio
async def test_parallel_dispatches_up_to_the_configured_width(patched_workflow):
    runtime = _parallel_runtime(count=5, max_parallel_iterations=3)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, blocked = await _dispatch_all(engine, state, runtime)

    # Three iterations in flight, each on its own token at its own index.
    assert len(tokens) == 3
    assert [t.loop_frame_for("loop").index for t in tokens] == [0, 1, 2]
    assert len({id(t) for t in tokens}) == 3
    assert state.loop_states["loop"].in_flight == {0, 1, 2}
    # A further head visit while the window is full parks instead of dispatching.
    assert blocked is None


@pytest.mark.asyncio
async def test_parallel_tops_up_the_window_as_iterations_retire(patched_workflow):
    runtime = _parallel_runtime(count=5, max_parallel_iterations=2)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 2

    await _retire(engine, state, runtime, tokens[0])
    lp = state.loop_states["loop"]
    assert lp.in_flight == {1}
    assert lp.completed == 1
    # loop_end re-arms the dispatcher.
    assert ("loop", None) in list(state.ready_queue)

    more, _ = await _dispatch_all(engine, state, runtime)
    assert [t.loop_frame_for("loop").index for t in more] == [2]


@pytest.mark.asyncio
async def test_parallel_runs_every_iteration_and_exits_done(patched_workflow):
    runtime = _parallel_runtime(count=4, max_parallel_iterations=4)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 4
    for token in tokens:
        await _retire(engine, state, runtime, token)

    result = await _head(engine, state, runtime)
    assert isinstance(result, tuple)
    assert result[0] == OUTCOME_DONE
    # The loop's state is released so a re-entry starts fresh.
    assert "loop" not in state.loop_states


@pytest.mark.asyncio
async def test_parallel_collect_keeps_iteration_order_despite_completion_order(
    patched_workflow,
):
    runtime = _parallel_runtime(
        mode="for_each", items_expr="items", max_parallel_iterations=3, collect="loop.item"
    )
    engine, fake = _parallel_engine(runtime, patched_workflow, items=["a", "b", "c"])
    # collect echoes each iteration's item.
    fake._results["evaluate_loop"] = lambda args, kwargs: LoopEvalOutput(
        ok=True,
        value=(["a", "b", "c"] if args[0].kind == "items" else args[0].loop_frames[-1]["item"]),
    )
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert [t.loop_frame_for("loop").item for t in tokens] == ["a", "b", "c"]

    # Retire out of order: last, first, middle.
    for token in (tokens[2], tokens[0], tokens[1]):
        await _retire(engine, state, runtime, token)

    result = await _head(engine, state, runtime)
    assert isinstance(result, tuple) and result[0] == OUTCOME_DONE
    finals = [
        call_args
        for name, _args, kwargs in fake.activity_calls
        if name == "update_step_status"
        for call_args in [kwargs.get("args") or []]
        if len(call_args) > 3
        and isinstance(call_args[3], dict)
        and (call_args[3].get("output") or {}).get("exit_reason")
    ]
    assert finals[-1][3]["output"]["results"] == ["a", "b", "c"]
    assert finals[-1][3]["output"]["iterations"] == 3


@pytest.mark.asyncio
async def test_parallel_body_state_is_scoped_per_iteration(patched_workflow):
    """Concurrent iterations must not absorb each other at the same body node.

    Trigger-limit bookkeeping is first-arrival-wins per key, so two iterations
    hitting 's1' at once only both execute if their keys differ.
    """
    runtime = _parallel_runtime(count=3, max_parallel_iterations=3)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    keys = [engine._state_key("s1", t) for t in tokens]
    assert keys == ["s1@loop#0", "s1@loop#1", "s1@loop#2"]
    assert len(set(keys)) == 3

    # Nodes outside the loop body keep the bare node id.
    assert engine._state_key("end", tokens[0]) == "end"

    # Retiring an iteration releases its scoped bookkeeping.
    for key in keys:
        state.trigger_counts[key] = 1
    await _retire(engine, state, runtime, tokens[1])
    assert "s1@loop#1" not in state.trigger_counts
    assert "s1@loop#0" in state.trigger_counts


def test_sequential_loop_keeps_unscoped_state_keys(patched_workflow):
    """A loop left at the default width must key state exactly as before."""
    runtime = _count_loop_runtime(3, 10)
    results = {"create_step_run": CreateStepRunOutput(step_run_id="sr", sequence=0)}
    fake = patched_workflow(results)
    engine = _make_engine(runtime, results, wf=fake)

    from apps.worker.graph_engine.state import Token

    token = Token.create(None, "loop")
    token.set_loop_frame("loop", 2, None)
    assert engine._state_key("s1", token) == "s1"
    assert runtime.is_parallel_loop("loop") is False


@pytest.mark.asyncio
async def test_parallel_max_iterations_caps_dispatch(patched_workflow):
    runtime = _parallel_runtime(
        mode="for_each", items_expr="items", max_parallel_iterations=5, max_iterations=2
    )
    engine, _fake = _parallel_engine(runtime, patched_workflow, items=["a", "b", "c", "d"])
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 2

    for token in tokens:
        await _retire(engine, state, runtime, token)
    result = await _head(engine, state, runtime)
    assert isinstance(result, tuple)
    assert result[0] == OUTCOME_MAX_ITERATIONS


@pytest.mark.asyncio
async def test_parallel_drain_finishes_inflight_then_fails_the_run(patched_workflow):
    runtime = _parallel_runtime(count=4, max_parallel_iterations=3, failure_policy="drain")
    engine, fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 3

    # Iteration 2 fails with nowhere to route.
    noted = await engine._note_parallel_iteration_failure(state, "s1", tokens[1], "boom")
    assert noted is True
    lp = state.loop_states["loop"]
    assert lp.draining is True
    assert lp.failed_indices == [1]

    # No new iteration is dispatched while draining, but the survivors finish.
    parked = await _head(engine, state, runtime)
    assert parked is None
    await _retire(engine, state, runtime, tokens[0])
    await _retire(engine, state, runtime, tokens[2])

    result = await _head(engine, state, runtime)
    assert isinstance(result, dict)
    assert result["success"] is False
    assert "iteration 2" in result["error"]
    assert "boom" in result["error"]
    assert any(name == "update_run_status" for name, _a, _k in fake.activity_calls)
    assert "loop" not in state.loop_states


@pytest.mark.asyncio
async def test_parallel_cancel_policy_cancels_inflight_activities(patched_workflow):
    runtime = _parallel_runtime(count=4, max_parallel_iterations=3, failure_policy="cancel")
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)

    class _Handle:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    body_handle = _Handle()
    outside_handle = _Handle()
    state.track_activity("s1:sr-1", body_handle)
    state.track_activity("end_1", outside_handle)

    await engine._note_parallel_iteration_failure(state, "s1", tokens[0], "boom")

    assert body_handle.cancelled is True
    # Work outside the loop body is left alone.
    assert outside_handle.cancelled is False
    assert state.loop_states["loop"].draining is True


@pytest.mark.asyncio
async def test_parallel_continue_policy_keeps_dispatching_after_a_failure(patched_workflow):
    runtime = _parallel_runtime(count=4, max_parallel_iterations=2, failure_policy="continue")
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 2

    await engine._note_parallel_iteration_failure(state, "s1", tokens[0], "boom")
    lp = state.loop_states["loop"]
    assert lp.draining is False

    # The remaining iterations still run.
    more, _ = await _dispatch_all(engine, state, runtime)
    assert [t.loop_frame_for("loop").index for t in more] == [2]
    await _retire(engine, state, runtime, tokens[1])
    rest, _ = await _dispatch_all(engine, state, runtime)
    for token in more + rest:
        await _retire(engine, state, runtime, token)

    result = await _head(engine, state, runtime)
    assert isinstance(result, dict)
    assert result["success"] is False
    assert "1 of 4" in result["error"]


@pytest.mark.asyncio
async def test_parallel_loop_end_rejects_a_token_for_no_running_iteration(patched_workflow):
    runtime = _parallel_runtime(count=3, max_parallel_iterations=2)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    await _retire(engine, state, runtime, tokens[0])

    # The same token arriving twice names an iteration that already retired.
    result = await _retire(engine, state, runtime, tokens[0])
    assert isinstance(result, dict)
    assert result["success"] is False
    assert "does not match any running iteration" in result["error"]


@pytest.mark.asyncio
async def test_parallel_iteration_tokens_carry_an_enclosing_loops_frames(patched_workflow):
    """A parallel loop nested in a sequential one must not lose the outer frame."""
    runtime = _parallel_runtime(count=2, max_parallel_iterations=2)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    from apps.worker.graph_engine.state import Token

    entry = Token.create(None, "loop")
    entry.set_loop_frame("outer", 3, "device-x")

    tokens, _ = await _dispatch_all(engine, state, runtime, token=entry)
    for token in tokens:
        outer = token.loop_frame_for("outer")
        assert outer is not None
        assert (outer.index, outer.item) == (3, "device-x")
        # Each iteration owns its frame copy: mutating one must not leak.
        assert token.loop_frame_for("loop") is not None
    tokens[0].loop_frame_for("outer").index = 99
    assert tokens[1].loop_frame_for("outer").index == 3

    # The loop routes the original entry token onward when it exits.
    for token in tokens:
        await _retire(engine, state, runtime, token)
    outcome, out_token = await _head(engine, state, runtime)
    assert outcome == OUTCOME_DONE
    assert out_token is entry


@pytest.mark.asyncio
async def test_parallel_loop_runs_every_iteration_through_the_scheduler(monkeypatch):
    """End-to-end through engine.run(): every iteration's body step executes.

    The regression this guards is token absorption — body nodes are
    first-arrival-wins, so without iteration-scoped keys the second and third
    iterations are swallowed at 's1' and the loop finishes having run the body
    once.
    """
    import asyncio

    from apps.worker.flow_activities import StepOutput

    runtime = _parallel_runtime(count=3, max_parallel_iterations=3)
    started: list[dict] = []
    counter = iter(range(100))

    class _DoneHandle:
        """Activity handle that is already complete."""

        def __await__(self):
            async def _result():
                return StepOutput(
                    success=True,
                    summary="ok",
                    error=None,
                    metrics={},
                    evidence_count=0,
                    output={},
                )

            return _result().__await__()

    class _SchedulerWorkflow(_FakeWorkflow):
        _is_paused = False

        def start_activity(self, activity_fn, step_input, **kwargs):
            started.append({"step_id": step_input.step_id, "frames": step_input.loop_frames})
            return _DoneHandle()

        async def wait(self, tasks, return_when=None, timeout=None):
            return await asyncio.wait(
                tasks, return_when=return_when or asyncio.FIRST_COMPLETED, timeout=timeout
            )

        async def wait_condition(self, predicate, timeout=None):
            # Never fires in this graph (no approvals, never paused); the drain
            # cancels it once an activity completes.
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

    results = {
        "create_step_run": lambda a, k: CreateStepRunOutput(
            step_run_id=f"sr-{next(counter)}", sequence=0
        ),
        "update_step_status": True,
        "emit_run_event": True,
        "update_run_status": SimpleNamespace(notification=None),
    }
    fake = _SchedulerWorkflow(results)
    monkeypatch.setattr(engine_mod, "workflow", fake)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    state.enqueue("loop", None)
    result = await asyncio.wait_for(engine.run(state), timeout=15)

    assert result["success"] is True, result.get("error")
    body_runs = [s for s in started if s["step_id"] == "s1"]
    assert len(body_runs) == 3, "every iteration must execute the body step"
    assert sorted(s["frames"][-1]["index"] for s in body_runs) == [0, 1, 2]


@pytest.mark.asyncio
async def test_parallel_failure_summary_separates_succeeded_from_failed(patched_workflow):
    """A failed iteration is reported as failed, never credited as done.

    The one-iteration case is the readable canary: "0 of 1 iteration(s)" alone
    reads as though nothing ran, and counting the failure into the done tally
    would instead claim work succeeded that did not.
    """
    runtime = _parallel_runtime(count=4, max_parallel_iterations=4)
    engine, fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 4
    await engine._note_parallel_iteration_failure(state, "s1", tokens[1], "boom")
    for token in (tokens[0], tokens[2], tokens[3]):
        await _retire(engine, state, runtime, token)

    result = await _head(engine, state, runtime)
    assert isinstance(result, dict) and result["success"] is False

    finals = [
        call_args
        for name, _args, kwargs in fake.activity_calls
        if name == "update_step_status"
        for call_args in [kwargs.get("args") or []]
        if len(call_args) > 3
        and isinstance(call_args[3], dict)
        and (call_args[3].get("output") or {}).get("exit_reason") == "iteration_failed"
    ]
    payload = finals[-1][3]
    # Three bodies finished successfully; the failed one is not among them.
    assert payload["output"]["iterations"] == 3
    assert payload["output"]["failed"] == 1
    assert payload["output"]["failed_iterations"] == [2]
    assert payload["summary"] == "Loop failed: 3 of 4 iteration(s) succeeded, 1 failed"


@pytest.mark.asyncio
async def test_parallel_single_failed_iteration_reads_unambiguously(patched_workflow):
    runtime = _parallel_runtime(count=2, max_parallel_iterations=2)
    engine, fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    for token in tokens:
        await engine._note_parallel_iteration_failure(state, "s1", token, "boom")

    result = await _head(engine, state, runtime)
    assert isinstance(result, dict) and result["success"] is False

    finals = [
        kwargs.get("args") or []
        for name, _args, kwargs in fake.activity_calls
        if name == "update_step_status"
    ]
    payload = next(
        args[3]
        for args in reversed(finals)
        if len(args) > 3
        and isinstance(args[3], dict)
        and (args[3].get("output") or {}).get("exit_reason") == "iteration_failed"
    )
    assert payload["summary"] == "Loop failed: 0 of 2 iteration(s) succeeded, 2 failed"
    assert payload["output"]["iterations"] == 0
    assert payload["output"]["failed"] == 2


@pytest.mark.asyncio
async def test_parallel_iteration_cleanup_does_not_touch_other_indices(patched_workflow):
    """Retiring one iteration must not strip a still-running iteration's state.

    The index is the last component of the scoped key, so "#1" is a prefix of
    "#10": a prefix-based cleanup would clear iteration 10's trigger claim
    while it is still in flight, letting a second token re-execute its body.
    """
    runtime = _parallel_runtime(count=12, max_parallel_iterations=12)
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 12
    for token in tokens:
        state.trigger_counts[engine._state_key("s1", token)] = 1

    await _retire(engine, state, runtime, tokens[1])

    assert "s1@loop#1" not in state.trigger_counts
    assert "s1@loop#10" in state.trigger_counts
    assert "s1@loop#11" in state.trigger_counts

    # The whole-loop sweep still clears every index at loop exit.
    engine._clear_parallel_loop_state(state, "loop")
    assert not [k for k in state.trigger_counts if k.startswith("s1@loop#")]


@pytest.mark.asyncio
async def test_parallel_loop_wider_than_the_activity_window_still_completes(monkeypatch):
    """max_parallel_iterations above the flow's max_parallelism must not stall.

    The scheduler stops dequeuing once the activity window is full and
    re-queues the node it could not batch; every iteration must still run.
    """
    import asyncio

    from apps.worker.flow_activities import StepOutput

    runtime = _parallel_runtime(count=6, max_parallel_iterations=6)
    # Narrower window than the loop asks for: dispatch outruns execution.
    runtime.max_parallelism = 2

    started: list[dict] = []
    counter = iter(range(200))

    class _DoneHandle:
        def __await__(self):
            async def _result():
                return StepOutput(
                    success=True,
                    summary="ok",
                    error=None,
                    metrics={},
                    evidence_count=0,
                    output={},
                )

            return _result().__await__()

    class _SchedulerWorkflow(_FakeWorkflow):
        _is_paused = False

        def start_activity(self, activity_fn, step_input, **kwargs):
            started.append({"step_id": step_input.step_id, "frames": step_input.loop_frames})
            return _DoneHandle()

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

    results = {
        "create_step_run": lambda a, k: CreateStepRunOutput(
            step_run_id=f"sr-{next(counter)}", sequence=0
        ),
        "update_step_status": True,
        "emit_run_event": True,
        "update_run_status": SimpleNamespace(notification=None),
    }
    fake = _SchedulerWorkflow(results)
    monkeypatch.setattr(engine_mod, "workflow", fake)
    engine = _make_engine(runtime, results, wf=fake)

    state = GraphExecutionState()
    state.enqueue("loop", None)
    result = await asyncio.wait_for(engine.run(state), timeout=20)

    assert result["success"] is True, result.get("error")
    body_runs = [s for s in started if s["step_id"] == "s1"]
    assert len(body_runs) == 6
    assert sorted(s["frames"][-1]["index"] for s in body_runs) == [0, 1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_parallel_cancel_drops_queued_body_work(patched_workflow):
    """Cancel must stop iterations that are queued but not yet started.

    When the loop is wider than the activity window, dispatch outruns
    execution and body tokens sit in the ready queue. Cancelling only the
    running activities would leave those to be started afterwards — and
    dropping them without retiring their iterations would leave the loop
    waiting on work that can never arrive.
    """
    runtime = _parallel_runtime(count=4, max_parallel_iterations=4, failure_policy="cancel")
    engine, _fake = _parallel_engine(runtime, patched_workflow)
    state = GraphExecutionState()

    tokens, _ = await _dispatch_all(engine, state, runtime)
    assert len(tokens) == 4

    # Iterations 1-3 are still queued at the body step (window full); only
    # iteration 0 got as far as a running activity.
    for token in tokens[1:]:
        state.enqueue("s1", token)
    state.enqueue("end", None)

    class _Handle:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    running = _Handle()
    state.track_activity("s1:sr-0", running)

    await engine._note_parallel_iteration_failure(state, "s1", tokens[0], "boom")

    assert running.cancelled is True
    # Queued body work is gone; unrelated queued work survives.
    queued = [node_id for node_id, _tok in state.ready_queue]
    assert "s1" not in queued, "queued body work must not run after cancellation"
    assert "end" in queued, "work outside the loop body must be left alone"

    lp = state.loop_states["loop"]
    assert lp.in_flight == set(), "cancelled iterations must not be left in flight"
    assert lp.failed_indices == [0]
    assert lp.cancelled_indices == [1, 2, 3]

    # With nothing in flight the loop can finalize instead of stalling.
    result = await _head(engine, state, runtime)
    assert isinstance(result, dict) and result["success"] is False
    assert "cancelled before starting" in result["error"]
