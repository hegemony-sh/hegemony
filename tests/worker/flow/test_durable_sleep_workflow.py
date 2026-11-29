# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``general.sleep`` waits on a durable workflow timer, end to end.

These run the real ``FlowExecutionWorkflow`` (in Temporal's workflow sandbox)
and the real ``prepare_sleep_step`` / ``finish_sleep_step`` activities against
Temporal's time-skipping test server, so an hour-long sleep takes moments.
The platform API is faked: every other activity the run schedules is answered
by one dynamic activity that records what it was asked, and the HTTP helpers
the sleep activities call are replaced.

The test server is downloaded on first use. Set ``TEMPORAL_TEST_SERVER_PATH``
to an existing test-server executable to use that instead; the tests skip
when no server can be started (an offline machine).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.common import RawValue
from temporalio.exceptions import CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from apps.worker import flow_activities, template_resolver
from apps.worker.flow_activities import (
    SleepPlan,
    StepInput,
    StepOutput,
    finish_sleep_step,
    prepare_sleep_step,
)
from apps.worker.flow_workflow import FlowExecutionWorkflow, FlowInput
from apps.worker.graph_engine.engine import _PATCH_DURABLE_GENERAL_SLEEP, GraphExecutionEngine
from packages.core.enums import StepStatus
from packages.core.step_handlers import registry as step_handler_registry

HOUR = 3600
# Parallel sleeps that are not a whole number of half-minutes. While a branch
# runs, the engine wakes every 30 s to look for work; with time skipped, a
# sleep ending on the same instant as one of those wakes makes the test server
# refuse the cancelled wake timer and stall the run (a real server lets the
# workflow task retry).
ODD_HOUR = HOUR + 7
ODD_MINUTE = 47


@dataclass
class _FakePlatform:
    """The platform API and the activities this test does not run for real."""

    calls: list[tuple[str, list[Any]]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    announced: list[tuple[str, int, str]] = field(default_factory=list)
    step_runs: int = 0

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def step_statuses(self) -> list[list[Any]]:
        return [args for name, args in self.calls if name == "update_step_status"]

    @activity.defn(dynamic=True)
    async def any_activity(self, args: Sequence[RawValue]) -> Any:
        name = activity.info().activity_type
        converter = activity.payload_converter()
        values = [converter.from_payload(arg.payload) for arg in args]
        self.calls.append((name, values))
        if name == "create_step_run":
            self.step_runs += 1
            return {"step_run_id": f"sr-{values[0]['step_id']}", "sequence": self.step_runs}
        if name == "update_run_status":
            return {"success": True, "notification": None}
        if name == "execute_step":
            # Any step not run for real (a sleep before the patch, a quick
            # sibling branch) succeeds at once.
            return {
                "success": True,
                "summary": f"ran {values[0]['handler']}",
                "error": None,
                "metrics": {},
                "evidence_count": 0,
            }
        if name == "stop_run_monitors":
            return 0
        return True

    @activity.defn(name="prepare_sleep_step")
    async def prepare(self, step_input: StepInput) -> SleepPlan:
        self.calls.append(("prepare_sleep_step", [step_input.step_id]))
        return await prepare_sleep_step(step_input)

    @activity.defn(name="finish_sleep_step")
    async def finish(self, step_input: StepInput, plan: SleepPlan) -> StepOutput:
        self.calls.append(("finish_sleep_step", [step_input.step_id]))
        return await finish_sleep_step(step_input, plan)

    def activities(self) -> list[Any]:
        return [self.any_activity, self.prepare, self.finish]


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> _FakePlatform:
    fake = _FakePlatform()

    async def _no_stamp(step_run_id: str) -> None:
        return None

    async def _save_artifact(**kwargs: Any) -> bool:
        fake.artifacts.append(kwargs)
        return True

    async def _announce(step_input: StepInput, seconds: int, message: str) -> None:
        fake.announced.append((step_input.step_run_id, seconds, message))

    async def _no_variables(org_id: str | None, *, allow_default_fallback: bool = False) -> dict:
        return {}

    async def _no_backends() -> dict:
        return {}

    monkeypatch.setattr(flow_activities, "_stamp_step_worker_id", _no_stamp)
    monkeypatch.setattr(flow_activities, "_save_artifact", _save_artifact)
    monkeypatch.setattr(flow_activities, "_announce_sleep", _announce)
    monkeypatch.setattr(template_resolver, "_get_org_variables", _no_variables)
    monkeypatch.setattr(template_resolver, "_get_secret_backends", _no_backends)
    # As at worker boot: the registry is loaded before any workflow runs, so
    # the workflow sandbox only ever reads it.
    step_handler_registry.ensure_handlers_loaded()
    return fake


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


def _worker(
    client: Client, task_queue: str, platform: _FakePlatform, *, sticky: bool = True
) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[FlowExecutionWorkflow],
        activities=platform.activities(),
        # Without a workflow cache the worker takes no sticky queue, so the
        # run's next task goes to the shared queue rather than to a worker
        # that has stopped (the test server would hold it there).
        max_cached_workflows=1000 if sticky else 0,
    )


def _sleep_node(node_id: str, seconds: Any, **extra: Any) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "step",
        "name": node_id.capitalize(),
        "handler": "general.sleep",
        "config": {"duration_seconds": seconds, **extra},
    }


def _flow(nodes: list[dict[str, Any]], edges: list[tuple[str, str, str]]) -> FlowInput:
    return FlowInput(
        run_id=f"run-{uuid.uuid4()}",
        flow_name="Sleepy",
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


def _single_sleep_flow(seconds: Any = HOUR, **extra: Any) -> FlowInput:
    return _flow(
        [_sleep_node("nap", seconds, **extra)],
        [
            ("start", "start", "nap"),
            ("nap", "success", "end"),
            ("nap", "failure", "end_fail"),
        ],
    )


async def _start(client: Client, task_queue: str, flow_input: FlowInput) -> WorkflowHandle:
    return await client.start_workflow(
        FlowExecutionWorkflow.run,
        flow_input,
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )


async def _events(handle: WorkflowHandle, event_type: int) -> list[Any]:
    history = await handle.fetch_history()
    return [event for event in history.events if event.event_type == event_type]


async def _wait_for_timer(handle: WorkflowHandle, count: int = 1) -> None:
    """Return once the run has started ``count`` timers (polled, no time skipped)."""
    for _ in range(300):
        if len(await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)) >= count:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the sleep step never started its timer")


async def _replay(handle: WorkflowHandle) -> None:
    """Replay the run's history on the current workflow code (raises on nondeterminism)."""
    await Replayer(workflows=[FlowExecutionWorkflow]).replay_workflow(await handle.fetch_history())


async def _timer_waited(handle: WorkflowHandle) -> list[timedelta]:
    """How long each timer ran, from its start to when it fired (history event times)."""
    history = await handle.fetch_history()
    started: dict[int, Any] = {}
    waited: list[timedelta] = []
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
            started[event.event_id] = event.event_time.ToDatetime()
        elif event.event_type == EventType.EVENT_TYPE_TIMER_FIRED:
            began = started[event.timer_fired_event_attributes.started_event_id]
            waited.append(event.event_time.ToDatetime() - began)
    return waited


def _timer_seconds(event: Any) -> float:
    return event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta().total_seconds()


async def test_sleep_completes_on_a_workflow_timer(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _single_sleep_flow(HOUR, message="Waiting for BGP to converge")
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, flow_input)
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    # The wait is the timer; no activity sleeps.
    assert "execute_step" not in platform.names()
    assert platform.names().count("prepare_sleep_step") == 1
    assert platform.names().count("finish_sleep_step") == 1
    timers = await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)
    assert [_timer_seconds(t) for t in timers] == [HOUR]
    # The run view's countdown is stamped once, as the timer starts.
    assert platform.announced == [("sr-nap", HOUR, "Waiting for BGP to converge")]
    markers = await _events(handle, EventType.EVENT_TYPE_MARKER_RECORDED)
    assert len(markers) == 1
    # Same step record as the handler's: status, summary, metrics, evidence.
    statuses = platform.step_statuses()
    assert statuses[0] == ["sr-nap", StepStatus.RUNNING.value, None, None]
    assert statuses[-1] == [
        "sr-nap",
        StepStatus.SUCCESS.value,
        None,
        {
            "summary": "Waiting for BGP to converge",
            "metrics": {"sleep_seconds": HOUR},
            "output": {},
        },
    ]
    assert [a["artifact"] for a in platform.artifacts] == [
        {
            "kind": "step_result",
            "name": "sleep_completed",
            "content_json": {"seconds": HOUR, "message": "Waiting for BGP to converge"},
        }
    ]
    completed = [args for name, args in platform.calls if name == "emit_run_event"][-1]
    assert completed[5] == "Step 'Nap' completed: Waiting for BGP to converge"
    await _replay(handle)


async def test_legacy_seconds_key_and_default_message(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _flow(
        [{"id": "nap", "type": "step", "handler": "general.sleep", "config": {"seconds": 45}}],
        [("start", "start", "nap"), ("nap", "success", "end")],
    )
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, flow_input)
        assert (await handle.result())["success"] is True

    timers = await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)
    assert [_timer_seconds(t) for t in timers] == [45]
    assert platform.step_statuses()[-1][3]["summary"] == "Sleeping for 45 seconds"


async def test_worker_restart_mid_sleep_does_not_restart_the_timer(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, platform, sticky=False):
        handle = await _start(env.client, task_queue, _single_sleep_flow(HOUR))
        await _wait_for_timer(handle)

    # No worker for half the sleep, then a new one with an empty workflow
    # cache: it rebuilds the run by replaying its history mid-sleep.
    await env.sleep(timedelta(minutes=30))
    async with _worker(env.client, task_queue, platform):
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    # One timer and one prepare: replay neither started the wait again nor
    # rendered the step again, and the run ended an hour after the timer
    # started, not an hour after the restart.
    assert len(await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)) == 1
    assert len(await _events(handle, EventType.EVENT_TYPE_TIMER_FIRED)) == 1
    assert platform.names().count("prepare_sleep_step") == 1
    assert platform.names().count("finish_sleep_step") == 1
    [waited] = await _timer_waited(handle)
    assert timedelta(hours=1) <= waited < timedelta(hours=1, seconds=5)
    await _replay(handle)


async def test_cancelling_the_run_cancels_the_sleep(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, _single_sleep_flow(HOUR))
        await _wait_for_timer(handle)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as raised:
            await handle.result()

    assert isinstance(raised.value.cause, CancelledError)
    assert len(await _events(handle, EventType.EVENT_TYPE_TIMER_CANCELED)) == 1
    assert "finish_sleep_step" not in platform.names()
    assert platform.artifacts == []
    await _replay(handle)


async def test_parallel_sleeps_run_side_by_side(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _flow(
        [
            {"id": "fork", "type": "fork"},
            _sleep_node("long", ODD_HOUR),
            _sleep_node("short", ODD_MINUTE),
            {"id": "join", "type": "join"},
        ],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "long"),
            ("fork", "fork", "short"),
            ("long", "success", "join"),
            ("short", "success", "join"),
            ("join", "joined", "end"),
        ],
    )
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, flow_input)
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    timers = await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)
    assert sorted(
        _timer_seconds(t) for t in timers if _timer_seconds(t) in (ODD_MINUTE, ODD_HOUR)
    ) == [ODD_MINUTE, ODD_HOUR]
    assert platform.names().count("finish_sleep_step") == 2
    # Side by side: the run ended when the longer sleep did.
    history = await handle.fetch_history()
    first, last = (
        history.events[0].event_time.ToDatetime(),
        history.events[-1].event_time.ToDatetime(),
    )
    assert timedelta(hours=1) <= last - first < timedelta(hours=1, minutes=5)
    await _replay(handle)


async def test_join_cancelling_a_sleeping_branch_fails_that_step(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _flow(
        [
            {"id": "fork", "type": "fork"},
            _sleep_node("nap", ODD_HOUR),
            {"id": "quick", "type": "step", "handler": "test.quick", "config": {}},
            {"id": "join", "type": "join", "join_mode": "any", "cancel_policy": "cancel_others"},
        ],
        [
            ("start", "start", "fork"),
            ("fork", "fork", "nap"),
            ("fork", "fork", "quick"),
            ("nap", "success", "join"),
            ("nap", "failure", "join"),
            ("quick", "success", "join"),
            ("join", "joined", "end"),
        ],
    )
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, flow_input)
        result = await handle.result()

    assert result == {"success": True, "terminal_node": "end"}
    nap_statuses = [args for args in platform.step_statuses() if args[0] == "sr-nap"]
    assert nap_statuses[-1][1] == StepStatus.FAILED.value
    assert "Sleep cancelled" in nap_statuses[-1][2]
    assert "finish_sleep_step" not in platform.names()
    assert len(await _events(handle, EventType.EVENT_TYPE_TIMER_CANCELED)) >= 1
    await _replay(handle)


async def test_sleep_longer_than_the_step_timeout_fails_at_the_timeout(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    """A duration the engine cannot read up front waits only for the step's timeout."""
    task_queue = f"tq-{uuid.uuid4()}"
    flow_input = _single_sleep_flow("{{ 2 * 3600 }}")
    flow_input.step_timeout_seconds = 600
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, flow_input)
        result = await handle.result()

    assert result == {"success": False, "terminal_node": "end_fail"}
    timers = await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED)
    assert 600 in [_timer_seconds(t) for t in timers]
    assert 2 * HOUR not in [_timer_seconds(t) for t in timers]
    failed = platform.step_statuses()[-1]
    assert failed[1] == StepStatus.FAILED.value
    assert "did not finish within the step's timeout of 600 s" in failed[2]
    assert "finish_sleep_step" not in platform.names()


async def test_invalid_duration_fails_without_waiting(
    env: WorkflowEnvironment, platform: _FakePlatform
) -> None:
    task_queue = f"tq-{uuid.uuid4()}"
    async with _worker(env.client, task_queue, platform):
        handle = await _start(env.client, task_queue, _single_sleep_flow(0))
        result = await handle.result()

    assert result == {"success": False, "terminal_node": "end_fail"}
    assert await _events(handle, EventType.EVENT_TYPE_TIMER_STARTED) == []
    failed = platform.step_statuses()[-1]
    assert failed[1] == StepStatus.FAILED.value
    assert failed[2].startswith("Invalid general.sleep config: duration_seconds")


async def test_history_recorded_before_the_patch_replays_on_execute_step(
    env: WorkflowEnvironment, platform: _FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that slept in ``execute_step`` replays, and carries on, as it ran."""
    # Record the history the previous engine wrote: the sleep step is an
    # execute_step activity, and no patch marker is recorded.
    with monkeypatch.context() as before_the_patch:
        before_the_patch.setattr(
            GraphExecutionEngine, "_uses_durable_sleep", staticmethod(lambda handler: False)
        )
        task_queue = f"tq-{uuid.uuid4()}"
        async with _worker(env.client, task_queue, platform):
            handle = await _start(env.client, task_queue, _single_sleep_flow(HOUR))
            assert (await handle.result())["success"] is True

    assert platform.names().count("execute_step") == 1
    assert "prepare_sleep_step" not in platform.names()
    history = await handle.fetch_history()
    assert not [e for e in history.events if e.event_type == EventType.EVENT_TYPE_MARKER_RECORDED]
    assert not [e for e in history.events if e.event_type == EventType.EVENT_TYPE_TIMER_STARTED]

    # The current engine replays it without a nondeterminism error.
    await Replayer(workflows=[FlowExecutionWorkflow]).replay_workflow(history)


def test_patch_id_is_stable() -> None:
    """Renaming the patch would make every recorded durable sleep nondeterministic."""
    assert _PATCH_DURABLE_GENERAL_SLEEP == "durable-general-sleep"
