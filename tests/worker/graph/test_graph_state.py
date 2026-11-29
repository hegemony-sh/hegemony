# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for graph execution state management.

Tests cover:
- PendingActivity dataclass
- PendingApproval dataclass
- JoinStateTracker
- GraphExecutionState methods
"""

from unittest.mock import MagicMock

from apps.worker.flow_graph_runtime import JoinState, Token, TokenState
from apps.worker.graph_engine.state import (
    GraphExecutionState,
    JoinStateTracker,
    PendingActivity,
    PendingApproval,
)

# ==============================================================================
# PendingActivity Tests
# ==============================================================================


class TestPendingActivity:
    """Tests for PendingActivity dataclass."""

    def test_create_minimal(self):
        """Test creating PendingActivity with required fields."""
        activity = PendingActivity(
            exec_key="node1_1",
            node_id="node1",
            step_run_id="sr-123",
            step_data={"handler": "test"},
        )

        assert activity.exec_key == "node1_1"
        assert activity.node_id == "node1"
        assert activity.step_run_id == "sr-123"
        assert activity.step_data == {"handler": "test"}
        assert activity.token is None
        assert activity.branch_id is None
        assert activity.is_background is False

    def test_create_full(self):
        """Test creating PendingActivity with all fields."""
        token = Token.create(fork_id="fork1", node_id="node1")
        activity = PendingActivity(
            exec_key="node1_1",
            node_id="node1",
            step_run_id="sr-123",
            step_data={"handler": "test"},
            token=token,
            branch_id="branch-1",
            is_background=True,
        )

        assert activity.token is token
        assert activity.branch_id == "branch-1"
        assert activity.is_background is True


# ==============================================================================
# PendingApproval Tests
# ==============================================================================


class TestPendingApproval:
    """Tests for PendingApproval dataclass."""

    def test_create_minimal(self):
        """Test creating PendingApproval with required fields."""
        approval = PendingApproval(
            approval_id="apr-123",
            node_id="approval_node",
            step_run_id="sr-456",
            step_data={"title": "Approve this"},
        )

        assert approval.approval_id == "apr-123"
        assert approval.node_id == "approval_node"
        assert approval.token is None
        assert approval.timeout_seconds is None

    def test_create_with_timeout(self):
        """Test creating PendingApproval with timeout."""
        approval = PendingApproval(
            approval_id="apr-123",
            node_id="approval_node",
            step_run_id="sr-456",
            step_data={"title": "Approve"},
            timeout_seconds=3600,
        )

        assert approval.timeout_seconds == 3600


# ==============================================================================
# JoinStateTracker Tests
# ==============================================================================


class TestJoinStateTracker:
    """Tests for JoinStateTracker."""

    def test_create(self):
        """Test creating JoinStateTracker."""
        join_state = JoinState(join_node_id="join1", expected_count=3)
        tracker = JoinStateTracker(
            join_state=join_state,
            node_id="join1",
            expected_count=3,
        )

        assert tracker.node_id == "join1"
        assert tracker.expected_count == 3

    def test_property_delegates(self):
        """Test that properties delegate to join_state."""
        join_state = JoinState(join_node_id="join1", expected_count=2)
        tracker = JoinStateTracker(
            join_state=join_state,
            node_id="join1",
            expected_count=2,
        )

        assert tracker.total_arrived == 0
        assert tracker.completed_count == 0
        assert tracker.failed_count == 0

    def test_add_token_delegates(self):
        """Test that add_token delegates to join_state."""
        join_state = JoinState(join_node_id="join1", expected_count=2)
        tracker = JoinStateTracker(
            join_state=join_state,
            node_id="join1",
            expected_count=2,
        )

        token = Token.create(fork_id="fork1", node_id="node1")
        token.state = TokenState.COMPLETED
        tracker.add_token(token)

        assert tracker.total_arrived == 1
        assert tracker.completed_count == 1

    def test_should_continue_delegates(self):
        """Test that should_continue delegates to join_state."""
        join_state = JoinState(join_node_id="join1", expected_count=1)
        tracker = JoinStateTracker(
            join_state=join_state,
            node_id="join1",
            expected_count=1,
        )

        token = Token.create(fork_id="fork1", node_id="node1")
        token.state = TokenState.COMPLETED
        tracker.add_token(token)

        # All arrived, so should continue
        should_continue, outcome = tracker.should_continue("all", "propagate")
        assert should_continue is True
        assert outcome == "joined"


# ==============================================================================
# GraphExecutionState Queue Tests
# ==============================================================================


class TestGraphExecutionStateQueue:
    """Tests for GraphExecutionState queue operations."""

    def test_initial_state(self):
        """Test initial state of GraphExecutionState."""
        state = GraphExecutionState()

        assert state.has_ready_nodes() is False
        assert state.ready_queue_size() == 0
        assert state.dequeue() is None

    def test_enqueue_dequeue(self):
        """Test basic enqueue/dequeue."""
        state = GraphExecutionState()

        state.enqueue("node1")
        assert state.has_ready_nodes() is True
        assert state.ready_queue_size() == 1

        result = state.dequeue()
        assert result == ("node1", None)
        assert state.has_ready_nodes() is False

    def test_enqueue_with_token(self):
        """Test enqueue with token."""
        state = GraphExecutionState()
        token = Token.create(fork_id="fork1", node_id="start")

        state.enqueue("node1", token)
        result = state.dequeue()

        assert result is not None
        assert result[0] == "node1"
        assert result[1] is token

    def test_enqueue_many(self):
        """Test enqueue_many."""
        state = GraphExecutionState()

        state.enqueue_many(
            [
                ("node1", None),
                ("node2", None),
                ("node3", None),
            ]
        )

        assert state.ready_queue_size() == 3
        r1 = state.dequeue()
        r2 = state.dequeue()
        r3 = state.dequeue()
        assert r1 is not None and r1[0] == "node1"
        assert r2 is not None and r2[0] == "node2"
        assert r3 is not None and r3[0] == "node3"


# ==============================================================================
# GraphExecutionState Visit Tracking Tests
# ==============================================================================


class TestGraphExecutionStateVisits:
    """Tests for GraphExecutionState visit tracking."""

    def test_bump_visit_increments(self):
        """Test bump_visit increments and returns count."""
        state = GraphExecutionState()

        assert state.bump_visit("node1") == 1
        assert state.bump_visit("node1") == 2
        assert state.bump_visit("node1") == 3

    def test_bump_visit_separate_nodes(self):
        """Test bump_visit tracks nodes separately."""
        state = GraphExecutionState()

        assert state.bump_visit("node1") == 1
        assert state.bump_visit("node2") == 1
        assert state.bump_visit("node1") == 2
        assert state.bump_visit("node2") == 2

    def test_get_exec_key(self):
        """Test get_exec_key returns correct format."""
        state = GraphExecutionState()

        # Before any visits
        assert state.get_exec_key("node1") == "node1_0"

        # After visits
        state.bump_visit("node1")
        assert state.get_exec_key("node1") == "node1_1"

    def test_increment_executions(self):
        """Test increment_executions."""
        state = GraphExecutionState()

        assert state.total_executions == 0
        assert state.increment_executions() == 1
        assert state.increment_executions() == 2
        assert state.total_executions == 2


# ==============================================================================
# GraphExecutionState Terminal State Tests
# ==============================================================================


class TestGraphExecutionStateTerminal:
    """Tests for GraphExecutionState terminal state."""

    def test_mark_terminal(self):
        """Test mark_terminal sets all terminal fields."""
        state = GraphExecutionState()

        assert state.terminal_reached is False
        assert state.terminal_node_id is None
        assert state.terminal_outcome is None

        state.mark_terminal("end_node", "completed")

        assert state.terminal_reached is True
        assert state.terminal_node_id == "end_node"
        assert state.terminal_outcome == "completed"


# ==============================================================================
# GraphExecutionState Activity Tracking Tests
# ==============================================================================


class TestGraphExecutionStateActivities:
    """Tests for GraphExecutionState activity tracking."""

    def test_track_activity(self):
        """Test track_activity stores handle."""
        state = GraphExecutionState()
        mock_handle = MagicMock()

        state.track_activity("node1_1", mock_handle)

        assert "node1_1" in state.active_activities
        assert state.active_activities["node1_1"] is mock_handle

    def test_track_activity_with_branch(self):
        """Test track_activity with branch_id."""
        state = GraphExecutionState()
        mock_handle = MagicMock()

        state.track_activity("node1_1", mock_handle, branch_id="branch-1")

        assert state.activity_to_branch["node1_1"] == "branch-1"

    def test_pop_activity(self):
        """Test pop_activity removes and returns handle."""
        state = GraphExecutionState()
        mock_handle = MagicMock()
        state.track_activity("node1_1", mock_handle, branch_id="branch-1")

        result = state.pop_activity("node1_1")

        assert result is mock_handle
        assert "node1_1" not in state.active_activities
        assert "node1_1" not in state.activity_to_branch

    def test_pop_activity_nonexistent(self):
        """Test pop_activity returns None for nonexistent."""
        state = GraphExecutionState()

        result = state.pop_activity("nonexistent")
        assert result is None

    def test_activity_count(self):
        """Test activity_count returns correct count."""
        state = GraphExecutionState()

        assert state.activity_count() == 0

        state.track_activity("a1", MagicMock())
        state.track_activity("a2", MagicMock())

        assert state.activity_count() == 2


# ==============================================================================
# GraphExecutionState Parallel Activity Tests
# ==============================================================================


class TestGraphExecutionStateParallel:
    """Tests for GraphExecutionState parallel activity tracking."""

    def test_track_parallel_activity(self):
        """Test track_parallel_activity."""
        state = GraphExecutionState()
        mock_handle = MagicMock()
        token = Token.create(fork_id="fork1", node_id="node1")
        step_data = {"handler": "test"}

        state.track_parallel_activity(
            "node1_1", mock_handle, step_data, token, branch_id="branch-1"
        )

        assert "node1_1" in state.pending_parallel
        assert state.pending_parallel["node1_1"] == (mock_handle, step_data, token)
        assert "node1_1" in state.active_activities

    def test_pop_parallel_activity(self):
        """Test pop_parallel_activity."""
        state = GraphExecutionState()
        mock_handle = MagicMock()
        token = Token.create(fork_id="fork1", node_id="node1")
        step_data = {"handler": "test"}

        state.track_parallel_activity("node1_1", mock_handle, step_data, token)

        result = state.pop_parallel_activity("node1_1")

        assert result == (mock_handle, step_data, token)
        assert "node1_1" not in state.pending_parallel
        assert "node1_1" not in state.active_activities


# ==============================================================================
# GraphExecutionState Join State Tests
# ==============================================================================


class TestGraphExecutionStateJoin:
    """Tests for GraphExecutionState join state management."""

    def test_get_or_create_join_state_creates(self):
        """Test get_or_create_join_state creates new state."""
        state = GraphExecutionState()

        join_state = state.get_or_create_join_state("join1", expected_count=3)

        assert join_state is not None
        assert join_state.join_node_id == "join1"
        assert join_state.expected_count == 3

    def test_get_or_create_join_state_reuses(self):
        """Test get_or_create_join_state reuses existing state."""
        state = GraphExecutionState()

        join_state1 = state.get_or_create_join_state("join1", expected_count=3)
        join_state2 = state.get_or_create_join_state("join1", expected_count=3)

        assert join_state1 is join_state2

    def test_clear_join_state(self):
        """Test clear_join_state removes state."""
        state = GraphExecutionState()
        state.get_or_create_join_state("join1", expected_count=3)

        state.clear_join_state("join1")

        assert "join1" not in state.join_states

    def test_clear_join_state_nonexistent(self):
        """Test clear_join_state handles nonexistent gracefully."""
        state = GraphExecutionState()

        state.clear_join_state("nonexistent")

        assert state.join_states == {}


# ==============================================================================
# GraphExecutionState Status Tests
# ==============================================================================


class TestGraphExecutionStateStatus:
    """Tests for GraphExecutionState status checks."""

    def test_has_pending_work_empty(self):
        """Test has_pending_work returns False when empty."""
        state = GraphExecutionState()
        assert state.has_pending_work() is False

    def test_has_pending_work_with_queue(self):
        """Test has_pending_work returns True with queue items."""
        state = GraphExecutionState()
        state.enqueue("node1")
        assert state.has_pending_work() is True

    def test_has_pending_work_with_activities(self):
        """Test has_pending_work returns True with activities."""
        state = GraphExecutionState()
        state.track_activity("a1", MagicMock())
        assert state.has_pending_work() is True

    def test_is_idle(self):
        """Test is_idle returns True when no work."""
        state = GraphExecutionState()
        assert state.is_idle() is True

        state.enqueue("node1")
        assert state.is_idle() is False

    def test_should_continue_loop(self):
        """Test should_continue_loop."""
        state = GraphExecutionState()
        assert state.should_continue_loop() is False

        state.enqueue("node1")
        assert state.should_continue_loop() is True


# ==============================================================================
# GraphExecutionState Approval Tracking Tests
# ==============================================================================


class TestGraphExecutionStateApprovals:
    """Tests for GraphExecutionState approval tracking."""

    def test_track_pending_approval(self):
        """Test track_pending_approval."""
        state = GraphExecutionState()
        token = Token.create(fork_id="fork1", node_id="approval")
        step_data = {"title": "Approve"}

        state.track_pending_approval("apr-1", step_data, token, 3600)

        assert "apr-1" in state.pending_approval_branches
        assert state.pending_approval_branches["apr-1"] == (step_data, token, 3600)

    def test_pop_pending_approval(self):
        """Test pop_pending_approval."""
        state = GraphExecutionState()
        step_data = {"title": "Approve"}
        state.track_pending_approval("apr-1", step_data, None, None)

        result = state.pop_pending_approval("apr-1")

        assert result == (step_data, None, None)
        assert "apr-1" not in state.pending_approval_branches
