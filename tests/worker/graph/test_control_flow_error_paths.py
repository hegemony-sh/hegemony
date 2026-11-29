# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unwired error outcomes on set_vars / branch nodes must FAIL THE RUN with
the real evaluation error — not drop the token and let the run die later with
the generic "no terminal node" diagnostic."""

from types import SimpleNamespace

import pytest

from apps.worker.flow_activities import BranchOutput, SetVarsOutput
from apps.worker.flow_graph_runtime import GraphRuntime
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine import engine as engine_mod
from apps.worker.graph_engine.engine import GraphExecutionEngine
from apps.worker.graph_engine.state import GraphExecutionState


class _FakeWorkflow:
    def __init__(self, activity_results):
        self._results = activity_results
        self._run_vars: dict = {}
        self.activity_calls: list[tuple[str, tuple, dict]] = []
        self.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )

    async def execute_activity(self, activity_fn, *args, **kwargs):
        name = getattr(activity_fn, "__name__", str(activity_fn))
        self.activity_calls.append((name, args, kwargs))
        result = self._results.get(name)
        return result(args, kwargs) if callable(result) else result

    async def _stop_monitors(self, run_id):
        """No-op stand-in for FlowExecutionWorkflow._stop_monitors."""

    async def _dispatch_notifications_if_needed(self, run_id, notification):
        """No-op stand-in for FlowExecutionWorkflow notification dispatch."""


def _engine(graph: dict, results: dict, monkeypatch) -> tuple[GraphExecutionEngine, _FakeWorkflow]:
    fake = _FakeWorkflow(results)
    monkeypatch.setattr(engine_mod, "workflow", fake)
    runtime = GraphRuntime.compile(graph)
    flow_input = FlowInput(
        run_id="run-1", flow_name="flow", target_devices_by_role={}, params={}, graph={}
    )
    engine = GraphExecutionEngine(wf=fake, runtime=runtime, flow_input=flow_input)  # type: ignore[arg-type]
    return engine, fake


def _base_results() -> dict:
    return {
        "create_step_run": SimpleNamespace(step_run_id="sr-1", sequence=0),
        "update_step_status": True,
        "emit_run_event": True,
        "update_run_status": SimpleNamespace(notification=None),
    }


@pytest.mark.asyncio
async def test_set_vars_error_without_error_edge_fails_run(monkeypatch):
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "sv",
                "type": "set_vars",
                "name": "Vars",
                "assignments": [{"name": "n", "expr": "x"}],
            },
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "sv"},
            {"id": "e2", "source": "sv", "source_outcome": "success", "target": "end"},
        ],
    }
    results = _base_results()
    results["evaluate_set_vars"] = SetVarsOutput(ok=False, run_vars={}, changed={}, error="boom")
    engine, fake = _engine(graph, results, monkeypatch)

    node = engine.runtime.get_node("sv")
    assert node is not None
    result = await engine._handle_set_vars(GraphExecutionState(), node, "sv", None)

    assert isinstance(result, dict)
    assert result["success"] is False
    assert "boom" in result["error"]
    # The run itself was marked FAILED (not just the StepRun).
    assert any(name == "update_run_status" for name, _a, _k in fake.activity_calls)


@pytest.mark.asyncio
async def test_branch_error_without_error_edge_fails_run(monkeypatch):
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "br",
                "type": "branch",
                "name": "Branch",
                "branch_mode": "rules",
                "cases": [{"id": "c1", "label": "x", "when": "1 < 2"}],
            },
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "br"},
            {"id": "e2", "source": "br", "source_outcome": "case:c1", "target": "end"},
            {"id": "e3", "source": "br", "source_outcome": "else", "target": "end"},
        ],
    }
    results = _base_results()
    results["evaluate_branch"] = BranchOutput(
        outcome="error",
        chosen_case_id=None,
        chosen_case_label=None,
        evaluated={},
        error="undefined variable",
        summary="Branch evaluation failed",
    )
    engine, fake = _engine(graph, results, monkeypatch)

    node = engine.runtime.get_node("br")
    assert node is not None
    result = await engine._handle_branch_node(GraphExecutionState(), node, "br", None)

    assert isinstance(result, dict)
    assert result["success"] is False
    assert "undefined variable" in result["error"]
    assert any(name == "update_run_status" for name, _a, _k in fake.activity_calls)


@pytest.mark.asyncio
async def test_loop_max_iterations_without_edge_fails_run(monkeypatch):
    """A loop hitting max_iterations with no max_iterations edge must fail the
    run with the cap breach (mirrors the branch/set_vars unwired-error paths)."""
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "loop",
                "type": "loop",
                "name": "L",
                "loop_mode": "count",
                "count": 5,
                "max_iterations": 1,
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
            # No max_iterations edge on purpose.
        ],
    }
    engine, fake = _engine(graph, _base_results(), monkeypatch)
    state = GraphExecutionState()

    node = engine.runtime.get_node("loop")
    assert node is not None
    first = await engine._handle_loop_head(state, node, "loop", None)
    assert isinstance(first, tuple)  # narrows away the failure-dict arm
    outcome, token = first
    assert outcome == "iterate"
    le = engine.runtime.get_node("le")
    assert le is not None
    await engine._handle_loop_end(state, le, "le", token)
    state.ready_queue.clear()

    # Second pass trips max_iterations=1; with no edge the run must fail.
    result = await engine._handle_loop_head(state, node, "loop", token)
    assert isinstance(result, dict)
    assert result["success"] is False
    assert "max_iterations" in result["error"]
    assert any(name == "update_run_status" for name, _a, _k in fake.activity_calls)
