# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Real flows through the whole stack, for the step plugins that need no outside system.

Every other flow test fakes a part: the engine tests run the workflow in a
Temporal test environment with stub activities, the API tests stop at the
database, and the plugins' own tests call a handler with a fake context. Here
a flow is saved and committed through the REST API, started, run by Temporal
on a worker with the pinned plugin wheels installed (``general``, ``flow``,
``evidence``, ``monitor``), and read back through the API: the run's status,
its step runs and their outputs, its artifacts, events, approvals, child runs
and monitor samples. A plugin release that changes what a handler reads or
writes, or a platform change to how the engine routes, records or resumes,
shows here as a run that ends differently.

``scripts/e2e/run_flows.py`` starts the stack and runs this module
(``task test:e2e:flows``); see docs/development/flow-e2e-tests.md.
"""

from __future__ import annotations

import os
from datetime import datetime

import pytest

from tests.e2e.conftest import (
    START,
    FlowApi,
    edge,
    only_step,
    output,
    step,
    steps_by_id,
    terminal,
)

# An address on the stack network the worker can reach (the API container),
# for the monitor's samples that must succeed. The runner sets it.
REACHABLE_IP = os.environ.get("HEGEMONY_E2E_REACHABLE_IP", "")
REACHABLE_PORT = int(os.environ.get("HEGEMONY_E2E_REACHABLE_PORT", "8000"))


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _sleep(node_id: str, message: str, seconds: int = 1) -> dict:
    return step(node_id, "general.sleep", {"duration_seconds": seconds, "message": message})


def _set_vars(node_id: str, **exprs: str) -> dict:
    return {
        "id": node_id,
        "type": "set_vars",
        "name": node_id,
        "assignments": [{"name": k, "expr": v} for k, v in exprs.items()],
    }


def _assert_sleep(node_id: str, sleep_node: str, expected: str) -> dict:
    """An ``evidence.assert`` on the artifact a ``general.sleep`` step records."""
    return step(
        node_id,
        "evidence.assert",
        {
            "artifact_step_id": sleep_node,
            "artifact_name": "sleep_completed",
            "operator": "contains",
            "expected": expected,
        },
    )


def _text_field(field_id: str) -> dict:
    """A run-form text field, so a parent can pass the child an input."""
    return {
        "nodes": [
            {
                "id": f"field_{field_id}",
                "kind": "field",
                "position_x": 0,
                "position_y": 0,
                "data": {"field_id": field_id, "field_type": "core.text", "label": field_id},
            }
        ],
        "edges": [],
    }


def test_fork_join_and_child_flow(api: FlowApi) -> None:
    """Variables, two parallel branches (a sleep and a child run) and a join.

    The child gets an input rendered from the parent's variables and hands
    back an output; the parent reads it after the join. (A flow output reads
    ``inputs`` and ``steps``, not ``run.vars``: apps/api/services/flow_outputs.py.)
    """
    child_id, child_name = api.create_flow(
        "child",
        [START, _sleep("say", "hello {{ inputs.who }}"), terminal("end")],
        [edge("start", "start", "say"), edge("say", "success", "end")],
        form=_text_field("who"),
        outputs={
            "greeting": {
                "label": "Greeting",
                "type": "string",
                "expression": "{{ 'hello ' ~ inputs.who }}",
            }
        },
    )
    parent_id, _ = api.create_flow(
        "parent",
        [
            START,
            _set_vars("vars", who="'parent'"),
            {"id": "fork", "type": "fork", "name": "fork"},
            _sleep("nap", "branch {{ run.vars.who }}", seconds=3),
            step(
                "call",
                "flow.run",
                {
                    "flow_id": child_id,
                    "field_mappings": {"who": {"mode": "template", "value": "{{ run.vars.who }}"}},
                    "target_mappings": {},
                    "wait_for_completion": True,
                    "poll_interval_seconds": 1,
                },
            ),
            {"id": "join", "type": "join", "name": "join", "join_mode": "all"},
            _set_vars("after", child_greeting="steps.call.output.outputs.greeting"),
            _assert_sleep("check", "nap", "branch parent"),
            terminal("end"),
        ],
        [
            edge("start", "start", "vars"),
            edge("vars", "success", "fork"),
            edge("fork", "fork", "nap"),
            edge("fork", "fork", "call"),
            edge("nap", "success", "join"),
            edge("call", "success", "join"),
            edge("join", "joined", "after"),
            edge("after", "success", "check"),
            edge("check", "success", "end"),
        ],
    )

    run_id = api.start_run(parent_id)
    detail = api.wait_finished(run_id)

    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    steps = steps_by_id(detail)
    for node_id in ("vars", "nap", "call", "after", "check"):
        assert [s["status"] for s in steps[node_id]] == ["SUCCESS"], node_id

    # The branches ran side by side: the child was started before the
    # three-second sleep ended.
    nap, call = only_step(detail, "nap"), only_step(detail, "call")
    assert _ts(call["started_at"]) < _ts(nap["finished_at"])

    call_out = output(call)
    assert call_out["child_status"] == "SUCCESS"
    assert call_out["waited"] is True
    assert call_out["outputs"] == {"greeting": "hello parent"}
    assert detail["run"]["run_vars_json"] == {"who": "parent", "child_greeting": "hello parent"}

    # The sleep's message was rendered from the run's variables, and the
    # assert read it from the artifact the sleep step stored.
    sleep_artifacts = [
        a for a in detail["artifacts"] if a["step_id"] == "nap" and a["name"] == "sleep_completed"
    ]
    assert [a["content_json"] for a in sleep_artifacts] == [
        {"message": "branch parent", "seconds": 3}
    ]
    assert output(only_step(detail, "check")) == {
        "passed": True,
        "checked": ["sleep_completed"],
        "failed": [],
        "extracted": {},
    }

    # The child is a run of its own, linked to the parent and its step.
    child = api.detail(call_out["child_run_id"])
    assert child["run"]["status"] == "SUCCESS"
    assert child["run"]["flow_name"] == child_name
    assert child["run"]["parent_run_id"] == run_id
    assert child["run"]["parent_step_run_id"] == call["id"]
    assert child["run"]["resolved_inputs_json"] == {"who": "parent"}
    assert only_step(child, "say")["result_json"]["summary"] == "hello parent"
    assert [c["id"] for c in detail["child_runs"]] == [call_out["child_run_id"]]

    messages = [e["message"] for e in api.events(run_id)]
    assert "Run succeeded at terminal 'end'" in messages


def test_evidence_compare_matches_and_differs(api: FlowApi) -> None:
    """``evidence.compare`` over the artifacts of earlier steps, in both modes."""
    flow_id, _ = api.create_flow(
        "compare",
        [
            START,
            _sleep("before", "steady"),
            _sleep("after_same", "steady"),
            _sleep("after_changed", "changed"),
            step(
                "same",
                "evidence.compare",
                {
                    "precheck_step_id": "before",
                    "postcheck_step_id": "after_same",
                    "artifact_name": "sleep_completed",
                    "comparison_type": "exact",
                },
            ),
            step(
                "differs",
                "evidence.compare",
                {
                    "precheck_step_id": "before",
                    "postcheck_step_id": "after_changed",
                    "artifact_name": "sleep_completed",
                    "comparison_type": "changed",
                },
            ),
            # Must fail: the two artifacts differ.
            step(
                "not_same",
                "evidence.compare",
                {
                    "precheck_step_id": "before",
                    "postcheck_step_id": "after_changed",
                    "artifact_name": "sleep_completed",
                    "comparison_type": "exact",
                },
            ),
            terminal("end"),
            terminal("wrong", "failure"),
        ],
        [
            edge("start", "start", "before"),
            edge("before", "success", "after_same"),
            edge("after_same", "success", "after_changed"),
            edge("after_changed", "success", "same"),
            edge("same", "success", "differs"),
            edge("differs", "success", "not_same"),
            edge("not_same", "failure", "end"),
            edge("not_same", "success", "wrong"),
        ],
    )

    detail = api.wait_finished(api.start_run(flow_id))

    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    same = only_step(detail, "same")
    assert same["status"] == "SUCCESS"
    assert output(same)["passed"] is True
    assert output(same)["compared"] == ["sleep_completed"]
    differs = only_step(detail, "differs")
    assert differs["status"] == "SUCCESS"
    assert output(differs)["passed"] is True
    not_same = only_step(detail, "not_same")
    assert not_same["status"] == "FAILED"
    assert output(not_same)["passed"] is False
    assert output(not_same)["failed"] == ["sleep_completed"]

    # Each compare stored its verdict as evidence, with the diff behind it.
    results = {
        a["step_id"]: a["content_json"]
        for a in detail["artifacts"]
        if a["kind"] == "comparison_result"
    }
    assert set(results) == {"same", "differs", "not_same"}
    assert results["not_same"]["passed"] is False


def _run_failing_flow(api: FlowApi, name: str) -> dict:
    """A run whose assert step fails with no failure edge wired."""
    flow_id, _ = api.create_flow(
        name,
        [
            START,
            _sleep("nap", "all good"),
            _assert_sleep("check", "nap", "not in the artifact"),
            _sleep("never", "must not run"),
            terminal("end"),
        ],
        [
            edge("start", "start", "nap"),
            edge("nap", "success", "check"),
            edge("check", "success", "never"),
            edge("never", "success", "end"),
        ],
    )

    return api.wait_finished(api.start_run(flow_id))


def test_failed_step_without_failure_edge_fails_the_run(api: FlowApi) -> None:
    """A step that fails with no failure edge ends the run FAILED; nothing after it runs."""
    detail = _run_failing_flow(api, "fail-run")

    assert detail["run"]["status"] == "FAILED"
    check = only_step(detail, "check")
    assert check["status"] == "FAILED"
    assert "not in the artifact" in check["error"]
    assert output(check) == {
        "passed": False,
        "checked": ["sleep_completed"],
        "failed": ["sleep_completed"],
        "extracted": {},
    }
    assert "never" not in steps_by_id(detail)


def test_failed_run_names_the_failed_step(api: FlowApi) -> None:
    """The failed run says which step failed it ({{ run.failed_at_step_id }})."""
    detail = _run_failing_flow(api, "fail-run-names-step")

    assert detail["run"]["status"] == "FAILED"
    assert detail["run"]["failed_at_step_id"] == "check"


def test_failure_edge_recovers_the_run(api: FlowApi) -> None:
    """The same failure routed over a failure edge lets the run finish SUCCESS."""
    flow_id, _ = api.create_flow(
        "fail-recover",
        [
            START,
            _sleep("nap", "all good"),
            _assert_sleep("check", "nap", "not in the artifact"),
            _sleep("recover", "recovered from {{ steps.check.output.failed | join(',') }}"),
            terminal("end"),
            terminal("wrong", "failure"),
        ],
        [
            edge("start", "start", "nap"),
            edge("nap", "success", "check"),
            edge("check", "failure", "recover"),
            edge("check", "success", "wrong"),
            edge("recover", "success", "end"),
        ],
    )

    detail = api.wait_finished(api.start_run(flow_id))

    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    assert only_step(detail, "check")["status"] == "FAILED"
    recover = only_step(detail, "recover")
    assert recover["status"] == "SUCCESS"
    # The recovery step read the failed step's output.
    assert recover["result_json"]["summary"] == "recovered from sleep_completed"


@pytest.mark.parametrize(
    ("failure_policy", "run_status"),
    [("ignore_failures", "SUCCESS"), ("propagate", "FAILED")],
)
def test_join_failure_policy(api: FlowApi, failure_policy: str, run_status: str) -> None:
    """One failed branch: an any-join that ignores failures goes on, a propagating one fails."""
    flow_id, _ = api.create_flow(
        f"join-{failure_policy}",
        [
            START,
            {"id": "fork", "type": "fork", "name": "fork"},
            _sleep("good", "fine", seconds=2),
            _sleep("nap", "fine"),
            _assert_sleep("bad", "nap", "not in the artifact"),
            {
                "id": "join",
                "type": "join",
                "name": "join",
                "join_mode": "any" if failure_policy == "ignore_failures" else "all",
                "failure_policy": failure_policy,
                "cancel_policy": "wait",
            },
            _sleep("done", "joined"),
            terminal("end"),
        ],
        [
            edge("start", "start", "fork"),
            edge("fork", "fork", "good"),
            edge("fork", "fork", "nap"),
            edge("nap", "success", "bad"),
            edge("good", "success", "join"),
            edge("bad", "success", "join"),
            edge("bad", "failure", "join"),
            edge("join", "joined", "done"),
            edge("done", "success", "end"),
        ],
    )

    detail = api.wait_finished(api.start_run(flow_id))

    assert detail["run"]["status"] == run_status, detail["run"]["error_message"]
    assert only_step(detail, "bad")["status"] == "FAILED"
    assert only_step(detail, "good")["status"] == "SUCCESS"
    ran_done = "done" in steps_by_id(detail)
    assert ran_done is (run_status == "SUCCESS")


def _approval_flow(
    api: FlowApi,
    name: str,
    *,
    wire_rejected: bool,
    wire_expired: bool = False,
    timeout_seconds: int = 600,
) -> str:
    """Variables, then an approval; Approved and (when wired) Rejected/Expired each run a step."""
    nodes = [
        START,
        _set_vars("vars", change="'CHG-1'"),
        {
            "id": "gate",
            "type": "approval",
            "name": "gate",
            "config": {
                "title": "Approve {{ run.vars.change }}",
                "message": "Proceed with {{ run.vars.change }}?",
                "timeout_seconds": timeout_seconds,
            },
        },
        _sleep("approved_step", "approved"),
        terminal("end"),
    ]
    edges = [
        edge("start", "start", "vars"),
        edge("vars", "success", "gate"),
        edge("gate", "approved", "approved_step"),
        edge("approved_step", "success", "end"),
    ]
    if wire_rejected:
        nodes.append(_sleep("rejected_step", "handled the rejection", seconds=2))
        edges += [
            edge("gate", "rejected", "rejected_step"),
            edge("rejected_step", "success", "end"),
        ]
    if wire_expired:
        nodes.append(_sleep("expired_step", "handled the timeout"))
        edges += [
            edge("gate", "expired", "expired_step"),
            edge("expired_step", "success", "end"),
        ]
    flow_id, _ = api.create_flow(name, nodes, edges)
    return flow_id


def _decide(api: FlowApi, run_id: str, decision: str) -> dict:
    """Wait for the run's approval, check what it asks, and decide it through the API."""
    api.wait_status(run_id, {"WAITING_APPROVAL"})
    approvals = api.request("GET", f"/runs/{run_id}/approvals")
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["status"] == "PENDING"
    assert approval["step_id"] == "gate"
    assert approval["title"] == "Approve CHG-1"
    assert approval["message"] == "Proceed with CHG-1?"
    assert approval["timeout_seconds"] == 600

    decided = api.request(
        "POST",
        f"/runs/{run_id}/approvals/{approval['id']}/decision",
        json={"decision": decision, "comment": f"e2e {decision}"},
    )
    assert decided["status"] == {"approve": "APPROVED", "reject": "REJECTED"}[decision]
    assert decided["decision_comment"] == f"e2e {decision}"
    return decided


def test_approval_approved_through_the_api(api: FlowApi) -> None:
    """A run waits at an approval node until the API approves it, then goes on."""
    run_id = api.start_run(_approval_flow(api, "approval-approve", wire_rejected=True))
    _decide(api, run_id, "approve")

    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["gate"]] == ["SUCCESS"]
    assert [s["status"] for s in steps["approved_step"]] == ["SUCCESS"]
    assert "rejected_step" not in steps
    assert [a["status"] for a in detail["approvals"]] == ["APPROVED"]


def test_approval_rejected_with_nothing_wired_fails_the_run(api: FlowApi) -> None:
    """A rejection with no Rejected output wired stops the run as failed."""
    run_id = api.start_run(_approval_flow(api, "approval-reject-unwired", wire_rejected=False))
    _decide(api, run_id, "reject")

    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "FAILED"
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["gate"]] == ["FAILED"]
    assert "approved_step" not in steps
    assert [a["status"] for a in detail["approvals"]] == ["REJECTED"]
    messages = [e["message"] for e in api.events(run_id)]
    assert any(m.startswith("Approval 'Approve CHG-1' rejected by ") for m in messages)


def test_approval_rejected_follows_the_rejected_output(api: FlowApi) -> None:
    """A rejection with the Rejected output wired runs that branch, and the run ends there.

    docs/guides/approvals.md: "the run follows the step's Rejected output;
    when nothing is wired to it, the run stops and is marked failed."
    """
    run_id = api.start_run(_approval_flow(api, "approval-reject-wired", wire_rejected=True))
    _decide(api, run_id, "reject")

    # The first finished status the run shows: the rejection must not fail it
    # on the way to the Rejected branch.
    first = api.wait_finished(run_id)["run"]
    assert first["status"] == "SUCCESS", first["error_message"]
    detail = api.wait_until(
        run_id,
        lambda d: d["run"]["status"] == "SUCCESS"
        and [s["status"] for s in steps_by_id(d).get("rejected_step", [])] == ["SUCCESS"],
        "the Rejected branch and SUCCESS",
    )
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["gate"]] == ["FAILED"]
    assert "approved_step" not in steps

    # No failure on the way: no "Run failed" event (nor its notification), and
    # the rejection is not kept as the run's error.
    messages = [e["message"] for e in api.events(run_id)]
    assert not any(m.startswith("Run failed") for m in messages), messages
    assert detail["run"]["error_message"] is None
    assert detail["run"]["failed_at_step_id"] is None


def test_approval_timed_out_follows_the_expired_output(api: FlowApi) -> None:
    """A timeout with the Expired output wired runs that branch, and the run ends there.

    docs/guides/approvals.md: "the request expires and the run follows the
    Expired output, failing the same way when it is not wired".
    """
    flow_id = _approval_flow(
        api, "approval-expire-wired", wire_rejected=True, wire_expired=True, timeout_seconds=3
    )
    run_id = api.start_run(flow_id)

    # Nobody decides. The first finished status must already be SUCCESS: the
    # timeout must not fail the run on the way to the Expired branch.
    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["gate"]] == ["FAILED"]
    assert [s["status"] for s in steps["expired_step"]] == ["SUCCESS"]
    assert "approved_step" not in steps
    assert "rejected_step" not in steps
    assert [a["status"] for a in detail["approvals"]] == ["EXPIRED"]

    messages = [e["message"] for e in api.events(run_id)]
    assert any(m.startswith("Approval 'Approve CHG-1' timed out") for m in messages), messages
    assert not any(m.startswith("Run failed") for m in messages), messages
    assert detail["run"]["error_message"] is None
    assert detail["run"]["failed_at_step_id"] is None


def test_approval_timed_out_with_nothing_wired_fails_the_run(api: FlowApi) -> None:
    """A timeout with no Expired output wired stops the run as failed at the approval."""
    flow_id = _approval_flow(api, "approval-expire-unwired", wire_rejected=True, timeout_seconds=3)
    run_id = api.start_run(flow_id)

    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "FAILED"
    assert detail["run"]["error_message"] == "Approval timed out"
    assert detail["run"]["failed_at_step_id"] == "gate"
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["gate"]] == ["FAILED"]
    assert "approved_step" not in steps
    assert "rejected_step" not in steps
    assert [a["status"] for a in detail["approvals"]] == ["EXPIRED"]


def _pause_flow(api: FlowApi, name: str, *, wire_failure: bool) -> str:
    """A Pause that times out after 3 seconds; Failure (when wired) runs a step."""
    nodes = [
        START,
        {
            "id": "hold",
            "type": "pause",
            "name": "hold",
            "handler": "control.pause",
            "config": {"message": "Check the LEDs", "timeout_seconds": 3},
        },
        terminal("end"),
    ]
    edges = [edge("start", "start", "hold"), edge("hold", "success", "end")]
    if wire_failure:
        nodes.append(_sleep("timed_out_step", "handled the timeout"))
        edges += [
            edge("hold", "failure", "timed_out_step"),
            edge("timed_out_step", "success", "end"),
        ]
    flow_id, _ = api.create_flow(name, nodes, edges)
    return flow_id


def test_pause_timed_out_follows_the_failure_output(api: FlowApi) -> None:
    """The step fails and the run goes on: it never fails, and keeps no error."""
    run_id = api.start_run(_pause_flow(api, "pause-expire-wired", wire_failure=True))

    detail = api.wait_finished(run_id)
    # A run marked FAILED on the way would be caught here or by its event.
    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    assert only_step(detail, "hold")["status"] == "FAILED"
    assert only_step(detail, "timed_out_step")["status"] == "SUCCESS"
    messages = [e["message"] for e in api.events(run_id)]
    assert not any(m.startswith("Run failed") for m in messages), messages
    assert detail["run"]["error_message"] is None
    assert detail["run"]["failed_at_step_id"] is None
    assert detail["run"]["is_paused"] is False


def test_pause_timed_out_with_nothing_wired_fails_the_run(api: FlowApi) -> None:
    """The run fails once, at the Pause and with its error."""
    run_id = api.start_run(_pause_flow(api, "pause-expire-unwired", wire_failure=False))

    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "FAILED"
    assert detail["run"]["error_message"] == "Pause timed out"
    assert detail["run"]["failed_at_step_id"] == "hold"
    messages = [e["message"] for e in api.events(run_id)]
    assert len([m for m in messages if m.startswith("Run failed")]) == 1, messages


def test_pause_timed_out_in_a_parallel_loop_follows_its_failure_policy(api: FlowApi) -> None:
    """Under ``continue`` every iteration runs, and the loop then fails the run."""
    flow_id, _ = api.create_flow(
        "pause-expire-loop",
        [
            START,
            {
                "id": "loop",
                "type": "loop",
                "name": "Sites",
                "loop_mode": "count",
                "count": 3,
                "max_parallel_iterations": 2,
                "parallel_failure_policy": "continue",
            },
            {
                "id": "hold",
                "type": "pause",
                "name": "hold",
                "handler": "control.pause",
                "config": {"timeout_seconds": 2},
            },
            {"id": "loop_end", "type": "loop_end", "name": "loop_end", "loop_ref": "loop"},
            terminal("end"),
        ],
        [
            edge("start", "start", "loop"),
            edge("loop", "iterate", "hold"),
            edge("hold", "success", "loop_end"),
            edge("loop", "done", "end"),
        ],
    )
    run_id = api.start_run(flow_id)

    detail = api.wait_finished(run_id)
    assert detail["run"]["status"] == "FAILED"
    assert "3 of 3 iteration(s) failed" in detail["run"]["error_message"]
    steps = steps_by_id(detail)
    assert [s["status"] for s in steps["hold"]] == ["FAILED"] * 3
    assert [s["status"] for s in steps["loop"]] == ["FAILED"]


def test_connectivity_monitor_count_mode(api: FlowApi) -> None:
    """A count monitor takes exactly its samples in the background while the flow goes on.

    One target answers (the API, on the stack network), one does not (a
    closed port on the worker's own loopback), so the samples show both.
    """
    if not REACHABLE_IP:
        pytest.skip("HEGEMONY_E2E_REACHABLE_IP is not set; the runner sets it")
    count = 3
    flow_id, _ = api.create_flow(
        "monitor",
        [
            START,
            step(
                "mon",
                "monitor.connectivity",
                {
                    "check_type": "tcp_connect",
                    "port": REACHABLE_PORT,
                    "interval_ms": 1000,
                    "timeout_seconds": 2,
                    "schedule_mode": "count",
                    "count": count,
                },
                target_selectors=[{"type": "ip", "addresses": [REACHABLE_IP, "127.0.0.1"]}],
            ),
            # The run's end stops its monitors, so it has to outlast this one.
            _sleep("meanwhile", "while the monitor samples", seconds=count + 5),
            terminal("end"),
        ],
        [
            edge("start", "start", "mon"),
            edge("mon", "success", "meanwhile"),
            edge("meanwhile", "success", "end"),
        ],
    )

    run_id = api.start_run(flow_id)
    detail = api.wait_finished(run_id)

    assert detail["run"]["status"] == "SUCCESS", detail["run"]["error_message"]
    mon = only_step(detail, "mon")
    assert mon["status"] == "SUCCESS"
    # The flow moved on while the monitor sampled: the sleep started before
    # the monitor's step was closed at the monitor's end.
    assert _ts(only_step(detail, "meanwhile")["started_at"]) < _ts(mon["finished_at"])

    monitors = api.request("GET", f"/runs/{run_id}/monitors")["monitors"]
    assert len(monitors) == 1
    monitor = monitors[0]
    assert monitor["status"] == "completed"
    assert monitor["check_id"] == "tcp_connect"
    assert monitor["total_ticks"] == count
    assert monitor["total_samples"] == 2 * count

    samples = api.request("GET", f"/runs/{run_id}/monitors/{monitor['monitor_id']}/samples")
    assert samples["total"] == 2 * count
    by_address: dict[str, list[bool]] = {}
    for sample in samples["samples"]:
        by_address.setdefault(sample["address"], []).append(sample["ok"])
    assert by_address == {REACHABLE_IP: [True] * count, "127.0.0.1": [False] * count}
