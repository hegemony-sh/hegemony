# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A Pause or an approval that times out, through the real workflow and engine.

The run's status follows what the run does next: it goes back to RUNNING when
the run goes on (the Failure output is wired, or another branch still has
work), and becomes FAILED, with the Pause's error, when nothing is left.

Runs against Temporal's time-skipping test server; the platform API is faked by
one dynamic activity that records what it was asked. See
``test_durable_sleep_workflow.py`` for how the server is found.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowHandle
from temporalio.common import RawValue
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from apps.worker.flow_workflow import (
    _PATCH_TIMED_OUT_PAUSE_KEEPS_RUN_GOING,
    FlowExecutionWorkflow,
    FlowInput,
)
from apps.worker.graph_engine.engine import (
    _PATCH_FAILED_WAIT_RETIRES_ITERATION,
    GraphExecutionEngine,
)
from packages.core.step_handlers import registry as step_handler_registry


class _Platform:
    """Answers every activity and records the run status writes."""

    def __init__(self) -> None:
        self.run_statuses: list[tuple[str, str | None, str | None]] = []
        self.steps_run: list[str] = []
        self.step_runs: list[str] = []
        self.approvals = 0

    @activity.defn(dynamic=True)
    async def any_activity(self, args: Sequence[RawValue]) -> Any:
        name = activity.info().activity_type
        values = [activity.payload_converter().from_payload(arg.payload) for arg in args]
        if name == "create_step_run":
            self.step_runs.append(values[0]["step_id"])
            number = len(self.step_runs)
            return {"step_run_id": f"sr-{number}", "sequence": number}
        if name == "create_approval_request":
            self.approvals += 1
            return {"approval_id": f"appr-{self.approvals}", "status": "PENDING"}
        if name == "update_run_status":
            self.run_statuses.append((values[1], values[2], values[3]))
            return {"success": True, "notification": None}
        if name == "execute_step":
            self.steps_run.append(values[0]["step_id"])
            return {
                "success": True,
                "summary": "ok",
                "error": None,
                "metrics": {},
                "evidence_count": 0,
            }
        return True if name != "stop_run_monitors" else 0


@pytest.fixture
async def env() -> AsyncIterator[WorkflowEnvironment]:
    try:
        environment = await WorkflowEnvironment.start_time_skipping(
            test_server_existing_path=os.environ.get("TEMPORAL_TEST_SERVER_PATH") or None
        )
    except RuntimeError as exc:
        pytest.skip(f"Temporal time-skipping test server unavailable: {exc}")
    try:
        yield environment
    finally:
        await environment.shutdown()


_PAUSE = {
    "id": "hold",
    "type": "pause",
    "name": "Hold",
    "handler": "control.pause",
    "config": {"timeout_seconds": 10},
}


def _flow(nodes: list[dict[str, Any]], edges: list[tuple[str, str, str]]) -> FlowInput:
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Pausing",
        target_devices_by_role={},
        params={},
        graph={
            "nodes": [
                {"id": "start", "type": "start"},
                _PAUSE,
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


def _wired_flow() -> FlowInput:
    return _flow(
        [{"id": "after", "type": "step", "handler": "test.after"}],
        [
            ("start", "start", "hold"),
            ("hold", "success", "end"),
            ("hold", "failure", "after"),
            ("after", "success", "end"),
        ],
    )


async def _run(
    env: WorkflowEnvironment, platform: _Platform, flow_input: FlowInput
) -> tuple[dict[str, Any], WorkflowHandle]:
    # As at worker boot: the workflow sandbox only ever reads the registry.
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
        return await handle.result(), handle


async def _replay(handle: WorkflowHandle) -> None:
    """Replay the run on the current workflow code (raises on nondeterminism)."""
    await Replayer(workflows=[FlowExecutionWorkflow]).replay_workflow(await handle.fetch_history())


async def test_wired_timeout_never_fails_the_run(env: WorkflowEnvironment) -> None:
    platform = _Platform()
    result, handle = await _run(env, platform, _wired_flow())

    assert result == {"success": True, "terminal_node": "end"}
    assert platform.steps_run == ["after"]
    assert platform.run_statuses == [
        ("RUNNING", None, None),
        ("PAUSED", None, None),
        ("RUNNING", None, None),
        ("SUCCESS", None, None),
    ]
    await _replay(handle)


async def test_wired_timeout_inside_a_loop_goes_on_to_the_next_iteration(
    env: WorkflowEnvironment,
) -> None:
    platform = _Platform()
    result, _ = await _run(
        env,
        platform,
        _flow(
            [
                {"id": "loop", "type": "loop", "loop_mode": "count", "count": 2},
                {"id": "loop_end", "type": "loop_end", "loop_ref": "loop"},
            ],
            [
                ("start", "start", "loop"),
                ("loop", "iterate", "hold"),
                ("hold", "success", "loop_end"),
                ("hold", "failure", "loop_end"),
                ("loop", "done", "end"),
            ],
        ),
    )

    assert result == {"success": True, "terminal_node": "end"}
    assert [status for status, _, _ in platform.run_statuses] == [
        "RUNNING",
        *("PAUSED", "RUNNING") * 2,
        "SUCCESS",
    ]


async def test_unwired_timeout_fails_the_run_with_the_pause_error(
    env: WorkflowEnvironment,
) -> None:
    platform = _Platform()
    result, handle = await _run(
        env, platform, _flow([], [("start", "start", "hold"), ("hold", "success", "end")])
    )

    assert result == {"success": False, "error": "Pause timed out"}
    # What the run is left with is the last write: the step and its own error,
    # not the engine's "ended without reaching a terminal node".
    assert platform.run_statuses[-1] == ("FAILED", "Pause timed out", "hold")
    # Out of PAUSED straight into FAILED, and nothing after it: the API sends
    # one run.failed per move into FAILED.
    assert [status for status, _, _ in platform.run_statuses[:3]] == [
        "RUNNING",
        "PAUSED",
        "FAILED",
    ]
    assert {status for status, _, _ in platform.run_statuses[2:]} == {"FAILED"}
    await _replay(handle)


async def test_unwired_timeout_on_a_branch_leaves_the_other_branch_running(
    env: WorkflowEnvironment,
) -> None:
    """The Pause's branch ends; an approval on the other one expires later and
    takes the run to its end, so the run never failed."""
    platform = _Platform()
    gate = {"id": "gate", "type": "approval", "config": {"timeout_seconds": 60}}
    result, handle = await _run(
        env,
        platform,
        _flow(
            [{"id": "fork", "type": "fork"}, gate],
            [
                ("start", "start", "fork"),
                ("fork", "fork", "gate"),
                ("fork", "fork", "hold"),
                ("hold", "success", "end"),
                ("gate", "approved", "end"),
                ("gate", "expired", "end"),
            ],
        ),
    )

    assert result == {"success": True, "terminal_node": "end"}
    statuses = [status for status, _, _ in platform.run_statuses]
    assert statuses[:3] == ["RUNNING", "PAUSED", "RUNNING"]
    assert "FAILED" not in statuses
    await _replay(handle)


async def test_unwired_approval_timeout_fails_the_run_with_its_error(
    env: WorkflowEnvironment,
) -> None:
    platform = _Platform()
    gate = {"id": "gate", "type": "approval", "config": {"timeout_seconds": 60}}
    result, handle = await _run(
        env, platform, _flow([gate], [("start", "start", "gate"), ("gate", "approved", "end")])
    )

    assert result == {"success": False, "error": "Approval timed out"}
    assert platform.run_statuses[-1] == ("FAILED", "Approval timed out", "gate")
    await _replay(handle)


async def test_unwired_approval_timeout_on_a_branch_fails_the_run_with_its_error(
    env: WorkflowEnvironment,
) -> None:
    """A branch parks its approval, so it expires on another path of the engine."""
    platform = _Platform()
    gate = {"id": "gate", "type": "approval", "config": {"timeout_seconds": 60}}
    result, handle = await _run(
        env,
        platform,
        _flow(
            [{"id": "fork", "type": "fork"}, gate],
            [("start", "start", "fork"), ("fork", "fork", "gate"), ("gate", "approved", "end")],
        ),
    )

    assert result == {"success": False, "error": "Approval timed out"}
    assert platform.run_statuses[-1] == ("FAILED", "Approval timed out", "gate")
    await _replay(handle)


def _parallel_loop_flow(wait: dict[str, Any], success: str, policy: str) -> FlowInput:
    """Three iterations, two at a time, of a wait whose failure is not wired."""
    loop = {
        "id": "loop",
        "type": "loop",
        "name": "Sites",
        "loop_mode": "count",
        "count": 3,
        "max_parallel_iterations": 2,
        "parallel_failure_policy": policy,
    }
    return _flow(
        [loop, wait, {"id": "loop_end", "type": "loop_end", "loop_ref": "loop"}],
        [
            ("start", "start", "loop"),
            ("loop", "iterate", wait["id"]),
            (wait["id"], success, "loop_end"),
            ("loop", "done", "end"),
        ],
    )


_GATE = {"id": "gate", "type": "approval", "config": {"timeout_seconds": 60}}


@pytest.mark.parametrize(
    ("wait", "success", "policy", "waits", "error"),
    [
        (_PAUSE, "success", "continue", 3, "step 'hold' failed: Pause timed out"),
        (_PAUSE, "success", "drain", 2, "step 'hold' failed: Pause timed out"),
        (_GATE, "approved", "continue", 3, "step 'gate' failed: Approval timed out"),
    ],
)
async def test_unwired_timeout_in_a_parallel_loop_follows_its_failure_policy(
    env: WorkflowEnvironment, wait: dict, success: str, policy: str, waits: int, error: str
) -> None:
    """``continue`` still starts the third iteration, ``drain`` does not; the
    loop then closes and fails the run, once, naming the failed iterations."""
    platform = _Platform()
    result, handle = await _run(env, platform, _parallel_loop_flow(wait, success, policy))

    assert platform.step_runs.count(wait["id"]) == waits
    assert result["success"] is False
    assert result["error"].startswith(f"Loop 'Sites' failed: {waits} of 3 iteration(s) failed")
    assert error in result["error"]
    statuses = [status for status, _, _ in platform.run_statuses]
    assert statuses.count("FAILED") == 1
    assert statuses[-1] == "FAILED"
    await _replay(handle)


async def test_parallel_loop_history_recorded_before_the_patch_replays(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose loop dropped its timed-out iterations replays as it recorded."""
    platform = _Platform()
    with monkeypatch.context() as old_code:
        old_code.setattr(
            GraphExecutionEngine, "_failed_wait_retires_iteration", lambda self, token: False
        )
        _, handle = await _run(env, platform, _parallel_loop_flow(_PAUSE, "success", "continue"))

    assert platform.step_runs.count("hold") == 2
    await _replay(handle)


async def test_history_recorded_before_the_patch_replays(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose wired Pause timed out on the old code marked itself FAILED
    on the way; it replays as it recorded."""
    platform = _Platform()

    async def execute_pause_before_the_patch(self, state, step, token):
        result = await self.wf._execute_pause_step(step, self.flow_input)
        return "success" if result.get("success") else "failure"

    with monkeypatch.context() as old_code:
        old_code.setattr(GraphExecutionEngine, "_execute_pause", execute_pause_before_the_patch)
        _, handle = await _run(env, platform, _wired_flow())

    assert ("FAILED", "Pause timed out", "hold") in platform.run_statuses
    await _replay(handle)


def test_patch_ids_are_stable() -> None:
    """Renaming a patch would make every run that recorded it nondeterministic."""
    assert _PATCH_TIMED_OUT_PAUSE_KEEPS_RUN_GOING == "timed-out-pause-keeps-run-going"
    assert _PATCH_FAILED_WAIT_RETIRES_ITERATION == "failed-wait-retires-iteration"
