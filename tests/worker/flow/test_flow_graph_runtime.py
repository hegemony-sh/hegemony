# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow graph runtime module.

Tests cover:
- Token and TokenState
- JoinState
- GraphRuntime compilation and methods
- Outcome mapping functions
"""

import time

import pytest

from apps.worker.flow_graph_runtime import (
    CANCEL_POLICY_CANCEL_OTHERS,
    CANCEL_POLICY_WAIT,
    DEFAULT_MAX_PARALLELISM,
    FAILURE_POLICY_FAIL_FAST,
    FAILURE_POLICY_IGNORE,
    FAILURE_POLICY_PROPAGATE,
    JOIN_MODE_ALL,
    JOIN_MODE_ANY,
    MAX_PARALLELISM_CEILING,
    NODE_TYPE_FORK,
    NODE_TYPE_JOIN,
    NODE_TYPE_PAUSE,
    NODE_TYPE_START,
    NODE_TYPE_STEP,
    NODE_TYPE_TERMINAL,
    OUTCOME_APPROVED,
    OUTCOME_CANCELLED,
    OUTCOME_EXPIRED,
    OUTCOME_FAILURE,
    OUTCOME_JOIN_FAILED,
    OUTCOME_JOINED,
    OUTCOME_REJECTED,
    OUTCOME_SUCCESS,
    GraphRuntime,
    JoinState,
    Token,
    TokenState,
    map_approval_result_to_outcome,
    map_step_result_to_outcome,
)

# ==============================================================================
# Token Tests
# ==============================================================================


class TestToken:
    """Tests for Token dataclass."""

    def test_create_default(self):
        """Test Token creation with defaults."""
        token = Token()

        assert token.id is not None
        assert len(token.id) == 36  # UUID format
        assert token.source_fork_id is None
        assert token.current_node_id == ""
        assert token.state == TokenState.ACTIVE
        assert token.result == {}

    def test_create_classmethod(self):
        """Test Token.create classmethod."""
        token = Token.create(fork_id="fork1", node_id="step1")

        assert token.source_fork_id == "fork1"
        assert token.current_node_id == "step1"
        assert token.state == TokenState.ACTIVE

    def test_create_without_fork(self):
        """Test Token.create without fork_id."""
        token = Token.create(fork_id=None, node_id="start")

        assert token.source_fork_id is None
        assert token.current_node_id == "start"


class TestTokenState:
    """Tests for TokenState enum."""

    def test_values(self):
        """Test TokenState enum values."""
        assert TokenState.ACTIVE == "active"
        assert TokenState.COMPLETED == "completed"
        assert TokenState.FAILED == "failed"
        assert TokenState.CANCELLED == "cancelled"


# ==============================================================================
# JoinState Tests
# ==============================================================================


class TestJoinState:
    """Tests for JoinState dataclass."""

    def test_create_default(self):
        """Test JoinState creation."""
        join = JoinState(join_node_id="join1", expected_count=3)

        assert join.join_node_id == "join1"
        assert join.expected_count == 3
        assert join.arrived_tokens == []
        assert join.completed_count == 0
        assert join.failed_count == 0
        assert join.cancelled_count == 0

    def test_add_completed_token(self):
        """Test add_token with completed token."""
        join = JoinState(join_node_id="join1", expected_count=2)
        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.COMPLETED

        join.add_token(token)

        assert join.total_arrived == 1
        assert join.completed_count == 1
        assert join.failed_count == 0

    def test_add_failed_token(self):
        """Test add_token with failed token."""
        join = JoinState(join_node_id="join1", expected_count=2)
        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.FAILED

        join.add_token(token)

        assert join.total_arrived == 1
        assert join.completed_count == 0
        assert join.failed_count == 1

    def test_add_cancelled_token(self):
        """Test add_token with cancelled token."""
        join = JoinState(join_node_id="join1", expected_count=2)
        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.CANCELLED

        join.add_token(token)

        assert join.cancelled_count == 1

    def test_total_arrived_property(self):
        """Test total_arrived property."""
        join = JoinState(join_node_id="join1", expected_count=3)

        assert join.total_arrived == 0

        for i in range(3):
            token = Token.create(fork_id="fork1", node_id=f"step{i}")
            token.state = TokenState.COMPLETED
            join.add_token(token)

        assert join.total_arrived == 3

    # ----- should_continue tests -----

    def test_should_continue_all_mode_not_all_arrived(self):
        """Test should_continue in 'all' mode when not all tokens arrived."""
        join = JoinState(join_node_id="join1", expected_count=2)
        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.COMPLETED
        join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ALL, FAILURE_POLICY_PROPAGATE)

        assert should_continue is False
        assert outcome == ""

    def test_should_continue_all_mode_all_succeeded(self):
        """Test should_continue in 'all' mode when all succeed."""
        join = JoinState(join_node_id="join1", expected_count=2)

        for i in range(2):
            token = Token.create(fork_id="fork1", node_id=f"step{i}")
            token.state = TokenState.COMPLETED
            join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ALL, FAILURE_POLICY_PROPAGATE)

        assert should_continue is True
        assert outcome == OUTCOME_JOINED

    def test_should_continue_all_mode_with_failure_propagate(self):
        """Test should_continue in 'all' mode with failure and propagate policy."""
        join = JoinState(join_node_id="join1", expected_count=2)

        token1 = Token.create(fork_id="fork1", node_id="step1")
        token1.state = TokenState.COMPLETED
        join.add_token(token1)

        token2 = Token.create(fork_id="fork1", node_id="step2")
        token2.state = TokenState.FAILED
        join.add_token(token2)

        should_continue, outcome = join.should_continue(JOIN_MODE_ALL, FAILURE_POLICY_PROPAGATE)

        assert should_continue is True
        assert outcome == OUTCOME_JOIN_FAILED

    def test_should_continue_all_mode_with_failure_ignore(self):
        """Test should_continue in 'all' mode with failure and ignore policy."""
        join = JoinState(join_node_id="join1", expected_count=2)

        token1 = Token.create(fork_id="fork1", node_id="step1")
        token1.state = TokenState.COMPLETED
        join.add_token(token1)

        token2 = Token.create(fork_id="fork1", node_id="step2")
        token2.state = TokenState.FAILED
        join.add_token(token2)

        should_continue, outcome = join.should_continue(JOIN_MODE_ALL, FAILURE_POLICY_IGNORE)

        assert should_continue is True
        assert outcome == OUTCOME_JOINED  # Ignores failure, has successful

    def test_should_continue_fail_fast_immediate(self):
        """Test should_continue with fail_fast policy triggers immediately."""
        join = JoinState(join_node_id="join1", expected_count=3)

        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.FAILED
        join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ALL, FAILURE_POLICY_FAIL_FAST)

        assert should_continue is True
        assert outcome == OUTCOME_JOIN_FAILED

    def test_should_continue_any_mode_first_success(self):
        """Test should_continue in 'any' mode continues on first success."""
        join = JoinState(join_node_id="join1", expected_count=3)

        token = Token.create(fork_id="fork1", node_id="step1")
        token.state = TokenState.COMPLETED
        join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ANY, FAILURE_POLICY_PROPAGATE)

        assert should_continue is True
        assert outcome == OUTCOME_JOINED

    def test_should_continue_any_mode_all_failed(self):
        """Test should_continue in 'any' mode when all branches fail."""
        join = JoinState(join_node_id="join1", expected_count=2)

        for i in range(2):
            token = Token.create(fork_id="fork1", node_id=f"step{i}")
            token.state = TokenState.FAILED
            join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ANY, FAILURE_POLICY_PROPAGATE)

        assert should_continue is True
        assert outcome == OUTCOME_JOIN_FAILED

    def test_should_continue_any_mode_all_cancelled(self):
        """Test should_continue in 'any' mode when all branches cancelled."""
        join = JoinState(join_node_id="join1", expected_count=2)

        for i in range(2):
            token = Token.create(fork_id="fork1", node_id=f"step{i}")
            token.state = TokenState.CANCELLED
            join.add_token(token)

        should_continue, outcome = join.should_continue(JOIN_MODE_ANY, FAILURE_POLICY_PROPAGATE)

        assert should_continue is True
        assert outcome == OUTCOME_CANCELLED


# ==============================================================================
# GraphRuntime Compilation Tests
# ==============================================================================


class TestGraphRuntimeCompilation:
    """Tests for GraphRuntime.compile method."""

    def test_compile_empty_graph(self):
        """Test compiling an empty graph."""
        graph = {"nodes": [], "edges": [], "start_node_id": ""}

        runtime = GraphRuntime.compile(graph)

        assert runtime.nodes_by_id == {}
        assert runtime.start_node_id == ""
        assert runtime.out_edges == {}

    def test_compile_simple_graph(self):
        """Test compiling a simple linear graph."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "step1", "type": NODE_TYPE_STEP},
                {"id": "end", "type": NODE_TYPE_TERMINAL},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "step1"},
                {"source": "step1", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.start_node_id == "start"
        assert len(runtime.nodes_by_id) == 3
        assert runtime.get_next_nodes("start", "start") == ["step1"]
        assert runtime.get_next_nodes("step1", "success") == ["end"]

    def test_compile_ignores_legacy_policy(self):
        """Legacy nested graph policy is ignored; only top-level keys apply."""
        graph = {
            "nodes": [],
            "edges": [],
            "start_node_id": "start",
            # Both values differ from the defaults asserted below, so the test
            # distinguishes "legacy policy ignored" from "legacy policy honoured".
            "policy": {
                "max_total_node_executions": 500,
                "max_parallelism": 7,
            },
        }

        runtime = GraphRuntime.compile(graph)

        # Legacy nested policy is ignored; default budget gives loops headroom.
        assert runtime.max_total_node_executions == 750
        assert runtime.max_parallelism == DEFAULT_MAX_PARALLELISM

    def test_compile_reads_top_level_max_parallelism(self):
        """The concurrency window is per-flow, read from the top-level graph key."""
        graph = {"nodes": [], "edges": [], "start_node_id": "start", "max_parallelism": 40}

        assert GraphRuntime.compile(graph).max_parallelism == 40

    def test_compile_clamps_max_parallelism_to_ceiling(self):
        """A stored graph above the ceiling still runs, clamped rather than rejected."""
        graph = {
            "nodes": [],
            "edges": [],
            "start_node_id": "start",
            "max_parallelism": MAX_PARALLELISM_CEILING + 500,
        }

        assert GraphRuntime.compile(graph).max_parallelism == MAX_PARALLELISM_CEILING

    @pytest.mark.parametrize("bad", [0, -1, True, "30", 2.5, None])
    def test_compile_falls_back_to_default_for_malformed_max_parallelism(self, bad):
        """Malformed values must not disable scheduling (a 0 window stalls the run)."""
        graph = {"nodes": [], "edges": [], "start_node_id": "start", "max_parallelism": bad}

        assert GraphRuntime.compile(graph).max_parallelism == DEFAULT_MAX_PARALLELISM

    def test_compile_with_termination_edges(self):
        """Test compiling a graph with termination edges."""
        graph = {
            "nodes": [
                {"id": "monitor1", "type": NODE_TYPE_STEP},
                {"id": "join1", "type": NODE_TYPE_JOIN},
            ],
            "edges": [
                {
                    "source": "monitor1",
                    "target": "join1",
                    "type": "termination",
                    "source_outcome": "",
                },
            ],
            "start_node_id": "start",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.get_monitors_to_terminate("join1") == ["monitor1"]

    def test_compile_fork_join(self):
        """Test compiling a graph with fork and join."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "fork1", "type": NODE_TYPE_FORK},
                {"id": "branch_a", "type": NODE_TYPE_STEP},
                {"id": "branch_b", "type": NODE_TYPE_STEP},
                {"id": "join1", "type": NODE_TYPE_JOIN},
                {"id": "end", "type": NODE_TYPE_TERMINAL},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork1"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_b"},
                {"source": "branch_a", "source_outcome": "success", "target": "join1"},
                {"source": "branch_b", "source_outcome": "success", "target": "join1"},
                {"source": "join1", "source_outcome": "joined", "target": "end"},
            ],
            "start_node_id": "start",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.get_fork_targets("fork1") == ["branch_a", "branch_b"]
        assert runtime.is_fork_node("fork1") is True
        assert runtime.is_join_node("join1") is True
        assert runtime.is_fork_node("branch_a") is False


# ==============================================================================
# GraphRuntime Cycle Detection Tests
# ==============================================================================


class TestGraphRuntimeCycleDetection:
    """Tests for cycle detection in GraphRuntime."""

    def test_no_cycle_linear(self):
        """Test linear graph has no cycle."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "step1", "type": NODE_TYPE_STEP},
                {"id": "end", "type": NODE_TYPE_TERMINAL},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "step1"},
                {"source": "step1", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.has_cycle is False

    def test_cycle_detected(self):
        """Test cycle is detected."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "step1", "type": NODE_TYPE_STEP},
                {"id": "step2", "type": NODE_TYPE_STEP},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "step1"},
                {"source": "step1", "source_outcome": "success", "target": "step2"},
                {"source": "step2", "source_outcome": "success", "target": "step1"},  # Cycle!
            ],
            "start_node_id": "start",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.has_cycle is True

    def test_no_cycle_with_empty_start(self):
        """Test no cycle detection with empty start node."""
        graph = {
            "nodes": [],
            "edges": [],
            "start_node_id": "",
        }

        runtime = GraphRuntime.compile(graph)

        assert runtime.has_cycle is False


# ==============================================================================
# GraphRuntime Node Access Tests
# ==============================================================================


class TestGraphRuntimeNodeAccess:
    """Tests for GraphRuntime node access methods."""

    @pytest.fixture
    def simple_runtime(self):
        """Create a simple runtime for testing."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "step1", "type": NODE_TYPE_STEP, "name": "Test Step"},
                {"id": "end", "type": NODE_TYPE_TERMINAL},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "step1"},
                {"source": "step1", "source_outcome": "success", "target": "end"},
            ],
            "start_node_id": "start",
        }
        return GraphRuntime.compile(graph)

    def test_get_node(self, simple_runtime):
        """Test get_node returns correct node."""
        node = simple_runtime.get_node("step1")

        assert node is not None
        assert node["id"] == "step1"
        assert node["name"] == "Test Step"

    def test_get_node_nonexistent(self, simple_runtime):
        """Test get_node returns None for nonexistent."""
        node = simple_runtime.get_node("nonexistent")

        assert node is None

    def test_get_start_node(self, simple_runtime):
        """Test get_start_node returns start node."""
        node = simple_runtime.get_start_node()

        assert node is not None
        assert node["id"] == "start"
        assert node["type"] == NODE_TYPE_START

    def test_get_initial_nodes(self, simple_runtime):
        """Test get_initial_nodes returns nodes after start."""
        nodes = simple_runtime.get_initial_nodes()

        assert nodes == ["step1"]

    def test_get_next_nodes(self, simple_runtime):
        """Test get_next_nodes returns correct targets."""
        nodes = simple_runtime.get_next_nodes("step1", "success")

        assert nodes == ["end"]

    def test_get_next_nodes_no_edge(self, simple_runtime):
        """Test get_next_nodes returns empty for no matching edge."""
        nodes = simple_runtime.get_next_nodes("step1", "failure")

        assert nodes == []


# ==============================================================================
# GraphRuntime Join Configuration Tests
# ==============================================================================


class TestGraphRuntimeJoinConfig:
    """Tests for GraphRuntime join configuration."""

    def test_get_join_config_default(self):
        """Test get_join_config with default values."""
        graph = {
            "nodes": [
                {"id": "fork1", "type": NODE_TYPE_FORK},
                {"id": "branch_a", "type": NODE_TYPE_STEP},
                {"id": "branch_b", "type": NODE_TYPE_STEP},
                {"id": "join1", "type": NODE_TYPE_JOIN},
            ],
            "edges": [
                {"source": "fork1", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_b"},
                {"source": "branch_a", "source_outcome": "success", "target": "join1"},
                {"source": "branch_b", "source_outcome": "success", "target": "join1"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        mode, failure_policy, cancel_policy, expected = runtime.get_join_config("join1")

        assert mode == JOIN_MODE_ALL
        assert failure_policy == FAILURE_POLICY_PROPAGATE
        assert cancel_policy == CANCEL_POLICY_WAIT
        assert expected == 2  # Two branches

    def test_get_join_config_custom(self):
        """Test get_join_config with custom settings."""
        graph = {
            "nodes": [
                {
                    "id": "join1",
                    "type": NODE_TYPE_JOIN,
                    "join_mode": JOIN_MODE_ANY,
                    "failure_policy": FAILURE_POLICY_FAIL_FAST,
                    "cancel_policy": CANCEL_POLICY_CANCEL_OTHERS,
                },
            ],
            "edges": [],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        mode, failure_policy, cancel_policy, _ = runtime.get_join_config("join1")

        assert mode == JOIN_MODE_ANY
        assert failure_policy == FAILURE_POLICY_FAIL_FAST
        assert cancel_policy == CANCEL_POLICY_CANCEL_OTHERS

    def test_downstream_join_counts_upstream_join_once_for_multiple_outcomes(self):
        """A join emits one selected outcome, so downstream joins expect one token from it."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "fork1", "type": NODE_TYPE_FORK},
                {"id": "branch_a", "type": NODE_TYPE_STEP},
                {"id": "branch_b", "type": NODE_TYPE_STEP},
                {"id": "join1", "type": NODE_TYPE_JOIN},
                {"id": "join2", "type": NODE_TYPE_JOIN},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork1"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_b"},
                {"source": "branch_a", "source_outcome": "success", "target": "join1"},
                {"source": "branch_b", "source_outcome": "success", "target": "join1"},
                {"source": "join1", "source_outcome": "joined", "target": "join2"},
                {"source": "join1", "source_outcome": "join_failed", "target": "join2"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        _, _, _, expected = runtime.get_join_config("join2")

        assert expected == 1

    def test_join_expected_count_ignores_disconnected_token_sources(self):
        """Disconnected forks must not make reachable joins wait for impossible tokens."""
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "fork1", "type": NODE_TYPE_FORK},
                {"id": "branch_a", "type": NODE_TYPE_STEP},
                {"id": "branch_b", "type": NODE_TYPE_STEP},
                {"id": "join1", "type": NODE_TYPE_JOIN},
                {"id": "disconnected_fork", "type": NODE_TYPE_FORK},
                {"id": "disconnected_branch", "type": NODE_TYPE_STEP},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork1"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_b"},
                {"source": "branch_a", "source_outcome": "success", "target": "join1"},
                {"source": "branch_b", "source_outcome": "success", "target": "join1"},
                {
                    "source": "disconnected_fork",
                    "source_outcome": "fork",
                    "target": "disconnected_branch",
                },
                {
                    "source": "disconnected_branch",
                    "source_outcome": "success",
                    "target": "join1",
                },
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)

        _, _, _, expected = runtime.get_join_config("join1")

        assert expected == 2

    def test_get_join_config_nonexistent(self):
        """Test get_join_config for nonexistent node."""
        runtime = GraphRuntime.compile({"nodes": [], "edges": [], "start_node_id": ""})

        mode, failure_policy, cancel_policy, expected = runtime.get_join_config("nonexistent")

        assert mode == JOIN_MODE_ALL
        assert expected == 0


# ==============================================================================
# GraphRuntime Token Creation Tests
# ==============================================================================


class TestGraphRuntimeTokens:
    """Tests for GraphRuntime token-related methods."""

    @pytest.fixture
    def fork_runtime(self):
        """Create a runtime with fork for testing."""
        graph = {
            "nodes": [
                {"id": "fork1", "type": NODE_TYPE_FORK},
                {"id": "branch_a", "type": NODE_TYPE_STEP},
                {"id": "branch_b", "type": NODE_TYPE_STEP},
                {"id": "branch_c", "type": NODE_TYPE_STEP},
            ],
            "edges": [
                {"source": "fork1", "source_outcome": "fork", "target": "branch_a"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_b"},
                {"source": "fork1", "source_outcome": "fork", "target": "branch_c"},
            ],
            "start_node_id": "start",
        }
        return GraphRuntime.compile(graph)

    def test_create_tokens_for_fork(self, fork_runtime):
        """Test create_tokens_for_fork creates tokens for each branch."""
        tokens = fork_runtime.create_tokens_for_fork("fork1")

        assert len(tokens) == 3
        for token in tokens:
            assert token.source_fork_id == "fork1"
            assert token.state == TokenState.ACTIVE

    def test_get_next_nodes_with_tokens_fork(self, fork_runtime):
        """Test get_next_nodes_with_tokens for fork node."""
        results = fork_runtime.get_next_nodes_with_tokens("fork1", "fork", None)

        assert len(results) == 3
        for node_id, token in results:
            assert node_id in ["branch_a", "branch_b", "branch_c"]
            assert token is not None
            assert token.source_fork_id == "fork1"

    def test_get_next_nodes_with_tokens_step(self):
        """Test get_next_nodes_with_tokens for regular step."""
        graph = {
            "nodes": [
                {"id": "step1", "type": NODE_TYPE_STEP},
                {"id": "step2", "type": NODE_TYPE_STEP},
            ],
            "edges": [
                {"source": "step1", "source_outcome": "success", "target": "step2"},
            ],
            "start_node_id": "start",
        }
        runtime = GraphRuntime.compile(graph)
        existing_token = Token.create("fork1", "step1")

        results = runtime.get_next_nodes_with_tokens("step1", "success", existing_token)

        assert len(results) == 1
        node_id, token = results[0]
        assert node_id == "step2"
        assert token is existing_token  # Same token passed forward


# ==============================================================================
# Outcome Mapping Tests
# ==============================================================================


class TestMapStepResultToOutcome:
    """Tests for map_step_result_to_outcome function."""

    def test_success(self):
        """Test mapping success result."""
        assert map_step_result_to_outcome(success=True) == OUTCOME_SUCCESS

    def test_failure(self):
        """Test mapping failure result."""
        assert map_step_result_to_outcome(success=False) == OUTCOME_FAILURE

    def test_cancelled(self):
        """Test mapping cancelled result."""
        assert map_step_result_to_outcome(success=True, cancelled=True) == OUTCOME_CANCELLED
        assert map_step_result_to_outcome(success=False, cancelled=True) == OUTCOME_CANCELLED


class TestMapApprovalResultToOutcome:
    """Tests for map_approval_result_to_outcome function."""

    def test_approved(self):
        """Test mapping approved result."""
        assert map_approval_result_to_outcome(approved=True) == OUTCOME_APPROVED

    def test_rejected_via_approved_false(self):
        """Test mapping rejected via approved=False."""
        assert map_approval_result_to_outcome(approved=False) == OUTCOME_REJECTED

    def test_rejected_explicit(self):
        """Test mapping explicit rejected."""
        assert map_approval_result_to_outcome(approved=None, rejected=True) == OUTCOME_REJECTED

    def test_expired(self):
        """Test mapping expired result."""
        assert map_approval_result_to_outcome(approved=None, expired=True) == OUTCOME_EXPIRED

    def test_cancelled(self):
        """Test mapping cancelled result."""
        assert map_approval_result_to_outcome(approved=None, cancelled=True) == OUTCOME_CANCELLED

    def test_ambiguous_defaults_to_cancelled(self):
        """Test ambiguous state defaults to cancelled."""
        assert map_approval_result_to_outcome(approved=None) == OUTCOME_CANCELLED

    def test_priority_cancelled_over_expired(self):
        """Test cancelled takes priority over expired."""
        assert (
            map_approval_result_to_outcome(approved=None, expired=True, cancelled=True)
            == OUTCOME_CANCELLED
        )


# ==============================================================================
# GraphRuntime Node Type Checks Tests
# ==============================================================================


class TestGraphRuntimeNodeTypeChecks:
    """Tests for GraphRuntime node type checking methods."""

    def test_is_fork_node_true(self):
        """Test is_fork_node returns True for fork nodes."""
        graph = {
            "nodes": [{"id": "fork1", "type": NODE_TYPE_FORK}],
            "edges": [],
            "start_node_id": "",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.is_fork_node("fork1") is True

    def test_is_fork_node_false(self):
        """Test is_fork_node returns False for non-fork nodes."""
        graph = {
            "nodes": [{"id": "step1", "type": NODE_TYPE_STEP}],
            "edges": [],
            "start_node_id": "",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.is_fork_node("step1") is False

    def test_is_fork_node_nonexistent(self):
        """Test is_fork_node returns False for nonexistent nodes."""
        runtime = GraphRuntime.compile({"nodes": [], "edges": [], "start_node_id": ""})

        assert runtime.is_fork_node("nonexistent") is False

    def test_is_join_node_true(self):
        """Test is_join_node returns True for join nodes."""
        graph = {
            "nodes": [{"id": "join1", "type": NODE_TYPE_JOIN}],
            "edges": [],
            "start_node_id": "",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.is_join_node("join1") is True

    def test_is_join_node_false(self):
        """Test is_join_node returns False for non-join nodes."""
        graph = {
            "nodes": [{"id": "step1", "type": NODE_TYPE_STEP}],
            "edges": [],
            "start_node_id": "",
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.is_join_node("step1") is False


class TestPauseNodeRuntime:
    """Tests for pause node semantics in the graph runtime."""

    def _pause_graph(self, pause_overrides: dict | None = None) -> dict:
        pause = {"id": "pause1", "type": NODE_TYPE_PAUSE, "name": "Pause"}
        if pause_overrides:
            pause.update(pause_overrides)
        return {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                pause,
                {"id": "end-ok", "type": NODE_TYPE_TERMINAL},
                {"id": "end-fail", "type": NODE_TYPE_TERMINAL, "terminal_status": "failure"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "pause1"},
                {"source": "pause1", "source_outcome": "success", "target": "end-ok"},
                {"source": "pause1", "source_outcome": "failure", "target": "end-fail"},
            ],
            "start_node_id": "start",
        }

    def test_pause_node_outcomes(self):
        runtime = GraphRuntime.compile(self._pause_graph())

        node = runtime.get_node("pause1")
        assert node is not None
        outcomes = runtime.node_outcomes(node)

        assert outcomes == [OUTCOME_SUCCESS, OUTCOME_FAILURE]

    def test_pause_node_edge_routing(self):
        runtime = GraphRuntime.compile(self._pause_graph())

        assert runtime.get_next_nodes("pause1", OUTCOME_SUCCESS) == ["end-ok"]
        assert runtime.get_next_nodes("pause1", OUTCOME_FAILURE) == ["end-fail"]

    def test_pause_node_trigger_limit_is_always_one(self):
        # Even an explicit trigger_limit on the node is overridden
        runtime = GraphRuntime.compile(self._pause_graph({"trigger_limit": 5}))

        assert runtime.get_trigger_limit("pause1") == 1


class TestJoinCountsOnWideGraphs:
    """Join token counts stay correct, and quick to compute, on wide graphs."""

    @staticmethod
    def _wide_fork_graph(width: int) -> dict:
        # start -> fork -> width branches -> one shared chain -> width joins
        nodes = [{"id": "start", "type": NODE_TYPE_START}, {"id": "fork", "type": NODE_TYPE_FORK}]
        edges = [{"source": "start", "source_outcome": "start", "target": "fork"}]
        for i in range(width):
            nodes.append({"id": f"b{i}", "type": NODE_TYPE_STEP})
            edges.append({"source": "fork", "source_outcome": "fork", "target": f"b{i}"})
            edges.append({"source": f"b{i}", "source_outcome": "success", "target": "c0"})
        for i in range(width):
            nodes.append({"id": f"c{i}", "type": NODE_TYPE_STEP})
            if i:
                edges.append(
                    {"source": f"c{i - 1}", "source_outcome": "success", "target": f"c{i}"}
                )
        for i in range(width):
            nodes.append({"id": f"j{i}", "type": NODE_TYPE_JOIN})
            edges.append(
                {"source": f"c{width - 1}", "source_outcome": "success", "target": f"j{i}"}
            )
        return {"nodes": nodes, "edges": edges}

    def test_every_fork_branch_counts_once_per_join(self):
        runtime = GraphRuntime.compile(self._wide_fork_graph(5))

        assert runtime.join_expected_counts == {f"j{i}": 5 for i in range(5)}

    def test_wide_graph_compiles_in_linear_time(self):
        start = time.perf_counter()
        runtime = GraphRuntime.compile(self._wide_fork_graph(300))
        elapsed = time.perf_counter() - start

        assert runtime.join_expected_counts["j0"] == 300
        assert elapsed < 1.0

    def test_join_stops_branch_reach_at_an_intermediate_join(self):
        # fork -> a -> j1 -> j2 and fork -> b -> j2: j1 consolidates branch a,
        # so j2 waits for one token from j1 and one from b.
        graph = {
            "nodes": [
                {"id": "start", "type": NODE_TYPE_START},
                {"id": "fork", "type": NODE_TYPE_FORK},
                {"id": "a", "type": NODE_TYPE_STEP},
                {"id": "b", "type": NODE_TYPE_STEP},
                {"id": "j1", "type": NODE_TYPE_JOIN},
                {"id": "j2", "type": NODE_TYPE_JOIN},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "fork"},
                {"source": "fork", "source_outcome": "fork", "target": "a"},
                {"source": "fork", "source_outcome": "fork", "target": "b"},
                {"source": "a", "source_outcome": "success", "target": "j1"},
                {"source": "a", "source_outcome": "failure", "target": "j1"},
                {"source": "j1", "source_outcome": "joined", "target": "j2"},
                {"source": "j1", "source_outcome": "join_failed", "target": "j2"},
                {"source": "b", "source_outcome": "success", "target": "j2"},
            ],
        }
        runtime = GraphRuntime.compile(graph)

        assert runtime.join_expected_counts == {"j1": 1, "j2": 2}
