# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rejecting a blocking approval (docs/guides/approvals.md).

The run follows the step's Rejected output; when nothing is wired to it, the
run stops and is marked failed. A wired rejection must not fail the run on the
way (no FAILED status, so no "Run failed" event and no failure notification).
"""

from types import SimpleNamespace

import pytest

from apps.worker import flow_workflow as module
from apps.worker.flow_activities import ApprovalOutput
from apps.worker.flow_graph_runtime import OUTCOME_REJECTED, GraphRuntime
from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine.engine import GraphExecutionEngine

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


def _setup(monkeypatch: pytest.MonkeyPatch, wf: FlowExecutionWorkflow, *, patched: bool) -> list:
    """Fake the workflow API: the person rejects while the request is created."""
    calls: list[tuple[str, list]] = []
    patches: list[str] = []

    async def fake_execute_activity(activity, *pos, args=None, **kwargs):
        name = getattr(activity, "__name__", str(activity))
        calls.append((name, args if args is not None else list(pos)))
        if activity is module.create_approval_request:
            await wf.approval_decision(_REJECTION)
            return ApprovalOutput(approval_id="appr-1", status="PENDING", title="Gate")
        return SimpleNamespace(notification=None)

    async def fake_wait_condition(condition, timeout=None):
        if not condition():
            raise TimeoutError

    def fake_patched(patch_id: str) -> bool:
        patches.append(patch_id)
        # The early-decision patch is always on: the rejection arrives early.
        return patched or patch_id != module._PATCH_WIRED_REJECTION_KEEPS_RUN_GOING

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

    assert result == {"success": False, "error": "Approval rejected: no"}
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
async def test_unwired_rejection_fails_the_run_at_the_step(monkeypatch):
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=True)

    result = await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=False)

    assert result == {
        "success": False,
        "failed_at_step_id": "gate",
        "error": "Approval rejected: no",
    }
    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval rejected: no", "gate"]


@pytest.mark.asyncio
async def test_a_run_rejected_before_the_patch_replays_as_it_failed(monkeypatch):
    """Without the patch marker in its history the run fails as it recorded."""
    wf = FlowExecutionWorkflow()
    calls = _setup(monkeypatch, wf, patched=False)

    await wf._execute_approval_step(_step(), _flow_input(), rejected_wired=True)

    assert _run_statuses(calls)[-1] == ["run-1", "FAILED", "Approval rejected: no", "gate"]


def _engine(wire_rejected: bool) -> tuple[GraphExecutionEngine, list[dict]]:
    edges = [
        {"source": "start", "source_outcome": "start", "target": "gate"},
        {"source": "gate", "source_outcome": "approved", "target": "end"},
    ]
    if wire_rejected:
        edges.append({"source": "gate", "source_outcome": "rejected", "target": "end"})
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
            return {"success": False, "error": "Approval rejected: no"}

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

    outcome = await engine._execute_approval(_step())

    assert outcome == OUTCOME_REJECTED
    assert seen == [{"rejected_wired": wire_rejected}]
