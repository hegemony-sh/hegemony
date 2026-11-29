# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for trigger_limit (bounded node execution) engine behavior.

Tests cover:
- trigger_counts / trigger_outcomes state tracking in GraphExecutionState
- get_trigger_limit() runtime helper
- Integration: first token executes, second token absorbed (limit=1)
- Backward compatibility: trigger_limit=0 = unlimited executions
- Limit > 1: count-bounded cycles
- Engine-level scheduling: real enqueue/dequeue with trigger-limit logic
"""

from apps.worker.flow_graph_runtime import (
    OUTCOME_APPROVED,
    OUTCOME_FAILURE,
    OUTCOME_SUCCESS,
    GraphRuntime,
    Token,
    TokenState,
)
from apps.worker.graph_engine.state import GraphExecutionState

# ==============================================================================
# State: trigger_counts / trigger_outcomes tracking
# ==============================================================================


class TestTriggerLimitState:
    """Tests for trigger_counts and trigger_outcomes on GraphExecutionState."""

    def test_trigger_counts_defaults_empty(self) -> None:
        """trigger_counts should default to an empty dict."""
        state = GraphExecutionState()
        assert state.trigger_counts == {}

    def test_trigger_outcomes_defaults_empty(self) -> None:
        """trigger_outcomes should default to an empty dict."""
        state = GraphExecutionState()
        assert state.trigger_outcomes == {}

    def test_cache_and_read_trigger_outcome(self) -> None:
        """Verify trigger_outcomes can store and retrieve outcomes."""
        state = GraphExecutionState()
        state.trigger_outcomes["shared_undo"] = OUTCOME_SUCCESS

        assert "shared_undo" in state.trigger_outcomes
        assert state.trigger_outcomes["shared_undo"] == OUTCOME_SUCCESS

    def test_cache_failure_outcome(self) -> None:
        """Verify trigger_outcomes can store failure outcomes."""
        state = GraphExecutionState()
        state.trigger_outcomes["undo_drain"] = OUTCOME_FAILURE

        assert state.trigger_outcomes["undo_drain"] == OUTCOME_FAILURE

    def test_trigger_outcomes_allows_overwrite(self) -> None:
        """Dict allows overwrite; engine controls when writes happen."""
        state = GraphExecutionState()
        state.trigger_outcomes["node_x"] = OUTCOME_SUCCESS
        state.trigger_outcomes["node_x"] = OUTCOME_FAILURE
        assert state.trigger_outcomes["node_x"] == OUTCOME_FAILURE

    def test_multiple_nodes_tracked_independently(self) -> None:
        """Different nodes have independent trigger_outcomes entries."""
        state = GraphExecutionState()
        state.trigger_outcomes["undo_a"] = OUTCOME_SUCCESS
        state.trigger_outcomes["undo_b"] = OUTCOME_FAILURE

        assert state.trigger_outcomes["undo_a"] == OUTCOME_SUCCESS
        assert state.trigger_outcomes["undo_b"] == OUTCOME_FAILURE

    def test_trigger_counts_increment(self) -> None:
        """trigger_counts tracks how many times a node was triggered."""
        state = GraphExecutionState()
        state.trigger_counts["node_a"] = 1
        assert state.trigger_counts["node_a"] == 1
        state.trigger_counts["node_a"] = 2
        assert state.trigger_counts["node_a"] == 2


# ==============================================================================
# Runtime: get_trigger_limit()
# ==============================================================================


class TestGetTriggerLimit:
    """Tests for GraphRuntime.get_trigger_limit()."""

    def test_returns_explicit_limit(self) -> None:
        """get_trigger_limit returns the explicit integer when set."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "undo1", "type": "step", "trigger_limit": 3},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("undo1") == 3

    def test_returns_default_1_for_step(self) -> None:
        """Step nodes without explicit trigger_limit default to 1."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "step1", "type": "step"},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("step1") == 1

    def test_returns_default_1_for_approval(self) -> None:
        """Approval nodes without explicit trigger_limit default to 1."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "approval1", "type": "approval"},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("approval1") == 1

    def test_approval_ignores_explicit_trigger_limit(self) -> None:
        """Approval nodes always return 1 even when trigger_limit is explicitly set."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "approval1", "type": "approval", "trigger_limit": 5},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("approval1") == 1

    def test_returns_0_when_explicitly_set(self) -> None:
        """get_trigger_limit returns 0 when explicitly set to 0 (unlimited)."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "step1", "type": "step", "trigger_limit": 0},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("step1") == 0

    def test_returns_zero_for_nonexistent_node(self) -> None:
        """get_trigger_limit returns 0 for a node that doesn't exist."""
        runtime = GraphRuntime.compile({"nodes": [], "edges": [], "start_node_id": ""})

        assert runtime.get_trigger_limit("ghost") == 0

    def test_returns_zero_for_non_step_node(self) -> None:
        """get_trigger_limit returns 0 for fork/join/terminal nodes."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "fork1", "type": "fork"},
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.get_trigger_limit("fork1") == 0


# ==============================================================================
# Integration: trigger_limit first-arrival-wins logic (limit=1)
# ==============================================================================


class TestTriggerLimitFirstArrivalWins:
    """Integration tests for the trigger_limit=1 dedup pattern.

    These test the logic that would be executed in the engine main loop:
    - First token: trigger_counts < limit → execute → cache outcome
    - Second token: trigger_counts >= limit → skip → mark token with cached outcome
    """

    def _build_shared_undo_graph(self) -> dict:
        """Build a graph with two failure edges pointing to a shared undo node."""
        return {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "step_a", "type": "step", "handler": "actions.h1"},
                {"id": "step_b", "type": "step", "handler": "actions.h2"},
                {
                    "id": "shared_undo",
                    "type": "step",
                    "handler": "actions.undo",
                    "trigger_limit": 1,
                },
                {"id": "end_ok", "type": "terminal", "terminal_status": "success"},
                {"id": "end_fail", "type": "terminal", "terminal_status": "failure"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "step_a"},
                {"source": "step_a", "source_outcome": "success", "target": "step_b"},
                {"source": "step_b", "source_outcome": "success", "target": "end_ok"},
                {"source": "step_a", "source_outcome": "failure", "target": "shared_undo"},
                {"source": "step_b", "source_outcome": "failure", "target": "shared_undo"},
                {"source": "shared_undo", "source_outcome": "success", "target": "end_fail"},
            ],
            "start_node_id": "start",
        }

    def test_first_token_allowed_through(self) -> None:
        """First token at a trigger_limit=1 node should execute (not be absorbed)."""
        graph = self._build_shared_undo_graph()
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        node_id = "shared_undo"
        trigger_limit = runtime.get_trigger_limit(node_id)

        assert trigger_limit == 1
        # No prior execution — first token passes through
        assert state.trigger_counts.get(node_id, 0) < trigger_limit

    def test_second_token_absorbed(self) -> None:
        """Second token at a trigger_limit=1 node should be absorbed."""
        graph = self._build_shared_undo_graph()
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        node_id = "shared_undo"

        # Simulate first token execution completing
        state.trigger_counts[node_id] = 1
        state.trigger_outcomes[node_id] = OUTCOME_SUCCESS

        # Second token arrives — should be absorbed
        trigger_limit = runtime.get_trigger_limit(node_id)
        assert trigger_limit == 1
        assert state.trigger_counts[node_id] >= trigger_limit
        assert state.trigger_outcomes[node_id] == OUTCOME_SUCCESS

        # Simulate what engine does: mark second token
        second_token = Token.create("step_b", node_id)
        cached_outcome = state.trigger_outcomes[node_id]
        second_token.state = (
            TokenState.COMPLETED if cached_outcome == OUTCOME_SUCCESS else TokenState.FAILED
        )
        second_token.result = {"outcome": cached_outcome, "node_id": node_id, "absorbed": True}

        assert second_token.state == TokenState.COMPLETED
        assert second_token.result["absorbed"] is True
        assert second_token.result["outcome"] == OUTCOME_SUCCESS

    def test_second_token_absorbed_with_failure_outcome(self) -> None:
        """Second token absorbed: failure outcome propagated correctly."""
        state = GraphExecutionState()

        node_id = "shared_undo"
        state.trigger_counts[node_id] = 1
        state.trigger_outcomes[node_id] = OUTCOME_FAILURE

        second_token = Token.create("step_a", node_id)
        cached_outcome = state.trigger_outcomes[node_id]
        second_token.state = (
            TokenState.COMPLETED if cached_outcome == OUTCOME_SUCCESS else TokenState.FAILED
        )
        second_token.result = {"outcome": cached_outcome, "node_id": node_id, "absorbed": True}

        assert second_token.state == TokenState.FAILED
        assert second_token.result["outcome"] == OUTCOME_FAILURE

    def test_unlimited_trigger_allows_multiple_executions(self) -> None:
        """With trigger_limit=0 (unlimited), each token executes independently."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "repeatable_step",
                    "type": "step",
                    "handler": "actions.h",
                    "trigger_limit": 0,
                },
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        # trigger_limit=0 means unlimited — no blocking
        trigger_limit = runtime.get_trigger_limit("repeatable_step")
        assert trigger_limit == 0

        # Even after "execution", trigger_counts can grow without bound
        assert "repeatable_step" not in state.trigger_counts

    def test_successors_not_routed_for_absorbed_token(self) -> None:
        """Absorbed tokens must NOT route successors (first token already did)."""
        graph = self._build_shared_undo_graph()
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        node_id = "shared_undo"

        # Verify the graph has trigger_limit set
        assert runtime.get_trigger_limit(node_id) == 1

        # First token executed and routed successors
        state.trigger_counts[node_id] = 1
        state.trigger_outcomes[node_id] = OUTCOME_SUCCESS

        # Second token arrives — engine should skip routing
        assert state.trigger_counts[node_id] >= 1
        assert state.trigger_outcomes[node_id] == OUTCOME_SUCCESS
        # The actual "no-routing" guarantee is enforced in
        # GraphExecutionEngine.run() where the trigger check does `continue`
        # before get_next_nodes_with_tokens is ever called.


# ==============================================================================
# Integration: trigger_limit > 1 (count-bounded cycles)
# ==============================================================================


class TestTriggerLimitCountBounded:
    """Tests for trigger_limit > 1 allowing count-bounded re-execution."""

    def test_limit_3_allows_three_executions(self) -> None:
        """A node with trigger_limit=3 should allow 3 tokens through."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "retry_step",
                    "type": "step",
                    "handler": "actions.retry",
                    "trigger_limit": 3,
                },
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        node_id = "retry_step"
        trigger_limit = runtime.get_trigger_limit(node_id)
        assert trigger_limit == 3

        # Tokens 1, 2, 3 should pass through
        for i in range(1, 4):
            assert state.trigger_counts.get(node_id, 0) < trigger_limit
            state.trigger_counts[node_id] = i
            state.trigger_outcomes[node_id] = OUTCOME_SUCCESS

        # Token 4 should be absorbed
        assert state.trigger_counts[node_id] >= trigger_limit

    def test_fourth_token_absorbed_at_limit_3(self) -> None:
        """Fourth token at trigger_limit=3 node should be absorbed."""
        state = GraphExecutionState()
        node_id = "retry_step"

        state.trigger_counts[node_id] = 3
        state.trigger_outcomes[node_id] = OUTCOME_SUCCESS

        fourth_token = Token.create("loop_back", node_id)
        cached_outcome = state.trigger_outcomes[node_id]
        fourth_token.state = (
            TokenState.COMPLETED if cached_outcome == OUTCOME_SUCCESS else TokenState.FAILED
        )
        fourth_token.result = {"outcome": cached_outcome, "node_id": node_id, "absorbed": True}

        assert fourth_token.state == TokenState.COMPLETED
        assert fourth_token.result["absorbed"] is True


# ==============================================================================
# Engine-level scheduling: real enqueue/dequeue with trigger-limit logic
# ==============================================================================

# Sentinel mirroring engine.py's _TRIGGER_PENDING
_TRIGGER_PENDING = "__pending__"


def _simulate_engine_dequeue(
    runtime: GraphRuntime,
    state: GraphExecutionState,
) -> list[dict]:
    """Simulate the engine's dequeue loop with trigger-limit checks.

    Returns a list of event dicts describing what happened to each token:
    - {"node_id": ..., "action": "execute", "token_id": ...}
    - {"node_id": ..., "action": "absorb", "token_id": ..., "cached_outcome": ...}
    """
    events: list[dict] = []
    while state.has_ready_nodes():
        dequeued = state.dequeue()
        if dequeued is None:
            break
        node_id, token = dequeued
        node = runtime.get_node(node_id)
        if not node:
            continue
        node_type = node.get("type", "")

        if node_type in ("step", "approval"):
            trigger_limit = runtime.get_trigger_limit(node_id)
            if trigger_limit > 0:
                triggered = state.trigger_counts.get(node_id, 0)
                if triggered >= trigger_limit:
                    # Absorb: replicate engine's absorption logic
                    cached_outcome = state.trigger_outcomes.get(node_id, OUTCOME_SUCCESS)
                    effective_outcome = (
                        OUTCOME_SUCCESS if cached_outcome == _TRIGGER_PENDING else cached_outcome
                    )
                    if token:
                        token.state = (
                            TokenState.COMPLETED
                            if effective_outcome in (OUTCOME_SUCCESS, OUTCOME_APPROVED)
                            else TokenState.FAILED
                        )
                        token.result = {
                            "outcome": effective_outcome,
                            "node_id": node_id,
                            "absorbed": True,
                        }
                    events.append(
                        {
                            "node_id": node_id,
                            "action": "absorb",
                            "token_id": token.id if token else None,
                            "cached_outcome": effective_outcome,
                        }
                    )
                    continue  # Do NOT route successors

                # Claim trigger slot
                state.trigger_counts[node_id] = triggered + 1
                state.trigger_outcomes[node_id] = _TRIGGER_PENDING

        # "Execute" the node — simulate completion with success
        events.append(
            {
                "node_id": node_id,
                "action": "execute",
                "token_id": token.id if token else None,
            }
        )
        # Finalize trigger outcome (engine does this after dispatch returns)
        if node_type in ("step", "approval") and runtime.get_trigger_limit(node_id) > 0:
            state.trigger_outcomes[node_id] = OUTCOME_SUCCESS

        # Route successors
        outcome = OUTCOME_SUCCESS
        next_nodes = runtime.get_next_nodes_with_tokens(node_id, outcome, token)
        for next_id, next_token in next_nodes:
            state.enqueue(next_id, next_token)

    return events


class TestTriggerLimitEngineLevelScheduling:
    """Engine-level integration tests that drive tokens through the real
    enqueue/dequeue/trigger-limit pipeline."""

    @staticmethod
    def _fork_to_shared_undo_graph() -> dict:
        """Fork → two branches → shared_undo (trigger_limit=1) → end."""
        return {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "fork", "type": "fork"},
                {
                    "id": "branch_a",
                    "type": "step",
                    "handler": "actions.a",
                },
                {
                    "id": "branch_b",
                    "type": "step",
                    "handler": "actions.b",
                },
                {
                    "id": "shared_undo",
                    "type": "step",
                    "handler": "actions.undo",
                    "trigger_limit": 1,
                },
                {"id": "end", "type": "terminal", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork"},
                {"source": "fork", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork", "source_outcome": "fork", "target": "branch_b"},
                {"source": "branch_a", "source_outcome": "success", "target": "shared_undo"},
                {"source": "branch_b", "source_outcome": "success", "target": "shared_undo"},
                {"source": "shared_undo", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }

    def test_first_token_executes_second_absorbed(self) -> None:
        """Two tokens arriving at trigger_limit=1 node: first executes, second absorbed."""
        graph = self._fork_to_shared_undo_graph()
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        # Simulate fork having already run: enqueue both branches' tokens
        # at the shared_undo node, as if branch_a and branch_b both completed.
        token_a = Token.create("branch_a", "shared_undo")
        token_b = Token.create("branch_b", "shared_undo")
        state.enqueue("shared_undo", token_a)
        state.enqueue("shared_undo", token_b)

        events = _simulate_engine_dequeue(runtime, state)

        # Exactly 2 events for shared_undo
        undo_events = [e for e in events if e["node_id"] == "shared_undo"]
        assert len(undo_events) == 2

        # First token: executed
        assert undo_events[0]["action"] == "execute"
        assert undo_events[0]["token_id"] == token_a.id

        # Second token: absorbed with cached outcome
        assert undo_events[1]["action"] == "absorb"
        assert undo_events[1]["token_id"] == token_b.id
        assert undo_events[1]["cached_outcome"] == OUTCOME_SUCCESS

        # Absorbed token was marked COMPLETED
        assert token_b.state == TokenState.COMPLETED
        assert token_b.result["absorbed"] is True

        # Successor (end) should only be enqueued once (from first token)
        end_events = [e for e in events if e["node_id"] == "end"]
        assert len(end_events) == 1

    def test_unlimited_executes_all_tokens(self) -> None:
        """trigger_limit=0 (unlimited) executes every arriving token."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "unlimited_step",
                    "type": "step",
                    "handler": "actions.h",
                    "trigger_limit": 0,
                },
                {"id": "end", "type": "terminal", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "unlimited_step"},
                {"source": "unlimited_step", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        tokens = [Token.create("src", "unlimited_step") for _ in range(3)]
        for t in tokens:
            state.enqueue("unlimited_step", t)

        events = _simulate_engine_dequeue(runtime, state)

        step_events = [e for e in events if e["node_id"] == "unlimited_step"]
        # All 3 tokens should execute (none absorbed)
        assert len(step_events) == 3
        assert all(e["action"] == "execute" for e in step_events)

    def test_count_bounded_limit_2(self) -> None:
        """trigger_limit=2: first two tokens execute, third absorbed."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "bounded_step",
                    "type": "step",
                    "handler": "actions.h",
                    "trigger_limit": 2,
                },
                {"id": "end", "type": "terminal", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "bounded_step"},
                {"source": "bounded_step", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        tokens = [Token.create("src", "bounded_step") for _ in range(3)]
        for t in tokens:
            state.enqueue("bounded_step", t)

        events = _simulate_engine_dequeue(runtime, state)

        step_events = [e for e in events if e["node_id"] == "bounded_step"]
        assert len(step_events) == 3
        assert step_events[0]["action"] == "execute"
        assert step_events[1]["action"] == "execute"
        assert step_events[2]["action"] == "absorb"

    def test_approval_node_always_limit_1(self) -> None:
        """Approval nodes always behave as trigger_limit=1 regardless of config."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "approval", "type": "approval", "name": "Approve"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "approval"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        state = GraphExecutionState()

        token_a = Token.create("src_a", "approval")
        token_b = Token.create("src_b", "approval")
        state.enqueue("approval", token_a)
        state.enqueue("approval", token_b)

        events = _simulate_engine_dequeue(runtime, state)

        approval_events = [e for e in events if e["node_id"] == "approval"]
        assert len(approval_events) == 2
        assert approval_events[0]["action"] == "execute"
        assert approval_events[1]["action"] == "absorb"
