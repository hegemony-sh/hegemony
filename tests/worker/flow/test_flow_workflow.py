# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow workflow input compatibility."""

import logging
from types import SimpleNamespace

import pytest

from apps.worker import flow_workflow as flow_workflow_module
from apps.worker.flow_graph_runtime import GraphRuntime
from apps.worker.flow_workflow import FlowInput


def _graph_with_step(step_overrides: dict | None = None) -> dict:
    step = {
        "id": "step-1",
        "type": "step",
        "name": "Step 1",
        "tags": {"phase": "IMPLEMENTATION", "kind": "ACTION"},
        "handler": "actions.noop",
    }
    if step_overrides:
        step.update(step_overrides)
    return {
        "start_node_id": "start",
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            step,
            {"id": "end", "type": "terminal", "name": "End"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "step-1"},
            {"id": "e2", "source": "step-1", "source_outcome": "success", "target": "end"},
        ],
    }


def _flow_input(
    graph: dict,
    *,
    run_id: str = "run-affinity",
    execution_affinity: str = "distributed",
    execution_worker: str = "",
) -> FlowInput:
    return FlowInput(
        run_id=run_id,
        flow_name="Affinity Flow",
        target_devices_by_role={},
        params={},
        graph=graph,
        execution_affinity=execution_affinity,
        execution_worker=execution_worker,
    )


class TestFlowInput:
    """Regression tests for FlowInput defaults."""

    def test_flow_id_defaults_for_legacy_workflow_payloads(self):
        """FlowInput should remain constructible when older payloads omit flow_id."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Legacy Flow",
            target_devices_by_role={},
            params={},
            graph={
                "start_node_id": "start",
                "nodes": [
                    {"id": "start", "type": "start", "name": "Start"},
                    {"id": "end", "type": "terminal", "name": "End"},
                ],
                "edges": [
                    {"id": "e1", "source": "start", "source_outcome": "start", "target": "end"},
                ],
            },
        )

        assert flow_input.flow_id == ""
        assert flow_input.run_name == ""
        assert flow_input.resolved_inputs == {}
        assert flow_input.step_targets_resolved == {}


class TestSharedWorkerResolution:
    """Regression tests for shared/explicit worker assignment validation."""

    @pytest.mark.asyncio
    async def test_explicit_flow_affinity_requires_worker(self):
        """Flow-level explicit affinity must not fall back to auto shared assignment."""
        graph = _graph_with_step()
        runtime = GraphRuntime.compile(graph)
        flow_input = _flow_input(
            graph,
            run_id="run-explicit-flow",
            execution_affinity="explicit",
            execution_worker="",
        )

        with pytest.raises(ValueError, match="run-explicit-flow"):
            await flow_workflow_module.FlowExecutionWorkflow()._resolve_shared_task_queue(
                flow_input,
                runtime,
            )

    @pytest.mark.asyncio
    async def test_explicit_node_affinity_requires_worker(self):
        """Node-level explicit affinity must include its own worker id."""
        graph = _graph_with_step({"execution_affinity": "explicit"})
        runtime = GraphRuntime.compile(graph)
        flow_input = _flow_input(graph, run_id="run-explicit-node")

        with pytest.raises(ValueError, match="run-explicit-node"):
            await flow_workflow_module.FlowExecutionWorkflow()._resolve_shared_task_queue(
                flow_input,
                runtime,
            )

    @pytest.mark.asyncio
    async def test_non_explicit_flow_worker_is_not_used_as_pin(self, monkeypatch):
        """A stale execution_worker on a shared flow must not force explicit pinning."""
        graph = _graph_with_step()
        runtime = GraphRuntime.compile(graph)
        flow_input = _flow_input(
            graph,
            execution_affinity="shared",
            execution_worker="stale-worker-id",
        )
        captured: dict[str, object] = {}

        async def fake_execute_activity(activity, arg, **kwargs):
            captured["requested_worker"] = arg.requested_worker
            return SimpleNamespace(shared_worker_id="w-auto", shared_task_queue="host-q")

        monkeypatch.setattr(
            flow_workflow_module.workflow,
            "execute_activity",
            fake_execute_activity,
        )
        monkeypatch.setattr(flow_workflow_module.workflow, "logger", logging.getLogger(__name__))

        queue = await flow_workflow_module.FlowExecutionWorkflow()._resolve_shared_task_queue(
            flow_input,
            runtime,
        )

        assert queue == "host-q"
        assert captured["requested_worker"] is None


def _pause_step(config: dict | None = None) -> dict:
    return {
        "step_id": "pause-1",
        "step_run_id": "sr-pause-1",
        "name": "Pause 1",
        "tags": {"phase": "IMPLEMENTATION", "kind": "ACTION"},
        "handler": "control.pause",
        "config": config or {},
        "params": {},
    }


def _pause_flow_input() -> FlowInput:
    return FlowInput(
        run_id="run-pause",
        flow_name="Pause Flow",
        target_devices_by_role={},
        params={},
        graph={},
    )


class TestExecutePauseStep:
    """Tests for the pause step (control.pause) workflow method."""

    @pytest.fixture(autouse=True)
    def _new_runs_take_every_patch(self, monkeypatch):
        """Outside a workflow there is no history: run the path a new run takes."""
        monkeypatch.setattr(flow_workflow_module.workflow, "patched", lambda _id: True)

    def _setup(self, monkeypatch, wf):
        """Monkeypatch activity execution; return the recorded calls list."""
        calls: list[tuple[str, list]] = []

        async def fake_execute_activity(activity, *pos, args=None, **kwargs):
            name = getattr(activity, "__name__", str(activity))
            calls.append((name, args if args is not None else list(pos)))
            if activity is flow_workflow_module.update_run_status:
                return SimpleNamespace(notification=None)
            return None

        monkeypatch.setattr(
            flow_workflow_module.workflow, "execute_activity", fake_execute_activity
        )
        monkeypatch.setattr(flow_workflow_module.workflow, "logger", logging.getLogger(__name__))
        return calls

    def _activity_order(self, calls):
        """Activity names in call order, with the pause_wait event and each
        run status write named so their order can be compared."""
        return [
            "pause_wait"
            if name == "emit_run_event" and (args[6] or {}).get("milestone") == "pause_wait"
            else f"{name}:{args[1]}"
            if name == "update_run_status"
            else name
            for name, args in calls
        ]

    def _status_calls(self, calls, activity_name):
        return [args for name, args in calls if name == activity_name]

    @pytest.mark.asyncio
    async def test_resume_completes_step_success(self, monkeypatch):
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)
        captured: dict[str, object] = {}

        async def fake_wait_condition(condition, timeout=None):
            captured["timeout"] = timeout
            # The pause flag must be engaged while waiting
            assert wf._is_paused is True
            assert condition() is False
            # Simulate the resume signal
            wf._is_paused = False
            assert condition() is True

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        result = await wf._execute_pause_step(_pause_step(), _pause_flow_input())

        assert result == {"success": True}
        assert wf._is_paused is False
        # Run status: PAUSED while waiting, RUNNING after resume
        run_statuses = [a[1] for a in self._status_calls(calls, "update_run_status")]
        assert run_statuses == ["PAUSED", "RUNNING"]
        # Step status: RUNNING while waiting, SUCCESS after resume
        step_statuses = [a[1] for a in self._status_calls(calls, "update_step_status")]
        assert step_statuses == ["RUNNING", "SUCCESS"]
        # No timeout configured -> wait indefinitely
        assert captured["timeout"] is None
        # Monitors untouched by default
        assert not self._status_calls(calls, "pause_run_monitors")
        assert not self._status_calls(calls, "resume_run_monitors")

    @pytest.mark.asyncio
    async def test_timeout_fails_step_and_clears_pause_flag(self, monkeypatch):
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)
        captured: dict[str, object] = {}

        async def fake_wait_condition(condition, timeout=None):
            captured["timeout"] = timeout
            raise TimeoutError()

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        result = await wf._execute_pause_step(
            _pause_step({"timeout_seconds": 300}), _pause_flow_input()
        )

        assert result == {
            "success": False,
            "failed_at_step_id": "pause-1",
            "error": "Pause timed out",
        }
        # Critical: the pause flag must be cleared, otherwise the engine
        # loop's _wait_if_paused check would deadlock the run
        assert wf._is_paused is False
        assert captured["timeout"] == flow_workflow_module.timedelta(seconds=300)
        run_status_calls = self._status_calls(calls, "update_run_status")
        assert run_status_calls[0][1] == "PAUSED"
        assert run_status_calls[-1][1] == "FAILED"
        assert run_status_calls[-1][3] == "pause-1"  # failed_at_step_id
        step_statuses = [a[1] for a in self._status_calls(calls, "update_step_status")]
        assert step_statuses == ["RUNNING", "FAILED"]

    @pytest.mark.asyncio
    async def test_timeout_puts_a_run_that_goes_on_back_to_running(self, monkeypatch):
        """With somewhere to go, the timeout fails the step and not the run:
        no FAILED status, and the monitors the step paused run again."""
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)

        async def fake_wait_condition(condition, timeout=None):
            raise TimeoutError()

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        result = await wf._execute_pause_step(
            _pause_step({"timeout_seconds": 300, "pause_monitors": True}),
            _pause_flow_input(),
            run_goes_on=True,
        )

        assert result == {"success": False, "error": "Pause timed out"}
        assert self._status_calls(calls, "update_run_status") == [
            ["run-pause", "PAUSED", None, None],
            ["run-pause", "RUNNING", None, None],
        ]
        step_statuses = [a[1] for a in self._status_calls(calls, "update_step_status")]
        assert step_statuses == ["RUNNING", "FAILED"]
        assert self._status_calls(calls, "resume_run_monitors") == [["run-pause"]]
        assert wf._monitors_paused is False
        assert wf._is_paused is False

    @pytest.mark.asyncio
    async def test_pause_monitors_config_pauses_and_resumes_monitors(self, monkeypatch):
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)

        async def fake_wait_condition(condition, timeout=None):
            # Monitors must already be paused before the wait begins
            assert wf._monitors_paused is True
            wf._is_paused = False

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        result = await wf._execute_pause_step(
            _pause_step({"pause_monitors": True}), _pause_flow_input()
        )

        assert result == {"success": True}
        assert wf._monitors_paused is False
        assert self._status_calls(calls, "pause_run_monitors") == [["run-pause"]]
        assert self._status_calls(calls, "resume_run_monitors") == [["run-pause"]]

    @pytest.mark.asyncio
    async def test_custom_message_is_emitted(self, monkeypatch):
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)

        async def fake_wait_condition(condition, timeout=None):
            wf._is_paused = False

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        await wf._execute_pause_step(
            _pause_step({"message": "Check the router LEDs"}), _pause_flow_input()
        )

        pause_events = [
            args
            for args in self._status_calls(calls, "emit_run_event")
            if args[4] == "log" and "Run paused" in args[5]
        ]
        assert len(pause_events) == 1
        assert "Check the router LEDs" in pause_events[0][5]
        assert pause_events[0][6]["message"] == "Check the router LEDs"
        # Milestone marker lets the run page surface the banner
        assert pause_events[0][6]["milestone"] == "pause_wait"

    @pytest.mark.asyncio
    async def test_pause_wait_event_is_recorded_before_the_run_shows_paused(self, monkeypatch):
        """The resume route reads the newest pause event to choose whether to
        send run.resumed. A resume can come as soon as the run shows PAUSED,
        so the pause_wait event must already exist then: otherwise an earlier
        step-mode pause is still the newest and run.resumed is wrongly dropped."""
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)

        async def fake_wait_condition(condition, timeout=None):
            wf._is_paused = False

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        await wf._execute_pause_step(_pause_step({}), _pause_flow_input())

        names = self._activity_order(calls)
        assert names.index("pause_wait") < names.index("update_run_status:PAUSED")

    @pytest.mark.asyncio
    async def test_run_paused_before_the_patch_replays_the_old_order(self, monkeypatch):
        """A run that paused on the old code recorded the PAUSED status first;
        replaying it must issue the activities in that order again."""
        wf = flow_workflow_module.FlowExecutionWorkflow()
        calls = self._setup(monkeypatch, wf)
        monkeypatch.setattr(flow_workflow_module.workflow, "patched", lambda _id: False)

        async def fake_wait_condition(condition, timeout=None):
            wf._is_paused = False

        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)

        await wf._execute_pause_step(_pause_step({}), _pause_flow_input())

        names = self._activity_order(calls)
        assert names.index("update_run_status:PAUSED") < names.index("pause_wait")

    @pytest.mark.asyncio
    async def test_node_notification_templates_override_flow_templates(self, monkeypatch):
        wf = flow_workflow_module.FlowExecutionWorkflow()
        dispatched: list[dict | None] = []

        async def fake_execute_activity(activity, *pos, args=None, **kwargs):
            if activity is flow_workflow_module.update_run_status:
                status = (args or list(pos))[1]
                if status == "PAUSED":
                    return SimpleNamespace(
                        notification={
                            "event": "run.paused",
                            "destinations": [],
                            "notification_templates": {"body": "flow-body"},
                            "default_notification_templates": {"title": "d", "body": "d"},
                        }
                    )
                return SimpleNamespace(notification=None)
            return None

        async def record_dispatch(run_id, notification_info):
            dispatched.append(notification_info)

        async def fake_wait_condition(condition, timeout=None):
            wf._is_paused = False

        monkeypatch.setattr(
            flow_workflow_module.workflow, "execute_activity", fake_execute_activity
        )
        monkeypatch.setattr(flow_workflow_module.workflow, "wait_condition", fake_wait_condition)
        monkeypatch.setattr(flow_workflow_module.workflow, "logger", logging.getLogger(__name__))
        monkeypatch.setattr(wf, "_dispatch_notifications_if_needed", record_dispatch)

        result = await wf._execute_pause_step(
            _pause_step({"notification_title_template": "node-title"}), _pause_flow_input()
        )

        assert result == {"success": True}
        paused_dispatch = dispatched[0]
        assert paused_dispatch is not None
        # Node title overrides; flow body override is preserved
        assert paused_dispatch["notification_templates"] == {
            "title": "node-title",
            "body": "flow-body",
        }
        assert paused_dispatch["default_notification_templates"] == {"title": "d", "body": "d"}
