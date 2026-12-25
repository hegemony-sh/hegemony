# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An approval an external system decides: the workflow runs its watch next to the wait.

The real ``FlowExecutionWorkflow`` on Temporal's time-skipping test server
(shared fixtures from ``test_durable_sleep_workflow``). The platform is fake:
``create_approval_request`` answers an id, and the ``flow.approval_watch``
step heartbeats until it is cancelled, recording that it was. The decision
arrives as the ``approval_decision`` signal, as the API sends it after the
watch reported the external system's verdict. Skips when no test server can
be started.
"""

# The shared fixtures are imported, then named as test parameters.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RawValue
from temporalio.worker import Replayer, Worker

from apps.worker.flow_activities import APPROVAL_WATCH_HANDLER
from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine.engine import (
    _PATCH_CANCELLED_APPROVAL_WATCH_ENDS,
    watch_failure,
)
from packages.core.enums import RunStatus, StepStatus
from tests.worker.flow.test_durable_sleep_workflow import (  # noqa: F401 (fixtures)
    env,
    platform,
)

EXTERNAL = {
    "provider": "jira",
    "poll_interval_seconds": 30,
    "config": {"site_url": "https://jira.example", "issue_key": "{{ steps.open.output.key }}"},
}


@dataclass
class _ApprovalPlatform:
    """Fake activities: approvals get ids, the watch runs until cancelled."""

    calls: list[tuple[str, list[Any]]] = field(default_factory=list)
    watch_started: asyncio.Event = field(default_factory=asyncio.Event)
    watch_cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    approvals: int = 0
    #: Set once the run is past its first approval: its watch then ends, as the
    #: real one does (the server skips no time while an activity runs).
    first_approval_over: asyncio.Event = field(default_factory=asyncio.Event)
    #: Watch runs that fail and return before one runs until cancelled.
    failing_watches: int = 0
    #: What the expiry answers: the API kept a decision the workflow never heard.
    kept_decision: dict[str, Any] | None = None

    def payloads(self, name: str) -> list[Any]:
        return [values[0] for call, values in self.calls if call == name]

    def payloads_of(self, name: str) -> list[list[Any]]:
        """Every argument of each call to ``name``."""
        return [values for call, values in self.calls if call == name]

    @activity.defn(dynamic=True)
    async def any_activity(self, args: Sequence[RawValue]) -> Any:
        name = activity.info().activity_type
        converter = activity.payload_converter()
        values = [converter.from_payload(arg.payload) for arg in args]
        self.calls.append((name, values))
        if name == "create_step_run":
            return {"step_run_id": f"sr-{values[0]['step_id']}", "sequence": len(self.calls)}
        if name == "create_approval_request":
            self.approvals += 1
            if self.approvals > 1:
                self.first_approval_over.set()
            return {"approval_id": f"appr-{self.approvals}", "status": "PENDING"}
        if name == "update_run_status":
            return {"success": True, "notification": None}
        if name == "execute_step" and values[0]["handler"] == APPROVAL_WATCH_HANDLER:
            if self.failing_watches:
                self.failing_watches -= 1
                return {
                    "success": False,
                    "summary": "failed",
                    "error": "could not resolve steps.open.output.key",
                    "metrics": {},
                    "evidence_count": 0,
                }
            self.watch_started.set()
            try:
                while not self.first_approval_over.is_set():
                    activity.heartbeat("watching")
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                self.watch_cancelled.set()
                raise
        if name == "execute_step":
            return {
                "success": True,
                "summary": "ok",
                "error": None,
                "metrics": {},
                "evidence_count": 0,
            }
        if name == "stop_run_monitors":
            return 0
        if name == "update_approval_status" and self.kept_decision is not None:
            return self.kept_decision
        return True


def _flow(nodes: list[dict[str, Any]], edges: list[tuple[str, str, str]]) -> FlowInput:
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Change",
        target_devices_by_role={},
        params={},
        graph={
            "nodes": [
                {"id": "start", "type": "start"},
                *nodes,
                {"id": "end", "type": "terminal", "terminal_status": "success"},
                {"id": "end_fail", "type": "terminal", "terminal_status": "failure"},
            ],
            "edges": [
                {"source": source, "source_outcome": outcome, "target": target}
                for source, outcome, target in edges
            ],
            "start_node_id": "start",
        },
    )


def _approval_node(external: dict[str, Any] | None) -> dict[str, Any]:
    params: dict[str, Any] = {"title": "Approve the change"}
    if external is not None:
        params["external"] = external
    return {
        "id": "gate",
        "type": "approval",
        "name": "Gate",
        "handler": "control.approval",
        "params": params,
    }


def _single_gate(external: dict[str, Any] | None) -> FlowInput:
    return _flow(
        [_approval_node(external)],
        [("start", "start", "gate"), ("gate", "approved", "end"), ("gate", "rejected", "end_fail")],
    )


def _gate_in_a_fork(external: dict[str, Any] | None) -> FlowInput:
    """The gate on one branch of a fork, so the engine parks it as a branch approval.

    The sibling waits at the join, so the run reaches no terminal before the
    approval is decided.
    """
    step = {
        "id": "work",
        "type": "step",
        "name": "Work",
        "handler": "general.noop",
        "config": {},
    }
    return _flow(
        [
            {"id": "fork", "type": "fork", "name": "Fork"},
            _approval_node(external),
            step,
            {"id": "join", "type": "join", "name": "Join", "join_mode": "all"},
        ],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "gate"),
            ("fork", "fork", "work"),
            ("gate", "approved", "join"),
            ("gate", "rejected", "end_fail"),
            ("work", "success", "join"),
            ("join", "joined", "end"),
        ],
    )


def _gate_after_a_step_in_a_fork(external: dict[str, Any] | None) -> FlowInput:
    """The gate reached later on a branch, after a step of its own."""

    def noop(node_id: str) -> dict[str, Any]:
        return {"id": node_id, "type": "step", "name": node_id, "handler": "general.noop"}

    return _flow(
        [
            {"id": "fork", "type": "fork", "name": "Fork"},
            noop("prepare"),
            _approval_node(external),
            noop("work"),
            {"id": "join", "type": "join", "name": "Join", "join_mode": "all"},
        ],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "prepare"),
            ("fork", "fork", "work"),
            ("prepare", "success", "gate"),
            ("gate", "approved", "join"),
            ("gate", "rejected", "end_fail"),
            ("work", "success", "join"),
            ("join", "joined", "end"),
        ],
    )


async def _run(env, flow_input: FlowInput, fake: _ApprovalPlatform, *, decide: bool) -> Any:
    client: Client = env.client
    task_queue = f"tq-{uuid.uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[FlowExecutionWorkflow],
        activities=[fake.any_activity],
    ):
        handle = await client.start_workflow(
            FlowExecutionWorkflow.run,
            flow_input,
            id=f"wf-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        if decide:
            # A failed watch starts again after a durable timer: move time on.
            for _ in range(400):
                if fake.watch_started.is_set():
                    break
                await env.sleep(10)
            await asyncio.wait_for(fake.watch_started.wait(), timeout=20)
            await handle.signal(
                "approval_decision",
                {"approval_id": "appr-1", "decision": "approve", "actor": "jira:Jane Doe"},
            )
        else:
            for _ in range(200):
                if fake.payloads("create_approval_request"):
                    break
                await asyncio.sleep(0.05)
            await handle.signal(
                "approval_decision",
                {"approval_id": "appr-1", "decision": "approve", "actor": "alice"},
            )
        await asyncio.wait_for(handle.result(), timeout=30)
        history = await handle.fetch_history()
        return [event.event_type for event in history.events]


@pytest.mark.parametrize("build", [_single_gate, _gate_in_a_fork, _gate_after_a_step_in_a_fork])
async def test_external_approval_runs_its_watch_until_decided(env, platform, build) -> None:
    fake = _ApprovalPlatform()

    events = await _run(env, build(EXTERNAL), fake, decide=True)

    (approval,) = fake.payloads("create_approval_request")
    assert approval["external_provider"] == "jira"
    watches = [p for p in fake.payloads("execute_step") if p["handler"] == APPROVAL_WATCH_HANDLER]
    assert len(watches) == 1
    watch = watches[0]
    assert watch["step_run_id"] == "sr-gate"
    assert watch["config"]["approval_id"] == "appr-1"
    assert watch["config"]["provider"] == "jira"
    assert watch["config"]["poll_interval_seconds"] == 30
    # Templates stay unrendered: the watch renders them on the worker.
    assert watch["config"]["provider_config"] == EXTERNAL["config"]
    assert watch["config"]["approval"] == {"kind": "approval", "options": []}
    # The decision ended the wait, and the workflow cancelled the watch.
    assert EventType.EVENT_TYPE_ACTIVITY_TASK_CANCEL_REQUESTED in events


@pytest.mark.parametrize("build", [_single_gate, _gate_in_a_fork, _gate_after_a_step_in_a_fork])
async def test_a_person_decided_approval_runs_no_watch(env, platform, build) -> None:
    fake = _ApprovalPlatform()

    await _run(env, build(None), fake, decide=False)

    (approval,) = fake.payloads("create_approval_request")
    assert approval["external_provider"] is None
    assert not [p for p in fake.payloads("execute_step") if p["handler"] == APPROVAL_WATCH_HANDLER]


@pytest.mark.parametrize("build", [_single_gate, _gate_in_a_fork, _gate_after_a_step_in_a_fork])
async def test_a_watch_that_fails_starts_again_while_the_approval_waits(
    env, platform, build, caplog
) -> None:
    """execute_step returns a failure (no exception) when templates cannot be resolved."""
    fake = _ApprovalPlatform(failing_watches=2)

    events = await _run(env, build(EXTERNAL), fake, decide=True)

    watches = [p for p in fake.payloads("execute_step") if p["handler"] == APPROVAL_WATCH_HANDLER]
    assert len(watches) == 3
    assert events.count(EventType.EVENT_TYPE_TIMER_STARTED) >= 2
    assert EventType.EVENT_TYPE_ACTIVITY_TASK_CANCEL_REQUESTED in events
    # One warning per failure, none for the watch the decision ended.
    warnings = _watch_warnings(caplog)
    assert len(warnings) == 2
    assert all("could not resolve steps.open.output.key" in text for text in warnings)


def _watch_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "External approval watch" in record.getMessage()
    ]


def _gate_then_a_five_minute_wait(gate_timeout: int) -> FlowInput:
    """The external gate, then a wait longer than a failed watch's first pause.

    The wait is an approval nobody answers, so it ends at its timeout.
    """
    gate = _approval_node(EXTERNAL)
    gate["params"]["timeout_seconds"] = gate_timeout
    later = _approval_node(None)
    later["id"] = "later"
    later["params"]["timeout_seconds"] = 300
    return _flow(
        [gate, later],
        [
            ("start", "start", "gate"),
            ("gate", "approved", "later"),
            ("gate", "rejected", "later"),
            ("gate", "expired", "later"),
            ("later", "approved", "end"),
            ("later", "expired", "end"),
        ],
    )


async def _settle_and_finish(env, fake: _ApprovalPlatform, how: str) -> Any:
    """Run the flow above, end its gate as ``how`` says, and return the finished run."""
    task_queue = f"tq-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=task_queue,
        workflows=[FlowExecutionWorkflow],
        activities=[fake.any_activity],
    ):
        handle = await env.client.start_workflow(
            FlowExecutionWorkflow.run,
            _gate_then_a_five_minute_wait(2 if how == "expired" else 3600),
            id=f"wf-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await asyncio.wait_for(fake.watch_started.wait(), timeout=20)
        if how == "run cancelled":
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), timeout=30)
        else:
            if how != "expired":
                await handle.signal(
                    "approval_decision",
                    {"approval_id": "appr-1", "decision": how, "actor": "jira:Jane Doe"},
                )
            await asyncio.wait_for(handle.result(), timeout=30)
    return handle


def _watch_runs(fake: _ApprovalPlatform) -> int:
    steps = fake.payloads("execute_step")
    return sum(step["handler"] == APPROVAL_WATCH_HANDLER for step in steps)


@pytest.mark.parametrize("how", ["approve", "reject", "expired", "run cancelled"])
async def test_a_watch_the_workflow_cancelled_is_over(env, platform, caplog, how) -> None:
    """No warning, and no second watch in a run that goes on for minutes after."""
    fake = _ApprovalPlatform()

    handle = await _settle_and_finish(env, fake, how)

    assert _watch_warnings(caplog) == []
    assert _watch_runs(fake) == 1
    # The run did reach the wait a restarted watch would have shown up in.
    assert fake.approvals == (1 if how == "run cancelled" else 2)
    await Replayer(workflows=[FlowExecutionWorkflow]).replay_workflow(await handle.fetch_history())


async def test_a_history_with_a_restarted_watch_replays(env, platform, monkeypatch) -> None:
    """Before the patch a settled approval's watch started again; such a run replays."""
    fake = _ApprovalPlatform()
    patched = workflow.patched
    with monkeypatch.context() as old_code:
        old_code.setattr(
            workflow,
            "patched",
            lambda id: id != _PATCH_CANCELLED_APPROVAL_WATCH_ENDS and patched(id),
        )
        handle = await _settle_and_finish(env, fake, "approve")
    assert _watch_runs(fake) == 2

    await Replayer(workflows=[FlowExecutionWorkflow]).replay_workflow(await handle.fetch_history())


def test_patch_id_is_stable() -> None:
    """Renaming the patch would make every run that recorded it nondeterministic."""
    assert _PATCH_CANCELLED_APPROVAL_WATCH_ENDS == "cancelled-approval-watch-ends"


@pytest.mark.parametrize(
    ("result", "failure"),
    [
        (SimpleNamespace(success=True), None),
        (SimpleNamespace(success=False, error="Unknown handler: x"), "Unknown handler: x"),
        (SimpleNamespace(success=False, error=None), "the watch step failed"),
        (RuntimeError("boom"), "boom"),
    ],
)
def test_watch_failure_says_why_a_watch_ended(result, failure) -> None:
    assert watch_failure(result) == failure


def _timed_gate(build):
    """``build``'s flow with a gate that times out after a minute."""
    flow_input = build(None)
    for node in flow_input.graph["nodes"]:
        if node["id"] == "gate":
            node["params"]["timeout_seconds"] = 60
    return flow_input


@pytest.mark.parametrize("build", [_single_gate, _gate_in_a_fork])
@pytest.mark.parametrize("kept", [True, False])
async def test_a_timed_out_approval_acts_on_the_decision_the_api_kept(
    env, platform, build, kept
) -> None:
    """The approval was decided, but its signal never arrived before the timeout.

    The expiry answers with the saved decision, and the run takes it: the
    approved edge, not the timeout. Without one the approval expires.
    """
    decision = {"approval_id": "appr-1", "decision": "approve", "actor": "jira:Jane Doe"}
    fake = _ApprovalPlatform(kept_decision=decision if kept else None)
    client: Client = env.client
    task_queue = f"tq-{uuid.uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[FlowExecutionWorkflow],
        activities=[fake.any_activity],
    ):
        handle = await client.start_workflow(
            FlowExecutionWorkflow.run,
            _timed_gate(build),
            id=f"wf-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await asyncio.wait_for(handle.result(), timeout=30)

    assert fake.payloads_of("update_approval_status")[0][:2] == ["appr-1", "EXPIRED"]
    gate = [v for v in fake.payloads_of("update_step_status") if v[0] == "sr-gate"]
    run_statuses = [v[1] for v in fake.payloads_of("update_run_status")]
    if kept:
        assert not any(v[1] == StepStatus.FAILED.value for v in gate), gate
        assert run_statuses[-1] == RunStatus.SUCCESS.value
    else:
        assert any(v[1] == StepStatus.FAILED.value for v in gate), gate
        assert run_statuses[-1] == RunStatus.FAILED.value
