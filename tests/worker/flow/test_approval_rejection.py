# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rejecting a blocking approval, or letting it time out (docs/guides/approvals.md).

The run follows the step's Rejected (Expired) output; when nothing is wired to
it, the run stops and is marked failed. A wired rejection or timeout must not
fail the run on the way (no FAILED status, so no "Run failed" event and no
failure notification).
"""

import asyncio
from types import SimpleNamespace

import pytest

from apps.worker import flow_workflow as module
from apps.worker.flow_activities import ApprovalOutput, StepOutput
from apps.worker.flow_graph_runtime import OUTCOME_EXPIRED, OUTCOME_REJECTED, GraphRuntime
from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine import engine as engine_mod
from apps.worker.graph_engine.engine import GraphExecutionEngine
from apps.worker.graph_engine.state import GraphExecutionState

_REJECTION = {"approval_id": "appr-1", "decision": "reject", "actor": "bob", "comment": "no"}


def _flow_input() -> FlowInput:
    return FlowInput(
        run_id="run-1", flow_name="Gate", target_devices_by_role={}, params={}, graph={}
    )


def _step(**config) -> dict:
    return {
        "step_id": "gate",
        "step_run_id": "sr-1",
        "name": "Gate",
        "tags": {},
        "handler": "control.approval",
        "config": config,
        "params": {},
    }


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    wf: FlowExecutionWorkflow,
    *,
    patched: bool,
    decision: dict | None = _REJECTION,
) -> list:
    """Fake the workflow API.

    The person makes ``decision`` while the request is created; with none,
    nobody decides and the wait times out (the API expires the request).
    """
    calls: list[tuple[str, list]] = []
    tested = {
        module._PATCH_WIRED_REJECTION_KEEPS_RUN_GOING,
        module._PATCH_WIRED_EXPIRY_KEEPS_RUN_GOING,
        module._PATCH_REJECTION_NAMES_ITS_OUTCOME,
    }

    async def fake_execute_activity(activity, *pos, args=None, **kwargs):
        name = getattr(activity, "__name__", str(activity))
        calls.append((name, args if args is not None else list(pos)))
        if activity is module.create_approval_request:
            if decision is not None:
                await wf.approval_decision(decision)
            return ApprovalOutput(approval_id="appr-1", status="PENDING", title="Gate")
        if activity is module.update_approval_status:
            return True  # expired; no decision kept by the API
        return SimpleNamespace(notification=None)

    async def fake_wait_condition(condition, timeout=None):
        if not condition():
            raise TimeoutError

    def fake_patched(patch_id: str) -> bool:
        # Older patches are always on; ``patched`` sets the two under test.
        return patched or patch_id not in tested

    quiet = SimpleNamespace(
        debug=lambda *a, **k: None,
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    monkeypatch.setattr(module.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(module.workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(module.workflow, "patched", fake_patched)
    monkeypatch.setattr(module.workflow, "logger", quiet)
    return calls


def _run_statuses(calls: list) -> list[list]:
    return [args for name, args in calls if name == "update_run_status"]


def _step_statuses(calls: list) -> list[str]:
    return [args[1] for name, args in calls if name == "update_step_status"]


@pytest.mark.asyncio
async def test_wired_rejection_puts_the_run_back_to_running(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True)

    result = await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=True)

    assert result == {"success": False, "error": "Approval rejected: no", "outcome": "rejected"}
    assert _run_statuses(calls) == [
        ["run-1", "WAITING_APPROVAL", None, None],
        ["run-1", "RUNNING", None, None],
    ]
    assert _step_statuses(calls) == ["RUNNING", "FAILED"]
    assert wf._pending_approval_id is None
    assert wf._approval_decision is None


@pytest.mark.asyncio
async def test_wired_rejection_resumes_paused_monitors(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True)

    await wf._execute_approval_step(_step(pause_monitors=True), _flow_input(), rejected_wired=True)

    names = [name for name, _args in calls]
    assert names.index("pause_run_monitors") < names.index("resume_run_monitors")
    assert wf._monitors_paused is False


@pytest.mark.asyncio
async def test_a_wired_rejection_saying_timed_out_still_follows_rejected(monkeypatch):
    """The engine reads "timed out" in an error as Expired; the named outcome wins."""
    wf = FlowExecutionWorkflow()
    comment = {**_REJECTION, "comment": "validation timed out"}
    _setup(monkeypatch, wf, patched=True, decision=comment)

    result = await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=True)

    assert result["outcome"] == "rejected"
    assert "timed out" in result["error"]


@pytest.mark.asyncio
async def test_unwired_rejection_fails_the_run_at_the_step(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True)

    result = await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=False)

    assert result == {
        "success": False,
        "failed_at_step_id": "gate",
        "error": "Approval rejected: no",
        "outcome": "rejected",
    }
    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval rejected: no", "gate"]


@pytest.mark.asyncio
async def test_an_unwired_rejection_saying_timed_out_is_still_a_rejection(monkeypatch):
    """With Expired wired, the failed run must not go on down Expired."""
    wf = FlowExecutionWorkflow()
    comment = {**_REJECTION, "comment": "maintenance window timed out"}
    _setup(monkeypatch, wf, patched=True, decision=comment)

    result = await wf._execute_approval_step(
        _step(), _flow_input(), rejected_wired=False, expired_wired=True
    )

    assert result["outcome"] == "rejected"
    assert result["failed_at_step_id"] == "gate"


@pytest.mark.asyncio
async def test_a_run_rejected_before_the_patch_replays_as_it_failed(monkeypatch):
    """Without the patch marker in its history the run fails as it recorded."""
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=False)

    result = await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=True)

    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval rejected: no", "gate"]
    assert "outcome" not in result  # routed from the error text, as it was


def _engine(
    wire_rejected: bool, wire_expired: bool = False, error: str = "Approval rejected: no"
) -> tuple[GraphExecutionEngine, list[dict]]:
    edges = [
        {"source": "start", "source_outcome": "start", "target": "gate"},
        {"source": "gate", "source_outcome": "approved", "target": "end"},
    ]
    if wire_rejected:
        edges.append({"source": "gate", "source_outcome": "rejected", "target": "end"})
    if wire_expired:
        edges.append({"source": "gate", "source_outcome": "expired", "target": "end"})
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {"id": "gate", "type": "approval", "name": "Gate"},
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": edges,
    }
    seen: list[dict] = []

    class _Host:
        async def _execute_approval_step(self, step, flow_input, **kwargs):
            seen.append(kwargs)
            return {"success": False, "error": error}

    engine = GraphExecutionEngine(
        wf=_Host(),  # type: ignore[arg-type]
        runtime=GraphRuntime.compile(graph),
        flow_input=_flow_input(),
    )
    return engine, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_rejected", [True, False])
async def test_the_engine_tells_the_approval_whether_rejected_is_wired(wire_rejected):
    engine, seen = _engine(wire_rejected)

    outcome = await engine._execute_approval(GraphExecutionState(), _step())

    assert outcome == OUTCOME_REJECTED
    assert seen == [{"rejected_wired": wire_rejected, "expired_wired": False}]


# --- Timeout (Expired output) ------------------------------------------------


@pytest.mark.asyncio
async def test_wired_expiry_puts_the_run_back_to_running(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True, decision=None)

    result = await wf._execute_approval_step(
        _step(timeout_seconds=5), _flow_input(), expired_wired=True
    )

    assert result == {"success": False, "error": "Approval timed out", "outcome": "expired"}
    assert _run_statuses(calls) == [
        ["run-1", "WAITING_APPROVAL", None, None],
        ["run-1", "RUNNING", None, None],
    ]
    assert _step_statuses(calls) == ["RUNNING", "FAILED"]
    assert wf._pending_approval_id is None
    assert wf._approval_decision is None


@pytest.mark.asyncio
async def test_wired_expiry_resumes_paused_monitors(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True, decision=None)

    await wf._execute_approval_step(
        _step(timeout_seconds=5, pause_monitors=True), _flow_input(), expired_wired=True
    )

    names = [name for name, _args in calls]
    assert names.index("pause_run_monitors") < names.index("resume_run_monitors")
    assert wf._monitors_paused is False


@pytest.mark.asyncio
async def test_unwired_expiry_fails_the_run_at_the_step(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True, decision=None)

    result = await wf._execute_approval_step(
        _step(timeout_seconds=5, pause_monitors=True),
        _flow_input(),
        rejected_wired=True,
        expired_wired=False,
    )

    assert result == {"success": False, "failed_at_step_id": "gate", "error": "Approval timed out"}
    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval timed out", "gate"]
    # The run is failing: its monitors stay stopped.
    assert "resume_run_monitors" not in [name for name, _args in calls]


@pytest.mark.asyncio
async def test_a_run_timed_out_before_the_patch_replays_as_it_failed(monkeypatch):
    """Without the patch marker in its history the run fails as it recorded."""
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=False, decision=None)

    await wf._execute_approval_step(_step(timeout_seconds=5), _flow_input(), expired_wired=True)

    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval timed out", "gate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_expired", [True, False])
async def test_the_engine_tells_the_approval_whether_expired_is_wired(wire_expired):
    engine, seen = _engine(False, wire_expired, error="Approval timed out")

    outcome = await engine._execute_approval(GraphExecutionState(), _step())

    assert outcome == OUTCOME_EXPIRED
    assert seen == [{"rejected_wired": False, "expired_wired": wire_expired}]


@pytest.mark.asyncio
async def test_the_engine_follows_the_expired_edge_to_its_terminal(monkeypatch):
    """start -> gate --expired--> cleanup -> end: the run ends at the terminal."""
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {"id": "gate", "type": "approval", "name": "Gate"},
            {"id": "cleanup", "type": "step", "name": "Cleanup", "handler": "x.cleanup"},
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "gate"},
            {"source": "gate", "source_outcome": "expired", "target": "cleanup"},
            {"source": "cleanup", "source_outcome": "success", "target": "end"},
        ],
    }
    activities: list[str] = []
    statuses: list[list] = []

    class _Workflow:
        _is_paused = False
        _run_vars: dict = {}  # noqa: RUF012 - read only by the engine
        logger = SimpleNamespace(
            info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None
        )

        def info(self):
            return SimpleNamespace(
                is_continue_as_new_suggested=lambda: False, get_current_history_length=lambda: 0
            )

        def cancellation_reason(self) -> str | None:
            return None

        async def execute_activity(self, activity_fn, *args, **kwargs):
            name = getattr(activity_fn, "__name__", "")
            activities.append(name)
            if name == "update_run_status":
                statuses.append(list(kwargs["args"]))
            if name == "create_step_run":
                return SimpleNamespace(step_run_id=f"sr-{len(activities)}", sequence=0)
            if name == "execute_step":
                return StepOutput(
                    success=True, summary="ok", error=None, metrics={}, evidence_count=0, output={}
                )
            return SimpleNamespace(notification=None)

        async def _wait_if_paused(self, run_id):
            return None

        async def _stop_monitors(self, run_id):
            return None

        async def _dispatch_notifications_if_needed(self, run_id, notification):
            return None

        async def _execute_approval_step(self, step, flow_input, **kwargs):
            assert kwargs == {"rejected_wired": False, "expired_wired": True}
            return {"success": False, "error": "Approval timed out"}

    wf = _Workflow()
    monkeypatch.setattr(engine_mod, "workflow", wf)
    engine = GraphExecutionEngine(
        wf=wf,  # type: ignore[arg-type]
        runtime=GraphRuntime.compile(graph),
        flow_input=_flow_input(),
    )
    state = GraphExecutionState()
    state.enqueue("gate", None)

    result = await asyncio.wait_for(engine.run(state), timeout=10)

    assert result == {"success": True, "terminal_node": "end"}
    assert "execute_step" in activities
    assert [s[1] for s in statuses] == ["SUCCESS"]
