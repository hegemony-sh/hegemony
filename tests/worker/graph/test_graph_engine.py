# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the graph execution engine module.

These tests verify the structural correctness of the engine components
without requiring Temporal. They focus on:
- GraphExecutionState helper methods
- Token state management
- Queue operations
- Activity tracking
"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import AliasChoices, BaseModel, Field
from temporalio.exceptions import (
    ActivityError,
    CancelledError as TemporalCancelledError,
    RetryState,
    TimeoutError as TemporalTimeoutError,
    TimeoutType,
)

from apps.worker.flow_activities import (
    CreateStepRunInput,
    StepInput,
    emit_run_event,
    execute_step,
    update_step_status,
)
from apps.worker.flow_graph_runtime import DEFAULT_MAX_PARALLELISM, Token, TokenState
from apps.worker.flow_workflow import FlowInput
from apps.worker.graph_engine.engine import (
    _PATCH_FOREGROUND_STEP_ACTIVITY_ERROR,
    CONTAINER_STEP_HEARTBEAT_TIMEOUT_SECONDS,
    STEP_HEARTBEAT_TIMEOUT_SECONDS,
    GraphExecutionEngine,
)
from apps.worker.graph_engine.state import GraphExecutionState
from apps.worker.graph_engine.types import EngineContext
from packages.core.enums import StepStatus


class TestGraphExecutionState:
    """Tests for GraphExecutionState helper methods."""

    def test_enqueue_dequeue_fifo_order(self) -> None:
        """Verify ready_queue maintains FIFO order."""
        state = GraphExecutionState()

        state.enqueue("node1", None)
        state.enqueue("node2", None)
        state.enqueue("node3", None)

        result1 = state.dequeue()
        result2 = state.dequeue()
        result3 = state.dequeue()
        result4 = state.dequeue()

        assert result1 == ("node1", None)
        assert result2 == ("node2", None)
        assert result3 == ("node3", None)
        assert result4 is None  # Empty queue returns None

    def test_enqueue_with_token(self) -> None:
        """Verify enqueue preserves token association."""
        state = GraphExecutionState()
        token = Token.create("fork1", "step1")

        state.enqueue("step1", token)

        result = state.dequeue()
        assert result is not None
        node_id, tok = result
        assert node_id == "step1"
        assert tok is token
        assert tok.source_fork_id == "fork1"

    def test_enqueue_many(self) -> None:
        """Verify enqueue_many adds all items to queue."""
        state = GraphExecutionState()

        nodes = [("a", None), ("b", None), ("c", None)]
        state.enqueue_many(nodes)

        assert state.has_ready_nodes()
        assert len(state.ready_queue) == 3

    def test_has_ready_nodes(self) -> None:
        """Verify has_ready_nodes reflects queue state."""
        state = GraphExecutionState()

        assert not state.has_ready_nodes()

        state.enqueue("node1", None)
        assert state.has_ready_nodes()

        state.dequeue()
        assert not state.has_ready_nodes()

    def test_bump_visit_increments_correctly(self) -> None:
        """Verify bump_visit increments and returns correct count."""
        state = GraphExecutionState()

        # First visit
        count1 = state.bump_visit("node1")
        assert count1 == 1
        assert state.visit_counts["node1"] == 1

        # Second visit
        count2 = state.bump_visit("node1")
        assert count2 == 2
        assert state.visit_counts["node1"] == 2

        # Different node
        count3 = state.bump_visit("node2")
        assert count3 == 1
        assert state.visit_counts["node2"] == 1

    def test_get_exec_key_format(self) -> None:
        """Verify exec_key format is node_id_visitcount."""
        state = GraphExecutionState()

        # Before any visit
        key1 = state.get_exec_key("step1")
        assert key1 == "step1_0"

        # After first visit
        state.bump_visit("step1")
        key2 = state.get_exec_key("step1")
        assert key2 == "step1_1"

    def test_increment_executions(self) -> None:
        """Verify total_executions increments correctly."""
        state = GraphExecutionState()

        assert state.total_executions == 0

        count1 = state.increment_executions()
        assert count1 == 1
        assert state.total_executions == 1

        count2 = state.increment_executions()
        assert count2 == 2
        assert state.total_executions == 2

    def test_mark_terminal(self) -> None:
        """Verify terminal state is marked correctly."""
        state = GraphExecutionState()

        assert not state.terminal_reached
        assert state.terminal_node_id is None
        assert state.terminal_outcome is None

        state.mark_terminal("terminal_success", "success")

        assert state.terminal_reached
        assert state.terminal_node_id == "terminal_success"
        assert state.terminal_outcome == "success"


class TestActivityTracking:
    """Tests for activity tracking in GraphExecutionState."""

    def test_track_and_pop_activity(self) -> None:
        """Verify activity tracking add/remove."""
        state = GraphExecutionState()
        handle = object()  # Mock handle

        state.track_activity("step1_1", handle, branch_id="token123")

        assert "step1_1" in state.active_activities
        assert state.active_activities["step1_1"] is handle
        assert state.activity_to_branch["step1_1"] == "token123"

        popped = state.pop_activity("step1_1")
        assert popped is handle
        assert "step1_1" not in state.active_activities
        assert "step1_1" not in state.activity_to_branch

    def test_pop_nonexistent_activity(self) -> None:
        """Verify pop_activity returns None for missing key."""
        state = GraphExecutionState()

        result = state.pop_activity("nonexistent")
        assert result is None

    def test_track_parallel_activity(self) -> None:
        """Verify parallel activity tracking includes step_data and token."""
        state = GraphExecutionState()
        handle = object()
        token = Token.create("fork1", "step1")
        step_data = {"step_id": "step1", "handler": "test.handler"}

        state.track_parallel_activity("step1_1", handle, step_data, token, branch_id=token.id)

        assert "step1_1" in state.pending_parallel
        h, s, t = state.pending_parallel["step1_1"]
        assert h is handle
        assert s is step_data
        assert t is token

        # Also tracked in active_activities
        assert "step1_1" in state.active_activities

    def test_pop_parallel_activity(self) -> None:
        """Verify pop_parallel_activity removes from all tracking dicts."""
        state = GraphExecutionState()
        handle = object()
        step_data = {"step_id": "step1"}

        state.track_parallel_activity("step1_1", handle, step_data, None)

        result = state.pop_parallel_activity("step1_1")
        assert result is not None
        h, s, t = result
        assert h is handle
        assert s is step_data
        assert t is None

        # Removed from both dicts
        assert "step1_1" not in state.pending_parallel
        assert "step1_1" not in state.active_activities

    def test_track_until_join_monitor(self) -> None:
        """Verify until-join monitor tracking."""
        state = GraphExecutionState()
        handle = object()
        step_data = {"step_id": "monitor1", "handler": "monitor.connectivity"}
        termination_joins = ["join1", "join2"]

        state.track_until_join_monitor("monitor1", handle, step_data, termination_joins)

        assert "monitor1" in state.until_join_monitors
        h, s = state.until_join_monitors["monitor1"]
        assert h is handle
        assert s is step_data

        # Check termination mappings
        assert "monitor1" in state.get_monitors_for_join("join1")
        assert "monitor1" in state.get_monitors_for_join("join2")

    def test_until_join_monitor_without_edge_does_not_block_run_completion(self) -> None:
        """An unconnected monitor remains tracked for cleanup without blocking idle."""
        state = GraphExecutionState()
        handle = object()
        step_data = {"step_id": "monitor1", "handler": "monitor.connectivity"}

        state.track_until_join_monitor("monitor1", handle, step_data, [])

        assert "monitor1" in state.until_join_monitors
        assert state.monitors_by_termination_target == {}
        assert state.is_idle()

    def test_pop_until_join_monitor(self) -> None:
        """Verify until-join monitor removal cleans up mappings."""
        state = GraphExecutionState()
        handle = object()
        step_data = {"step_id": "monitor1", "handler": "monitor.connectivity"}

        state.track_until_join_monitor("monitor1", handle, step_data, ["join1"])
        result = state.pop_until_join_monitor("monitor1")

        assert result is not None
        assert "monitor1" not in state.until_join_monitors
        assert state.get_monitors_for_join("join1") == []


class TestJoinStateTracking:
    """Tests for join state management."""

    def test_get_or_create_join_state_creates_new(self) -> None:
        """Verify join state is created when it doesn't exist."""
        state = GraphExecutionState()

        join_state = state.get_or_create_join_state("join1", expected_count=3)

        assert join_state is not None
        assert join_state.join_node_id == "join1"
        assert join_state.expected_count == 3
        assert "join1" in state.join_states

    def test_get_or_create_join_state_returns_existing(self) -> None:
        """Verify existing join state is returned."""
        state = GraphExecutionState()

        join1 = state.get_or_create_join_state("join1", expected_count=3)
        join2 = state.get_or_create_join_state("join1", expected_count=5)

        assert join1 is join2
        # Expected count should remain 3 (first creation)
        assert join1.expected_count == 3

    def test_clear_join_state(self) -> None:
        """Verify join state is cleared."""
        state = GraphExecutionState()

        state.get_or_create_join_state("join1", expected_count=2)
        assert "join1" in state.join_states

        state.clear_join_state("join1")
        assert "join1" not in state.join_states


class TestApprovalTracking:
    """Tests for approval tracking."""

    def test_track_pending_approval(self) -> None:
        """Verify pending approval tracking."""
        state = GraphExecutionState()
        step_data = {"step_id": "approval1"}
        token = Token.create("fork1", "approval1")

        state.track_pending_approval("approval123", step_data, token, timeout_seconds=300)

        assert "approval123" in state.pending_approval_branches
        s, t, timeout = state.pending_approval_branches["approval123"]
        assert s is step_data
        assert t is token
        assert timeout == 300

    def test_pop_pending_approval(self) -> None:
        """Verify pop_pending_approval removes and returns."""
        state = GraphExecutionState()
        step_data = {"step_id": "approval1"}

        state.track_pending_approval("approval123", step_data, None, timeout_seconds=None)

        result = state.pop_pending_approval("approval123")
        assert result is not None
        s, t, timeout = result
        assert s is step_data
        assert t is None
        assert timeout is None

        assert "approval123" not in state.pending_approval_branches


class TestStatusChecks:
    """Tests for status check helper methods."""

    def test_has_pending_work_empty(self) -> None:
        """Verify has_pending_work returns False when all empty."""
        state = GraphExecutionState()

        assert not state.has_pending_work()

    def test_has_pending_work_with_ready_queue(self) -> None:
        """Verify has_pending_work returns True with queued nodes."""
        state = GraphExecutionState()
        state.enqueue("node1", None)

        assert state.has_pending_work()

    def test_has_pending_work_with_active_activities(self) -> None:
        """Verify has_pending_work returns True with active activities."""
        state = GraphExecutionState()
        state.track_activity("step1_1", object())

        assert state.has_pending_work()

    def test_is_idle_true(self) -> None:
        """Verify is_idle returns True when all collections empty."""
        state = GraphExecutionState()

        assert state.is_idle()

    def test_is_idle_false_with_pending(self) -> None:
        """Verify is_idle returns False with any pending work."""
        state = GraphExecutionState()
        state.track_pending_approval("app1", {}, None, None)

        assert not state.is_idle()

    def test_activity_count(self) -> None:
        """Verify activity_count returns correct count."""
        state = GraphExecutionState()

        assert state.activity_count() == 0

        state.track_activity("a", object())
        assert state.activity_count() == 1

        state.track_activity("b", object())
        assert state.activity_count() == 2

        state.pop_activity("a")
        assert state.activity_count() == 1


class TestEngineContext:
    """Tests for EngineContext dataclass."""

    def test_engine_context_immutable(self) -> None:
        """Verify EngineContext is frozen (immutable)."""
        ctx = EngineContext(
            run_id="run123",
            flow_name="test_flow",
            run_name="Test Run",
        )

        with pytest.raises(AttributeError):  # FrozenInstanceError
            ctx.run_id = "changed"  # type: ignore[misc]  # intentionally testing immutability

    def test_engine_context_defaults(self) -> None:
        """Verify EngineContext default values."""
        ctx = EngineContext(
            run_id="run123",
            flow_name="test_flow",
        )

        assert ctx.run_name == ""
        assert ctx.target_devices_by_role == {}
        assert ctx.params == {}
        assert ctx.max_total_node_executions == 200
        assert ctx.max_parallelism == DEFAULT_MAX_PARALLELISM


class TestGraphExecutionEngineStepInput:
    """Tests for building worker activity input from resolved graph targets."""

    def test_step_runtime_config_ignores_run_container_config(self) -> None:
        step_config = GraphExecutionEngine._step_runtime_config(
            {
                "handler": "container.run",
                "config": {"privileged": True, "image": "ignored:latest"},
                "params": {"image": "alpine:3.20"},
            }
        )

        assert step_config == {"image": "alpine:3.20"}

    def test_step_runtime_config_preserves_legacy_merge_for_other_handlers(self) -> None:
        step_config = GraphExecutionEngine._step_runtime_config(
            {
                "handler": "netcli.collect_evidence",
                "config": {"commands": ["show version"], "timeout_seconds": 10},
                "params": {"timeout_seconds": 20},
            }
        )

        assert step_config == {"commands": ["show version"], "timeout_seconds": 20}

    def test_resolve_step_timeout_uses_flow_default_when_override_missing(self) -> None:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Timeout Flow",
            target_devices_by_role={},
            params={},
            graph={},
            step_timeout_seconds=900,
        )
        engine = GraphExecutionEngine(wf=object(), runtime=object(), flow_input=flow_input)  # type: ignore[arg-type]

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {}},
                "netcli.collect_evidence",
                {},
            )
            == 900
        )

    def test_resolve_step_timeout_prefers_step_override_over_flow_default(self) -> None:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Timeout Flow",
            target_devices_by_role={},
            params={},
            graph={},
            step_timeout_seconds=900,
        )
        engine = GraphExecutionEngine(wf=object(), runtime=object(), flow_input=flow_input)  # type: ignore[arg-type]

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 120}},
                "netcli.collect_evidence",
                {},
            )
            == 120
        )

    def test_resolve_step_timeout_preserves_upgrade_default_without_flow_default(self) -> None:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Upgrade Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )
        engine = GraphExecutionEngine(wf=object(), runtime=object(), flow_input=flow_input)  # type: ignore[arg-type]

        assert (
            engine._resolve_step_timeout_seconds({"policy": {}}, "acme.upgrade.thing", {}) == 7200
        )

    def test_long_steps_notice_a_dead_worker_before_their_timeout(self) -> None:
        """A step longer than the heartbeat limit gets it, not its step timeout."""
        for handler in ("flow.run", "acme.upgrade.thing", "netcli.collect_evidence"):
            assert GraphExecutionEngine._get_activity_heartbeat_timeout(handler, 7200) == timedelta(
                seconds=STEP_HEARTBEAT_TIMEOUT_SECONDS
            )
        # Raised by the step's own settings, a short handler's step gets it too.
        assert GraphExecutionEngine._get_activity_heartbeat_timeout(
            "netcli.collect_evidence", 900
        ) == timedelta(seconds=STEP_HEARTBEAT_TIMEOUT_SECONDS)
        # A step that times out before the limit would trip needs none.
        for handler in ("flow.run", "netcli.collect_evidence"):
            assert GraphExecutionEngine._get_activity_heartbeat_timeout(handler, 300) is None
            assert (
                GraphExecutionEngine._get_activity_heartbeat_timeout(
                    handler, STEP_HEARTBEAT_TIMEOUT_SECONDS - 30
                )
                is None
            )

    @pytest.mark.asyncio
    async def test_execute_foreground_step_uses_heartbeat_helper_for_run_flow(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Nested Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )
        engine = GraphExecutionEngine(wf=object(), runtime=object(), flow_input=flow_input)  # type: ignore[arg-type]

        execute_kwargs: list[dict[str, object]] = []

        async def _fake_execute_activity(activity, *args, **kwargs):
            if activity is execute_step:
                execute_kwargs.append(kwargs)
                return SimpleNamespace(
                    success=True,
                    summary="child complete",
                    metrics={},
                    output={},
                    error=None,
                )
            return None

        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.execute_activity",
            _fake_execute_activity,
        )

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-1",
            step_id="launch-child",
            name="Launch Child",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="flow.run",
            config={},
            params={},
            timeout_seconds=300,
            target_devices_by_role={},
            target_roles=[],
            target_selectors=[],
            step_target_ips=[],
            flow_name="Nested Flow",
            run_name="Nested Flow Run",
            resolved_inputs={},
            mounted_files=None,
            shared_workspace=False,
        )

        outcome, token = await engine._execute_foreground_step(
            GraphExecutionState(),
            {
                "step_run_id": "step-run-1",
                "name": "Launch Child",
                "tags": {"phase": "IMPLEMENTATION"},
            },
            "launch-child",
            None,
            "launch-child_1",
            step_input,
            7200,
            1,
            "flow.run",
        )

        assert outcome == "success"
        assert token is None
        assert execute_kwargs[0]["heartbeat_timeout"] == timedelta(
            seconds=STEP_HEARTBEAT_TIMEOUT_SECONDS
        )

    @staticmethod
    def _activity_error(cause: BaseException) -> ActivityError:
        error = ActivityError(
            "Activity task timed out",
            scheduled_event_id=1,
            started_event_id=2,
            identity="worker",
            activity_type="execute_step",
            activity_id="1",
            retry_state=RetryState.TIMEOUT,
        )
        error.__cause__ = cause
        return error

    async def _run_foreground_step_raising(
        self,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
        *,
        patched: bool = True,
        run_cancelled: bool = False,
    ) -> tuple[tuple[str, Token | None], list[tuple[object, list[object]]], list[str]]:
        """Run a foreground step whose execute_step activity raises ``error``."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )
        engine = GraphExecutionEngine(wf=object(), runtime=object(), flow_input=flow_input)  # type: ignore[arg-type]
        calls: list[tuple[object, list[object]]] = []
        patch_calls: list[str] = []

        cancellation_reasons: list[str | None] = [None]

        async def _fake_execute_activity(activity, *args, **kwargs):
            if activity is execute_step:
                if run_cancelled:
                    cancellation_reasons.append("")
                raise error
            calls.append((activity, list(kwargs.get("args", args))))
            return None

        def _fake_patched(patch_id: str) -> bool:
            patch_calls.append(patch_id)
            return patched

        base = "apps.worker.graph_engine.engine.workflow"
        monkeypatch.setattr(f"{base}.execute_activity", _fake_execute_activity)
        monkeypatch.setattr(f"{base}.patched", _fake_patched)
        monkeypatch.setattr(f"{base}.cancellation_reason", lambda: cancellation_reasons[-1])
        monkeypatch.setattr(f"{base}.logger", SimpleNamespace(error=lambda *a, **k: None))

        step_input = StepInput(
            run_id="run-123",
            flow_id="flow-123",
            step_run_id="step-run-1",
            step_id="slow-step",
            name="Slow Step",
            tags={"phase": "IMPLEMENTATION", "kind": "ACTION"},
            handler="shell.execute",
            config={},
            params={},
            timeout_seconds=60,
            target_devices_by_role={},
            target_roles=[],
            target_selectors=[],
            step_target_ips=[],
            flow_name="Flow",
            run_name="Flow Run",
            resolved_inputs={},
            mounted_files=None,
            shared_workspace=False,
        )
        token = Token(current_node_id="slow-step")
        result = await engine._execute_foreground_step(
            GraphExecutionState(),
            {"step_run_id": "step-run-1", "name": "Slow Step", "tags": {"phase": "IMPLEMENTATION"}},
            "slow-step",
            token,
            "slow-step_1",
            step_input,
            60,
            1,
            "shell.execute",
        )
        return result, calls, patch_calls

    @pytest.mark.asyncio
    async def test_foreground_step_activity_timeout_fails_the_step(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A timed-out step takes its failure edge instead of failing the run."""
        error = self._activity_error(
            TemporalTimeoutError(
                "activity StartToClose timeout",
                type=TimeoutType.START_TO_CLOSE,
                last_heartbeat_details=[],
            )
        )

        (outcome, token), calls, patch_calls = await self._run_foreground_step_raising(
            monkeypatch, error
        )

        assert outcome == "failure"
        assert token is not None
        assert token.state == TokenState.FAILED
        assert token.result == {"outcome": "failure", "node_id": "slow-step"}
        assert patch_calls == [_PATCH_FOREGROUND_STEP_ACTIVITY_ERROR]
        status_args = next(args for activity, args in calls if activity is update_step_status)
        text = "Activity task timed out: activity StartToClose timeout"
        assert status_args == ["step-run-1", StepStatus.FAILED.value, text, None]
        event_args = next(args for activity, args in calls if activity is emit_run_event)
        assert event_args[4] == "error"
        assert event_args[5] == f"Step 'Slow Step' failed: {text}"

    @pytest.mark.asyncio
    async def test_foreground_step_activity_error_before_the_patch_fails_the_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A run recorded before the patch replays as it ran: the error ends the run."""
        error = self._activity_error(
            TemporalTimeoutError(
                "activity Heartbeat timeout",
                type=TimeoutType.HEARTBEAT,
                last_heartbeat_details=[],
            )
        )

        with pytest.raises(ActivityError):
            await self._run_foreground_step_raising(monkeypatch, error, patched=False)

    @pytest.mark.asyncio
    async def test_foreground_step_activity_cancellation_still_cancels(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        error = self._activity_error(TemporalCancelledError("cancelled"))

        with pytest.raises(ActivityError):
            await self._run_foreground_step_raising(monkeypatch, error, run_cancelled=True)

    def test_build_step_input_defaults_run_container_artifacts_to_upstream_steps(self) -> None:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Container Flow",
            target_devices_by_role={},
            params={},
            graph={
                "nodes": [
                    {"id": "start", "type": "start"},
                    {"id": "prep-step", "type": "step"},
                    {"id": "approval-step", "type": "approval"},
                    {"id": "container-step", "type": "step"},
                ],
                "edges": [
                    {"source": "start", "source_outcome": "start", "target": "prep-step"},
                    {
                        "source": "prep-step",
                        "source_outcome": "success",
                        "target": "approval-step",
                    },
                    {
                        "source": "approval-step",
                        "source_outcome": "approved",
                        "target": "container-step",
                    },
                ],
            },
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "container-step",
                "step_run_id": "step-run-1",
                "tags": {"phase": "IMPLEMENTATION", "kind": "ACTION"},
                "handler": "container.run",
                "params": {"image": "alpine:3.20"},
                "target_selectors": [],
            },
            "container-step",
            "Run Container",
        )

        assert step_input.config["mounted_artifacts"] == ["prep-step"]
        assert step_input.config["mounted_step_outputs"] == ["prep-step"]

    def test_build_step_input_includes_step_target_ips(self) -> None:
        """IP selectors resolved by API are forwarded as step_target_ips."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Inventory Flow",
            target_devices_by_role={},
            params={},
            graph={"nodes": [], "edges": []},
            step_targets_resolved={
                "step-1": {"ips": ["10.0.0.1", "10.0.0.2"]},
            },
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "step-1",
                "step_run_id": "step-run-1",
                "tags": {"phase": "VERIFY", "kind": "CHECK"},
                "handler": "checks.connectivity_tcp",
                "config": {},
                "params": {},
                "target_selectors": [
                    {"type": "ip", "addresses": ["10.0.0.1", "10.0.0.2"]},
                ],
            },
            "step-1",
            "Check IP Targets",
        )

        assert step_input.step_target_ips == ["10.0.0.1", "10.0.0.2"]
        assert step_input.target_roles == []

    def test_build_step_input_carries_the_flow_version(self) -> None:
        """A step's notifications can show the flow version only if the step gets it."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Tests",
            flow_version=4,
            target_devices_by_role={},
            params={},
            graph={"nodes": [], "edges": []},
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "notify",
                "step_run_id": "step-run-1",
                "tags": {},
                "handler": "flow.notify",
                "config": {},
                "params": {},
                "target_selectors": [],
            },
            "notify",
            "Notify",
        )

        assert step_input.flow_version == 4

    def test_build_step_input_carries_the_step_transport(self) -> None:
        """A step's transport override reaches connect() only if the step gets it."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Tests",
            target_devices_by_role={},
            params={},
            graph={"nodes": [], "edges": []},
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "show",
                "step_run_id": "step-run-1",
                "handler": "cli.show",
                "config": {},
                "params": {},
                "target_selectors": [],
                "transport": "asyncssh",
            },
            "show",
            "Show",
        )

        assert step_input.transport == "asyncssh"

    def test_build_step_input_carries_the_literal_inputs(self) -> None:
        """A webhook's values stay unrendered only if the step learns which they are."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Hooked Flow",
            target_devices_by_role={},
            params={"message": "{{ run_id }}"},
            graph={"nodes": [], "edges": []},
            resolved_inputs={"message": "{{ run_id }}"},
            literal_input_keys=["message"],
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "step-1",
                "step_run_id": "step-run-1",
                "handler": "core.log",
                "config": {},
                "params": {},
                "target_selectors": [],
            },
            "step-1",
            "Log",
        )

        assert step_input.literal_input_keys == ["message"]

    def test_build_step_input_ignores_non_dict_step_target_resolution(self) -> None:
        """Malformed resolved target payloads should not crash worker input building."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Inventory Flow",
            target_devices_by_role={},
            params={},
            graph={"nodes": [], "edges": []},
            step_targets_resolved={"step-1": ["not", "a", "mapping"]},  # type: ignore[dict-item]
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "step-1",
                "step_run_id": "step-run-1",
                "tags": {"phase": "VERIFY", "kind": "CHECK"},
                "handler": "checks.connectivity_tcp",
                "config": {},
                "params": {},
                "target_selectors": [],
            },
            "step-1",
            "Malformed Resolution",
        )

        assert step_input.step_target_ips == []

    def test_build_step_input_empty_when_step_resolution_absent(self) -> None:
        """Pure-role steps have no step_targets_resolved entry; ips list stays empty."""
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Inventory Flow",
            target_devices_by_role={"primary": [{"id": "role-dev"}]},
            params={},
            graph={"nodes": [], "edges": []},
            step_targets_resolved={},
        )
        engine = GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

        step_input = engine._build_step_input(
            {
                "id": "step-1",
                "step_run_id": "step-run-1",
                "tags": {"phase": "VERIFY", "kind": "CHECK"},
                "handler": "checks.connectivity_tcp",
                "config": {},
                "params": {},
                "target_selectors": [{"type": "role", "role": "primary"}],
            },
            "step-1",
            "Check Role Targets",
        )

        assert step_input.step_target_ips == []
        assert step_input.target_roles == ["primary"]


class TestExecutionAffinityRouting:
    """Tests for step task-queue routing based on execution affinity."""

    class _StubRuntime:
        def __init__(self, affinities: dict[str, str | None]) -> None:
            self._affinities = affinities

        def get_node_affinity(self, node_id: str) -> str | None:
            return self._affinities.get(node_id)

    def _engine(self, affinity: str, shared_task_queue: str | None, node_affinities=None):
        flow_input = FlowInput(
            run_id="run-affinity",
            flow_name="Affinity Flow",
            target_devices_by_role={},
            params={},
            graph={"nodes": [], "edges": []},
            execution_affinity=affinity,
        )
        runtime = self._StubRuntime(node_affinities or {})
        return GraphExecutionEngine(
            wf=object(),  # type: ignore[arg-type]
            runtime=runtime,  # type: ignore[arg-type]
            flow_input=flow_input,
            shared_task_queue=shared_task_queue,
        )

    def test_distributed_returns_no_task_queue(self) -> None:
        engine = self._engine("distributed", shared_task_queue=None)
        assert engine._resolve_step_task_queue("step-1") is None

    def test_shared_flow_routes_to_shared_queue(self) -> None:
        engine = self._engine("shared", shared_task_queue="hegemony-host-worker-a")
        assert engine._resolve_step_task_queue("step-1") == "hegemony-host-worker-a"

    def test_shared_flow_without_queue_falls_back(self) -> None:
        engine = self._engine("shared", shared_task_queue=None)
        assert engine._resolve_step_task_queue("step-1") is None

    def test_node_override_shared_in_distributed_flow(self) -> None:
        engine = self._engine(
            "distributed",
            shared_task_queue="hegemony-host-worker-a",
            node_affinities={"step-1": "shared"},
        )
        assert engine._resolve_step_task_queue("step-1") == "hegemony-host-worker-a"
        assert engine._resolve_step_task_queue("step-2") is None

    def test_node_override_distributed_in_shared_flow(self) -> None:
        engine = self._engine(
            "shared",
            shared_task_queue="hegemony-host-worker-a",
            node_affinities={"step-1": "distributed"},
        )
        assert engine._resolve_step_task_queue("step-1") is None
        assert engine._resolve_step_task_queue("step-2") == "hegemony-host-worker-a"


class TestHandlerDefaultTimeoutMetadata:
    """Registry-declared default_timeout_seconds wins over the id heuristic."""

    def test_metadata_timeout_overrides_heuristic(self) -> None:
        from packages.core.step_handlers import registry as step_handler_registry

        class MetadataTimeoutHandler:
            handler_id = "acme.slowop"
            supported_kinds = ("ACTION",)
            default_timeout_seconds = 1234

        step_handler_registry.register_handler_class(MetadataTimeoutHandler)
        try:
            assert GraphExecutionEngine._get_handler_default_timeout("acme.slowop") == 1234
            # Longer than the heartbeat limit => heartbeat treatment
            assert GraphExecutionEngine._get_activity_heartbeat_timeout(
                "acme.slowop", 1234
            ) == timedelta(seconds=STEP_HEARTBEAT_TIMEOUT_SECONDS)
        finally:
            step_handler_registry._HANDLER_TYPES.pop("acme.slowop", None)

    def test_container_backed_steps_get_a_short_heartbeat_timeout(self) -> None:
        """A dead worker is noticed in two minutes, not at the step's timeout."""
        from packages.core.step_handlers import registry as step_handler_registry

        class ToolHandler:
            handler_id = "acme.tool"
            supported_kinds = ("ACTION",)
            default_timeout_seconds = 3600
            container_backed = True

        step_handler_registry.register_handler_class(ToolHandler)
        try:
            for handler in ("container.run", "acme.tool"):
                assert GraphExecutionEngine._get_activity_heartbeat_timeout(
                    handler, 3600
                ) == timedelta(seconds=CONTAINER_STEP_HEARTBEAT_TIMEOUT_SECONDS)
            # Never longer than the step's own time plus the activity's margin.
            assert GraphExecutionEngine._get_activity_heartbeat_timeout(
                "container.run", 30
            ) == timedelta(seconds=60)
        finally:
            step_handler_registry._HANDLER_TYPES.pop("acme.tool", None)

    def test_unknown_handler_falls_back_to_id_heuristic(self) -> None:
        # Wheels predating the metadata field keep the legacy behavior.
        assert GraphExecutionEngine._get_handler_default_timeout("acme.upgrade.thing") == 7200
        assert GraphExecutionEngine._get_handler_default_timeout("acme.quickop") == 300
        assert GraphExecutionEngine._get_activity_heartbeat_timeout("acme.quickop", 300) is None


@pytest.fixture
def own_limit_handlers() -> Iterator[None]:
    """Register handlers with and without a declared own time limit."""
    from packages.core.step_handlers import registry as step_handler_registry

    class OwnLimitHandler:
        handler_id = "acme.ownlimit"
        supported_kinds = ("ACTION",)
        run_timeout_field = "timeout_seconds"

    class WideMarginHandler:
        handler_id = "acme.widemargin"
        supported_kinds = ("ACTION",)
        run_timeout_field = "max_wait_seconds"
        run_timeout_margin_seconds = 120

    class NoOwnLimitHandler:
        handler_id = "acme.noownlimit"
        supported_kinds = ("ACTION",)

    class DefaultLimitConfig(BaseModel):
        max_wait_seconds: int = Field(
            300,
            validation_alias=AliasChoices("max_wait_seconds", "max_wait"),
            json_schema_extra={"x_legacy_keys": ["max_wait"]},
        )

    class DefaultLimitHandler:
        handler_id = "acme.defaultlimit"
        supported_kinds = ("ACTION",)
        run_timeout_field = "max_wait_seconds"
        config_model = DefaultLimitConfig

    handlers = (OwnLimitHandler, WideMarginHandler, NoOwnLimitHandler, DefaultLimitHandler)
    for handler in handlers:
        step_handler_registry.register_handler_class(handler)
    try:
        yield
    finally:
        for handler in handlers:
            step_handler_registry._HANDLER_TYPES.pop(handler.handler_id, None)


@pytest.mark.usefixtures("own_limit_handlers")
class TestHandlerRunTimeout:
    """A handler's own time limit (``run_timeout_field``) raises the step timeout."""

    @staticmethod
    def _engine(
        step_timeout_seconds: int | None = None, resolved_inputs: dict[str, object] | None = None
    ) -> GraphExecutionEngine:
        flow_input = FlowInput(
            run_id="run-123",
            flow_name="Timeout Flow",
            target_devices_by_role={},
            params={},
            graph={},
            step_timeout_seconds=step_timeout_seconds,
            resolved_inputs=resolved_inputs,
        )
        return GraphExecutionEngine(
            wf=SimpleNamespace(_run_vars={}),  # type: ignore[arg-type]
            runtime=object(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )

    def test_own_limit_above_the_policy_raises_the_step_timeout(self) -> None:
        engine = self._engine()
        step = {"policy": {"timeout_sec": 330}}

        assert (
            engine._resolve_step_timeout_seconds(step, "acme.ownlimit", {"timeout_seconds": 1800})
            == 1860
        )
        # Digit strings count; a float is rounded up.
        assert (
            engine._resolve_step_timeout_seconds(
                step, "acme.ownlimit", {"timeout_seconds": " 1800 "}
            )
            == 1860
        )
        assert (
            engine._resolve_step_timeout_seconds(step, "acme.ownlimit", {"timeout_seconds": 1799.5})
            == 1860
        )

    def test_policy_above_the_own_limit_wins(self) -> None:
        engine = self._engine()

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 4000}}, "acme.ownlimit", {"timeout_seconds": 1800}
            )
            == 4000
        )

    def test_own_limit_raises_flow_and_handler_defaults(self) -> None:
        assert (
            self._engine(600)._resolve_step_timeout_seconds(
                {"policy": {}}, "acme.ownlimit", {"timeout_seconds": 1800}
            )
            == 1860
        )
        # Below the engine's 300 s default, the default stays.
        assert (
            self._engine()._resolve_step_timeout_seconds(
                {}, "acme.ownlimit", {"timeout_seconds": 100}
            )
            == 300
        )

    def test_declared_margin_and_field_are_used(self) -> None:
        engine = self._engine()

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 330}}, "acme.widemargin", {"max_wait_seconds": 1800}
            )
            == 1920
        )
        # Another handler's field name does not count.
        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 330}}, "acme.widemargin", {"timeout_seconds": 1800}
            )
            == 330
        )

    @pytest.mark.parametrize(
        "value",
        [
            "{{ params.timeout }}",
            "{{ 1800 }}",
            "",
            "1800.5",
            "-1800",
            "thirty",
            0,
            -5,
            True,
            None,
            float("nan"),
            [1800],
            "9" * 5000,
        ],
    )
    def test_templates_and_invalid_values_are_ignored(self, value: object) -> None:
        engine = self._engine()

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 330}}, "acme.ownlimit", {"timeout_seconds": value}
            )
            == 330
        )

    @pytest.mark.parametrize("value", [10**20, "100000000000000000000", 1e20])
    def test_an_oversized_own_limit_counts_as_the_maximum(self, value: object) -> None:
        from packages.core.step_handlers.registry import MAX_RUN_TIMEOUT_SECONDS

        engine = self._engine()
        timeout = engine._resolve_step_timeout_seconds(
            {"policy": {"timeout_sec": 330}}, "acme.ownlimit", {"timeout_seconds": value}
        )

        assert timeout == MAX_RUN_TIMEOUT_SECONDS + 60
        # The activity's own timeout (step timeout + 30 s) must fit a timedelta.
        assert timedelta(seconds=timeout + 30)

    def test_a_step_without_the_field_gets_the_handler_default(self) -> None:
        # The handler waits its default 300 s when the step leaves the field
        # out, so a 300 s step timeout would cancel it before it reports.
        engine = self._engine()

        assert engine._resolve_step_timeout_seconds({}, "acme.defaultlimit", {}) == 360

    def test_a_step_saved_under_the_earlier_name_is_read(self) -> None:
        engine = self._engine()

        assert (
            engine._resolve_step_timeout_seconds({}, "acme.defaultlimit", {"max_wait": 900}) == 960
        )
        # The current name wins over the earlier one, as in the handler's model.
        assert (
            engine._resolve_step_timeout_seconds(
                {}, "acme.defaultlimit", {"max_wait_seconds": 600, "max_wait": 900}
            )
            == 660
        )
        # A template under the current name is not replaced by the default.
        assert (
            engine._resolve_step_timeout_seconds(
                {}, "acme.defaultlimit", {"max_wait_seconds": "{{ params.wait }}"}
            )
            == 300
        )

    @pytest.mark.parametrize(
        "template", ["{{ inputs.wait }}", "{{inputs['wait']}}", "{{ inputs.wait | int }}"]
    )
    def test_a_limit_set_to_a_run_input_is_read_from_it(self, template: str) -> None:
        engine = self._engine(resolved_inputs={"wait": "1800"})

        assert (
            engine._resolve_step_timeout_seconds({}, "acme.ownlimit", {"timeout_seconds": template})
            == 1860
        )

    @pytest.mark.parametrize(
        "template", ["{{ vars.wait }}", "{{ inputs.wait * 2 }}", "{{ inputs.missing }}"]
    )
    def test_a_limit_from_another_template_is_known_only_when_the_step_runs(
        self, template: str
    ) -> None:
        engine = self._engine(resolved_inputs={"wait": 1800})

        assert (
            engine._resolve_step_timeout_seconds({}, "acme.ownlimit", {"timeout_seconds": template})
            == 300
        )

    def test_handler_without_an_own_limit_is_unchanged(self) -> None:
        engine = self._engine()
        config = {"timeout_seconds": 1800}

        assert (
            engine._resolve_step_timeout_seconds(
                {"policy": {"timeout_sec": 330}}, "acme.noownlimit", config
            )
            == 330
        )
        assert engine._resolve_step_timeout_seconds({}, "acme.noownlimit", config) == 300
        assert engine._resolve_step_timeout_seconds({}, "acme.unregistered", config) == 300

    @pytest.mark.asyncio
    async def test_step_input_and_activity_carry_the_raised_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = self._engine()
        execute_calls: list[tuple[StepInput, dict[str, object]]] = []

        async def _fake_execute_activity(activity, *args, **kwargs):
            if activity is execute_step:
                execute_calls.append((args[0], kwargs))
                return SimpleNamespace(
                    success=True, summary="done", metrics={}, output={}, error=None
                )
            return None

        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.execute_activity",
            _fake_execute_activity,
        )

        outcome = await engine._execute_regular_step(
            GraphExecutionState(),
            {
                "step_run_id": "step-run-1",
                "name": "Long Job",
                "handler": "acme.ownlimit",
                "policy": {"timeout_sec": 330},
                "params": {"timeout_seconds": 1800},
                "target_selectors": [],
            },
            "long-job",
            None,
            "long-job:step-run-1",
        )

        assert outcome == ("success", None)
        step_input, kwargs = execute_calls[0]
        assert step_input.timeout_seconds == 1860
        assert kwargs["start_to_close_timeout"] == timedelta(seconds=1890)


class TestPauseNodeDispatch:
    """Tests for pause node handling in _handle_step_node."""

    def _engine(self, wf) -> GraphExecutionEngine:
        flow_input = FlowInput(
            run_id="run-pause",
            flow_name="Pause Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )
        runtime = SimpleNamespace(
            get_next_nodes=lambda node_id, outcome: [], parallel_loop_frame=lambda token: None
        )
        return GraphExecutionEngine(wf=wf, runtime=runtime, flow_input=flow_input)  # type: ignore[arg-type]

    def _patch_create_step_run(self, monkeypatch) -> None:
        async def _fake_execute_activity(activity, *args, **kwargs):
            return SimpleNamespace(step_run_id="sr-pause-1")

        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.execute_activity",
            _fake_execute_activity,
        )

    @pytest.mark.asyncio
    async def test_pause_node_routes_to_execute_pause_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        received: dict[str, dict] = {}

        async def fake_execute_pause_step(step, flow_input, **kwargs):
            received["step"] = step
            return {"success": True}

        wf = SimpleNamespace(_execute_pause_step=fake_execute_pause_step)
        engine = self._engine(wf)
        self._patch_create_step_run(monkeypatch)

        node = {
            "type": "pause",
            "name": "Hold here",
            "handler": "control.pause",
            "config": {"message": "wait for op"},
        }
        result = await engine._handle_step_node(GraphExecutionState(), node, "pause-1", None)

        assert result == ("success", None)
        step = received["step"]
        assert step["step_id"] == "pause-1"
        assert step["step_run_id"] == "sr-pause-1"
        assert step["handler"] == "control.pause"

    @pytest.mark.asyncio
    async def test_pause_node_failure_maps_to_failure_outcome_and_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_execute_pause_step(step, flow_input, **kwargs):
            return {"success": False, "failed_at_step_id": "pause-1", "error": "Pause timed out"}

        wf = SimpleNamespace(_execute_pause_step=fake_execute_pause_step)
        engine = self._engine(wf)
        self._patch_create_step_run(monkeypatch)

        token = Token.create("fork-1", "pause-1")
        node = {"type": "pause", "name": "Hold here", "handler": "control.pause"}
        result = await engine._handle_step_node(GraphExecutionState(), node, "pause-1", token)

        assert result is not None
        outcome, out_token = result
        assert outcome == "failure"
        assert out_token is token
        assert out_token.state.value == "failed"

    @pytest.mark.asyncio
    async def test_step_node_with_pause_handler_routes_to_execute_pause_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A step-typed node with handler control.pause gets pause semantics."""
        called: dict[str, bool] = {}

        async def fake_execute_pause_step(step, flow_input, **kwargs):
            called["pause"] = True
            return {"success": True}

        wf = SimpleNamespace(_execute_pause_step=fake_execute_pause_step)
        engine = self._engine(wf)
        self._patch_create_step_run(monkeypatch)

        node = {"type": "step", "name": "Hold", "handler": "control.pause"}
        result = await engine._handle_step_node(GraphExecutionState(), node, "pause-2", None)

        assert called.get("pause") is True
        assert result == ("success", None)


class TestStepTags:
    """Tags are the author's; the engine copies them through and invents none."""

    def _engine(self, wf) -> GraphExecutionEngine:
        flow_input = FlowInput(
            run_id="run-tags",
            flow_name="Tags Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )
        runtime = SimpleNamespace(
            get_next_nodes=lambda node_id, outcome: [], parallel_loop_frame=lambda token: None
        )
        return GraphExecutionEngine(wf=wf, runtime=runtime, flow_input=flow_input)  # type: ignore[arg-type]

    def _capture_create_step_run(
        self, monkeypatch: pytest.MonkeyPatch, captured: list[CreateStepRunInput]
    ) -> None:
        async def _fake_execute_activity(activity, *args, **kwargs):
            if args and isinstance(args[0], CreateStepRunInput):
                captured.append(args[0])
            return SimpleNamespace(step_run_id="sr-tags-1")

        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.execute_activity",
            _fake_execute_activity,
        )

    async def _run_pause_node(
        self, monkeypatch: pytest.MonkeyPatch, node: dict
    ) -> tuple[list[CreateStepRunInput], dict]:
        received: dict[str, dict] = {}
        captured: list[CreateStepRunInput] = []

        async def fake_execute_pause_step(step, flow_input, **kwargs):
            received["step"] = step
            return {"success": True}

        engine = self._engine(SimpleNamespace(_execute_pause_step=fake_execute_pause_step))
        self._capture_create_step_run(monkeypatch, captured)
        await engine._handle_step_node(GraphExecutionState(), node, "pause-1", None)
        return captured, received["step"]

    @pytest.mark.asyncio
    async def test_node_without_tags_yields_an_empty_map(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node = {"type": "pause", "name": "Hold here", "handler": "control.pause"}
        captured, step = await self._run_pause_node(monkeypatch, node)

        assert captured[0].tags == {}
        assert step["tags"] == {}
        # The step dict carries tags only; phase/kind are not keys of their own.
        assert "phase" not in step
        assert "kind" not in step

    @pytest.mark.asyncio
    async def test_node_tags_reach_the_step_run_and_the_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node = {
            "type": "pause",
            "name": "Hold here",
            "handler": "control.pause",
            "tags": {"phase": "VERIFY", "kind": "WAIT", "env": "prod"},
        }
        captured, step = await self._run_pause_node(monkeypatch, node)

        assert captured[0].tags == {"phase": "VERIFY", "kind": "WAIT", "env": "prod"}
        assert step["tags"] == {"phase": "VERIFY", "kind": "WAIT", "env": "prod"}

    @pytest.mark.asyncio
    async def test_top_level_phase_kind_and_labels_are_not_tags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The engine reads ``node['tags']`` only.

        Stored definitions were rewritten by migration 053 and bundle import
        upgrades the old shape on the way in, so a node that still carries the
        retired keys contributes nothing from them.
        """
        node = {
            "type": "pause",
            "name": "Hold here",
            "handler": "control.pause",
            "phase": "VERIFY",
            "kind": "WAIT",
            "labels": {"env": "prod"},
            "tags": {"team": "net"},
        }
        captured, step = await self._run_pause_node(monkeypatch, node)

        assert captured[0].tags == {"team": "net"}
        assert step["tags"] == {"team": "net"}
        assert "phase" not in step
        assert "kind" not in step
        assert "labels" not in step

    def test_step_input_carries_the_step_tags(self) -> None:
        engine = self._engine(SimpleNamespace(_run_vars={}))
        step_input = engine._build_step_input(
            {
                "id": "step-1",
                "step_run_id": "step-run-1",
                "tags": {"phase": "VERIFY", "env": "prod"},
                "handler": "actions.noop",
                "config": {},
                "params": {},
                "target_selectors": [],
            },
            "step-1",
            "Step 1",
        )

        assert step_input.tags == {"phase": "VERIFY", "env": "prod"}


class _FakeParkRuntime:
    """Minimal runtime surface for driving GraphExecutionEngine.run()."""

    def __init__(self, max_parallelism: int = 5) -> None:
        self.max_parallelism = max_parallelism
        self.max_total_node_executions = 1000

    def get_node(self, node_id: str) -> dict | None:
        return None

    def get_trigger_limit(self, node_id: str) -> int:
        return 0

    def get_next_nodes_with_tokens(self, node_id: str, outcome: str, token: Token | None) -> list:
        return []


class _FakeWorkflowHost:
    """Minimal FlowExecutionWorkflow surface for driving run()."""

    def __init__(self) -> None:
        self._is_paused = False
        self._pending_approval_id: str | None = None
        self._approval_decision: dict | None = None
        self._parallel_approval_decisions: dict[str, dict] = {}
        self.pause_waits = 0

    async def _wait_if_paused(self, run_id: str | None = None) -> None:
        if self._is_paused:
            self.pause_waits += 1
            self._is_paused = False  # simulate an immediate resume signal

    async def _stop_monitors(self, run_id: str) -> None:
        return None

    async def _dispatch_notifications_if_needed(self, run_id: str, notification) -> None:
        return None


async def _ticks(n: int) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class _FakeClock:
    """Deterministic stand-in for workflow.now()."""

    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class TestApprovalParkHistoryChurn:
    """Regression guards for the approval-park history exhaustion incident.

    Runs parked at approval gates used to poll ``workflow.wait_condition``
    on a 5s timeout, burning ~1 Temporal history event per second until the
    server's 51,200-event limit force-terminated them after ~14h. These
    tests drive ``run()`` with the workflow module faked out (there is no
    time-skipping Temporal test harness in this repo) and assert the park
    is a single unbounded wait that wakes on every legitimate wake source —
    O(1) history events per approval decision instead of O(elapsed time).
    """

    def _flow_input(self) -> FlowInput:
        return FlowInput(
            run_id="run-park",
            flow_name="Park Flow",
            target_devices_by_role={},
            params={},
            graph={},
        )

    def _approval_step(self) -> dict:
        return {
            "step_id": "appr-node",
            "step_run_id": "sr-1",
            "tags": {"phase": "IMPLEMENTATION"},
            "name": "Gate",
        }

    def _patch_workflow(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        can_suggested: bool = False,
        timeouts_fire: bool = False,
    ) -> dict:
        """Fake the temporalio workflow surface used by run() when parked.

        With timeouts_fire=True, a bounded wait behaves like a real Temporal
        timer: if the predicate stays false for a few ticks, workflow time
        jumps past the deadline and TimeoutError is raised — exercising the
        contextlib.suppress and re-loop paths in run().
        """
        clock = _FakeClock()
        recorder: dict = {
            "wait_timeouts": [],
            "activities": [],
            "warnings": [],
            "clock": clock,
        }

        async def fake_wait_condition(predicate, timeout=None):
            recorder["wait_timeouts"].append(timeout)
            if timeout is not None and timeouts_fire:
                for _ in range(20):
                    if predicate():
                        return
                    await asyncio.sleep(0)
                clock.now += timeout
                raise TimeoutError
            while not predicate():
                await asyncio.sleep(0)

        async def fake_execute_activity(activity, *args, **kwargs):
            recorder["activities"].append(
                (getattr(activity, "__name__", str(activity)), args, kwargs)
            )
            return SimpleNamespace(notification=None)

        def fake_info():
            return SimpleNamespace(
                is_continue_as_new_suggested=lambda: can_suggested,
                get_current_history_length=lambda: 60_000,
            )

        fake_logger = SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: recorder["warnings"].append(a[0] if a else ""),
            error=lambda *a, **k: None,
        )

        base = "apps.worker.graph_engine.engine.workflow"
        monkeypatch.setattr(f"{base}.wait_condition", fake_wait_condition)
        monkeypatch.setattr(f"{base}.execute_activity", fake_execute_activity)
        monkeypatch.setattr(f"{base}.info", fake_info)
        monkeypatch.setattr(f"{base}.logger", fake_logger)
        monkeypatch.setattr(f"{base}.now", clock)
        monkeypatch.setattr(f"{base}.cancellation_reason", lambda: None)
        return recorder

    def _engine(self, wf: _FakeWorkflowHost, max_parallelism: int = 5) -> GraphExecutionEngine:
        return GraphExecutionEngine(
            wf=wf,  # type: ignore[arg-type]
            runtime=_FakeParkRuntime(max_parallelism),  # type: ignore[arg-type]
            flow_input=self._flow_input(),
        )

    @pytest.mark.asyncio
    async def test_park_is_unbounded_and_wakes_on_parallel_decision(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = self._patch_workflow(monkeypatch)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        assert not run_task.done()

        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
            "actor": "alice",
            "comment": None,
        }
        # The synthetic graph has no terminal node, so run() exits through the
        # abnormal-termination path once the approval branch is consumed.
        await asyncio.wait_for(run_task, timeout=5)

        # Exactly one wait, with NO timeout: the old 5s poll re-issued this
        # wait forever, at ~1 history event per second.
        assert recorder["wait_timeouts"] == [None]
        assert wf._parallel_approval_decisions == {}
        step_updates = [c for c in recorder["activities"] if c[0] == "update_step_status"]
        assert step_updates and step_updates[0][2]["args"][1] == "SUCCESS"

    @pytest.mark.asyncio
    async def test_park_reports_waiting_approval_then_resumes_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run blocked solely on an approval gate reports WAITING_APPROVAL
        (once, deduped) and returns to RUNNING when the decision arrives —
        the graph-approval-after-join case that used to stay RUNNING."""
        recorder = self._patch_workflow(monkeypatch)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        def run_status_calls() -> list[str]:
            return [c[2]["args"][1] for c in recorder["activities"] if c[0] == "update_run_status"]

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        assert not run_task.done()

        # Parked: WAITING_APPROVAL reported exactly once (not once per loop).
        assert run_status_calls() == ["WAITING_APPROVAL"]
        assert engine._waiting_approval_reported is True

        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
            "actor": "alice",
            "comment": None,
        }
        await asyncio.wait_for(run_task, timeout=5)

        # On resume the run returns to RUNNING before its terminal handling.
        calls = run_status_calls()
        assert calls[0] == "WAITING_APPROVAL"
        assert "RUNNING" in calls[1:]
        assert engine._waiting_approval_reported is False

    @pytest.mark.asyncio
    async def test_park_wakes_on_buffered_sequential_decision(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = self._patch_workflow(monkeypatch)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        assert not run_task.done()

        wf._approval_decision = {
            "approval_id": "appr-1",
            "decision": "reject",
            "actor": "bob",
            "comment": "no",
        }
        await asyncio.wait_for(run_task, timeout=5)

        assert recorder["wait_timeouts"] == [None]
        assert wf._approval_decision is None
        step_updates = [c for c in recorder["activities"] if c[0] == "update_step_status"]
        assert step_updates and step_updates[0][2]["args"][1] == "FAILED"

    @pytest.mark.asyncio
    async def test_park_ignores_stale_decisions_without_spinning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A decision matching no pending branch must neither wake the park
        (it can never be consumed, so waking would busy-spin the scheduler
        loop) nor be dropped."""
        recorder = self._patch_workflow(monkeypatch)
        wf = _FakeWorkflowHost()
        wf._parallel_approval_decisions["ghost"] = {
            "approval_id": "ghost",
            "decision": "approve",
            "actor": "mallory",
            "comment": None,
        }
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        assert not run_task.done()
        # Still parked in the ONE original wait — no wake/re-park loop.
        assert recorder["wait_timeouts"] == [None]

        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
            "actor": "alice",
            "comment": None,
        }
        await asyncio.wait_for(run_task, timeout=5)
        assert "ghost" in wf._parallel_approval_decisions

    @pytest.mark.asyncio
    async def test_park_wakes_on_pause_signal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = self._patch_workflow(monkeypatch)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        assert not run_task.done()

        wf._is_paused = True
        await _ticks(50)
        # The pause woke the park, the loop honored _wait_if_paused, and the
        # engine parked again for the still-pending approval.
        assert wf.pause_waits == 1
        assert recorder["wait_timeouts"] == [None, None]
        assert not run_task.done()

        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
            "actor": "alice",
            "comment": None,
        }
        await asyncio.wait_for(run_task, timeout=5)

    @pytest.mark.asyncio
    async def test_idle_activity_wait_is_bounded_wait_condition(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The believed-unreachable active-activities-only branch must use a
        bounded wait_condition, never a 100ms sleep loop — and run() must
        survive the timer firing (the suppress(TimeoutError) is load-bearing:
        an escaped TimeoutError would mark a healthy run FAILED)."""
        recorder = self._patch_workflow(monkeypatch, timeouts_fire=True)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.active_activities["orphan"] = object()

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(80)
        # At least one 30s timer fired and was suppressed; the loop re-parked
        # instead of failing the run.
        assert len(recorder["wait_timeouts"]) >= 2
        assert set(recorder["wait_timeouts"]) == {timedelta(seconds=30)}
        assert not run_task.done()

        state.active_activities.clear()
        result = await asyncio.wait_for(run_task, timeout=5)
        assert "terminal node" in result["error"]

    @pytest.mark.asyncio
    async def test_continue_as_new_suggestion_warns_once_per_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = self._patch_workflow(monkeypatch, can_suggested=True)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        run_task = asyncio.ensure_future(engine.run(state))
        await _ticks(50)
        # Force a second loop iteration via a pause/resume bounce.
        wf._is_paused = True
        await _ticks(50)
        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
            "actor": "alice",
            "comment": None,
        }
        await asyncio.wait_for(run_task, timeout=5)

        can_warnings = [w for w in recorder["warnings"] if "continue-as-new" in w]
        assert len(can_warnings) == 1

    @pytest.mark.asyncio
    async def test_park_expires_timed_branch_approval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A branch approval with timeout_seconds must expire in-workflow.

        Regression: an unbounded park would hang the run forever once the
        DB-side maintenance job expired the approval (it never signals the
        workflow, and the API refuses decisions on non-PENDING approvals).
        The park must instead carry a timer for the earliest deadline and
        route the expired branch through the EXPIRED outcome.
        """
        recorder = self._patch_workflow(monkeypatch, timeouts_fire=True)
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, 60)
        state.approval_deadlines["appr-1"] = recorder["clock"].now + timedelta(seconds=60)

        result = await asyncio.wait_for(engine.run(state), timeout=5)

        # One park, bounded by the branch deadline — not an unbounded wait.
        assert recorder["wait_timeouts"] == [timedelta(seconds=60)]
        approvals = [c for c in recorder["activities"] if c[0] == "update_approval_status"]
        assert approvals and approvals[0][2]["args"] == ["appr-1", "EXPIRED", "system", "Timed out"]
        steps = [c for c in recorder["activities"] if c[0] == "update_step_status"]
        assert steps and steps[0][2]["args"][1] == "FAILED"
        assert state.pending_approval_branches == {}
        assert state.approval_deadlines == {}
        assert result["success"] is False

    def test_next_approval_deadline_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = self._patch_workflow(monkeypatch)
        engine = self._engine(_FakeWorkflowHost())
        state = GraphExecutionState()

        # No timed approvals: the park stays unbounded.
        state.pending_approval_branches["a"] = (self._approval_step(), None, None)
        assert engine._next_approval_deadline_timeout(state) is None

        state.pending_approval_branches["b"] = (self._approval_step(), None, 120)
        state.approval_deadlines["b"] = recorder["clock"].now + timedelta(seconds=120)
        assert engine._next_approval_deadline_timeout(state) == timedelta(seconds=120)

        # Overdue deadlines clamp to a short positive timer, never zero/negative.
        state.approval_deadlines["b"] = recorder["clock"].now - timedelta(seconds=5)
        assert engine._next_approval_deadline_timeout(state) == timedelta(seconds=1)

    def test_note_approval_deadline_only_for_timed_approvals(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = self._patch_workflow(monkeypatch)
        engine = self._engine(_FakeWorkflowHost())
        state = GraphExecutionState()

        state.pending_approval_branches["timed"] = (self._approval_step(), None, 300)
        state.pending_approval_branches["open"] = (self._approval_step(), None, None)
        engine._note_approval_deadline(state, "timed")
        engine._note_approval_deadline(state, "open")
        engine._note_approval_deadline(state, "unknown")
        engine._note_approval_deadline(state, None)

        assert state.approval_deadlines == {"timed": recorder["clock"].now + timedelta(seconds=300)}

    def test_has_actionable_approval_decision(self) -> None:
        wf = _FakeWorkflowHost()
        engine = self._engine(wf)
        state = GraphExecutionState()
        state.pending_approval_branches["appr-1"] = (self._approval_step(), None, None)

        assert not engine._has_actionable_approval_decision(state)

        wf._parallel_approval_decisions["ghost"] = {"approval_id": "ghost"}
        assert not engine._has_actionable_approval_decision(state)

        wf._approval_decision = {"approval_id": "other"}
        assert not engine._has_actionable_approval_decision(state)

        wf._approval_decision = {"approval_id": "appr-1"}
        assert engine._has_actionable_approval_decision(state)

        wf._approval_decision = None
        wf._parallel_approval_decisions["appr-1"] = {"approval_id": "appr-1"}
        assert engine._has_actionable_approval_decision(state)


class TestDrainParallelCompletionsChurn:
    """The drain wait must not fast-poll while an approval branch pends."""

    def _setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        max_parallelism: int = 5,
    ) -> tuple[GraphExecutionEngine, _FakeWorkflowHost, GraphExecutionState, dict]:
        recorder: dict = {"wait_calls": []}

        async def fake_wait(tasks, *, return_when=None, timeout=None):
            task_list = list(tasks)
            recorder["wait_calls"].append({"timeout": timeout, "task_count": len(task_list)})
            return set(), set(task_list)

        async def fake_wait_condition(predicate, timeout=None):
            while not predicate():
                await asyncio.sleep(0)

        base = "apps.worker.graph_engine.engine.workflow"
        monkeypatch.setattr(f"{base}.wait", fake_wait)
        monkeypatch.setattr(f"{base}.wait_condition", fake_wait_condition)

        wf = _FakeWorkflowHost()
        engine = GraphExecutionEngine(
            wf=wf,  # type: ignore[arg-type]
            runtime=_FakeParkRuntime(max_parallelism),  # type: ignore[arg-type]
            flow_input=FlowInput(
                run_id="run-drain",
                flow_name="Drain Flow",
                target_devices_by_role={},
                params={},
                graph={},
            ),
        )
        state = GraphExecutionState()
        return engine, wf, state, recorder

    @pytest.mark.asyncio
    async def test_no_fast_poll_while_approval_branch_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, _wf, state, recorder = self._setup(monkeypatch)
        handle = asyncio.get_event_loop().create_future()
        state.track_parallel_activity("k", handle, {"step_id": "s1"}, None, None)
        state.pending_approval_branches["appr-1"] = ({"step_id": "appr-node"}, None, None)

        await engine._drain_parallel_completions(state)
        await _ticks(2)

        # Old code polled at 0.5s here (~10 history events/s); now the wait is
        # slow, with a wake task included for approval decisions and pause.
        assert recorder["wait_calls"] == [{"timeout": 30.0, "task_count": 2}]

    @pytest.mark.asyncio
    async def test_fast_timeout_only_when_ready_nodes_can_schedule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Slots full: only an activity completion can unblock, so wait slow.
        engine, _wf, state, recorder = self._setup(monkeypatch, max_parallelism=1)
        handle = asyncio.get_event_loop().create_future()
        state.track_parallel_activity("k", handle, {"step_id": "s1"}, None, None)
        state.enqueue("ready-node", None)
        await engine._drain_parallel_completions(state)
        await _ticks(2)
        assert recorder["wait_calls"][-1]["timeout"] == 30.0

        # Free slots: the queued node can start now, so only a short yield.
        engine2, _wf2, state2, recorder2 = self._setup(monkeypatch, max_parallelism=5)
        handle2 = asyncio.get_event_loop().create_future()
        state2.track_parallel_activity("k", handle2, {"step_id": "s1"}, None, None)
        state2.enqueue("ready-node", None)
        await engine2._drain_parallel_completions(state2)
        await _ticks(2)
        assert recorder2["wait_calls"][-1]["timeout"] == 0.5

    @pytest.mark.asyncio
    async def test_wake_task_returns_drain_promptly_on_matching_decision(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine, wf, state, _recorder = self._setup(monkeypatch)

        wait_timeouts: list = []
        logged_errors: list = []

        async def recording_real_wait(tasks, *, return_when, timeout=None):
            wait_timeouts.append(timeout)
            return await asyncio.wait(list(tasks), return_when=return_when, timeout=timeout)

        monkeypatch.setattr("apps.worker.graph_engine.engine.workflow.wait", recording_real_wait)
        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.logger",
            SimpleNamespace(
                debug=lambda *a, **k: None,
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: logged_errors.append(a[0] if a else ""),
            ),
        )

        handle = asyncio.get_event_loop().create_future()  # never completes
        state.track_parallel_activity("k", handle, {"step_id": "s1"}, None, None)
        state.pending_approval_branches["appr-1"] = ({"step_id": "appr-node"}, None, None)
        wf._parallel_approval_decisions["appr-1"] = {
            "approval_id": "appr-1",
            "decision": "approve",
        }

        # Without the wake task this would block for the full 30s timeout.
        await asyncio.wait_for(engine._drain_parallel_completions(state), timeout=5)
        await _ticks(2)

        # Pin the slow-timeout policy: pre-fix code fast-polled at 0.5s here,
        # which is why it returned "promptly" too.
        assert wait_timeouts == [30.0]
        # The completed wake task must be skipped, never unpacked as an
        # activity completion (which would surface as a logged error).
        assert logged_errors == []
        assert "k" in state.pending_parallel  # untouched, still in flight


class _FakeLinearRuntime(_FakeParkRuntime):
    """A linear chain of foreground steps: a -> b -> c."""

    _NEXT = {"a": ["b"], "b": ["c"], "c": []}

    def get_node(self, node_id: str) -> dict | None:
        return {"type": "step", "name": node_id, "handler": "noop"}

    def get_next_nodes_with_tokens(self, node_id: str, outcome: str, token: Token | None) -> list:
        return [(n, None) for n in self._NEXT[node_id]]

    def parallel_loop_frame(self, token: Token | None) -> None:
        return None


class TestPauseBetweenForegroundSteps:
    """A pause that lands while a foreground step runs must hold the next step.

    Foreground steps put their successor straight back on the ready queue,
    so the scheduling pass used to run a whole linear flow in one go and
    only checked for a pause at its start. An operator pause mid-run was
    recorded (run status PAUSED) but every later step still ran.
    """

    @pytest.mark.asyncio
    async def test_pause_during_step_holds_next_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        errors: list[str] = []

        async def fake_execute_activity(activity, *args, **kwargs):
            return SimpleNamespace(notification=None)

        base = "apps.worker.graph_engine.engine.workflow"
        monkeypatch.setattr(f"{base}.execute_activity", fake_execute_activity)
        monkeypatch.setattr(
            f"{base}.info",
            lambda: SimpleNamespace(
                is_continue_as_new_suggested=lambda: False,
                get_current_history_length=lambda: 0,
            ),
        )
        monkeypatch.setattr(
            f"{base}.logger",
            SimpleNamespace(
                debug=lambda *a, **k: None,
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: errors.append(a[0] if a else ""),
            ),
        )

        wf = _FakeWorkflowHost()
        engine = GraphExecutionEngine(
            wf=wf,  # type: ignore[arg-type]
            runtime=_FakeLinearRuntime(),  # type: ignore[arg-type]
            flow_input=FlowInput(
                run_id="run-pause-mid",
                flow_name="Linear Flow",
                target_devices_by_role={},
                params={},
                graph={},
            ),
        )

        timeline: list[str] = []

        async def fake_dispatch(state, node, node_id, token):
            timeline.append(f"step:{node_id}")
            if node_id == "a":
                wf._is_paused = True  # pause signal arrives while step a runs
            return ("success", None)

        async def recording_wait_if_paused(run_id: str | None = None) -> None:
            if wf._is_paused:
                timeline.append("paused")
                wf._is_paused = False  # simulate the resume signal

        monkeypatch.setattr(engine, "_dispatch_node", fake_dispatch)
        monkeypatch.setattr(wf, "_wait_if_paused", recording_wait_if_paused)

        state = GraphExecutionState()
        state.enqueue("a", None)
        # The synthetic chain has no terminal node, so run() exits through
        # the abnormal-termination path after step c.
        await asyncio.wait_for(engine.run(state), timeout=5)

        assert not [e for e in errors if e.startswith("Graph execution error")]
        assert timeline == ["step:a", "paused", "step:b", "step:c"]


class TestStepMode:
    """Step mode pauses before each step node; a resume runs exactly one step.

    Drives run() with the real FlowExecutionWorkflow as the host, so the
    resume and step_mode_off signal handlers are the ones under test.
    """

    def _engine(self, monkeypatch: pytest.MonkeyPatch, *, step_mode: bool, runtime=None):
        from apps.worker import flow_workflow as flow_workflow_module

        activity_calls: list[tuple[str, list]] = []

        async def fake_execute_activity(activity, *args, **kwargs):
            activity_calls.append((getattr(activity, "__name__", ""), kwargs.get("args") or []))
            return SimpleNamespace(notification=None)

        quiet = SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )
        base = "apps.worker.graph_engine.engine.workflow"
        monkeypatch.setattr(f"{base}.execute_activity", fake_execute_activity)
        monkeypatch.setattr(
            f"{base}.info",
            lambda: SimpleNamespace(
                is_continue_as_new_suggested=lambda: False,
                get_current_history_length=lambda: 0,
            ),
        )
        monkeypatch.setattr(f"{base}.logger", quiet)
        monkeypatch.setattr(flow_workflow_module.workflow, "logger", quiet)

        flow_input = FlowInput(
            run_id="run-step-mode",
            flow_name="Linear Flow",
            target_devices_by_role={},
            params={},
            graph={},
            step_mode=step_mode,
        )
        wf = flow_workflow_module.FlowExecutionWorkflow()
        wf._step_mode = flow_input.step_mode  # as run() sets it
        engine = GraphExecutionEngine(
            wf=wf,
            runtime=runtime or _FakeLinearRuntime(),  # type: ignore[arg-type]
            flow_input=flow_input,
        )
        return wf, engine, activity_calls

    async def _run(self, monkeypatch, wf, engine, timeline, on_pause=None, start=("a",)) -> None:
        async def fake_dispatch(state, node, node_id, token):
            timeline.append(f"step:{node_id}")
            return ("success", None)

        async def fake_wait_if_paused(run_id: str | None = None) -> None:
            if wf._is_paused:
                timeline.append("paused")
                if on_pause is not None:
                    await on_pause()
                await wf.resume()  # the person presses "Next step"

        monkeypatch.setattr(engine, "_dispatch_node", fake_dispatch)
        monkeypatch.setattr(wf, "_wait_if_paused", fake_wait_if_paused)
        state = GraphExecutionState()
        for node_id in start:
            state.enqueue(node_id, None)
        await asyncio.wait_for(engine.run(state), timeout=5)

    @pytest.mark.asyncio
    async def test_pauses_before_every_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wf, engine, calls = self._engine(monkeypatch, step_mode=True)
        timeline: list[str] = []

        await self._run(monkeypatch, wf, engine, timeline)

        assert timeline == ["paused", "step:a", "paused", "step:b", "paused", "step:c"]
        # Written with the strict activity, which retries until it is recorded.
        paused_statuses = [
            args for name, args in calls if name == "set_run_status_strict" and args[1] == "PAUSED"
        ]
        assert len(paused_statuses) == 3
        next_steps = [
            args[4]["next_step_id"]
            for name, args in calls
            if name == "emit_run_event_strict" and args[4].get("milestone") == "step_mode_pause"
        ]
        assert next_steps == ["a", "b", "c"]
        # The event comes first: the resume endpoint reads it, and accepts
        # only a run recorded as paused.
        pause_writes = [
            name
            for name, args in calls
            if name == "emit_run_event_strict"
            or (name == "set_run_status_strict" and args[1] == "PAUSED")
        ]
        assert pause_writes == ["emit_run_event_strict", "set_run_status_strict"] * 3

    @pytest.mark.asyncio
    async def test_a_failed_pause_write_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The strict activities raise while the API cannot store the write
        # (tests/worker/flow/test_flow_activities.py::TestEmitRunEventStrict),
        # and Temporal retries a raised activity under its retry policy. Both
        # pause writes carry STRICT_RETRY, which never gives up, so the run
        # pauses only once its event is stored.
        from apps.worker.wait_window_step import STRICT_RETRY

        wf, engine, _ = self._engine(monkeypatch, step_mode=True)
        policies: dict[str, object] = {}

        async def recording_execute_activity(activity, *args, **kwargs):
            policies.setdefault(getattr(activity, "__name__", ""), kwargs.get("retry_policy"))
            return SimpleNamespace(notification=None)

        monkeypatch.setattr(
            "apps.worker.graph_engine.engine.workflow.execute_activity", recording_execute_activity
        )

        await self._run(monkeypatch, wf, engine, [], start=("c",))

        assert policies["emit_run_event_strict"] is STRICT_RETRY
        assert policies["set_run_status_strict"] is STRICT_RETRY
        assert STRICT_RETRY.maximum_attempts == 0  # unlimited

    @pytest.mark.asyncio
    async def test_step_mode_off_runs_the_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wf, engine, _ = self._engine(monkeypatch, step_mode=True)
        timeline: list[str] = []
        pauses = 0

        async def turn_off_at_second_pause() -> None:
            nonlocal pauses
            pauses += 1
            if pauses == 2:
                await wf.step_mode_off()  # "Continue to end"

        await self._run(monkeypatch, wf, engine, timeline, on_pause=turn_off_at_second_pause)

        assert timeline == ["paused", "step:a", "paused", "step:b", "step:c"]

    @pytest.mark.asyncio
    async def test_without_step_mode_no_pauses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wf, engine, calls = self._engine(monkeypatch, step_mode=False)
        timeline: list[str] = []

        await self._run(monkeypatch, wf, engine, timeline)

        assert timeline == ["step:a", "step:b", "step:c"]
        assert not [a for n, a in calls if n == "set_run_status_strict" and a[1] == "PAUSED"]

    @pytest.mark.asyncio
    async def test_resume_of_other_pause_allows_no_extra_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.worker import flow_workflow as flow_workflow_module

        monkeypatch.setattr(flow_workflow_module.workflow, "logger", SimpleNamespace(info=print))
        wf = flow_workflow_module.FlowExecutionWorkflow()
        wf._step_mode = True
        # A pause a person (or a pause step) made, not step mode.
        wf._is_paused = True
        await wf.resume()

        assert wf._step_mode_holds() is True

    @pytest.mark.asyncio
    async def test_an_absorbed_arrival_does_not_pause(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FirstArrivalWins(_FakeLinearRuntime):
            def get_trigger_limit(self, node_id: str) -> int:
                return 1

        wf, engine, _ = self._engine(monkeypatch, step_mode=True, runtime=_FirstArrivalWins())
        timeline: list[str] = []

        # Two arrivals at "a": the second is absorbed and runs nothing, so it
        # must not pause or take the step the resume allowed for "b".
        await self._run(monkeypatch, wf, engine, timeline, start=("a", "a"))

        assert timeline == ["paused", "step:a", "paused", "step:b", "paused", "step:c"]

    @pytest.mark.asyncio
    async def test_step_mode_off_before_the_run_starts_stays_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run still queued for a worker can be turned off before run() reads its input."""
        from apps.worker import flow_workflow as flow_workflow_module

        monkeypatch.setattr(
            flow_workflow_module.workflow, "logger", SimpleNamespace(info=lambda *a, **k: None)
        )
        wf = flow_workflow_module.FlowExecutionWorkflow()
        seen: list[bool] = []

        async def fake_run_graph(flow_input):
            seen.append(wf._step_mode)
            return {}

        monkeypatch.setattr(wf, "_run_graph", fake_run_graph)

        await wf.step_mode_off()
        await wf.run(
            FlowInput(
                run_id="run-early-off",
                flow_name="Linear Flow",
                target_devices_by_role={},
                params={},
                graph={},
                step_mode=True,
            )
        )

        assert seen == [False]
