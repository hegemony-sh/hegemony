# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Graph execution runtime for v2 flow definitions.

This module provides helper functions for the graph-based workflow executor:
- Graph compilation (building node/edge lookups)
- Cycle detection
- Next node resolution based on outcomes
- Policy enforcement (loop guards)
- Token-based parallel execution (fork/join)
"""

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

# Node type constants (matching FlowGraphNodeType enum)
NODE_TYPE_START = "start"
NODE_TYPE_STEP = "step"
NODE_TYPE_APPROVAL = "approval"
NODE_TYPE_DECISION = "decision"
NODE_TYPE_PAUSE = "pause"
NODE_TYPE_WAIT_WINDOW = "wait_window"
NODE_TYPE_TERMINAL = "terminal"
NODE_TYPE_FORK = "fork"
NODE_TYPE_JOIN = "join"
NODE_TYPE_GROUP = "group"
NODE_TYPE_BRANCH = "branch"
NODE_TYPE_LOOP = "loop"
NODE_TYPE_LOOP_END = "loop_end"
NODE_TYPE_SET_VARS = "set_vars"

# Runaway guard for open-ended (while/until) loops with no explicit
# max_iterations. Shared with the API's execution-budget estimate so the
# validator and the engine cannot drift.
DEFAULT_LOOP_MAX_ITERATIONS = 100

# Standard outcomes
OUTCOME_START = "start"
OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_APPROVED = "approved"
OUTCOME_REJECTED = "rejected"
OUTCOME_EXPIRED = "expired"
OUTCOME_FORK = "fork"
OUTCOME_JOINED = "joined"
OUTCOME_JOIN_FAILED = "join_failed"
OUTCOME_ELSE = "else"
OUTCOME_BRANCH_ERROR = "error"

# Loop head outcomes
OUTCOME_ITERATE = "iterate"
OUTCOME_DONE = "done"
OUTCOME_MAX_ITERATIONS = "max_iterations"

# set_vars outcomes
OUTCOME_SET_VARS_ERROR = "error"

# Prefix for dynamic branch case outcomes ("case:<case_id>")
CASE_OUTCOME_PREFIX = "case:"

# Hard ceiling on a flow's per-run node-execution budget (protects Temporal
# history size). Commit-time validation warns well before this.
LOOP_EXECUTION_CEILING = 2000

# How many step activities one run may keep in flight at once (fork branches
# and loop-body steps). Per-flow configurable; the ceiling matches the Temporal
# SDK's default per-worker activity concurrency, above which a single run would
# be promising more parallelism than one worker can execute anyway.
DEFAULT_MAX_PARALLELISM = 20
MAX_PARALLELISM_CEILING = 100


def case_outcome(case_id: str) -> str:
    """Build the outcome string for a branch case id."""
    return f"{CASE_OUTCOME_PREFIX}{case_id}"


def branch_outcomes(node: dict[str, Any]) -> list[str]:
    """All possible outcomes of a branch node: its cases plus else and error."""
    cases = node.get("cases") or []
    outcomes = [
        case_outcome(str(case["id"])) for case in cases if isinstance(case, dict) and case.get("id")
    ]
    outcomes.extend([OUTCOME_ELSE, OUTCOME_BRANCH_ERROR])
    return outcomes


def decision_option_ids(node: dict[str, Any]) -> list[str]:
    """The ids of a decision node's options, in order."""
    options = node.get("options") or []
    return [str(o["id"]) for o in options if isinstance(o, dict) and o.get("id")]


def decision_step_result(
    option: str, label: str, actor: str | None, comment: str | None
) -> dict[str, Any]:
    """The ``result_json`` of a decided decision step, in the shape other steps use.

    Later steps read the choice as ``steps.<id>.output.option`` (and
    ``.label``, ``.actor``, ``.comment``), so it goes under ``output``; the
    step-outputs endpoint serves only that key as a step's output.
    """
    return {
        "summary": f"'{label}' chosen by {actor or 'unknown'}",
        "output": {
            "decision": "decided",
            "option": option,
            "label": label,
            "actor": actor,
            "comment": comment,
        },
    }


def decision_outcomes(node: dict[str, Any]) -> list[str]:
    """All possible outcomes of a decision node: one per option, then expired and cancelled."""
    outcomes = [case_outcome(option_id) for option_id in decision_option_ids(node)]
    outcomes.extend([OUTCOME_EXPIRED, OUTCOME_CANCELLED])
    return outcomes


# Join modes
JOIN_MODE_ALL = "all"
JOIN_MODE_ANY = "any"

# Join policies
FAILURE_POLICY_PROPAGATE = "propagate"
FAILURE_POLICY_FAIL_FAST = "fail_fast"
FAILURE_POLICY_IGNORE = "ignore_failures"

CANCEL_POLICY_CANCEL_OTHERS = "cancel_others"
CANCEL_POLICY_WAIT = "wait"


class TokenState(str, Enum):
    """State of an execution token."""

    ACTIVE = "active"  # Token is currently executing
    COMPLETED = "completed"  # Token completed successfully
    FAILED = "failed"  # Token failed
    CANCELLED = "cancelled"  # Token was cancelled


@dataclass
class LoopFrame:
    """One active loop iteration carried by a token.

    Tokens accumulate a stack of loop frames (outermost first). The innermost
    frame provides ``{{ loop.index }}`` / ``{{ loop.item }}``; every frame is
    reachable as ``{{ loops.<loop_id>.index }}``.
    """

    loop_id: str
    index: int = 0
    item: Any = None


@dataclass
class Token:
    """Represents an execution token in the flow.

    Tokens are created by fork nodes and tracked until they reach
    a join node or terminal node.
    """

    id: str = field(default_factory=lambda: str(uuid4()))
    source_fork_id: str | None = None  # Fork node that created this token
    current_node_id: str = ""  # Current node being executed
    state: TokenState = TokenState.ACTIVE
    result: dict[str, Any] = field(default_factory=dict)  # Execution result data
    # Active loop iteration stack (outermost first)
    loop_frames: list[LoopFrame] = field(default_factory=list)

    @classmethod
    def create(cls, fork_id: str | None, node_id: str) -> "Token":
        """Create a new token."""
        return cls(
            source_fork_id=fork_id,
            current_node_id=node_id,
        )

    def loop_frame_for(self, loop_id: str) -> "LoopFrame | None":
        """Return this token's frame for the given loop, if any."""
        for frame in self.loop_frames:
            if frame.loop_id == loop_id:
                return frame
        return None

    def set_loop_frame(self, loop_id: str, index: int, item: Any) -> None:
        """Set (or append) this loop's frame with the current index/item."""
        frame = self.loop_frame_for(loop_id)
        if frame is None:
            self.loop_frames.append(LoopFrame(loop_id=loop_id, index=index, item=item))
        else:
            frame.index = index
            frame.item = item

    def pop_loop_frame(self, loop_id: str) -> None:
        """Remove this loop's frame (on loop exit / break)."""
        self.loop_frames = [f for f in self.loop_frames if f.loop_id != loop_id]


@dataclass
class JoinState:
    """Tracks the state of a join node waiting for branches.

    A join node aggregates tokens from multiple branches and
    determines when to continue based on mode and policies.
    """

    join_node_id: str = ""
    expected_count: int = 0  # Number of branches expected
    arrived_tokens: list[Token] = field(default_factory=list)
    completed_count: int = 0
    failed_count: int = 0
    cancelled_count: int = 0

    def add_token(self, token: Token) -> None:
        """Record a token arrival at this join."""
        self.arrived_tokens.append(token)
        if token.state == TokenState.COMPLETED:
            self.completed_count += 1
        elif token.state == TokenState.FAILED:
            self.failed_count += 1
        elif token.state == TokenState.CANCELLED:
            self.cancelled_count += 1

    @property
    def total_arrived(self) -> int:
        """Total number of tokens that have arrived."""
        return len(self.arrived_tokens)

    def should_continue(self, mode: str, failure_policy: str) -> tuple[bool, str]:
        """Check if join should continue and with what outcome.

        Note: FAIL_FAST is handled by the caller checking this method after each
        token arrival. When a failed token arrives with FAIL_FAST policy, the
        caller should immediately trigger the join failure.

        Returns:
            Tuple of (should_continue, outcome)
        """
        # FAIL_FAST: Check immediately when any branch fails
        if failure_policy == FAILURE_POLICY_FAIL_FAST and self.failed_count > 0:
            return True, OUTCOME_JOIN_FAILED

        if mode == JOIN_MODE_ANY:
            # Any mode: continue when any branch completes successfully
            if self.completed_count > 0:
                return True, OUTCOME_JOINED
            # All arrived but none succeeded - wait for more or report failure
            if self.total_arrived >= self.expected_count:
                if self.failed_count > 0:
                    return True, OUTCOME_JOIN_FAILED
                if self.cancelled_count > 0 and self.completed_count == 0:
                    # All were cancelled, no successes
                    return True, OUTCOME_CANCELLED
            # Still waiting for more arrivals
            return False, ""
        else:
            # All mode: wait for all branches
            if self.total_arrived < self.expected_count:
                return False, ""

            # All arrived - check for failures
            if failure_policy == FAILURE_POLICY_PROPAGATE and self.failed_count > 0:
                return True, OUTCOME_JOIN_FAILED
            if failure_policy == FAILURE_POLICY_IGNORE:
                # Ignore failures if at least one succeeded
                if self.completed_count > 0:
                    return True, OUTCOME_JOINED
                return True, OUTCOME_JOIN_FAILED

            # All succeeded
            if self.failed_count == 0 and self.cancelled_count == 0:
                return True, OUTCOME_JOINED

            return True, OUTCOME_JOIN_FAILED


@dataclass
class GraphRuntime:
    """Compiled runtime for a flow graph.

    Provides efficient lookups for graph traversal during execution.
    """

    # Core graph data
    nodes_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    start_node_id: str = ""

    # Outgoing edges (execution type): (source_id, outcome) -> [target_node_ids]
    out_edges: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    # Termination edges: join_node_id -> [monitor_node_ids]
    # When a join fires, these monitors should be stopped
    termination_targets: dict[str, list[str]] = field(default_factory=dict)

    # Expected token count per join, computed at compile time from the graph
    # via token-flow analysis (see _compute_join_expected_counts).
    join_expected_counts: dict[str, int] = field(default_factory=dict)

    # Policy settings. The default gives loops headroom; a flow may raise it up
    # to LOOP_EXECUTION_CEILING. Commit-time validation checks the loop budget.
    max_total_node_executions: int = 750
    max_parallelism: int = DEFAULT_MAX_PARALLELISM

    # Loop analysis: head_id -> loop_end_id, and the inverse.
    loop_end_by_head: dict[str, str] = field(default_factory=dict)
    loop_head_by_end: dict[str, str] = field(default_factory=dict)
    # head_id -> set of body node ids (executed within one iteration, excluding
    # the head; includes the loop_end and any nested loop nodes).
    loop_bodies: dict[str, set[str]] = field(default_factory=dict)

    # Graph analysis results
    has_cycle: bool = False

    @classmethod
    def compile(cls, graph: dict[str, Any]) -> "GraphRuntime":
        """Compile a graph definition into a runtime structure.

        Args:
            graph: Graph definition with nodes and edges.
                   The start node is auto-detected (type='start').
                   max_parallelism defaults to DEFAULT_MAX_PARALLELISM and may
                   be set per-flow up to MAX_PARALLELISM_CEILING;
                   max_total_node_executions defaults to 750 and may be raised
                   per-flow up to the LOOP_EXECUTION_CEILING.

        Returns:
            Compiled GraphRuntime for efficient traversal
        """
        runtime = cls()

        # Build node lookup
        nodes = graph.get("nodes", [])
        for node in nodes:
            node_id = node.get("id", "")
            runtime.nodes_by_id[node_id] = node

        # Auto-detect start node — reject ambiguous graphs with multiple start nodes
        start_nodes = [n for n in nodes if n.get("type") == NODE_TYPE_START]
        if len(start_nodes) > 1:
            raise ValueError(
                f"Graph must contain exactly one start node, but found {len(start_nodes)}: "
                f"{[n.get('id') for n in start_nodes]}"
            )
        if start_nodes:
            runtime.start_node_id = start_nodes[0].get("id", "")
        else:
            # Backward compat: fall back to explicit field from old graph data
            runtime.start_node_id = graph.get("start_node_id", "")

        # Build edge lookups
        edges = graph.get("edges", [])
        for edge in edges:
            source = edge.get("source", "")
            outcome = edge.get("source_outcome", "")
            target = edge.get("target", "")
            edge_type_raw = edge.get("type") or edge.get("edge_type", "execution")
            # Normalize type to string (handle enum values, str enum, etc.)
            edge_type = str(edge_type_raw).lower() if edge_type_raw else "execution"
            # Handle cases like "EdgeType.TERMINATION" or just "termination"
            is_termination = "termination" in edge_type

            if is_termination:
                # Termination edge: source (monitor) -> target (join)
                # When target join fires, stop source monitor
                if target not in runtime.termination_targets:
                    runtime.termination_targets[target] = []
                runtime.termination_targets[target].append(source)
            else:
                # Execution edge (default)
                key = (source, outcome)
                if key not in runtime.out_edges:
                    runtime.out_edges[key] = []
                runtime.out_edges[key].append(target)

        # Per-flow execution cap override, clamped to a hard ceiling that keeps
        # Temporal history within safe bounds even for large loops.
        raw_cap = graph.get("max_total_node_executions")
        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
            runtime.max_total_node_executions = min(raw_cap, LOOP_EXECUTION_CEILING)

        # Per-flow concurrency window: how many step activities this run may
        # keep in flight. Clamped rather than rejected — a stored graph must
        # still run, and the ceiling is what one worker can realistically
        # execute at once.
        raw_parallelism = graph.get("max_parallelism")
        if (
            isinstance(raw_parallelism, int)
            and not isinstance(raw_parallelism, bool)
            and raw_parallelism > 0
        ):
            runtime.max_parallelism = min(raw_parallelism, MAX_PARALLELISM_CEILING)

        # Pair loop heads with their loop_end nodes and compute body membership.
        runtime._compile_loops()

        # Detect cycles
        runtime.has_cycle = runtime._detect_cycles()

        # Pre-compute expected token counts for join nodes
        runtime.join_expected_counts = runtime._compute_join_expected_counts()

        return runtime

    def _compile_loops(self) -> None:
        """Pair loop heads with loop_end nodes and compute per-loop body sets.

        The body of a loop is every node executed within a single iteration:
        the nodes reachable from the head's ``iterate`` edge that can also reach
        the matching loop_end. Inner loops are traversed via their implicit
        loop_end -> head back-edge so a nested loop's whole body counts as part
        of the enclosing loop's body. Break/escape paths (nodes that leave the
        loop without returning to the loop_end) are excluded.
        """
        for end_id, end_node in self.nodes_by_id.items():
            if end_node.get("type") != NODE_TYPE_LOOP_END:
                continue
            head_id = end_node.get("loop_ref")
            if not head_id or head_id not in self.nodes_by_id:
                continue
            if self.nodes_by_id[head_id].get("type") != NODE_TYPE_LOOP:
                continue
            self.loop_end_by_head[head_id] = end_id
            self.loop_head_by_end[end_id] = head_id

        # Augmented forward adjacency: real edges plus inner loop back-edges.
        # (loop_end -> its head) lets forward/reverse reachability cross nested
        # loops. We build it once and mask a loop's own boundary per-computation.
        back_edges: dict[str, str] = dict(self.loop_head_by_end)  # end_id -> head_id

        for head_id, end_id in self.loop_end_by_head.items():
            iterate_targets = self.out_edges.get((head_id, OUTCOME_ITERATE), [])

            # Forward reachability from the iterate targets, following real edges
            # and inner back-edges, never expanding this loop's own boundary end
            # or head.
            forward = self._loop_reach_forward(iterate_targets, head_id, end_id, back_edges)
            # Reverse reachability to the boundary end (which nodes can still
            # reach the loop_end), same edge set. Nodes that cannot reach the
            # end are escape/break paths and are not body.
            can_reach = self._loop_reach_backward(end_id, head_id, back_edges)

            body = (forward & can_reach) | {end_id}
            body.discard(head_id)
            self.loop_bodies[head_id] = body

    def _loop_reach_forward(
        self,
        starts: list[str],
        head_id: str,
        boundary_end: str,
        back_edges: dict[str, str],
    ) -> set[str]:
        """Forward reachability over real edges + inner back-edges.

        Stops at (does not expand) the loop's own head and boundary loop_end.
        """
        visited: set[str] = set()
        stack: list[str] = list(starts)
        while stack:
            node_id = stack.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            if node_id in (boundary_end, head_id):
                # Included as a boundary, but its successors are outside this loop.
                continue
            node = self.nodes_by_id.get(node_id, {})
            for outcome in self.node_outcomes(node):
                for nxt in self.out_edges.get((node_id, outcome), []):
                    if nxt not in visited:
                        stack.append(nxt)
            # Inner loop_end back-edge (but never the boundary end's own back-edge)
            if node_id in back_edges and node_id != boundary_end:
                nxt = back_edges[node_id]
                if nxt not in visited:
                    stack.append(nxt)
        return visited

    def _loop_reach_backward(
        self,
        target: str,
        head_id: str,
        back_edges: dict[str, str],
    ) -> set[str]:
        """Reverse reachability to ``target`` over real edges + inner back-edges.

        Never traverses the boundary end's own back-edge (which leaves the loop)
        nor treats the head as a predecessor via that back-edge.
        """
        # Build reverse adjacency lazily.
        reverse: dict[str, list[str]] = {}
        for (src, _outcome), targets in self.out_edges.items():
            for tgt in targets:
                reverse.setdefault(tgt, []).append(src)
        for end_id, head in back_edges.items():
            if end_id == target:
                # Do not walk the boundary loop's own back-edge into the head.
                continue
            reverse.setdefault(head, []).append(end_id)

        visited: set[str] = set()
        stack: list[str] = [target]
        while stack:
            node_id = stack.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            if node_id == head_id and node_id != target:
                continue
            for prev in reverse.get(node_id, []):
                if prev not in visited:
                    stack.append(prev)
        return visited

    def _compute_join_expected_counts(self) -> dict[str, int]:
        """Compute expected token count for each join via token-flow analysis.

        A token at a join corresponds to one upstream *branch*. A branch is
        produced by a token-multiplying boundary in the graph:

          - each outgoing edge of a fork node produces one token;
                    - an upstream join produces at most one (consolidated) token because
                        exactly one join outcome is emitted at runtime;
          - the start node's outgoing edge produces the initial token.

        For each join J we count the number of such branch-producing edges whose
        forward execution path reaches J without first being consolidated by
        another join (which would itself reduce N tokens to 1) or re-multiplied
        by another fork (which produces its own, separately counted, branches).

        Counting unique inbound source nodes (the previous approach) is wrong:
        a single linear branch may have multiple nodes that each have a
        conditional edge to the same join (e.g. `wait:failure -> join` and
        `wait:success -> next -> join`), yet at runtime exactly one such edge
        fires and only one token arrives from that branch.
        """
        reachable_nodes = self._reachable_nodes_from_start()
        join_ids = [
            nid for nid, node in self.nodes_by_id.items() if node.get("type") == NODE_TYPE_JOIN
        ]
        join_bit = {join_id: 1 << index for index, join_id in enumerate(join_ids)}
        # One reachability pass, shared by every (source, join) pair: each node
        # maps to the joins it reaches without passing through a fork or join.
        reach = self._consolidation_free_join_reach(join_bit)
        arrivals = dict.fromkeys(join_ids, 0)
        for src_id, src_node in self.nodes_by_id.items():
            if src_id not in reachable_nodes:
                continue
            src_type = src_node.get("type")
            if src_type not in (NODE_TYPE_FORK, NODE_TYPE_JOIN, NODE_TYPE_START):
                continue
            branch_masks = [
                reach(branch_target)
                for outcome in self.node_outcomes(src_node)
                for branch_target in self.out_edges.get((src_id, outcome), [])
            ]
            if src_type != NODE_TYPE_FORK:
                # Starts and joins emit a single selected outcome at runtime.
                # If multiple possible outcomes can reach the downstream join,
                # count the source once to avoid waiting for impossible tokens.
                merged = 0
                for mask in branch_masks:
                    merged |= mask
                branch_masks = [merged]
            # Forks multiply tokens: each outgoing branch that can reach a join
            # contributes one expected arrival there.
            for mask in branch_masks:
                while mask:
                    lowest = mask & -mask
                    join_id = join_ids[lowest.bit_length() - 1]
                    if join_id != src_id:
                        arrivals[join_id] += 1
                    mask ^= lowest

        counts: dict[str, int] = {}
        for join_id in join_ids:
            if join_id not in reachable_nodes:
                counts[join_id] = 0
                continue
            count = arrivals[join_id]
            if count == 0:
                # Defensive fallback for malformed graphs with no upstream
                # branch-producing node feeding J: count unique source nodes.
                unique_sources = {
                    src
                    for (src, _), targets in self.out_edges.items()
                    if src in reachable_nodes and join_id in targets
                }
                count = len(unique_sources)
            counts[join_id] = count
        return counts

    def _reachable_nodes_from_start(self) -> set[str]:
        """Return nodes reachable from the configured start node.

        Legacy/unit-test graphs may omit the concrete start node while still
        setting ``start_node_id``. In that case, preserve historical behavior by
        treating every node as reachable.
        """
        if not self.start_node_id or self.start_node_id not in self.nodes_by_id:
            return set(self.nodes_by_id)

        reachable: set[str] = set()
        stack: list[str] = [self.start_node_id]
        while stack:
            node_id = stack.pop()
            if node_id in reachable:
                continue
            reachable.add(node_id)
            node = self.nodes_by_id.get(node_id, {})
            for outcome in self.node_outcomes(node):
                for nxt in self.out_edges.get((node_id, outcome), []):
                    if nxt not in reachable:
                        stack.append(nxt)
        return reachable

    def _consolidation_free_join_reach(self, join_bit: dict[str, int]) -> Any:
        """Return ``reach(node_id)``: a bitmask of the joins ``node_id`` reaches
        without passing through an intermediate fork or join (their outputs are
        token boundaries accounted for separately by the caller).

        A join reaches itself; a fork or join is not expanded. Results are
        memoised per strongly connected component (iterative Tarjan), so the
        whole graph is walked once however many branches ask.
        """
        memo: dict[str, int] = {}
        boundary = (NODE_TYPE_FORK, NODE_TYPE_JOIN)

        def successors(node_id: str) -> list[str]:
            node = self.nodes_by_id.get(node_id, {})
            if node.get("type") in boundary:
                return []
            return [
                nxt
                for outcome in self.node_outcomes(node)
                for nxt in self.out_edges.get((node_id, outcome), [])
            ]

        def reach(start_id: str) -> int:
            if start_id in memo:
                return memo[start_id]
            index: dict[str, int] = {}
            low: dict[str, int] = {}
            on_stack: set[str] = set()
            scc_stack: list[str] = []
            work: list[tuple[str, list[str], int]] = []

            def enter(node_id: str) -> None:
                index[node_id] = low[node_id] = len(index)
                scc_stack.append(node_id)
                on_stack.add(node_id)
                work.append((node_id, successors(node_id), 0))

            enter(start_id)
            while work:
                node_id, succ, pos = work[-1]
                if pos < len(succ):
                    work[-1] = (node_id, succ, pos + 1)
                    nxt = succ[pos]
                    if nxt in memo:
                        continue
                    if nxt not in index:
                        enter(nxt)
                    elif nxt in on_stack:
                        low[node_id] = min(low[node_id], index[nxt])
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node_id])
                if low[node_id] != index[node_id]:
                    continue
                # node_id roots a component: pop it and resolve its mask from
                # its own joins and the (already resolved) components below.
                component: list[str] = []
                while True:
                    member = scc_stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node_id:
                        break
                members = set(component)
                mask = 0
                for member in component:
                    mask |= join_bit.get(member, 0)
                    for nxt in successors(member):
                        if nxt not in members:
                            mask |= memo[nxt]
                for member in component:
                    memo[member] = mask
            return memo[start_id]

        return reach

    def _detect_cycles(self) -> bool:
        """Detect if the graph contains cycles using DFS."""
        if not self.start_node_id:
            return False

        visited: set[str] = set()
        rec_stack: set[str] = set()

        def dfs(node_id: str) -> bool:
            visited.add(node_id)
            rec_stack.add(node_id)

            # Get outgoing edges for all possible outcomes
            node = self.nodes_by_id.get(node_id, {})
            outcomes = self.node_outcomes(node)

            for outcome in outcomes:
                targets = self.out_edges.get((node_id, outcome), [])
                for target in targets:
                    if target not in visited:
                        if dfs(target):
                            return True
                    elif target in rec_stack:
                        return True

            rec_stack.remove(node_id)
            return False

        return dfs(self.start_node_id)

    def node_outcomes(self, node: dict[str, Any]) -> list[str]:
        """Get possible outcomes for a node based on its type."""
        node_type = node.get("type", "")

        if node_type == NODE_TYPE_START:
            return [OUTCOME_START]
        elif node_type == NODE_TYPE_STEP:
            return [OUTCOME_SUCCESS, OUTCOME_FAILURE, OUTCOME_CANCELLED]
        elif node_type == NODE_TYPE_APPROVAL:
            return [OUTCOME_APPROVED, OUTCOME_REJECTED, OUTCOME_EXPIRED, OUTCOME_CANCELLED]
        elif node_type == NODE_TYPE_DECISION:
            return decision_outcomes(node)
        elif node_type in (NODE_TYPE_PAUSE, NODE_TYPE_WAIT_WINDOW):
            return [OUTCOME_SUCCESS, OUTCOME_FAILURE]
        elif node_type == NODE_TYPE_FORK:
            return [OUTCOME_FORK]
        elif node_type == NODE_TYPE_JOIN:
            return [OUTCOME_JOINED, OUTCOME_JOIN_FAILED]
        elif node_type == NODE_TYPE_BRANCH:
            return branch_outcomes(node)
        elif node_type == NODE_TYPE_LOOP:
            return [OUTCOME_ITERATE, OUTCOME_DONE, OUTCOME_MAX_ITERATIONS]
        elif node_type == NODE_TYPE_SET_VARS:
            return [OUTCOME_SUCCESS, OUTCOME_SET_VARS_ERROR]
        elif node_type == NODE_TYPE_LOOP_END:
            # loop_end routes back to its head implicitly; no forward outcomes.
            return []
        elif node_type == NODE_TYPE_TERMINAL:
            return []  # Terminal nodes have no outgoing edges
        elif node_type == NODE_TYPE_GROUP:
            return []  # Group nodes are visual only
        else:
            return []

    def get_next_nodes(self, source_id: str, outcome: str) -> list[str]:
        """Get target node IDs for a given source and outcome.

        Args:
            source_id: Source node ID
            outcome: Outcome string (e.g., "success", "approved")

        Returns:
            List of target node IDs (empty if no edges for this outcome)
        """
        return self.out_edges.get((source_id, outcome), [])

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        """Get a node by ID."""
        return self.nodes_by_id.get(node_id)

    def get_node_affinity(self, node_id: str) -> str | None:
        """Get a node's execution-affinity override.

        Returns the per-step override string ('distributed' | 'shared' |
        'explicit') when set, otherwise None to signal "inherit the flow
        default".
        """
        node = self.get_node(node_id)
        if not node:
            return None
        affinity = node.get("execution_affinity")
        return affinity if isinstance(affinity, str) and affinity else None

    def get_start_node(self) -> dict[str, Any] | None:
        """Get the start node."""
        return self.nodes_by_id.get(self.start_node_id)

    def get_initial_nodes(self) -> list[str]:
        """Get the initial nodes to schedule (those connected from start node's 'start' outcome)."""
        return self.get_next_nodes(self.start_node_id, OUTCOME_START)

    def is_fork_node(self, node_id: str) -> bool:
        """Check if a node is a fork node."""
        node = self.get_node(node_id)
        return node is not None and node.get("type") == NODE_TYPE_FORK

    def is_join_node(self, node_id: str) -> bool:
        """Check if a node is a join node."""
        node = self.get_node(node_id)
        return node is not None and node.get("type") == NODE_TYPE_JOIN

    def get_monitors_to_terminate(self, join_id: str) -> list[str]:
        """Get monitor node IDs attached via termination edges to this join.

        When a join fires (completes), monitors connected via termination
        edges should be stopped.

        Args:
            join_id: The join node ID that just fired.

        Returns:
            List of monitor node IDs to stop.
        """
        return self.termination_targets.get(join_id, [])

    def get_fork_targets(self, fork_id: str) -> list[str]:
        """Get all target nodes from a fork node.

        Fork nodes route to multiple targets via the 'fork' outcome.
        """
        return self.get_next_nodes(fork_id, OUTCOME_FORK)

    def get_join_config(self, join_id: str) -> tuple[str, str, str, int]:
        """Get join node configuration.

        Returns:
            Tuple of (mode, failure_policy, cancel_policy, expected_count)
        """
        node = self.get_node(join_id)
        if not node:
            return JOIN_MODE_ALL, FAILURE_POLICY_PROPAGATE, CANCEL_POLICY_WAIT, 0

        mode = node.get("join_mode", JOIN_MODE_ALL)
        failure_policy = node.get("failure_policy", FAILURE_POLICY_PROPAGATE)
        cancel_policy = node.get("cancel_policy", CANCEL_POLICY_WAIT)

        expected = self.join_expected_counts.get(join_id, 0)

        return mode, failure_policy, cancel_policy, expected

    def get_trigger_limit(self, node_id: str) -> int:
        """Get trigger limit for a node.

        Returns:
            Positive int = max executions allowed, 0 = unlimited.
            Default is 1 (first-arrival-wins) for step nodes.
            Approval, decision, pause and wait_window nodes always return 1
            (multi-fire not supported).
        """
        node = self.get_node(node_id)
        if not node:
            return 0
        # Human gates, pause and wait_window nodes always use first-arrival-wins (no multi-fire)
        if node.get("type") in (
            NODE_TYPE_APPROVAL,
            NODE_TYPE_DECISION,
            NODE_TYPE_PAUSE,
            NODE_TYPE_WAIT_WINDOW,
        ):
            return 1
        limit = node.get("trigger_limit")
        # Treat missing key as default 1 for step-like single-fire nodes
        if limit is None and node.get("type") in (
            NODE_TYPE_STEP,
            NODE_TYPE_BRANCH,
            NODE_TYPE_SET_VARS,
        ):
            return 1
        # Reject booleans (isinstance(True, int) is True in Python)
        if isinstance(limit, bool):
            return 1
        return limit if isinstance(limit, int) else 0

    def create_tokens_for_fork(self, fork_id: str) -> list[Token]:
        """Create tokens for a fork node's branches.

        Each outgoing edge from the fork creates a new token.
        """
        targets = self.get_fork_targets(fork_id)
        return [Token.create(fork_id, target) for target in targets]

    def get_next_nodes_with_tokens(
        self, source_id: str, outcome: str, current_token: Token | None = None
    ) -> list[tuple[str, Token | None]]:
        """Get next nodes with associated tokens.

        For fork nodes, creates new tokens for each branch.
        For regular nodes, passes the current token forward.

        Returns:
            List of (node_id, token) tuples
        """
        node = self.get_node(source_id)
        if node and node.get("type") == NODE_TYPE_FORK:
            # Fork creates new tokens. Branches inherit the parent's loop frames
            # so body templates inside the fork still see {{ loop.* }}.
            parent_frames = list(current_token.loop_frames) if current_token else []
            targets = self.get_fork_targets(source_id)
            new_tokens: list[tuple[str, Token | None]] = []
            for target in targets:
                tok = Token.create(source_id, target)
                tok.loop_frames = [
                    LoopFrame(loop_id=f.loop_id, index=f.index, item=f.item) for f in parent_frames
                ]
                new_tokens.append((target, tok))
            return new_tokens
        else:
            # Regular node passes token forward
            targets = self.get_next_nodes(source_id, outcome)
            return [(target, current_token) for target in targets]

    def get_loop_body(self, head_id: str) -> set[str]:
        """Return the set of body node ids for a loop head."""
        return self.loop_bodies.get(head_id, set())

    def get_loop_end(self, head_id: str) -> str | None:
        """Return the loop_end node id paired with a loop head."""
        return self.loop_end_by_head.get(head_id)

    def get_loop_head(self, end_id: str) -> str | None:
        """Return the loop head id paired with a loop_end node."""
        return self.loop_head_by_end.get(end_id)

    def loop_parallelism(self, head_id: str) -> int:
        """How many iterations of a loop may be in flight at once (1 = sequential).

        Values below 1 (and malformed ones) read as sequential; commit
        validation rejects them, and a run that somehow carries one must fall
        back to the sequential engine path rather than dispatch nothing.
        """
        node = self.get_node(head_id) or {}
        value = node.get("max_parallel_iterations")
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return 1
        return value

    def is_parallel_loop(self, head_id: str) -> bool:
        """Whether this loop head runs iterations concurrently."""
        return self.loop_parallelism(head_id) > 1

    def parallel_loop_frame(self, token: "Token | None") -> "LoopFrame | None":
        """The token's frame for the parallel loop it is iterating, if any.

        v1 validation forbids nesting inside a parallel body, so at most one
        frame can belong to a parallel loop.
        """
        if token is None:
            return None
        for frame in token.loop_frames:
            if self.is_parallel_loop(frame.loop_id):
                return frame
        return None

    def enclosing_loop(self, node_id: str) -> str | None:
        """Return the innermost loop head whose body contains ``node_id``.

        When loops nest, the innermost containing loop is returned (its body is
        a subset of every enclosing loop's body).
        """
        best: str | None = None
        best_size: int | None = None
        for head_id, body in self.loop_bodies.items():
            if node_id in body and (best_size is None or len(body) < best_size):
                best = head_id
                best_size = len(body)
        return best


def map_step_result_to_outcome(success: bool, cancelled: bool = False) -> str:
    """Map step execution result to an outcome string.

    Args:
        success: Whether the step succeeded
        cancelled: Whether the step was cancelled

    Returns:
        Outcome string for edge routing
    """
    if cancelled:
        return OUTCOME_CANCELLED
    return OUTCOME_SUCCESS if success else OUTCOME_FAILURE


def map_approval_result_to_outcome(
    approved: bool | None, rejected: bool = False, expired: bool = False, cancelled: bool = False
) -> str:
    """Map approval result to an outcome string.

    Args:
        approved: True if approved, False if rejected, None if expired/cancelled
        rejected: Explicit rejected flag
        expired: Whether the approval expired
        cancelled: Whether the approval was cancelled

    Returns:
        Outcome string for edge routing
    """
    if cancelled:
        return OUTCOME_CANCELLED
    if expired:
        return OUTCOME_EXPIRED
    if rejected or approved is False:
        return OUTCOME_REJECTED
    if approved:
        return OUTCOME_APPROVED
    # Default to cancelled for ambiguous states (approved=None, no explicit flags).
    # This is a safe default because cancelled is typically treated as a "soft" failure
    # that doesn't trigger failure-path logic. Callers should ensure explicit flags
    # are set for definitive outcomes.
    return OUTCOME_CANCELLED
