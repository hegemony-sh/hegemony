# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Graph execution state management.

Contains GraphExecutionState and related dataclasses for tracking all mutable
state during graph execution.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..flow_graph_runtime import JoinState, Token


@dataclass
class PendingActivity:
    """Tracks a pending activity execution.

    Used for both parallel fork branch activities and background steps.
    """

    exec_key: str  # Unique key: "{node_id}_{visit_count}"
    node_id: str
    step_run_id: str
    step_data: dict[str, Any]  # The step dict with config, params, etc.
    token: Token | None = None  # Token for parallel branches
    branch_id: str | None = None  # Token ID for cancel_others policy
    is_background: bool = False  # True for monitors


@dataclass
class PendingApproval:
    """Tracks a pending approval on a parallel branch.

    Non-parallel (blocking) approvals are handled differently and don't
    use this tracker - they block the workflow directly.
    """

    approval_id: str
    node_id: str
    step_run_id: str
    step_data: dict[str, Any]
    token: Token | None = None
    timeout_seconds: int | None = None


@dataclass
class LoopExecState:
    """Per-loop iteration bookkeeping.

    Lives in the workflow's execution state (deterministic across replay). The
    head node updates ``index`` each iteration; ``items`` caches a for_each
    iterable evaluated once; ``results`` accumulates the optional collect value.

    A loop with ``max_parallel_iterations > 1`` keeps several iterations in
    flight: ``index`` then means "next index to dispatch", ``in_flight`` holds
    the dispatched-but-unfinished indices, and results are stored per index
    (``results_by_index``) so the collected list stays in iteration order no
    matter which iteration finishes first. Sequential loops leave all of the
    parallel fields empty and behave exactly as before.
    """

    index: int = 0
    items: list[Any] | None = None
    items_loaded: bool = False
    results: list[Any] = field(default_factory=list)
    exit_reason: str | None = None
    step_run_id: str | None = None

    # Parallel-iteration bookkeeping (unused while max_parallel_iterations <= 1)
    # The token that entered the loop: iteration tokens branch from it (so an
    # enclosing loop's frames survive) and the loop's exit routes it onward.
    entry_token: Token | None = None
    entry_captured: bool = False
    in_flight: set[int] = field(default_factory=set)
    completed: int = 0
    results_by_index: dict[int, Any] = field(default_factory=dict)
    failed_indices: list[int] = field(default_factory=list)
    # Iterations dropped before their body ever started, under the 'cancel'
    # policy. Distinct from failed: they did not run, so they are reported
    # separately rather than blamed for the failure.
    cancelled_indices: list[int] = field(default_factory=list)
    failure_error: str | None = None
    draining: bool = False


@dataclass
class JoinStateTracker:
    """Extended join state with tracking metadata.

    Wraps the core JoinState with additional tracking info.
    """

    join_state: JoinState
    node_id: str
    expected_count: int

    @property
    def total_arrived(self) -> int:
        """Total number of tokens that have arrived at the wrapped join state."""
        return self.join_state.total_arrived

    @property
    def completed_count(self) -> int:
        """Number of arrived tokens that completed successfully."""
        return self.join_state.completed_count

    @property
    def failed_count(self) -> int:
        """Number of arrived tokens that failed."""
        return self.join_state.failed_count

    def add_token(self, token: Token) -> None:
        """Record a token arrival on the wrapped join state, bucketed by its state."""
        self.join_state.add_token(token)

    def should_continue(self, mode: str, failure_policy: str) -> tuple[bool, str]:
        """Return ``(should_fire, outcome)`` from :meth:`JoinState.should_continue`."""
        return self.join_state.should_continue(mode, failure_policy)


@dataclass
class GraphExecutionState:
    """Runtime state for graph execution.

    Tracks all mutable state during graph traversal including the ready queue,
    visit counts, join states, active activities, and pending approvals.
    """

    # =========================================================================
    # Ready queue: nodes waiting to be scheduled
    # =========================================================================
    ready_queue: deque[tuple[str, Token | None]] = field(default_factory=deque)

    # =========================================================================
    # Execution tracking
    # =========================================================================
    total_executions: int = 0
    # Estimated Temporal history events accrued (loop history-budget guard)
    estimated_events: int = 0
    visit_counts: dict[str, int] = field(default_factory=dict)  # node_id -> count
    step_run_ids: dict[str, str] = field(default_factory=dict)  # node_id -> step_run_id

    # =========================================================================
    # Join state tracking
    # =========================================================================
    join_states: dict[str, JoinState] = field(default_factory=dict)  # join_node_id -> JoinState
    # Joins that already fired (routed successors). Late branch arrivals at a
    # fired join (any-mode / fail_fast) are absorbed instead of re-firing —
    # otherwise get_or_create_join_state would build a fresh JoinState and the
    # join would route its successors once per late arrival. Cleared per join
    # by _reset_loop_body so a join inside a loop body fires once per iteration.
    fired_joins: set[str] = field(default_factory=set)

    # =========================================================================
    # Loop iteration tracking (loop_head_id -> LoopExecState)
    # =========================================================================
    loop_states: dict[str, "LoopExecState"] = field(default_factory=dict)

    # =========================================================================
    # Activity tracking (handles for running activities)
    # =========================================================================
    # exec_key -> activity_handle (raw Temporal handle)
    active_activities: dict[str, Any] = field(default_factory=dict)
    # exec_key -> branch_id (token.id, for cancel_others policy)
    activity_to_branch: dict[str, str] = field(default_factory=dict)

    # =========================================================================
    # Parallel activity tracking (fork branches)
    # =========================================================================
    # exec_key -> (handle, step_data, token)
    pending_parallel: dict[str, tuple[Any, dict[str, Any], Token | None]] = field(
        default_factory=dict
    )

    # =========================================================================
    # Until-join monitor tracking (fire-and-forget monitors stopped by join)
    # =========================================================================
    # node_id -> (handle, step_data)
    until_join_monitors: dict[str, tuple[Any, dict[str, Any]]] = field(default_factory=dict)
    # join_node_id -> [monitor_node_ids] - which monitors to stop when join fires
    monitors_by_termination_target: dict[str, list[str]] = field(default_factory=dict)

    # =========================================================================
    # Parallel approval tracking
    # =========================================================================
    # approval_id -> (step_data, token, timeout_seconds)
    pending_approval_branches: dict[str, tuple[dict[str, Any], Token | None, int | None]] = field(
        default_factory=dict
    )
    # approval_id -> workflow-time deadline (only for branches with
    # timeout_seconds); consulted by the engine to bound the approval park
    # and expire overdue branches in-workflow.
    approval_deadlines: dict[str, datetime] = field(default_factory=dict)
    # approval_id -> running flow.approval_watch activity of an approval an
    # external system decides; cancelled when the approval leaves the pending set.
    approval_watches: dict[str, Any] = field(default_factory=dict)

    # Maintenance-window waits parked like approval branches: step_run_id ->
    # the wait (apps/worker/wait_window_step.py: WindowWait). The rest of the
    # run keeps working while they wait.
    pending_window_waits: dict[str, Any] = field(default_factory=dict)

    # =========================================================================
    # Trigger-limit tracking (deduplication for bounded-execution nodes)
    # =========================================================================
    trigger_counts: dict[str, int] = field(default_factory=dict)  # node_id -> times triggered
    trigger_outcomes: dict[str, str] = field(default_factory=dict)  # node_id -> last outcome

    # =========================================================================
    # Terminal state
    # =========================================================================
    terminal_reached: bool = False
    terminal_node_id: str | None = None
    terminal_outcome: str | None = None
    # The first step whose failure outcome (failure, rejected, expired, ...)
    # had no outgoing edge, so its token was dropped there. A run that then
    # ends without reaching a terminal failed at this step: it is reported as
    # the run's failed_at_step_id.
    unrouted_failure_step_id: str | None = None
    # That step's own error, when it is the reason to report for the run in
    # place of the engine's "ended without reaching a terminal node".
    unrouted_failure_error: str | None = None
    # node_id -> why a Pause or a blocking approval just failed; the scheduler
    # takes it when it routes the outcome.
    step_failure_errors: dict[str, str] = field(default_factory=dict)

    # =========================================================================
    # Helper methods (thin wrappers - no behavior change)
    # =========================================================================

    def enqueue(self, node_id: str, token: Token | None = None) -> None:
        """Add a node to the ready queue."""
        self.ready_queue.append((node_id, token))

    def enqueue_many(self, nodes: list[tuple[str, Token | None]]) -> None:
        """Add multiple nodes to the ready queue."""
        self.ready_queue.extend(nodes)

    def dequeue(self) -> tuple[str, Token | None] | None:
        """Pop the next node from the ready queue.

        Returns None if queue is empty.
        """
        if self.ready_queue:
            return self.ready_queue.popleft()
        return None

    def has_ready_nodes(self) -> bool:
        """Check if there are nodes in the ready queue."""
        return len(self.ready_queue) > 0

    def ready_queue_size(self) -> int:
        """Return the number of nodes in the ready queue."""
        return len(self.ready_queue)

    def bump_visit(self, node_id: str) -> int:
        """Increment and return the visit count for a node."""
        self.visit_counts[node_id] = self.visit_counts.get(node_id, 0) + 1
        return self.visit_counts[node_id]

    def get_exec_key(self, node_id: str) -> str:
        """Get the execution key for the current visit of a node."""
        visit_count = self.visit_counts.get(node_id, 0)
        return f"{node_id}_{visit_count}"

    def increment_executions(self) -> int:
        """Increment total executions and return new count."""
        self.total_executions += 1
        return self.total_executions

    def mark_terminal(self, node_id: str, outcome: str) -> None:
        """Mark that a terminal node has been reached."""
        self.terminal_reached = True
        self.terminal_node_id = node_id
        self.terminal_outcome = outcome

    # =========================================================================
    # Activity tracking helpers
    # =========================================================================

    def track_activity(
        self,
        exec_key: str,
        handle: Any,
        branch_id: str | None = None,
    ) -> None:
        """Track an active activity handle."""
        self.active_activities[exec_key] = handle
        if branch_id:
            self.activity_to_branch[exec_key] = branch_id

    def pop_activity(self, exec_key: str) -> Any | None:
        """Remove and return an activity handle."""
        handle = self.active_activities.pop(exec_key, None)
        self.activity_to_branch.pop(exec_key, None)
        return handle

    def track_parallel_activity(
        self,
        exec_key: str,
        handle: Any,
        step_data: dict[str, Any],
        token: Token | None,
        branch_id: str | None = None,
    ) -> None:
        """Track a parallel fork branch activity."""
        self.pending_parallel[exec_key] = (handle, step_data, token)
        self.track_activity(exec_key, handle, branch_id)

    def pop_parallel_activity(
        self, exec_key: str
    ) -> tuple[Any, dict[str, Any], Token | None] | None:
        """Remove and return a parallel activity tuple."""
        result = self.pending_parallel.pop(exec_key, None)
        self.pop_activity(exec_key)
        return result

    def track_until_join_monitor(
        self,
        node_id: str,
        handle: Any,
        step_data: dict[str, Any],
        termination_targets: list[str],
    ) -> None:
        """Track an until-join monitor (fire-and-forget, stopped by join).

        Args:
            node_id: The monitor node ID.
            handle: The activity handle.
            step_data: The step configuration.
            termination_targets: Join node IDs that should stop this monitor when they fire.
        """
        self.until_join_monitors[node_id] = (handle, step_data)
        for join_id in termination_targets:
            if join_id not in self.monitors_by_termination_target:
                self.monitors_by_termination_target[join_id] = []
            self.monitors_by_termination_target[join_id].append(node_id)

    def get_monitors_for_join(self, join_id: str) -> list[str]:
        """Get monitor node IDs that should be stopped when this join fires."""
        return self.monitors_by_termination_target.get(join_id, [])

    def pop_until_join_monitor(self, node_id: str) -> tuple[Any, dict[str, Any]] | None:
        """Remove and return an until-join monitor."""
        result = self.until_join_monitors.pop(node_id, None)
        # Also clean up from termination target mappings
        for join_id in list(self.monitors_by_termination_target.keys()):
            if node_id in self.monitors_by_termination_target[join_id]:
                self.monitors_by_termination_target[join_id].remove(node_id)
                if not self.monitors_by_termination_target[join_id]:
                    del self.monitors_by_termination_target[join_id]
        return result

    # =========================================================================
    # Join state helpers
    # =========================================================================

    def get_or_create_join_state(self, node_id: str, expected_count: int) -> JoinState:
        """Get or create join state for a node."""
        if node_id not in self.join_states:
            self.join_states[node_id] = JoinState(
                join_node_id=node_id,
                expected_count=expected_count,
            )
        return self.join_states[node_id]

    def clear_join_state(self, node_id: str) -> None:
        """Clear join state after join completes."""
        self.join_states.pop(node_id, None)

    # =========================================================================
    # Approval tracking helpers
    # =========================================================================

    def track_pending_approval(
        self,
        approval_id: str,
        step_data: dict[str, Any],
        token: Token | None,
        timeout_seconds: int | None,
    ) -> None:
        """Track a pending parallel approval."""
        self.pending_approval_branches[approval_id] = (step_data, token, timeout_seconds)

    def pop_pending_approval(
        self, approval_id: str
    ) -> tuple[dict[str, Any], Token | None, int | None] | None:
        """Remove and return a pending approval."""
        self.approval_deadlines.pop(approval_id, None)
        watch = self.approval_watches.pop(approval_id, None)
        if watch is not None and not watch.done():
            watch.cancel()
        return self.pending_approval_branches.pop(approval_id, None)

    # =========================================================================
    # Status checks
    # =========================================================================

    def has_pending_work(self) -> bool:
        """Check if there's any pending work (activities, approvals, etc.)."""
        return bool(
            self.ready_queue
            or self.active_activities
            or self.pending_parallel
            or self.pending_approval_branches
            or self.pending_window_waits
        )

    def should_continue_loop(self) -> bool:
        """Check if the main execution loop should continue."""
        return self.has_pending_work()

    def is_idle(self) -> bool:
        """Check if there's no ready work and no active parallel work."""
        return (
            not self.ready_queue
            and not self.active_activities
            and not self.pending_parallel
            and not self.pending_approval_branches
            and not self.pending_window_waits
        )

    def activity_count(self) -> int:
        """Get the count of active activities."""
        return len(self.active_activities)
