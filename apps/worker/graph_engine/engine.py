# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Graph execution engine.

The GraphExecutionEngine handles graph scheduling and node execution.
It implements token-based scheduling for parallel branches (fork/join),
approval handling, and activity lifecycle management.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    CancelledError as TemporalCancelledError,
    is_cancelled_exception,
)

from packages.core.enums import RunStatus, StepStatus

# Imported at module scope on purpose: this module is imported inside
# flow_workflow's ``workflow.unsafe.imports_passed_through()`` block, so the
# registry module (whose import-time ``RLock()`` the workflow sandbox forbids)
# resolves outside the sandbox and shares the worker-boot registrations. A
# deferred import here would re-import it inside the sandbox at run time.
from packages.core.step_handlers.registry import (
    get_handler_type,
    handler_run_timeout_seconds,
    is_container_backed_handler,
)
from packages.core.step_tags import node_tags

from ..flow_activities import (
    APPROVAL_HANDLER,
    APPROVAL_WATCH_HANDLER,
    DECISION_HANDLER,
    DEFAULT_APPROVAL_WAIT_SECONDS,
    SLEEP_HANDLER_ID,
    ApprovalInput,
    ApprovalOutput,
    BranchInput,
    BranchOutput,
    CreateStepRunInput,
    CreateStepRunOutput,
    LoopEvalInput,
    LoopEvalOutput,
    SetVarsInput,
    SetVarsOutput,
    SleepPlan,
    StepInput,
    StepOutput,
    UpdateRunStatusOutput,
    approval_prompt_defaults,
    approval_watch_params,
    build_approval_meta_json,
    create_approval_request,
    create_step_run,
    emit_run_event,
    emit_run_event_strict,
    evaluate_branch,
    evaluate_loop,
    evaluate_set_vars,
    execute_step,
    external_approval_setting,
    finish_sleep_step,
    persist_run_vars,
    prepare_sleep_step,
    set_run_status_strict,
    stop_monitor_by_id,
    update_approval_status,
    update_run_status,
    update_step_status,
)
from ..flow_graph_runtime import (
    CANCEL_POLICY_CANCEL_OTHERS,
    CASE_OUTCOME_PREFIX,
    DEFAULT_LOOP_MAX_ITERATIONS,
    DEFAULT_MAX_PARALLELISM,
    NODE_TYPE_APPROVAL,
    NODE_TYPE_BRANCH,
    NODE_TYPE_DECISION,
    NODE_TYPE_FORK,
    NODE_TYPE_GROUP,
    NODE_TYPE_JOIN,
    NODE_TYPE_LOOP,
    NODE_TYPE_LOOP_END,
    NODE_TYPE_PAUSE,
    NODE_TYPE_SET_VARS,
    NODE_TYPE_STEP,
    NODE_TYPE_TERMINAL,
    NODE_TYPE_WAIT_WINDOW,
    OUTCOME_APPROVED,
    OUTCOME_BRANCH_ERROR,
    OUTCOME_CANCELLED,
    OUTCOME_DONE,
    OUTCOME_ELSE,
    OUTCOME_EXPIRED,
    OUTCOME_FAILURE,
    OUTCOME_FORK,
    OUTCOME_ITERATE,
    OUTCOME_JOINED,
    OUTCOME_MAX_ITERATIONS,
    OUTCOME_REJECTED,
    OUTCOME_SET_VARS_ERROR,
    OUTCOME_SUCCESS,
    GraphRuntime,
    LoopFrame,
    Token,
    TokenState,
    case_outcome,
    decision_option_ids,
    decision_step_result,
)
from ..wait_window_step import STRICT_RETRY, WAIT_WINDOW_HANDLER_ID, WindowWaits
from .state import GraphExecutionState, LoopExecState

if TYPE_CHECKING:
    from ..flow_workflow import FlowExecutionWorkflow, FlowInput

logger = logging.getLogger(__name__)

# Handlers under the ``monitor.`` namespace start background monitors and get
# monitor node semantics (schedule modes, until_join routing, join-stop) —
# except the lifecycle control handlers, which were ordinary steps. The plugins
# dropped them in 0.14. This set only keeps the classification, so a run whose
# history holds one replays as it ran; it does not keep the handlers runnable:
# a run that reaches one it has not run yet fails that step as an unknown handler.
_MONITOR_LIFECYCLE_HANDLERS = frozenset({"monitor.start", "monitor.stop"})


def _is_background_monitor_handler(handler_name: str) -> bool:
    """Whether this step starts a background monitor (monitor node semantics)."""
    return handler_name.startswith("monitor.") and handler_name not in _MONITOR_LIFECYCLE_HANDLERS


# Workflow patch: until-join monitors are tracked per step run rather than per
# node, so every execution of a monitor node (each pass of a loop, each
# parallel iteration) is stopped by its join, and a join stops every monitor
# attached to it. Both can schedule more stop activities than the node-keyed
# tracking did, so a run that tracked a monitor before the patch replays —
# and carries on — with node keys.
_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN = "until-join-monitors-per-step-run"

# Workflow patch: a foreground step whose activity raises (it timed out, missed
# its heartbeat, or lost its worker) fails that step and takes its failure
# edge, as a parallel branch does, instead of failing the whole run. A run that
# failed this way before the patch replays as it ran.
_PATCH_FOREGROUND_STEP_ACTIVITY_ERROR = "foreground-step-activity-error-fails-step"

# Workflow patch: the engine waits for an until-join monitor's start activity
# and reads its result. A monitor that did not start (no targets, a config or
# start_monitor error) fails its step and routes its failure outcome, rather
# than being left for its join to record as a success. A run that started an
# until-join monitor before the patch replays — and carries on — as it
# recorded: it does not wait for the start and never reads its result.
_PATCH_UNTIL_JOIN_MONITOR_START_RESULT = "until-join-monitor-start-result"

# Workflow patch: a join leaves the step of an until-join monitor that had
# already ended when the join stopped it (its worker shut down) as the
# monitor recorded it — failed — rather than marking it a success. A run that
# met such a join before the patch replays — and carries on — as it recorded.
_PATCH_JOIN_KEEPS_ENDED_MONITOR_STATUS = "join-keeps-ended-monitor-status"

# Workflow patch: an approval that times out on a decision the API kept (it
# was decided, but its signal never arrived) acts on that decision instead of
# expiring: the API answers the expiry with 409 and the saved decision. Both
# the blocking approval (flow_workflow) and a parked branch use it. A run that
# timed out this way before the patch replays as it ran: its step failed.
_PATCH_TIMED_OUT_APPROVAL_TAKES_KEPT_DECISION = "timed-out-approval-takes-kept-decision"

# Workflow patch: a general.sleep step waits on a durable workflow timer
# between two short activities (prepare_sleep_step renders and checks its
# settings, finish_sleep_step records its result) instead of sleeping inside
# execute_step. A worker restart mid-sleep then neither restarts the wait nor
# stalls the step until its activity times out. patched() answers once per
# run, so a run that reached a sleep step before the patch replays, and
# carries on, with execute_step for every sleep step.
_PATCH_DURABLE_GENERAL_SLEEP = "durable-general-sleep"

# Workflow patch: a Pause, an approval, a decision or a window wait that fails
# with nowhere to go inside a loop with parallel iterations retires its
# iteration under the loop's failure policy, as any other step does. Before the
# patch the iteration was dropped: the loop never closed, its remaining
# iterations never started, and the run ended without a terminal. A run that
# did so replays, and carries on, as it recorded.
_PATCH_FAILED_WAIT_RETIRES_ITERATION = "failed-wait-retires-iteration"

# Workflow patch: cancelling the run ends it cancelled, whatever it was doing.
# A cancel that lands on a running activity surfaces as an ActivityError. Before
# the patch the engine took that for a crash and marked the run FAILED (a false
# run.failed), and the calls that tolerate their own failure (a notification,
# stopping a monitor) swallowed the cancel, so the run went on. An activity that
# is cancelled while the run is not fails its step, as a timeout does. A run
# cancelled before the patch replays as it recorded.
_PATCH_CANCELLED_RUN_STAYS_CANCELLED = "cancelled-run-stays-cancelled"

# Workflow patch: the watch of an external approval ends when the workflow
# cancels it. The cancel surfaces as the watch activity's ActivityError, which
# the watch loop took for a failed watch: it started a timer and, in a run that
# outlived it, a second watch of an approval already settled. A run that did so
# before the patch replays, and carries on, as it recorded.
_PATCH_CANCELLED_APPROVAL_WATCH_ENDS = "cancelled-approval-watch-ends"

# Workflow patch: a cancelled run starts no more work. Temporal delivers a
# cancel once, and an update that may fail without failing the run (a loop's
# progress, the saved variables) swallowed one that landed on it. The run then
# carried on, changing devices, while the UI showed it cancelled. The engine
# now asks before it starts a node or a step and before it waits. A run that
# lost its cancel before the patch replays as it recorded.
_PATCH_CANCELLED_RUN_STARTS_NOTHING = "cancelled-run-starts-nothing"

# Limit for each of the sleep step's two activities: rendering the settings
# (step outputs, secrets) or saving the evidence, each with its own retries.
_SLEEP_ACTIVITY_TIMEOUT = timedelta(seconds=60)


def run_is_cancelled() -> bool:
    """Whether someone cancelled this run, as opposed to one of its activities.

    Asks Temporal for the cancel request itself: the error alone cannot tell,
    since an activity its join cancelled raises the same one.
    """
    return workflow.cancellation_reason() is not None and workflow.patched(
        _PATCH_CANCELLED_RUN_STAYS_CANCELLED
    )


def swallows_run_cancel(error: BaseException) -> bool:
    """Whether tolerating ``error`` would lose the run's cancel.

    Temporal delivers a cancel once, to whatever the run awaits then. Code that
    carries on after a failed activity re-raises when this is true.
    """
    return is_cancelled_exception(error) and run_is_cancelled()


def raise_if_run_cancelled() -> None:
    """End the run here if someone cancelled it and the cancel got lost.

    Call it before work or a wait that a cancelled run must not start.
    """
    if workflow.cancellation_reason() is not None and workflow.patched(
        _PATCH_CANCELLED_RUN_STARTS_NOTHING
    ):
        raise TemporalCancelledError("Run cancelled")


def _is_run_cancel(error: BaseException) -> bool:
    """Whether a step's activity error is the run's cancel, not the step's failure."""
    run_cancelled = workflow.cancellation_reason() is not None
    activity_cancelled = is_cancelled_exception(error)
    if run_cancelled == activity_cancelled:
        return run_cancelled
    # Before the patch only the error counted.
    patched = workflow.patched(_PATCH_CANCELLED_RUN_STAYS_CANCELLED)
    return run_cancelled if patched else activity_cancelled


def _activity_error_text(error: BaseException) -> str:
    """The error and its causes on one line.

    ``str()`` of an activity error is only "Activity task timed out"; the cause
    says which timeout ("activity Heartbeat timeout") or what the activity raised.
    """
    parts: list[str] = []
    current: BaseException | None = error
    while current is not None and len(parts) < 4:
        text = str(current)
        if text and text not in parts:
            parts.append(text)
        current = current.__cause__
    return ": ".join(parts) or type(error).__name__


# Sentinel written to trigger_outcomes when a trigger-limited node accepts a
# token but hasn't completed yet.  Prevents a second token dequeued in the
# same scheduling loop from bypassing the dedup check.
_TRIGGER_PENDING = "__pending__"

# Node types that participate in trigger-limit dedup (first-arrival-wins).
_TRIGGER_LIMITED_NODE_TYPES = (
    NODE_TYPE_STEP,
    NODE_TYPE_APPROVAL,
    NODE_TYPE_DECISION,
    NODE_TYPE_PAUSE,
    NODE_TYPE_WAIT_WINDOW,
    NODE_TYPE_BRANCH,
    NODE_TYPE_SET_VARS,
)
# Nodes that run as a step run: a failure outcome of one with no edge to
# follow names the step the run failed at (GraphExecutionState.unrouted_failure_step_id).
_STEP_LIKE_NODE_TYPES = (
    NODE_TYPE_STEP,
    NODE_TYPE_APPROVAL,
    NODE_TYPE_DECISION,
    NODE_TYPE_PAUSE,
    NODE_TYPE_WAIT_WINDOW,
)

# Rough per-node Temporal history-event cost (activities x ~6 events each),
# used only to fail a run cleanly before it hits Temporal's hard history limit.
_ESTIMATED_EVENT_COST = {
    NODE_TYPE_STEP: 36,
    NODE_TYPE_APPROVAL: 24,
    NODE_TYPE_DECISION: 24,
    NODE_TYPE_PAUSE: 18,
    # step + run status twice, start/wait/end events, a moved window or two
    NODE_TYPE_WAIT_WINDOW: 30,
    NODE_TYPE_BRANCH: 12,
    NODE_TYPE_SET_VARS: 12,
    # eval activity + iteration event + live StepRun refresh per visit
    NODE_TYPE_LOOP: 13,
    NODE_TYPE_FORK: 6,
    NODE_TYPE_JOIN: 6,
    NODE_TYPE_LOOP_END: 6,
}
# Clean-fail threshold — well below Temporal's ~51,200-event hard termination.
_HISTORY_EVENT_BUDGET = 30000


def _outcome_completes_token(outcome: str) -> bool:
    """Whether an outcome leaves the token COMPLETED (vs FAILED) for join counting.

    Branch case/else and loop done/iterate outcomes are successful routing
    decisions; only error/failure/cancellation families fail the token.
    """
    return outcome in (
        OUTCOME_SUCCESS,
        OUTCOME_APPROVED,
        OUTCOME_ELSE,
        OUTCOME_DONE,
        OUTCOME_ITERATE,
    ) or outcome.startswith(CASE_OUTCOME_PREFIX)


def _iteration_name(name: str, token: Token | None) -> str:
    """Step-run display name with the loop iteration(s) appended.

    Every iteration re-fires the body nodes under the same step_id and name,
    which collapses logs, events and artifacts into one indistinguishable
    bucket in the run views. Appending the 1-based iteration ("... #2",
    nested "... #2.1") keeps each firing identifiable everywhere the
    step-run name is shown.
    """
    if token is None or not token.loop_frames:
        return name
    return f"{name} #{'.'.join(str(f.index + 1) for f in token.loop_frames)}"


#: Heartbeat timeout of a container-backed step's activity (see
#: ``GraphExecutionEngine._get_activity_heartbeat_timeout``). Two minutes: the
#: SDK sends a heartbeat at most once a minute, so one late heartbeat is not a
#: dead worker.
CONTAINER_STEP_HEARTBEAT_TIMEOUT_SECONDS = 120

#: Heartbeat timeout of any other step's activity whose step timeout is longer.
#: Ten minutes: long enough that a handler which briefly blocks its event loop
#: (and with it the worker's heartbeats) is not taken for a dead worker, and far
#: shorter than step timeouts that run to hours.
STEP_HEARTBEAT_TIMEOUT_SECONDS = 600


#: Heartbeat timeout of a ``flow.approval_watch`` step. The step heartbeats every
#: 10 s; a cancel is delivered with a heartbeat, at most every 80% of this.
APPROVAL_WATCH_HEARTBEAT_TIMEOUT_SECONDS = 120


#: First pause before a watch that ended on its own starts again; it doubles
#: up to :data:`APPROVAL_WATCH_RESTART_MAX_SECONDS`.
APPROVAL_WATCH_RESTART_SECONDS = 60
APPROVAL_WATCH_RESTART_MAX_SECONDS = 1800


def watch_failure(result: Any) -> str | None:
    """Why a finished watch run failed, or None when it ended with the approval decided.

    ``result`` is the step's output, or the exception its activity raised.
    """
    if isinstance(result, BaseException):
        return str(result) or type(result).__name__
    if getattr(result, "success", True):
        return None
    return getattr(result, "error", None) or "the watch step failed"


async def _keep_watching(start: Callable[[], Any], approval_id: str) -> None:
    """Run an approval's watch until it ends with a decision, or the workflow cancels it.

    Temporal retries the watch activity when it raises, but a watch step can
    also fail and return (its templates could not be resolved while the API
    was away, its provider is not installed on this worker). The approval
    still waits, so the watch starts again after a pause that doubles, up to
    half an hour, with a warning each time. The workflow cancels this task
    when the approval ends; the cancel reaches the running watch activity,
    which ends as cancelled, and the watch is over.
    """
    task = asyncio.current_task()
    delay = APPROVAL_WATCH_RESTART_SECONDS
    while True:
        try:
            result: Any = await start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the activity failed for good (retries exhausted)
            result = exc
        failure = watch_failure(result)
        if failure is None:
            return
        # Ask the task, not the error: only the workflow cancels this task, while
        # its activity can be cancelled by others with the approval still waiting.
        settled = task is not None and task.cancelling() > 0
        if settled and workflow.patched(_PATCH_CANCELLED_APPROVAL_WATCH_ENDS):
            return
        if not settled:
            workflow.logger.warning(
                f"External approval watch ended without a decision (approval_id={approval_id}): "
                f"{failure}. Starting it again in {delay} s; the approval still waits."
            )
        await workflow.sleep(delay)
        delay = min(delay * 2, APPROVAL_WATCH_RESTART_MAX_SECONDS)


class GraphExecutionEngine:
    """Graph-based workflow execution engine.

    This engine handles:
    - Scheduling nodes from the ready queue
    - Dispatching to appropriate handlers based on node type
    - Managing activity completion and routing
    - Tracking state in GraphExecutionState

    The engine receives a reference to the workflow for Temporal operations.
    """

    def __init__(
        self,
        wf: FlowExecutionWorkflow,
        runtime: GraphRuntime,
        flow_input: FlowInput,
        shared_task_queue: str | None = None,
    ) -> None:
        """Initialize the graph execution engine.

        Args:
            wf: Reference to the workflow instance (for Temporal operations)
            runtime: Compiled graph runtime for traversal
            flow_input: Input parameters for the flow execution
            shared_task_queue: Resolved host task queue for shared/explicit
                steps, or None when the run is not pinned to a worker.
        """
        self.wf = wf
        self.runtime = runtime
        self.flow_input = flow_input
        self.run_id = flow_input.run_id
        self.shared_task_queue = shared_task_queue
        self.flow_affinity = flow_input.execution_affinity or "distributed"
        self.flow_step_timeout = flow_input.step_timeout_seconds
        # True once we have reported RunStatus.WAITING_APPROVAL because the run's
        # only outstanding work is an approval gate. Deduped so the transition
        # costs one history event, not one per scheduling-loop iteration.
        self._waiting_approval_reported = False
        # True once we have reported RunStatus.WAITING_WINDOW because window
        # waits are all that is left to do (see _reconcile_wait_status).
        self._waiting_window_reported = False
        self._windows = WindowWaits(wf, flow_input)

    def _resolve_step_task_queue(self, node_id: str) -> str | None:
        """Resolve the Temporal task queue for a step's execute activity.

        Steps resolve to the run's shared host queue when their effective
        affinity (node override, else flow default) is 'shared' or 'explicit'
        and a shared worker has been assigned. Otherwise they return None so
        Temporal uses the workflow's default (distributed) task queue.
        """
        if not self.shared_task_queue:
            return None
        affinity = self.runtime.get_node_affinity(node_id) or self.flow_affinity
        if affinity in ("shared", "explicit"):
            return self.shared_task_queue
        return None

    @staticmethod
    def _get_handler_default_timeout(handler_name: str) -> int:
        """Return the built-in timeout for a handler when no overrides are set.

        Registry metadata (``default_timeout_seconds`` declared by the handler)
        wins; the id heuristic remains as a fallback for wheels predating the
        field. The registry was populated at worker boot and this module is
        sandbox-passed-through, so the read is stable within a run (the loaded
        fast path touches no lock).
        """
        info = get_handler_type(handler_name)
        if info is not None and info.default_timeout_seconds:
            return info.default_timeout_seconds
        return 7200 if handler_name == "flow.run" or ".upgrade." in handler_name else 300

    @staticmethod
    def _get_activity_heartbeat_timeout(handler_name: str, step_timeout: int) -> timedelta | None:
        """Return the step activity's heartbeat timeout, or None when it needs none.

        The worker heartbeats every 10 s while a step runs, so a worker that
        died is noticed within the heartbeat timeout rather than at the step's
        timeout: the step fails or retries, and its run can go on or end. A
        container-backed step gets :data:`CONTAINER_STEP_HEARTBEAT_TIMEOUT_SECONDS`,
        because the run's end is also what frees the managed-state locks of the
        dead worker's steps and lets the container sweep remove their
        containers. Any other step gets :data:`STEP_HEARTBEAT_TIMEOUT_SECONDS`
        once its step timeout is longer than that, whether the handler's default
        or the step's own settings made it so; a shorter step times out first.
        """
        if is_container_backed_handler(handler_name):
            return timedelta(
                seconds=min(CONTAINER_STEP_HEARTBEAT_TIMEOUT_SECONDS, step_timeout + 30)
            )
        if step_timeout + 30 > STEP_HEARTBEAT_TIMEOUT_SECONDS:
            return timedelta(seconds=STEP_HEARTBEAT_TIMEOUT_SECONDS)
        return None

    def _resolve_step_timeout_seconds(
        self, step: dict[str, Any], handler_name: str, step_config: dict[str, Any]
    ) -> int:
        """Resolve the step timeout and raise it to the step's own time limit.

        The base is the step override, then the flow default, then the handler
        default. A handler that declares ``run_timeout_field`` stops on its own
        at the limit ``step_config`` sets there, so the step gets at least that
        limit plus the handler's margin: stopped at the base, the activity
        would be cancelled before the handler saved its output.
        """
        base = self._resolve_base_step_timeout_seconds(step, handler_name)
        # A limit set to one run input is read from it; another template is
        # known only when the step renders it (the worker then warns if the
        # step's timeout is shorter).
        run_timeout = handler_run_timeout_seconds(
            handler_name, step_config, self.flow_input.resolved_inputs
        )
        return base if run_timeout is None else max(base, run_timeout)

    def _resolve_base_step_timeout_seconds(self, step: dict[str, Any], handler_name: str) -> int:
        """Resolve step timeout using step override, then flow default, then handler default."""
        policy = step.get("policy")
        if isinstance(policy, dict):
            raw_timeout = policy.get("timeout_sec")
            if (
                isinstance(raw_timeout, int)
                and not isinstance(raw_timeout, bool)
                and raw_timeout > 0
            ):
                return raw_timeout

        flow_timeout = self.flow_step_timeout
        if (
            isinstance(flow_timeout, int)
            and not isinstance(flow_timeout, bool)
            and flow_timeout > 0
        ):
            return flow_timeout

        return self._get_handler_default_timeout(handler_name)

    # -------------------------------------------------------------------------
    # Main execution loop
    # -------------------------------------------------------------------------

    async def run(self, state: GraphExecutionState) -> dict[str, Any]:
        """Execute the graph using token-based scheduling.

        Args:
            state: Mutable execution state

        Returns:
            Result dict with success, terminal_node, error, etc.
        """
        run_id = self.run_id
        runtime = self.runtime
        wf = self.wf
        history_pressure_warned = False

        try:
            while state.has_pending_work():
                # Surface history pressure once per run. Continue-as-new is not
                # supported for flow runs; this warning is the early signal that
                # a run is heading toward Temporal's per-execution history
                # limits before the server terminates it.
                if not history_pressure_warned and workflow.info().is_continue_as_new_suggested():
                    history_pressure_warned = True
                    workflow.logger.warning(
                        "Temporal suggests continue-as-new for this run "
                        f"(history length {workflow.info().get_current_history_length()}); "
                        "continue-as-new is not supported for flow runs, so a very "
                        "long run may still hit the server's history limits"
                    )

                raise_if_run_cancelled()

                # Check pause before scheduling new work
                await wf._wait_if_paused(run_id)

                # Collect parallel branch steps for batch-starting
                pending_parallel_steps: list[tuple[str, Token, dict[str, Any]]] = []

                # Schedule ready nodes (up to max_parallelism)
                while state.has_ready_nodes() and state.activity_count() < runtime.max_parallelism:
                    # A pause signal can land mid-pass: every dispatch awaits
                    # activities. Foreground steps and inline nodes (branch,
                    # set_vars) put their successors straight back on the
                    # ready queue, so without this check a linear flow runs
                    # every remaining step in this one pass and never gets back
                    # to the _wait_if_paused above. Breaking flushes the batch
                    # and the next outer iteration parks on the pause.
                    if wf._is_paused:
                        break
                    raise_if_run_cancelled()
                    dequeued = state.dequeue()
                    if dequeued is None:
                        break
                    node_id, token = dequeued
                    node = runtime.get_node(node_id)
                    if not node:
                        workflow.logger.warning(f"Node {node_id} not found, skipping")
                        continue

                    node_type = node.get("type", "")
                    workflow.logger.info(
                        f"Processing node {node_id} type={node_type} token={token.id if token else None} "
                        f"ready={state.ready_queue_size()} activities={state.activity_count()}"
                    )

                    # Skip group nodes (visual only)
                    if node_type == NODE_TYPE_GROUP:
                        continue

                    # Step mode: pause before each step node. The node goes
                    # back to the front of the queue before any visit,
                    # execution or trigger count is taken, and the next pass
                    # parks on the pause like any other. Steps already in
                    # the batch still start. An arrival the trigger limit
                    # absorbs below runs nothing, so it neither pauses nor
                    # takes the one step a resume allowed.
                    if (
                        node_type == NODE_TYPE_STEP
                        and self.flow_input.step_mode
                        and not self._trigger_limit_absorbs(state, node_id, token)
                        and wf._step_mode_holds()
                    ):
                        state.ready_queue.appendleft((node_id, token))
                        await self._pause_for_step_mode(node_id, node)
                        break

                    # Break: a token that still carries a loop frame but was
                    # routed to a node outside that loop's body has exited the
                    # loop via a body -> outside (break) edge. Finalize the
                    # abandoned loop(s) before the node executes.
                    if token is not None and token.loop_frames:
                        break_failure = await self._finalize_broken_loops(state, node_id, token)
                        if break_failure is not None:
                            if pending_parallel_steps:
                                await self._batch_start_parallel_steps(
                                    state, pending_parallel_steps
                                )
                            return break_failure

                    # Check loop guards
                    total_executions = state.increment_executions()
                    if total_executions > runtime.max_total_node_executions:
                        # Batch-start any collected parallel steps before failing
                        if pending_parallel_steps:
                            await self._batch_start_parallel_steps(state, pending_parallel_steps)
                        return await self._fail_max_executions(state)

                    # History-budget guard: fail cleanly before Temporal's hard
                    # history-size termination (which would kill the run with no
                    # diagnosable status). Loops are the only realistic way to
                    # approach this bound.
                    node_event_cost = _ESTIMATED_EVENT_COST.get(node_type, 6)
                    state.estimated_events += node_event_cost
                    if state.estimated_events > _HISTORY_EVENT_BUDGET:
                        if pending_parallel_steps:
                            await self._batch_start_parallel_steps(state, pending_parallel_steps)
                        return await self._fail_history_budget(state)

                    state.bump_visit(node_id)

                    # Trigger limit: cap how many times a node may execute
                    trigger_key = self._state_key(node_id, token)
                    if node_type in _TRIGGER_LIMITED_NODE_TYPES:
                        trigger_limit = runtime.get_trigger_limit(node_id)
                        if trigger_limit > 0:
                            triggered = state.trigger_counts.get(trigger_key, 0)
                            if triggered >= trigger_limit:
                                cached_outcome = state.trigger_outcomes.get(
                                    trigger_key, OUTCOME_SUCCESS
                                )
                                workflow.logger.info(
                                    f"Trigger limit ({trigger_limit}): absorbing token at {node_id} "
                                    f"(fired={triggered}, cached outcome={cached_outcome})"
                                )
                                if token:
                                    # Map outcome to token state, matching _finalize_step_token logic
                                    effective_outcome = (
                                        OUTCOME_SUCCESS
                                        if cached_outcome == _TRIGGER_PENDING
                                        else cached_outcome
                                    )
                                    token.state = (
                                        TokenState.COMPLETED
                                        if _outcome_completes_token(effective_outcome)
                                        else TokenState.FAILED
                                    )
                                    token.result = {
                                        "outcome": effective_outcome,
                                        "node_id": node_id,
                                        "absorbed": True,
                                    }
                                # Do NOT route successors — earlier token(s) already did
                                continue
                            # Claim a slot so a second token dequeued in the same
                            # loop iteration is absorbed.
                            state.trigger_counts[trigger_key] = triggered + 1
                            state.trigger_outcomes[trigger_key] = _TRIGGER_PENDING

                    # Check if this is a parallel branch step that can be batched
                    # Note: step dict is built in _handle_step_node, so check node directly
                    # Respect max_parallelism: only batch if we have available slots
                    max_parallelism = self.runtime.max_parallelism or DEFAULT_MAX_PARALLELISM
                    current_parallel_count = state.activity_count()
                    available_slots = max(0, max_parallelism - current_parallel_count)

                    if (
                        node_type in (NODE_TYPE_STEP, NODE_TYPE_APPROVAL, NODE_TYPE_DECISION)
                        and token is not None
                    ):
                        if len(pending_parallel_steps) < available_slots:
                            # Still have room in the batch
                            pending_parallel_steps.append((node_id, token, node))
                        else:
                            # Roll back trigger claim before re-queuing so the
                            # token isn't absorbed on its next dequeue.
                            tl = runtime.get_trigger_limit(node_id)
                            if tl > 0:
                                state.trigger_counts[trigger_key] = max(
                                    0, state.trigger_counts.get(trigger_key, 1) - 1
                                )
                                if state.trigger_outcomes.get(trigger_key) == _TRIGGER_PENDING:
                                    state.trigger_outcomes.pop(trigger_key, None)
                            # Also roll back the execution/budget/visit counters:
                            # a re-queued node has not executed, and without the
                            # rollback a fork wider than max_parallelism spins
                            # here and inflates the counters until the run
                            # falsely fails on max-executions / history budget.
                            state.total_executions -= 1
                            state.estimated_events -= node_event_cost
                            state.visit_counts[node_id] = max(
                                0, state.visit_counts.get(node_id, 1) - 1
                            )
                            # Re-queue and END this scheduling pass: the batch is
                            # full, and with the counters rolled back the pass
                            # would otherwise dequeue this node again forever.
                            # Breaking flushes the batch; completions then free
                            # slots for the next pass to schedule this node.
                            state.enqueue(node_id, token)
                            break
                        continue

                    # Pause nodes block the whole scheduling loop - flush any
                    # collected parallel steps first so sibling branches start
                    # before the run pauses
                    if node_type == NODE_TYPE_PAUSE and pending_parallel_steps:
                        await self._batch_start_parallel_steps(state, pending_parallel_steps)
                        pending_parallel_steps = []

                    # Dispatch to node-type handler (non-batchable nodes: fork, join, terminal, foreground steps)
                    result = await self._dispatch_node(state, node, node_id, token)

                    # Handle dispatch result
                    if result is None:
                        # Node handled, continue to next ready node
                        continue
                    elif isinstance(result, dict):
                        # Terminal result - batch-start pending before returning
                        if pending_parallel_steps:
                            await self._batch_start_parallel_steps(state, pending_parallel_steps)
                        return result
                    # Otherwise result is (outcome, token) - queue successors
                    outcome, out_token = result

                    # Cache trigger outcome for trigger-limited nodes
                    if (
                        node_type in _TRIGGER_LIMITED_NODE_TYPES
                        and runtime.get_trigger_limit(node_id) > 0
                    ):
                        state.trigger_outcomes[trigger_key] = outcome

                    next_nodes = runtime.get_next_nodes_with_tokens(node_id, outcome, out_token)
                    for next_id, next_token in next_nodes:
                        state.enqueue(next_id, next_token)
                    error = state.step_failure_errors.pop(node_id, None)
                    if not next_nodes and node_type in _STEP_LIKE_NODE_TYPES:
                        await self._settle_unrouted_failure(
                            state, node_id, out_token, outcome, error
                        )

                # Batch-start all collected parallel steps
                if pending_parallel_steps:
                    await self._batch_start_parallel_steps(state, pending_parallel_steps)

                if state.is_idle():
                    break

                # Process pending approval decisions
                await self._process_approval_decisions(state)

                # Expire branch approvals whose timeout_seconds elapsed
                await self._expire_due_approvals(state)

                # Drain completed parallel activities
                await self._drain_parallel_completions(state)

                # Take in moved windows and "start now", and end the window
                # waits that are due. Their successors go on the ready queue.
                await self._process_window_waits(state)

                # The run's only outstanding work is an approval gate when there
                # are pending approval branches and nothing else can run. Unlike
                # a single branch parking while siblings keep working, this means
                # the whole run is genuinely blocked on a human decision — so
                # reflect that in the run status (WAITING_APPROVAL) instead of
                # leaving it RUNNING. A graph approval reached after a join takes
                # the parallel-branch path, which otherwise never sets this.
                # Window waits park the same way; when they are all that is
                # left, the status is WAITING_WINDOW (an approval that is also
                # pending wins: it needs a person).
                only_pending_approvals = (
                    bool(state.pending_approval_branches)
                    and not state.has_ready_nodes()
                    and not state.pending_parallel
                )
                await self._reconcile_waiting_approval_status(only_pending_approvals)
                only_pending_windows = (
                    bool(state.pending_window_waits)
                    and not state.pending_approval_branches
                    and not state.has_ready_nodes()
                    and not state.pending_parallel
                )
                await self._reconcile_waiting_window_status(only_pending_windows)

                # Park until an approval decision (or pause signal) arrives.
                # This wait must not poll: a 5s timer here burned ~1 history
                # event per second, which hit Temporal's default 51,200-event
                # limit (limit.historyCount.error) in ~14h and got runs parked
                # at approval gates force-terminated. Every wake source is
                # covered: matching decisions and pause via the predicate
                # (so the loop still reaches _wait_if_paused), gate expiry via
                # the deadline timeout (a single timer for the earliest
                # timeout_seconds among pending branches — unbounded when none
                # have one), and cancellation propagates out of wait_condition
                # on its own. Stale decisions that match no pending branch
                # must NOT wake the park — _process_approval_decisions cannot
                # consume them, so waking on them would spin this loop without
                # yielding. The sequential approval wait in flow_workflow
                # handles its own timeout and is unaffected by this park.
                # Window waits wake it the same way: a move or "start now"
                # (always consumed by _process_window_waits), a wait that is
                # due, and one timer for the earliest window start.
                if only_pending_approvals or only_pending_windows:
                    raise_if_run_cancelled()
                    with contextlib.suppress(TimeoutError):
                        await workflow.wait_condition(
                            lambda: (
                                self._has_actionable_approval_decision(state)
                                or wf._is_paused
                                or self._window_waits_need_attention(state)
                            ),
                            timeout=self._next_park_timeout(state),
                        )

                # Yield when no ready work. Parallel activities register in
                # both pending_parallel and active_activities in lockstep
                # (track_parallel_activity/pop_parallel_activity), foreground
                # steps are awaited inline without track_activity, and
                # until-join monitors are deliberately kept out of
                # active_activities — so this branch is believed unreachable.
                # It stays as a safety net, but as a bounded wait instead of a
                # 100ms sleep: if a latent state bug ever makes it hot, it
                # costs a few history events per 30s rather than ~50 per
                # second (which would exhaust the history limit in minutes).
                if (
                    not state.has_ready_nodes()
                    and not state.pending_parallel
                    and not state.pending_approval_branches
                    and not state.pending_window_waits
                    and state.active_activities
                ):
                    with contextlib.suppress(TimeoutError):
                        await workflow.wait_condition(
                            lambda: state.has_ready_nodes() or not state.active_activities,
                            timeout=timedelta(seconds=30),
                        )

        except (asyncio.CancelledError, TemporalCancelledError):
            workflow.logger.info("Workflow cancelled")
            await wf._stop_monitors(run_id)
            raise
        except Exception as e:
            if run_is_cancelled():
                # Whoever cancelled the run has recorded that (status, finished
                # event, notification): report no status over it.
                workflow.logger.info(f"Workflow cancelled during an activity: {e}")
                await wf._stop_monitors(run_id)
                raise TemporalCancelledError("Run cancelled") from e
            workflow.logger.error(f"Graph execution error: {e}")
            await wf._stop_monitors(run_id)
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value, str(e), None],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Dispatch notifications if any
            await wf._dispatch_notifications_if_needed(run_id, result.notification)
            return {"success": False, "error": str(e)}

        # If we exit without hitting a terminal node, the run is abnormally
        # terminated, not successful. Common causes:
        #   - a join is stalled waiting for tokens that will never arrive
        #     (graph design error or upstream branch died on an outcome with
        #     no outgoing edge);
        #   - a step produced an outcome with no outgoing edge, so its token
        #     was dropped and no further work was scheduled;
        #   - the execution cap was hit (handled separately above).
        # Mark FAILED with a diagnostic so this surfaces instead of being
        # silently reported as success.
        await self._cancel_pending_approvals(
            state,
            reason="Execution ended without reaching a terminal node",
        )
        await self._windows.cancel_all(
            state.pending_window_waits, "Execution ended without reaching a terminal node"
        )
        await wf._stop_monitors(run_id)

        stalled_joins: list[str] = []
        for jid, jstate in state.join_states.items():
            jnode = runtime.get_node(jid)
            jname = jnode.get("name", jid) if jnode else jid
            stalled_joins.append(
                f"'{jname}' ({jstate.total_arrived}/{jstate.expected_count} arrived, "
                f"completed={jstate.completed_count}, failed={jstate.failed_count})"
            )

        if stalled_joins:
            error_msg = (
                "Execution ended without reaching a terminal node; "
                f"stalled join(s): {', '.join(stalled_joins)}"
            )
        else:
            error_msg = (
                "Execution ended without reaching a terminal node "
                "(no further work scheduled and no terminal hit)"
            )
        # The step whose unrouted failure left the run without a way on, when
        # one did: the run failed there ({{ run.failed_at_step_id }}).
        failed_at_step_id = state.unrouted_failure_step_id
        workflow.logger.error(error_msg, extra={"run_id": run_id, "step_id": failed_at_step_id})
        if state.unrouted_failure_error:
            error_msg = state.unrouted_failure_error

        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.FAILED.value, error_msg, failed_at_step_id],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        # Dispatch notifications if any
        await wf._dispatch_notifications_if_needed(run_id, result.notification)
        return {"success": False, "error": error_msg}

    # -------------------------------------------------------------------------
    # Node dispatching
    # -------------------------------------------------------------------------

    async def _dispatch_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> dict[str, Any] | tuple[str, Token | None] | None:
        """Dispatch to the appropriate node-type handler.

        Returns:
            - dict: Terminal result (return from run())
            - tuple[outcome, token]: Queue successors with this outcome
            - None: Node handled, continue to next (no successor queuing needed)
        """
        node_type = node.get("type", "")

        if node_type == NODE_TYPE_TERMINAL:
            return await self._handle_terminal_node(state, node, node_id)

        elif node_type == NODE_TYPE_FORK:
            await self._handle_fork_node(state, node, node_id, token)
            return None

        elif node_type == NODE_TYPE_JOIN:
            await self._handle_join_node(state, node, node_id, token)
            return None

        elif node_type == NODE_TYPE_BRANCH:
            return await self._handle_branch_node(state, node, node_id, token)

        elif node_type == NODE_TYPE_LOOP:
            return await self._handle_loop_head(state, node, node_id, token)

        elif node_type == NODE_TYPE_LOOP_END:
            # Propagate a fatal-failure dict (invalid loop_ref / iteration
            # mismatch / collect error) so run() terminates instead of
            # continuing to schedule work after the run was marked FAILED.
            return await self._handle_loop_end(state, node, node_id, token)

        elif node_type == NODE_TYPE_SET_VARS:
            return await self._handle_set_vars(state, node, node_id, token)

        elif node_type in (
            NODE_TYPE_STEP,
            NODE_TYPE_APPROVAL,
            NODE_TYPE_DECISION,
            NODE_TYPE_PAUSE,
            NODE_TYPE_WAIT_WINDOW,
        ):
            return await self._handle_step_node(state, node, node_id, token)

        else:
            workflow.logger.warning(f"Unknown node type '{node_type}' for {node_id}, skipping")
            return None

    # -------------------------------------------------------------------------
    # Node-type handlers
    # -------------------------------------------------------------------------

    async def _handle_terminal_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
    ) -> dict[str, Any]:
        """Handle terminal node - determine final status and end execution.

        Returns:
            Terminal result dict to return from run().
        """
        run_id = self.run_id
        wf = self.wf
        node_name = node.get("name", node_id)

        terminal_status = node.get("terminal_status", "success")
        final_status = (
            RunStatus.SUCCESS
            if terminal_status == "success"
            else RunStatus.FAILED
            if terminal_status == "failure"
            else RunStatus.CANCELLED
        )
        workflow.logger.info(
            f"Reached terminal node '{node_name}' with status {final_status.value}"
        )

        # Wait for pending parallel activities before terminating
        await self._drain_pending_at_terminal(state)

        # Cancel any remaining active activities
        await self._cancel_remaining_activities(state)

        # Cancel pending approval branches
        await self._cancel_pending_approvals(state)
        await self._windows.cancel_all(state.pending_window_waits, "Run reached terminal node")

        await wf._stop_monitors(run_id)
        try:
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                # The terminal names the run's finished event.
                args=[run_id, final_status.value, None, None, False, node_id, node.get("name")],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError as error:
            if swallows_run_cancel(error):
                raise
            # Workers share one task queue, so mid-upgrade an older worker,
            # whose update_run_status takes no terminal arguments, can take
            # every attempt. Report the end without them: the run's status
            # must not be lost for the sake of naming its terminal.
            workflow.logger.warning(
                "Reporting the run's end with its terminal failed; reporting it without",
                exc_info=True,
            )
            result = await workflow.execute_activity(
                update_run_status,
                args=[run_id, final_status.value, None, None],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        # Dispatch notifications if any
        await wf._dispatch_notifications_if_needed(run_id, result.notification)
        return {
            "success": final_status == RunStatus.SUCCESS,
            "terminal_node": node_id,
        }

    async def _handle_fork_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> None:
        """Handle fork node - create tokens for each branch."""
        run_id = self.run_id
        runtime = self.runtime
        node_name = node.get("name", node_id)

        fork_targets = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_FORK, token)
        branch_count = len(fork_targets)
        workflow.logger.info(f"Fork node '{node_name}': creating {branch_count} branch tokens")
        for target_id, new_token in fork_targets:
            state.enqueue(target_id, new_token)

        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                None,
                node_id,
                node_tags(node).get("phase"),
                "graph.fork_split",
                f"Fork '{node_name}' split into {branch_count} branches",
                {
                    "fork_node_id": node_id,
                    "branch_count": branch_count,
                    "branch_targets": [t for t, _ in fork_targets],
                },
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _handle_join_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> None:
        """Handle join node - aggregate tokens from branches."""
        run_id = self.run_id
        runtime = self.runtime
        node_name = node.get("name", node_id)

        # A join fires exactly once (per loop iteration). Late branch arrivals
        # after an any-mode / fail_fast join already routed its successors must
        # be absorbed — re-evaluating a fresh JoinState here would re-fire the
        # join and duplicate all downstream work.
        if node_id in state.fired_joins:
            workflow.logger.info(
                f"Join node '{node_name}': late arrival absorbed (join already fired)"
            )
            return

        mode, failure_policy, cancel_policy, expected = runtime.get_join_config(node_id)
        join_state = state.get_or_create_join_state(node_id, expected)

        if token:
            # Token state is already set by the source node (COMPLETED or FAILED)
            # Don't override - join needs to track failed tokens for join_failed logic
            join_state.add_token(token)

        workflow.logger.info(
            f"Join node '{node_name}': {join_state.total_arrived}/{expected} "
            f"(mode={mode}, completed={join_state.completed_count}, "
            f"failed={join_state.failed_count})"
        )

        last_outcome = token.result.get("outcome", "") if token and token.result else ""
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                None,
                node_id,
                node_tags(node).get("phase"),
                "graph.join_arrival",
                f"Join '{node_name}': {join_state.total_arrived}/{expected} branches arrived",
                {
                    "join_node_id": node_id,
                    "arrived": join_state.total_arrived,
                    "expected": expected,
                    "completed": join_state.completed_count,
                    "failed": join_state.failed_count,
                    "last_outcome": last_outcome,
                    "mode": mode,
                },
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        should_continue, outcome = join_state.should_continue(mode, failure_policy)

        if should_continue:
            # Handle cancel_others policy
            if cancel_policy == CANCEL_POLICY_CANCEL_OTHERS:
                for exec_key, handle in list(state.active_activities.items()):
                    branch_id = state.activity_to_branch.get(exec_key)
                    if branch_id and token and branch_id != token.id:
                        with contextlib.suppress(Exception):
                            handle.cancel()
                            workflow.logger.info(f"Cancelled branch activity {exec_key}")

            # Stop monitors attached via termination edges
            await self._stop_monitors_for_join(state, node_id)

            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    None,
                    node_id,
                    node_tags(node).get("phase"),
                    "graph.join_complete",
                    f"Join '{node_name}' completed with outcome: {outcome}",
                    {
                        "join_node_id": node_id,
                        "result": outcome,
                        "completed": join_state.completed_count,
                        "failed": join_state.failed_count,
                        "mode": mode,
                    },
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Preserve loop iteration frames: all arrived branches share the same
            # iteration, so the consolidated token must carry the loop frame(s)
            # forward (a join inside a loop body must still reach loop_end with a
            # frame for its head).
            inherited_frames = (
                list(join_state.arrived_tokens[-1].loop_frames) if join_state.arrived_tokens else []
            )

            next_nodes = runtime.get_next_nodes(node_id, outcome)
            for next_id in next_nodes:
                # Create a token for join output so downstream joins can count it
                # The token represents this join's "branch" to the next node
                out_token = Token.create(node_id, next_id)
                out_token.result = {"outcome": outcome}
                out_token.loop_frames = [
                    LoopFrame(loop_id=f.loop_id, index=f.index, item=f.item)
                    for f in inherited_frames
                ]
                # Set token state based on outcome - join_failed means failure propagates
                out_token.state = (
                    TokenState.COMPLETED if outcome == OUTCOME_JOINED else TokenState.FAILED
                )
                state.enqueue(next_id, out_token)

            state.fired_joins.add(node_id)
            state.clear_join_state(node_id)

    # -------------------------------------------------------------------------
    # Loop handling
    # -------------------------------------------------------------------------

    @staticmethod
    def _exec_key_node_id(exec_key: str) -> str:
        """Extract the node id from an activity exec key.

        Foreground activities key as ``{node_id}_{visit}``; batch-started
        parallel activities key as ``{node_id}:{step_run_id}``. Node ids never
        contain a colon, so the colon form is unambiguous; otherwise strip the
        trailing ``_{visit}`` suffix.
        """
        if ":" in exec_key:
            return exec_key.split(":", 1)[0]
        return exec_key.rsplit("_", 1)[0]

    def _state_key(self, node_id: str, token: Token | None) -> str:
        """Per-node execution-state key, scoped to the iteration that owns it.

        Trigger-limit bookkeeping is keyed by node id, which assumes one token
        per node at a time. A loop running iterations concurrently breaks that
        assumption: the second iteration's token would be absorbed as a
        duplicate arrival at the same body node. Scoping the key by the
        iteration's loop frame gives every in-flight iteration its own
        first-arrival-wins bookkeeping. Nodes outside a parallel loop body
        (and every node of a sequential loop) keep the bare node id, so their
        behavior is unchanged.
        """
        frame = self.runtime.parallel_loop_frame(token)
        if frame is None or node_id not in self.runtime.get_loop_body(frame.loop_id):
            return node_id
        return f"{node_id}@{frame.loop_id}#{frame.index}"

    @staticmethod
    def _clear_scoped_keys(state: GraphExecutionState, prefix: str) -> None:
        """Drop scoped trigger bookkeeping whose key starts with ``prefix``."""
        for store in (state.trigger_counts, state.trigger_outcomes):
            for key in [k for k in store if k.startswith(prefix)]:
                store.pop(key, None)

    def _clear_iteration_state(self, state: GraphExecutionState, head_id: str, index: int) -> None:
        """Release the scoped state of one finished parallel iteration.

        Exact keys, never a prefix scan: the index is the last component, so
        ``#1`` is a prefix of ``#10``, and retiring iteration 1 would strip the
        trigger claim of iteration 10 while it is still running — letting a
        second token execute that iteration's body node a second time.
        """
        for node_id in self.runtime.get_loop_body(head_id):
            key = f"{node_id}@{head_id}#{index}"
            state.trigger_counts.pop(key, None)
            state.trigger_outcomes.pop(key, None)

    def _clear_parallel_loop_state(self, state: GraphExecutionState, head_id: str) -> None:
        """Release every iteration's scoped state when a parallel loop ends.

        Indices restart at 0 when the loop is re-entered (an inner loop on an
        outer loop's next iteration), so leftover keys would absorb the new
        activation's tokens.
        """
        for node_id in self.runtime.get_loop_body(head_id):
            self._clear_scoped_keys(state, f"{node_id}@{head_id}#")

    def _loop_body_quiescent(self, state: GraphExecutionState, head_id: str) -> bool:
        """Whether a loop's body has no in-flight or queued work.

        The body must be fully drained before re-iterating (resetting) it,
        otherwise a still-running branch would route into the next iteration and
        corrupt loop state. This guards against fork/join topologies validation
        should already forbid, but defends in depth.
        """
        body = self.runtime.get_loop_body(head_id)
        if not body:
            return True
        for queued_id, _tok in state.ready_queue:
            if queued_id in body:
                return False
        for exec_key in list(state.active_activities) + list(state.pending_parallel):
            if self._exec_key_node_id(exec_key) in body:
                return False
        for step_data, _tok, _timeout in state.pending_approval_branches.values():
            if step_data.get("step_id") in body:
                return False
        for window_wait in state.pending_window_waits.values():
            if window_wait.step.get("step_id") in body:
                return False
        return True

    def _reset_loop_body(self, state: GraphExecutionState, head_id: str) -> None:
        """Re-arm a loop body for the next iteration.

        Clears per-node dedup/trigger state, in-body join state, and stale
        StepRun ids so body nodes execute (and record fresh evidence) again.
        Nested loops are reset (their loop_states cleared) so they restart from
        iteration 0. All operations are order-independent in-memory mutations
        (no Temporal commands), so set-iteration order is replay-safe.
        """
        body = self.runtime.get_loop_body(head_id)
        for n in body:
            state.trigger_counts.pop(n, None)
            state.trigger_outcomes.pop(n, None)
            # Iteration-scoped keys of a nested parallel loop: the nested loop
            # restarts at index 0, so its previous activation's keys would
            # absorb the new one's tokens.
            self._clear_scoped_keys(state, f"{n}@")
            # Drop stale StepRun mapping so a skipped node resolves to undefined
            # (fail-loud) rather than leaking the previous iteration's output.
            state.step_run_ids.pop(n, None)
            # Clear in-body join state so a join re-arms each iteration.
            state.join_states.pop(n, None)
            state.fired_joins.discard(n)
            # Restart nested loops from scratch each outer iteration.
            if n != head_id:
                state.loop_states.pop(n, None)

    async def _finalize_broken_loops(
        self,
        state: GraphExecutionState,
        node_id: str,
        token: Token,
    ) -> dict[str, Any] | None:
        """Finalize loops the token exited via a break (body -> outside) edge.

        A body node may route outside its loop's body; the token then still
        carries the loop's frame when it is dequeued at the outside node. Each
        such frame (checked innermost-first, so breaking out of nested loops
        closes the inner loop before the outer) is popped and the loop's
        StepRun closes with ``exit_reason='break'``. Returns a terminal failure
        dict when a broken loop's body still has in-flight work (validation
        forbids breaks from fork-containing bodies, so this is defense in
        depth), otherwise None.
        """
        runtime = self.runtime
        for frame in reversed(list(token.loop_frames)):
            head_id = frame.loop_id
            if node_id == head_id or node_id in runtime.get_loop_body(head_id):
                # Still inside this loop (or back at its head): not a break.
                continue
            if not self._loop_body_quiescent(state, head_id):
                return await self._fail_run(
                    f"Loop '{head_id}' was exited via break while body work was still "
                    "in flight (unsupported fork topology inside the loop body).",
                )
            token.pop_loop_frame(head_id)
            lp = state.loop_states.pop(head_id, None)
            if lp is None:
                continue
            head_node = runtime.get_node(head_id) or {}
            head_name = head_node.get("name", head_id)
            lp.exit_reason = "break"
            workflow.logger.info(
                f"Loop {head_id} exited via break at {node_id} "
                f"(during iteration {lp.index + 1}, token={token.id})"
            )
            # Best-effort display updates: the break itself must not fail the
            # run over StepRun/event bookkeeping.
            if lp.step_run_id:
                with contextlib.suppress(Exception):
                    await workflow.execute_activity(
                        update_step_status,
                        args=[
                            lp.step_run_id,
                            StepStatus.SUCCESS.value,
                            None,
                            {
                                "summary": (
                                    f"Loop exited via break during iteration {lp.index + 1}"
                                ),
                                "metrics": {"iterations": lp.index},
                                "output": {
                                    "iterations": lp.index,
                                    "exit_reason": "break",
                                    "results": lp.results,
                                },
                            },
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    emit_run_event,
                    args=[
                        self.run_id,
                        lp.step_run_id,
                        head_id,
                        node_tags(head_node).get("phase"),
                        "log",
                        f"Loop '{head_name}' exited via break at '{node_id}'",
                        {"loop_node_id": head_id, "index": lp.index, "exit_reason": "break"},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
        return None

    async def _handle_loop_head(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> tuple[str, Token | None] | dict[str, Any] | None:
        """Handle a loop head - decide iterate/done/max_iterations.

        Maintains one StepRun for the loop (updated with the running iteration
        count) and emits a per-iteration event. On ``iterate`` it re-arms the
        body and pushes/refreshes the token's loop frame; on ``done`` it pops
        the frame and records results.

        Returns ``None`` only on the parallel path, when the concurrency window
        is full and the visit dispatches nothing: the scheduler treats that as
        "handled, nothing to route" and loop_end re-queues the head as
        iterations retire.
        """
        run_id = self.run_id
        runtime = self.runtime
        node_name = node.get("name", node_id)
        tags = node_tags(node)

        lp = state.loop_states.get(node_id)
        if lp is None:
            lp = LoopExecState()
            state.loop_states[node_id] = lp
            create_result: CreateStepRunOutput = await workflow.execute_activity(
                create_step_run,
                CreateStepRunInput(
                    run_id=run_id,
                    step_id=node_id,
                    name=node_name,
                    tags=tags,
                    handler="flow.loop",
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            lp.step_run_id = create_result.step_run_id
            state.step_run_ids[node_id] = lp.step_run_id
            await workflow.execute_activity(
                update_step_status,
                args=[lp.step_run_id, StepStatus.RUNNING.value, None, None],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        # Loops configured to run iterations concurrently take a different
        # scheduler contract (the head dispatches, loop_end retires); the
        # sequential path below is left exactly as it was so runs started
        # before this feature replay unchanged.
        if runtime.is_parallel_loop(node_id):
            return await self._handle_loop_head_parallel(state, node, node_id, lp, token)

        mode = node.get("loop_mode") or "while"
        explicit_max = node.get("max_iterations")

        # Stage the frame at the current index so a while/until condition that
        # references {{ loop.index }} observes the iteration it is deciding on.
        if token is not None:
            existing = token.loop_frame_for(node_id)
            token.set_loop_frame(node_id, lp.index, existing.item if existing else None)

        # Decide the natural per-mode action first ("iterate" | "done"); the
        # max_iterations cap only overrides a would-be *continuation*, so a loop
        # that finishes exactly at the cap (e.g. count == max_iterations) still
        # exits via 'done' rather than being spuriously failed.
        action = "done"
        item: Any = None
        if mode == "count":
            count = int(node.get("count") or 0)
            action = "iterate" if lp.index < count else "done"
        elif mode == "for_each":
            if not lp.items_loaded:
                res = await self._eval_loop_expr(node, "items", node.get("items_expr") or "", token)
                if not res.ok:
                    return await self._fail_loop(state, node_id, lp, res.error or "items error")
                lp.items = list(res.value or [])
                lp.items_loaded = True
            items = lp.items or []
            if lp.index < len(items):
                action = "iterate"
                item = items[lp.index]
            else:
                action = "done"
        elif mode == "until":
            if lp.index == 0:
                action = "iterate"  # do-while: always run the first iteration
            else:
                res = await self._eval_loop_expr(
                    node, "condition", node.get("condition") or "", token
                )
                if not res.ok:
                    return await self._fail_loop(state, node_id, lp, res.error or "condition error")
                action = "done" if res.value else "iterate"
        else:  # while
            res = await self._eval_loop_expr(node, "condition", node.get("condition") or "", token)
            if not res.ok:
                return await self._fail_loop(state, node_id, lp, res.error or "condition error")
            action = "iterate" if res.value else "done"

        # Effective max_iterations: an explicit value always wins; otherwise
        # count/for_each default to their natural bound (count / item total) so
        # e.g. count=500 is not silently truncated at a flat default, while the
        # open-ended while/until modes keep 100 as the runaway guard.
        if explicit_max:
            max_iterations = int(explicit_max)
        elif mode == "count":
            max_iterations = int(node.get("count") or 0)
        elif mode == "for_each":
            max_iterations = len(lp.items or [])
        else:
            max_iterations = DEFAULT_LOOP_MAX_ITERATIONS

        # Cap only a genuine continuation; a natural exit at the boundary wins.
        if action == "iterate" and lp.index >= max_iterations:
            action = "max"
            item = None

        if action == "iterate":
            if not self._loop_body_quiescent(state, node_id):
                return await self._fail_loop(
                    state,
                    node_id,
                    lp,
                    "Loop body was not idle before the next iteration (unsupported "
                    "fork/join or monitor topology inside the loop body).",
                )
            # Optional pacing between iterations (poll-style loops re-checking
            # external state). A durable timer, applied only before iterations
            # 2+ — never ahead of the first pass or after the natural exit.
            # Like a pause node, this holds the scheduling loop itself.
            delay_sec = node.get("iteration_delay_sec")
            if lp.index > 0 and isinstance(delay_sec, int | float) and delay_sec > 0:
                wait_sec = min(float(delay_sec), 3600.0)
                # Surface the wait on the loop's StepRun so the run view can
                # show a live countdown ("next attempt at ...") instead of an
                # unexplained stall. Best-effort display data; the follow-up
                # per-iteration update clears waiting_until once the body runs.
                waiting_until = (workflow.now() + timedelta(seconds=wait_sec)).isoformat()
                with contextlib.suppress(Exception):
                    await workflow.execute_activity(
                        update_step_status,
                        args=[
                            lp.step_run_id,
                            StepStatus.RUNNING.value,
                            None,
                            {
                                "summary": (
                                    f"Waiting {int(wait_sec)}s before iteration {lp.index + 1}"
                                ),
                                "output": {
                                    "iterations": lp.index,
                                    "running": True,
                                    "waiting_until": waiting_until,
                                    "iteration_delay_sec": wait_sec,
                                },
                            },
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                # Emit a run event too: the run view refreshes instantly on
                # SSE events, so the countdown appears at the START of the
                # wait instead of whenever the next poll happens to land.
                with contextlib.suppress(Exception):
                    await workflow.execute_activity(
                        emit_run_event,
                        args=[
                            run_id,
                            lp.step_run_id,
                            node_id,
                            node_tags(node).get("phase"),
                            "log",
                            f"Loop '{node_name}' waiting {int(wait_sec)}s "
                            f"before iteration {lp.index + 1}",
                            {
                                "loop_node_id": node_id,
                                "waiting_until": waiting_until,
                                "delay_sec": wait_sec,
                            },
                            None,
                            None,
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                raise_if_run_cancelled()
                await workflow.sleep(wait_sec)
            self._reset_loop_body(state, node_id)
            if token is None:
                token = Token.create(None, node_id)
            token.set_loop_frame(node_id, lp.index, item)
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    lp.step_run_id,
                    node_id,
                    node_tags(node).get("phase"),
                    "log",
                    f"Loop '{node_name}' iteration {lp.index}",
                    {"loop_node_id": node_id, "index": lp.index, "mode": mode},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Refresh the running iteration count on the loop's StepRun so the
            # run view shows live progress instead of a badge that only appears
            # at loop exit. Best-effort: display data, never blocks iteration.
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    update_step_status,
                    args=[
                        lp.step_run_id,
                        StepStatus.RUNNING.value,
                        None,
                        {
                            "summary": f"Loop iteration {lp.index + 1} in progress",
                            "output": {"iterations": lp.index + 1, "running": True},
                        },
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            return (OUTCOME_ITERATE, token)

        # done or max: exit the loop.
        if token is not None:
            token.pop_loop_frame(node_id)
        if action == "max":
            lp.exit_reason = "max_iterations"
            outcome = OUTCOME_MAX_ITERATIONS
            has_edge = bool(runtime.get_next_nodes(node_id, OUTCOME_MAX_ITERATIONS))
            status = StepStatus.SUCCESS.value if has_edge else StepStatus.FAILED.value
            error = None if has_edge else f"Loop exceeded max_iterations ({max_iterations})"
        else:
            lp.exit_reason = (
                "count_reached"
                if mode == "count"
                else "items_exhausted"
                if mode == "for_each"
                else "condition"
            )
            outcome = OUTCOME_DONE
            status = StepStatus.SUCCESS.value
            error = None

        await workflow.execute_activity(
            update_step_status,
            args=[
                lp.step_run_id,
                status,
                error,
                {
                    "summary": f"Loop finished after {lp.index} iteration(s) ({lp.exit_reason})",
                    "metrics": {"iterations": lp.index},
                    "output": {
                        "iterations": lp.index,
                        "exit_reason": lp.exit_reason,
                        "results": lp.results,
                    },
                },
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        # Clear the per-loop state so a later re-entry (an inner loop on the
        # outer loop's next iteration, or a back-edge into the head) starts a
        # fresh loop instead of reusing the exhausted counters — mirrors the
        # break path's cleanup.
        state.loop_states.pop(node_id, None)
        if token is not None:
            token.state = (
                TokenState.COMPLETED if status == StepStatus.SUCCESS.value else (TokenState.FAILED)
            )
            token.result = {"outcome": outcome, "node_id": node_id}
        if action == "max" and not runtime.get_next_nodes(node_id, OUTCOME_MAX_ITERATIONS):
            # No max_iterations edge: the token would be dropped and the run
            # would end with the generic "no terminal node" diagnostic —
            # surface the cap breach at run level (mirrors branch/set_vars).
            return await self._fail_run(
                f"Loop '{node_name}' exceeded max_iterations ({max_iterations})"
            )
        return (outcome, token)

    async def _handle_loop_head_parallel(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        lp: LoopExecState,
        token: Token | None,
    ) -> tuple[str, Token | None] | dict[str, Any] | None:
        """Dispatch iterations of a loop that runs several of them at once.

        The head becomes a dispatcher: each visit starts at most one iteration
        (on its own token, carrying that iteration's index/item) and re-queues
        itself while the concurrency window has room, so a scheduling pass fills
        the window. ``loop_end`` retires an iteration and re-queues the head.
        Once nothing is left to dispatch and nothing is in flight, the head
        exits the loop.

        Only count/for_each reach this path: their iteration set is known up
        front, which is what makes dispatching ahead of completion sound.
        """
        runtime = self.runtime
        node_name = node.get("name", node_id)
        mode = node.get("loop_mode") or "count"
        width = runtime.loop_parallelism(node_id)

        if not lp.entry_captured:
            lp.entry_token = token
            lp.entry_captured = True

        if mode == "for_each":
            if not lp.items_loaded:
                res = await self._eval_loop_expr(
                    node, "items", node.get("items_expr") or "", lp.entry_token
                )
                if not res.ok:
                    return await self._fail_loop(state, node_id, lp, res.error or "items error")
                lp.items = list(res.value or [])
                lp.items_loaded = True
            total = len(lp.items or [])
        else:
            total = int(node.get("count") or 0)

        # An explicit cap below the natural total truncates the loop and exits
        # via 'max_iterations', mirroring the sequential path.
        explicit_max = node.get("max_iterations")
        max_iterations = int(explicit_max) if explicit_max else total
        dispatch_limit = min(total, max_iterations)
        capped = total > max_iterations

        has_room = len(lp.in_flight) < width
        if not lp.draining and lp.index < dispatch_limit and has_room:
            index = lp.index
            item = (lp.items or [])[index] if mode == "for_each" else None
            lp.index += 1
            lp.in_flight.add(index)

            iteration_token = Token.create(None, node_id)
            outer_frames = lp.entry_token.loop_frames if lp.entry_token is not None else []
            iteration_token.loop_frames = [
                LoopFrame(loop_id=f.loop_id, index=f.index, item=f.item) for f in outer_frames
            ]
            iteration_token.set_loop_frame(node_id, index, item)

            await workflow.execute_activity(
                emit_run_event,
                args=[
                    self.run_id,
                    lp.step_run_id,
                    node_id,
                    node_tags(node).get("phase"),
                    "log",
                    f"Loop '{node_name}' iteration {index}",
                    {
                        "loop_node_id": node_id,
                        "index": index,
                        "mode": mode,
                        "parallel": True,
                    },
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Live progress for the run view: with iterations overlapping, the
            # useful numbers are how many are running and how many are done.
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    update_step_status,
                    args=[
                        lp.step_run_id,
                        StepStatus.RUNNING.value,
                        None,
                        {
                            "summary": (
                                f"{len(lp.in_flight)} iteration(s) running, "
                                f"{lp.completed} of {dispatch_limit} done"
                                + (
                                    f", {len(lp.failed_indices)} failed"
                                    if lp.failed_indices
                                    else ""
                                )
                            ),
                            "output": {
                                # 'iterations' counts iterations that finished
                                # their body successfully; failures are reported
                                # separately so a badge never credits failed work.
                                "iterations": lp.completed,
                                "running": True,
                                "in_flight": len(lp.in_flight),
                                "failed": len(lp.failed_indices),
                                "dispatched": lp.index,
                                "total": dispatch_limit,
                                "max_parallel_iterations": width,
                            },
                        },
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )

            if not lp.draining and lp.index < dispatch_limit and len(lp.in_flight) < width:
                state.enqueue(node_id, None)
            return (OUTCOME_ITERATE, iteration_token)

        if lp.in_flight:
            # Window full (or draining after a failure): loop_end re-queues the
            # head as iterations retire.
            return None

        return await self._finalize_parallel_loop(state, node, node_id, lp, dispatch_limit, capped)

    async def _finalize_parallel_loop(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        lp: LoopExecState,
        dispatch_limit: int,
        capped: bool,
    ) -> tuple[str, Token | None] | dict[str, Any]:
        """Close a parallel loop once every dispatched iteration has retired."""
        runtime = self.runtime
        node_name = node.get("name", node_id)
        mode = node.get("loop_mode") or "count"
        token = lp.entry_token

        # Collected values are stored per index, so the list reads in iteration
        # order however the iterations interleaved.
        lp.results = [lp.results_by_index[i] for i in sorted(lp.results_by_index)]

        failed = sorted(lp.failed_indices)
        cancelled = sorted(lp.cancelled_indices)
        if failed or cancelled:
            lp.exit_reason = "iteration_failed"
            failed_labels = ", ".join(str(i + 1) for i in failed)
            error = (
                f"{len(failed)} of {dispatch_limit} iteration(s) failed (iteration {failed_labels})"
            )
            if lp.failure_error:
                error = f"{error}: {lp.failure_error}"
            if cancelled:
                error = f"{error}; {len(cancelled)} iteration(s) cancelled before starting"
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    update_step_status,
                    args=[
                        lp.step_run_id,
                        StepStatus.FAILED.value,
                        error,
                        {
                            # Spell out both counts: "after N of M" alone reads
                            # as though nothing ran when the only iteration
                            # failed.
                            "summary": (
                                f"Loop failed: {lp.completed} of {dispatch_limit} "
                                f"iteration(s) succeeded, {len(failed)} failed"
                                + (f", {len(cancelled)} cancelled" if cancelled else "")
                            ),
                            "metrics": {
                                "iterations": lp.completed,
                                "failed": len(failed),
                                "cancelled": len(cancelled),
                            },
                            "output": {
                                "iterations": lp.completed,
                                "exit_reason": lp.exit_reason,
                                "failed": len(failed),
                                "failed_iterations": [i + 1 for i in failed],
                                "cancelled": len(cancelled),
                                "cancelled_iterations": [i + 1 for i in cancelled],
                                "results": lp.results,
                            },
                        },
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            state.loop_states.pop(node_id, None)
            self._clear_parallel_loop_state(state, node_id)
            return await self._fail_run(f"Loop '{node_name}' failed: {error}")

        if capped:
            lp.exit_reason = "max_iterations"
            outcome = OUTCOME_MAX_ITERATIONS
            has_edge = bool(runtime.get_next_nodes(node_id, OUTCOME_MAX_ITERATIONS))
            status = StepStatus.SUCCESS.value if has_edge else StepStatus.FAILED.value
            error = None if has_edge else f"Loop exceeded max_iterations ({dispatch_limit})"
        else:
            lp.exit_reason = "count_reached" if mode == "count" else "items_exhausted"
            outcome = OUTCOME_DONE
            status = StepStatus.SUCCESS.value
            error = None

        await workflow.execute_activity(
            update_step_status,
            args=[
                lp.step_run_id,
                status,
                error,
                {
                    "summary": (
                        f"Loop finished after {lp.completed} iteration(s) ({lp.exit_reason})"
                    ),
                    "metrics": {"iterations": lp.completed},
                    "output": {
                        "iterations": lp.completed,
                        "exit_reason": lp.exit_reason,
                        "results": lp.results,
                    },
                },
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        state.loop_states.pop(node_id, None)
        self._clear_parallel_loop_state(state, node_id)
        if token is not None:
            token.state = (
                TokenState.COMPLETED if status == StepStatus.SUCCESS.value else TokenState.FAILED
            )
            token.result = {"outcome": outcome, "node_id": node_id}
        if capped and not runtime.get_next_nodes(node_id, OUTCOME_MAX_ITERATIONS):
            return await self._fail_run(
                f"Loop '{node_name}' exceeded max_iterations ({dispatch_limit})"
            )
        return (outcome, token)

    async def _note_parallel_iteration_failure(
        self,
        state: GraphExecutionState,
        node_id: str,
        token: Token | None,
        error: str | None,
    ) -> bool:
        """Account a parallel iteration whose failure had nowhere to route.

        Without a wired failure edge the token is dropped, so the iteration
        would never reach loop_end and the loop would wait on it forever.
        Retire it here and apply the loop's failure policy.
        """
        frame = self.runtime.parallel_loop_frame(token)
        if frame is None:
            return False
        lp = state.loop_states.get(frame.loop_id)
        if lp is None or frame.index not in lp.in_flight:
            return False

        lp.in_flight.discard(frame.index)
        lp.failed_indices.append(frame.index)
        if lp.failure_error is None:
            lp.failure_error = f"step '{node_id}' failed: {error or 'unknown error'}"

        head_node = self.runtime.get_node(frame.loop_id) or {}
        policy = head_node.get("parallel_failure_policy") or "drain"
        if policy in ("drain", "cancel"):
            lp.draining = True
        if policy == "cancel":
            self._cancel_loop_body_activities(state, frame.loop_id)
            for index in sorted(self._discard_queued_body_tokens(state, frame.loop_id)):
                if index in lp.in_flight:
                    lp.in_flight.discard(index)
                    lp.cancelled_indices.append(index)
                    self._clear_iteration_state(state, frame.loop_id, index)

        # The failing step logs its own error, but the loop-level consequence
        # (which iteration was retired, whether the rest were stopped or
        # cancelled) is otherwise invisible when diagnosing a half-run loop.
        workflow.logger.warning(
            f"Parallel loop '{frame.loop_id}' iteration {frame.index} failed at "
            f"step '{node_id}'; applying failure policy '{policy}'",
            extra={
                "run_id": self.run_id,
                "step_id": node_id,
                "loop_node_id": frame.loop_id,
                "iteration_index": frame.index,
                "parallel_failure_policy": policy,
            },
        )

        self._clear_iteration_state(state, frame.loop_id, frame.index)
        state.enqueue(frame.loop_id, None)
        return True

    def _cancel_loop_body_activities(self, state: GraphExecutionState, head_id: str) -> None:
        """Request cancellation of every activity running inside a loop body.

        Cancelled activities still surface through the normal drain path, so
        their iterations retire (as failures) and the loop can finalize.
        """
        body = self.runtime.get_loop_body(head_id)
        for exec_key, handle in list(state.active_activities.items()):
            if self._exec_key_node_id(exec_key) in body:
                with contextlib.suppress(Exception):
                    handle.cancel()

    def _discard_queued_body_tokens(self, state: GraphExecutionState, head_id: str) -> set[int]:
        """Drop body work this loop has queued but not yet started.

        Cancelling only the running activities leaves queued tokens behind, and
        the scheduler would start them after the cancellation — which is
        exactly what happens when the loop is wider than the activity window,
        since dispatch outruns execution. Returns the iteration indices whose
        body work was discarded so the caller can retire them; without that the
        loop would wait forever on iterations that can no longer arrive.
        """
        body = self.runtime.get_loop_body(head_id)
        discarded: set[int] = set()
        kept: deque[tuple[str, Token | None]] = deque()
        for node_id, tok in state.ready_queue:
            frame = tok.loop_frame_for(head_id) if tok is not None else None
            if node_id in body and frame is not None:
                discarded.add(frame.index)
                continue
            kept.append((node_id, tok))
        state.ready_queue = kept
        return discarded

    async def _eval_loop_expr(
        self,
        node: dict[str, Any],
        kind: str,
        expression: str,
        token: Token | None,
    ) -> LoopEvalOutput:
        """Evaluate a loop condition/items/collect expression via activity."""
        loop_frames = (
            [{"loop_id": f.loop_id, "index": f.index, "item": f.item} for f in token.loop_frames]
            if token is not None
            else None
        )
        return await workflow.execute_activity(
            evaluate_loop,
            LoopEvalInput(
                run_id=self.run_id,
                kind=kind,
                expression=expression,
                resolved_inputs=self.flow_input.resolved_inputs,
                run_vars=dict(self.wf._run_vars),
                loop_frames=loop_frames,
                flow_name=self.flow_input.flow_name,
                run_name=self.flow_input.run_name,
                targets=self.flow_input.target_devices_by_role,
                org_id=self.flow_input.org_id,
                org_slug=self.flow_input.org_slug,
            ),
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _fail_loop(
        self,
        state: GraphExecutionState,
        node_id: str,
        lp: LoopExecState,
        error: str,
    ) -> dict[str, Any]:
        """Fail the run due to a loop evaluation/topology error."""
        if lp.step_run_id:
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    update_step_status,
                    args=[lp.step_run_id, StepStatus.FAILED.value, error, None],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
        return await self._fail_run(f"Loop '{node_id}' failed: {error}")

    async def _handle_loop_end(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> dict[str, Any] | None:
        """Handle a loop_end - collect, advance the iteration, route back to head.

        Returns a terminal failure dict on fatal errors (propagated by the
        dispatcher to stop the run), or ``None`` on the normal continue path.
        """
        runtime = self.runtime
        head_id = runtime.get_loop_head(node_id)
        if head_id is None or head_id not in state.loop_states:
            return await self._fail_run(
                f"loop_end '{node_id}' has no active loop head (loop_ref invalid or loop inactive).",
            )
        lp = state.loop_states[head_id]

        if runtime.is_parallel_loop(head_id):
            return await self._handle_loop_end_parallel(state, node_id, head_id, lp, token)

        # Guard against double-iteration: the arriving token must carry this
        # loop's frame at the current index (exactly one consolidated token per
        # iteration reaches loop_end).
        frame = token.loop_frame_for(head_id) if token is not None else None
        if frame is None or frame.index != lp.index:
            return await self._fail_run(
                f"loop_end '{node_id}' received a token that does not match the current "
                f"iteration (expected index {lp.index}); unsupported loop topology.",
            )

        head_node = runtime.get_node(head_id) or {}
        collect_expr = head_node.get("collect")
        if collect_expr:
            res = await self._eval_loop_expr(head_node, "collect", str(collect_expr), token)
            if not res.ok:
                return await self._fail_loop(state, head_id, lp, res.error or "collect error")
            lp.results.append(res.value)

        lp.index += 1
        # Route the token back to the head (implicit continue).
        state.enqueue(head_id, token)
        return None

    async def _handle_loop_end_parallel(
        self,
        state: GraphExecutionState,
        node_id: str,
        head_id: str,
        lp: LoopExecState,
        token: Token | None,
    ) -> dict[str, Any] | None:
        """Retire one iteration of a parallel loop and re-arm the dispatcher.

        Iterations finish in whatever order their bodies complete, so the
        arriving token identifies itself by index: it must name an iteration
        this loop still has in flight.
        """
        frame = token.loop_frame_for(head_id) if token is not None else None
        if frame is None or frame.index not in lp.in_flight:
            return await self._fail_run(
                f"loop_end '{node_id}' received a token that does not match any running "
                f"iteration (in flight: {sorted(lp.in_flight)}); unsupported loop topology.",
            )

        head_node = self.runtime.get_node(head_id) or {}
        collect_expr = head_node.get("collect")
        if collect_expr:
            res = await self._eval_loop_expr(head_node, "collect", str(collect_expr), token)
            if not res.ok:
                return await self._fail_loop(state, head_id, lp, res.error or "collect error")
            lp.results_by_index[frame.index] = res.value

        lp.in_flight.discard(frame.index)
        lp.completed += 1
        self._clear_iteration_state(state, head_id, frame.index)
        # Re-arm the dispatcher: a slot just freed up (or this was the last
        # iteration and the head can now exit the loop).
        state.enqueue(head_id, None)
        return None

    async def _handle_set_vars(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> tuple[str, Token | None] | dict[str, Any]:
        """Handle a set_vars node - evaluate assignments and update run vars.

        An evaluation error routes the ``error`` outcome when wired; with no
        error edge it fails the StepRun AND the run with the assignment error
        (a dropped token would otherwise end the run with only the generic
        "no terminal node" diagnostic).
        """
        run_id = self.run_id
        runtime = self.runtime
        wf = self.wf
        node_name = node.get("name", node_id)
        tags = node_tags(node)

        create_result: CreateStepRunOutput = await workflow.execute_activity(
            create_step_run,
            CreateStepRunInput(
                run_id=run_id,
                step_id=node_id,
                name=_iteration_name(node_name, token),
                tags=tags,
                handler="flow.set_vars",
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        step_run_id = create_result.step_run_id
        state.step_run_ids[node_id] = step_run_id

        loop_frames = (
            [{"loop_id": f.loop_id, "index": f.index, "item": f.item} for f in token.loop_frames]
            if token is not None
            else None
        )
        before = dict(wf._run_vars)
        result: SetVarsOutput = await workflow.execute_activity(
            evaluate_set_vars,
            SetVarsInput(
                run_id=run_id,
                step_run_id=step_run_id,
                node_id=node_id,
                assignments=node.get("assignments") or [],
                current_run_vars=before,
                resolved_inputs=self.flow_input.resolved_inputs,
                loop_frames=loop_frames,
                flow_name=self.flow_input.flow_name,
                run_name=self.flow_input.run_name,
                targets=self.flow_input.target_devices_by_role,
                org_id=self.flow_input.org_id,
                org_slug=self.flow_input.org_slug,
            ),
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        if result.ok:
            wf._run_vars = dict(result.run_vars)
            # Persist snapshot for the UI (best-effort; in-memory copy is authoritative).
            with contextlib.suppress(Exception):
                await workflow.execute_activity(
                    persist_run_vars,
                    args=[run_id, result.run_vars],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.SUCCESS.value,
                    None,
                    {
                        "summary": f"Set {len(result.changed)} variable(s)",
                        "metrics": {},
                        "output": {"changed": result.changed, "before": before},
                    },
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            return self._finalize_step_token(token, OUTCOME_SUCCESS, node_id)

        # Error: route the error outcome if wired, else fail the StepRun + run.
        has_error_edge = bool(runtime.get_next_nodes(node_id, OUTCOME_SET_VARS_ERROR))
        await workflow.execute_activity(
            update_step_status,
            args=[
                step_run_id,
                StepStatus.SUCCESS.value if has_error_edge else StepStatus.FAILED.value,
                result.error,
                {
                    "summary": "Set variables failed",
                    "metrics": {},
                    "output": {"error": result.error},
                },
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if not has_error_edge:
            # No error edge: the token would be dropped and the run would end
            # with the generic "no terminal node" diagnostic. Surface the real
            # assignment error at run level instead.
            self._finalize_step_token(token, OUTCOME_SET_VARS_ERROR, node_id)
            return await self._fail_run(f"Set variables '{node_name}' failed: {result.error}")
        return self._finalize_step_token(token, OUTCOME_SET_VARS_ERROR, node_id)

    async def _handle_branch_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> tuple[str, Token | None] | dict[str, Any]:
        """Handle a branch node - evaluate conditions and route on the result.

        Creates a StepRun so the decision (and the evaluated case values) is
        recorded in run history, then routes the token on the chosen outcome
        (``case:<id>`` / ``else`` / ``error``). An ``error`` result with no
        wired error edge fails the StepRun AND the run with the evaluation
        error (mirrors set_vars — a dropped token would only produce the
        generic "no terminal node" diagnostic).
        """
        run_id = self.run_id
        flow_input = self.flow_input
        node_name = node.get("name", node_id)
        tags = node_tags(node)

        create_input = CreateStepRunInput(
            run_id=run_id,
            step_id=node_id,
            name=_iteration_name(node_name, token),
            tags=tags,
            handler="flow.branch",
        )
        create_result: CreateStepRunOutput = await workflow.execute_activity(
            create_step_run,
            create_input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        step_run_id = create_result.step_run_id
        state.step_run_ids[node_id] = step_run_id

        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        branch_input = BranchInput(
            run_id=run_id,
            step_run_id=step_run_id,
            node_id=node_id,
            branch_mode=node.get("branch_mode") or "rules",
            cases=node.get("cases") or [],
            value_expr=node.get("value_expr"),
            resolved_inputs=flow_input.resolved_inputs,
            flow_name=flow_input.flow_name,
            run_name=flow_input.run_name,
            org_id=flow_input.org_id,
            org_slug=flow_input.org_slug,
            run_vars=dict(self.wf._run_vars),
            targets=flow_input.target_devices_by_role,
            loop_frames=(
                [
                    {"loop_id": f.loop_id, "index": f.index, "item": f.item}
                    for f in token.loop_frames
                ]
                if token is not None
                else None
            ),
        )
        result: BranchOutput = await workflow.execute_activity(
            evaluate_branch,
            branch_input,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        outcome = result.outcome
        output = {
            "chosen": outcome,
            "chosen_case_id": result.chosen_case_id,
            "chosen_case_label": result.chosen_case_label,
            "evaluated": result.evaluated,
        }
        error_unwired = outcome == OUTCOME_BRANCH_ERROR and not self.runtime.get_next_nodes(
            node_id, OUTCOME_BRANCH_ERROR
        )

        if error_unwired:
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    result.error,
                    {"summary": result.summary, "metrics": {}, "output": output},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(node).get("phase"),
                    "error",
                    f"Branch '{node_name}' failed: {result.error}",
                    {"error": result.error},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            self._finalize_step_token(token, outcome, node_id)
            return await self._fail_run(f"Branch '{node_name}' failed: {result.error}")
        else:
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.SUCCESS.value,
                    None,
                    {"summary": result.summary, "metrics": {}, "output": output},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(node).get("phase"),
                    "log",
                    f"Branch '{node_name}': {result.summary}",
                    {"outcome": outcome},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        return self._finalize_step_token(token, outcome, node_id)

    async def _handle_step_node(
        self,
        state: GraphExecutionState,
        node: dict[str, Any],
        node_id: str,
        token: Token | None,
    ) -> tuple[str, Token | None] | None:
        """Handle step or approval node - create StepRun and execute.

        Returns:
            - tuple[outcome, token]: Queue successors with this outcome
            - None: Node started async (parallel/background), continue without queuing
        """
        run_id = self.run_id
        flow_input = self.flow_input
        wf = self.wf
        node_name = node.get("name", node_id)
        node_type = node.get("type", "")
        tags = node_tags(node)

        exec_key = state.get_exec_key(node_id)

        # Create StepRun dynamically
        create_input = CreateStepRunInput(
            run_id=run_id,
            step_id=node_id,
            name=_iteration_name(node_name, token),
            tags=tags,
            handler=node.get("handler") or "",
        )

        create_result: CreateStepRunOutput = await workflow.execute_activity(
            create_step_run,
            create_input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        step_run_id = create_result.step_run_id
        state.step_run_ids[node_id] = step_run_id

        step = {
            "step_id": node_id,
            "step_run_id": step_run_id,
            "name": node_name,
            "tags": tags,
            "handler": node.get("handler") or "",
            "config": node.get("config") or {},
            "params": node.get("params") or {},
            "policy": node.get("policy") or {},
            "target_selectors": node.get("target_selectors") or [],
            "mounted_files": node.get("mounted_files"),
            "transport": node.get("transport"),
            # A decision node's options (None for every other node)
            "options": node.get("options") if node_type == NODE_TYPE_DECISION else None,
        }

        # Handle pause steps - always blocking (pausing the whole run is the point)
        is_pause_step = node_type == NODE_TYPE_PAUSE or step["handler"] == "control.pause"
        if is_pause_step:
            outcome = await self._execute_pause(state, step, token)
            return self._finalize_step_token(token, outcome, node_id)

        # Wait-for-window steps park like an approval on a branch: the node
        # waits for its window while the rest of the run keeps working
        # (_process_window_waits ends the wait and queues its successors).
        if node_type == NODE_TYPE_WAIT_WINDOW or step["handler"] == WAIT_WINDOW_HANDLER_ID:
            window_outcome = await self._windows.begin(state.pending_window_waits, step, token)
            if window_outcome is None:
                return None  # Don't block, continue
            return self._finalize_step_token(token, window_outcome, node_id)

        is_approval_step = node_type in (NODE_TYPE_APPROVAL, NODE_TYPE_DECISION) or step[
            "handler"
        ] in (APPROVAL_HANDLER, DECISION_HANDLER)
        is_parallel_approval = is_approval_step and token is not None

        # Handle approval steps
        if is_approval_step and not is_parallel_approval:
            outcome = await self._execute_approval(state, step)
            return self._finalize_step_token(token, outcome, node_id)

        if is_parallel_approval:
            approval_id = await wf._start_parallel_approval(
                step, flow_input, token, state.pending_approval_branches
            )
            self._note_approval_deadline(state, approval_id)
            workflow.logger.info(f"Started parallel approval {approval_id} for step {node_id}")
            return None  # Don't block, continue

        # Regular step execution
        return await self._execute_regular_step(state, step, node_id, token, exec_key)

    async def _execute_pause(
        self, state: GraphExecutionState, step: dict[str, Any], token: Token | None
    ) -> str:
        """Execute a pause step (blocks until resume signal or timeout).

        A timeout must not fail a run that goes on: down the step's Failure
        output, with the work other branches still have, or to a parallel
        loop that applies its failure policy (and then fails the run itself).

        Returns:
            Outcome string (success/failure).
        """
        node_id = step["step_id"]
        failure_wired = bool(self.runtime.get_next_nodes(node_id, OUTCOME_FAILURE))
        result = await self.wf._execute_pause_step(
            step,
            self.flow_input,
            run_goes_on=failure_wired
            or state.has_pending_work()
            or self._failed_wait_retires_iteration(token),
        )
        if result.get("success"):
            return OUTCOME_SUCCESS
        state.step_failure_errors[node_id] = result.get("error") or ""
        return OUTCOME_FAILURE

    async def _execute_approval(self, state: GraphExecutionState, step: dict[str, Any]) -> str:
        """Execute a non-parallel approval step.

        Returns:
            Outcome string (approved/rejected/expired/cancelled).
        """
        node_id = step.get("step_id") or ""
        # A rejection or timeout with somewhere to go must not fail the run.
        rejected_wired = bool(self.runtime.get_next_nodes(node_id, OUTCOME_REJECTED))
        expired_wired = bool(self.runtime.get_next_nodes(node_id, OUTCOME_EXPIRED))
        if external_approval_setting(step) is None:
            result = await self.wf._execute_approval_step(
                step,
                self.flow_input,
                rejected_wired=rejected_wired,
                expired_wired=expired_wired,
            )
        else:
            result = await self.wf._execute_approval_step(
                step,
                self.flow_input,
                start_watch=lambda approval_id, timeout: self._start_approval_watch(
                    step, node_id, None, approval_id, timeout
                ),
                rejected_wired=rejected_wired,
                expired_wired=expired_wired,
            )
        if result.get("error"):
            state.step_failure_errors[node_id] = result["error"]
        if result.get("outcome"):
            # A decision: the option picked, or why there was none.
            return str(result["outcome"])
        if result.get("success"):
            return OUTCOME_APPROVED
        error = result.get("error", "")
        if "timed out" in error.lower():
            return OUTCOME_EXPIRED
        if "rejected" in error.lower():
            return OUTCOME_REJECTED
        return OUTCOME_CANCELLED

    async def _execute_regular_step(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        node_id: str,
        token: Token | None,
        exec_key: str,
        skip_pre_events: bool = False,
    ) -> tuple[str, Token | None] | None:
        """Execute a regular (non-approval) step.

        Returns:
            - tuple[outcome, token]: For foreground steps and completed monitors
            - None: For parallel steps or until_join monitors (async)

        Args:
            skip_pre_events: If True, skip emitting start event and status update
                (used when batch-starting parallel branches for better concurrency)
        """
        run_id = self.run_id
        step_run_id = step["step_run_id"]
        node_name = step["name"]
        handler_name = step.get("handler", "")
        tags = node_tags(step)

        is_monitor = _is_background_monitor_handler(handler_name)

        # Determine monitor schedule mode
        step_config = self._step_runtime_config(step)
        schedule_mode = step_config.get("schedule_mode", "count") if is_monitor else None

        # until_join monitors are fire-and-forget (no token routing)
        is_until_join_monitor = is_monitor and schedule_mode == "until_join"
        # count/duration monitors complete and route tokens like normal steps
        is_parallel_branch = token is not None and not is_until_join_monitor

        # Emit step start event and update status (skip if batch-started)
        if not skip_pre_events:
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    tags.get("phase"),
                    "stage_change",
                    f"Step '{node_name}' started",
                    {"handler": handler_name, "kind": tags.get("kind")},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            await workflow.execute_activity(
                update_step_status,
                args=[step_run_id, StepStatus.RUNNING.value, None, None],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        # Build step input
        step_input = self._build_step_input(step, node_id, node_name, token)
        policy = step.get("policy") or {}
        step_timeout = self._resolve_step_timeout_seconds(step, handler_name, step_config)
        max_attempts = policy.get("retries", 0) + 1

        if is_until_join_monitor:
            return await self._start_until_join_monitor(
                state, step, node_id, token, exec_key, step_input, step_timeout, max_attempts
            )

        if is_parallel_branch:
            assert token is not None  # Type narrowing: is_parallel_branch implies token is not None
            return await self._start_parallel_step(
                state,
                step,
                node_id,
                token,
                exec_key,
                step_input,
                step_timeout,
                max_attempts,
                handler_name,
            )

        # Foreground step - execute and wait
        return await self._execute_foreground_step(
            state,
            step,
            node_id,
            token,
            exec_key,
            step_input,
            step_timeout,
            max_attempts,
            handler_name,
        )

    def _build_step_input(
        self,
        step: dict[str, Any],
        node_id: str,
        node_name: str,
        token: Token | None = None,
    ) -> StepInput:
        """Build StepInput for activity execution."""
        flow_input = self.flow_input
        handler_name = step.get("handler", "")
        step_config = self._step_runtime_config(step)
        if handler_name == "container.run":
            predecessor_step_ids: list[str] | None = None

            if "mounted_artifacts" not in step_config and "mount_step_artifacts" not in step_config:
                predecessor_step_ids = self._get_predecessor_step_ids(node_id)
                step_config["mounted_artifacts"] = predecessor_step_ids

            if "mounted_step_outputs" not in step_config:
                if predecessor_step_ids is None:
                    predecessor_step_ids = self._get_predecessor_step_ids(node_id)
                step_config["mounted_step_outputs"] = predecessor_step_ids
        target_selectors = step.get("target_selectors", [])
        target_roles = [
            ts.get("role") for ts in target_selectors if ts.get("type") == "role" and ts.get("role")
        ]
        step_targets_resolved = flow_input.step_targets_resolved or {}
        step_target_ips: list[str] = []
        resolution = step_targets_resolved.get(node_id)
        if isinstance(resolution, dict):
            raw_ips = resolution.get("ips", [])
            step_target_ips = [str(ip) for ip in raw_ips if isinstance(ip, str)]
        step_timeout = self._resolve_step_timeout_seconds(step, handler_name, step_config)

        return StepInput(
            run_id=self.run_id,
            flow_id=flow_input.flow_id,
            step_run_id=step["step_run_id"],
            step_id=node_id,
            name=node_name,
            tags=step.get("tags") or {},
            handler=handler_name,
            config=step_config,
            params=flow_input.params,
            timeout_seconds=step_timeout,
            target_devices_by_role=flow_input.target_devices_by_role,
            target_roles=target_roles,
            target_selectors=target_selectors,
            step_target_ips=step_target_ips,
            flow_name=flow_input.flow_name,
            flow_version=flow_input.flow_version,
            run_name=flow_input.run_name,
            org_id=flow_input.org_id,
            org_slug=flow_input.org_slug,
            shared_org_slug=flow_input.shared_org_slug,
            mounted_files=step.get("mounted_files"),
            transport=step.get("transport"),
            resolved_inputs=flow_input.resolved_inputs,
            literal_input_keys=list(flow_input.literal_input_keys),
            shared_workspace=self._resolve_step_task_queue(node_id) is not None,
            network_policy=flow_input.network_policy,
            run_vars=dict(self.wf._run_vars),
            loop_frames=(
                [
                    {"loop_id": f.loop_id, "index": f.index, "item": f.item}
                    for f in token.loop_frames
                ]
                if token is not None
                else None
            ),
        )

    @staticmethod
    def _step_runtime_config(step: dict[str, Any]) -> dict[str, Any]:
        """Return handler config for runtime execution.

        Most handlers still accept legacy ``node.config`` merged with ``params``.
        ``actions.run_container`` intentionally does not: container options must
        live in params so content-level authorization and runtime behavior use
        the same source of truth.
        """
        raw_params = step.get("params")
        params = cast(dict[str, Any], raw_params) if isinstance(raw_params, dict) else {}
        if step.get("handler") == "container.run":
            return dict(params)

        raw_config = step.get("config")
        config = cast(dict[str, Any], raw_config) if isinstance(raw_config, dict) else {}
        return {**config, **params}

    def _get_predecessor_step_ids(self, node_id: str) -> list[str]:
        """Return transitive predecessor step ids for the given node."""
        graph = self.flow_input.graph if isinstance(self.flow_input.graph, dict) else {}
        raw_edges = graph.get("edges", [])
        raw_nodes = graph.get("nodes", [])
        edges = raw_edges if isinstance(raw_edges, list) else []
        nodes = raw_nodes if isinstance(raw_nodes, list) else []

        reverse_edges: dict[str, list[str]] = {}
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            edge_type_raw = edge.get("type") or edge.get("edge_type", "execution")
            edge_type = str(edge_type_raw).lower() if edge_type_raw else "execution"
            if "termination" in edge_type:
                continue
            source = edge.get("source")
            target = edge.get("target")
            if not isinstance(source, str) or not isinstance(target, str):
                continue
            reverse_edges.setdefault(target, []).append(source)

        predecessors: set[str] = set()
        stack = list(reverse_edges.get(node_id, []))
        while stack:
            current = stack.pop()
            if current in predecessors:
                continue
            predecessors.add(current)
            stack.extend(reverse_edges.get(current, []))

        predecessor_steps: list[str] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            step_id = node.get("id")
            if not isinstance(step_id, str) or step_id not in predecessors:
                continue
            if node.get("type") == NODE_TYPE_STEP:
                predecessor_steps.append(step_id)

        return predecessor_steps

    async def _start_until_join_monitor(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        node_id: str,
        token: Token | None,
        exec_key: str,
        step_input: StepInput,
        step_timeout: int,
        max_attempts: int,
    ) -> None:
        """Start an until-join monitor.

        These monitors run until a join node (connected via termination edge) fires.
        They don't route tokens on success - the graph continues without waiting
        for the monitor to end, only for its start (see
        :data:`_PATCH_UNTIL_JOIN_MONITOR_START_RESULT`). A monitor that did not
        start fails its step and routes its failure outcome instead.
        """
        runtime = self.runtime
        workflow.logger.info(f"Starting until-join monitor: {node_id}")

        raise_if_run_cancelled()
        handle = workflow.start_activity(
            execute_step,
            step_input,
            task_queue=self._resolve_step_task_queue(node_id),
            start_to_close_timeout=timedelta(seconds=step_timeout + 30),
            retry_policy=RetryPolicy(maximum_attempts=max_attempts),
        )

        if workflow.patched(_PATCH_UNTIL_JOIN_MONITOR_START_RESULT):
            failure = await self._until_join_monitor_start_failure(handle)
            if failure is not None:
                await self._fail_unstarted_until_join_monitor(state, step, token, failure)
                return None

        # Find which join nodes should terminate this monitor
        # This is the inverse lookup - find joins that have this monitor in their termination_targets
        termination_joins = [
            join_id
            for join_id, monitors in runtime.termination_targets.items()
            if node_id in monitors
        ]

        state.track_until_join_monitor(
            self._until_join_monitor_key(node_id, step["step_run_id"]),
            handle,
            step,
            termination_joins,
        )
        # Intentionally NOT calling state.track_activity here: until-join monitors
        # are fire-and-forget and tracked separately in `until_join_monitors`.
        # Registering the handle in `active_activities` would block `is_idle()`
        # forever when no termination edge exists, preventing the engine from
        # ever reaching the natural exit that calls `_stop_monitors`.

        workflow.logger.info(
            f"Until-join monitor {node_id} started, will be stopped by joins: {termination_joins}"
        )
        return None  # Fire-and-forget, no token routing

    @staticmethod
    async def _until_join_monitor_start_failure(handle: Any) -> StepOutput | Exception | None:
        """Wait for an until-join monitor's start; why it did not start, or None.

        The handler's failed result, or the error the activity failed with
        after its retries. When the run is being cancelled the error is raised,
        not returned: the step takes no failure edge.
        """
        try:
            result: StepOutput = await handle
        except Exception as exc:
            if _is_run_cancel(exc):
                raise
            return exc
        return None if result.success else result

    async def _fail_unstarted_until_join_monitor(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        token: Token | None,
        failure: StepOutput | Exception,
    ) -> None:
        """Fail the step of an until-join monitor that did not start.

        Like any failed step: the step is marked failed with the handler's
        error, the error is a run event, and the failure outcome is routed.
        The monitor is not tracked, so no join stops it or records it as a
        success.
        """
        workflow.logger.warning(f"Until-join monitor {step['step_id']} did not start")
        if isinstance(failure, StepOutput):
            await self._handle_parallel_failure(state, step, token, failure)
        else:
            await self._handle_parallel_error(state, step, token, failure)

    async def _start_parallel_step(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        node_id: str,
        token: Token,
        exec_key: str,
        step_input: StepInput,
        step_timeout: int,
        max_attempts: int,
        handler_name: str,
    ) -> None:
        """Start a parallel fork branch step."""
        workflow.logger.info(f"Starting parallel fork branch: {node_id}")
        handle = self._start_step_activity(
            step_input, node_id, step_timeout, max_attempts, handler_name
        )

        state.track_parallel_activity(exec_key, handle, step, token, token.id)
        return None  # Don't block, process completions later

    async def _batch_start_parallel_steps(
        self,
        state: GraphExecutionState,
        pending_steps: list[tuple[str, Token, dict[str, Any]]],
    ) -> None:
        """Batch-start multiple parallel steps for maximum concurrency.

        This method handles ALL parallel step types (regular, monitors, approvals)
        and starts them with maximum parallelism:
        1. Create all step runs concurrently
        2. Start all activities/approvals concurrently (non-blocking)
        3. Emit all events concurrently

        Args:
            state: Execution state
            pending_steps: List of (node_id, token, node) tuples to start
        """
        if not pending_steps:
            return
        raise_if_run_cancelled()

        workflow.logger.info(
            f"Batch-starting {len(pending_steps)} parallel steps: {[n[0] for n in pending_steps]}"
        )

        run_id = self.run_id
        runtime = self.runtime

        # Phase 1: Create all step runs concurrently
        create_tasks = []
        node_info: list[tuple[str, Token, dict[str, Any], str]] = []

        for node_id, token, node in pending_steps:
            node_name = node.get("name", node_id)
            node_type = node.get("type", "")
            tags = node_tags(node)

            create_input = CreateStepRunInput(
                run_id=run_id,
                step_id=node_id,
                name=_iteration_name(node_name, token),
                tags=tags,
                handler=node.get("handler") or "",
            )

            create_tasks.append(
                workflow.execute_activity(
                    create_step_run,
                    create_input,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )
            node_info.append((node_id, token, node, node_type))

        # Run all create_step_run activities concurrently
        create_results = await asyncio.gather(*create_tasks)

        # Phase 2: Classify steps and start activities/approvals
        # Separate into approvals (need create_approval_request) and activities
        approval_steps: list[tuple[str, dict[str, Any], Token]] = []
        activity_steps: list[tuple[str, Any, Token, Any]] = []

        for i, (node_id, token, node, node_type) in enumerate(node_info):
            create_result: CreateStepRunOutput = create_results[i]
            step_run_id = create_result.step_run_id
            state.step_run_ids[node_id] = step_run_id
            node_name = node.get("name", node_id)
            tags = node_tags(node)

            step = {
                "step_id": node_id,
                "step_run_id": step_run_id,
                "name": node_name,
                "tags": tags,
                "handler": node.get("handler") or "",
                "config": node.get("config") or {},
                "params": node.get("params") or {},
                "policy": node.get("policy") or {},
                "target_selectors": node.get("target_selectors") or [],
                "mounted_files": node.get("mounted_files"),
                "transport": node.get("transport"),
                "options": node.get("options") if node_type == NODE_TYPE_DECISION else None,
            }

            handler_name = step["handler"]
            is_approval = node_type in (NODE_TYPE_APPROVAL, NODE_TYPE_DECISION) or handler_name in (
                APPROVAL_HANDLER,
                DECISION_HANDLER,
            )

            if is_approval:
                approval_steps.append((node_id, step, token))
            else:
                activity_steps.append((node_id, step, token, handler_name))

        # Phase 2a: Create all approval requests concurrently
        approval_tasks = []
        approval_info: list[tuple[str, dict[str, Any], Token, dict[str, Any]]] = []

        for node_id, step, token in approval_steps:
            step_params = {**step.get("config", {}), **step.get("params", {})}
            step_name = step["name"]
            default_title, default_message = approval_prompt_defaults(step)
            title = step_params.get("title", default_title)
            message = step_params.get("message", default_message)
            timeout_seconds = step_params.get("timeout_seconds")

            approval_input = ApprovalInput(
                run_id=run_id,
                step_run_id=step["step_run_id"],
                step_id=node_id,
                title=title,
                message=message,
                timeout_seconds=timeout_seconds,
                meta_json=build_approval_meta_json(
                    step_name, node_tags(step).get("phase"), step_params, step.get("options")
                ),
                # Context the title/message templates render in (in the activity).
                resolved_inputs=self.flow_input.resolved_inputs,
                run_vars=dict(self.wf._run_vars),
                loop_frames=[
                    {"loop_id": f.loop_id, "index": f.index, "item": f.item}
                    for f in token.loop_frames
                ]
                or None,
                targets=self.flow_input.target_devices_by_role,
                flow_name=self.flow_input.flow_name,
                run_name=self.flow_input.run_name,
                org_id=self.flow_input.org_id or "",
                org_slug=self.flow_input.org_slug or "",
                kind="decision" if step.get("options") else "approval",
                external_provider=(external_approval_setting(step) or {}).get("provider"),
            )

            approval_tasks.append(
                workflow.execute_activity(
                    create_approval_request,
                    approval_input,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )
            approval_info.append(
                (
                    node_id,
                    step,
                    token,
                    {"title": title, "message": message, "timeout_seconds": timeout_seconds},
                )
            )

        # Run all approval creations concurrently
        approval_results: list[ApprovalOutput] = []
        if approval_tasks:
            approval_results = await asyncio.gather(*approval_tasks)

        # Phase 2b: Start all regular activities immediately (non-blocking)
        started_activities: list[tuple[str, dict[str, Any], str, Token]] = []
        # Until-join monitors started here: (tracking key, handle, step, token)
        until_join_starts: list[tuple[str, Any, dict[str, Any], Token]] = []

        for node_id, step, token, handler_name in activity_steps:
            step_run_id = step["step_run_id"]
            node_name = step["name"]

            # Check if this is an until_join monitor
            is_monitor = _is_background_monitor_handler(handler_name)
            step_config = self._step_runtime_config(step)
            schedule_mode = step_config.get("schedule_mode", "count") if is_monitor else None
            is_until_join_monitor = is_monitor and schedule_mode == "until_join"

            # Build activity params
            exec_key = f"{node_id}:{step_run_id}"
            step_input = self._build_step_input(step, node_id, node_name, token)
            policy = step.get("policy") or {}
            step_timeout = self._resolve_step_timeout_seconds(step, handler_name, step_config)
            max_attempts = policy.get("retries", 0) + 1

            # Start activity (non-blocking)
            handle = self._start_step_activity(
                step_input, node_id, step_timeout, max_attempts, handler_name
            )

            # Track based on type
            if is_until_join_monitor:
                termination_joins = [
                    join_id
                    for join_id, monitors in runtime.termination_targets.items()
                    if node_id in monitors
                ]
                monitor_key = self._until_join_monitor_key(node_id, step_run_id)
                state.track_until_join_monitor(monitor_key, handle, step, termination_joins)
                until_join_starts.append((monitor_key, handle, step, token))
                # See _start_until_join_monitor: do NOT register the handle in
                # active_activities or the engine will never reach idle when
                # there is no termination edge.
            else:
                state.track_parallel_activity(exec_key, handle, step, token, token.id)

            started_activities.append((node_id, step, handler_name, token))

        # Phase 2c: Track approved approvals
        for i, (_node_id, step, token, params) in enumerate(approval_info):
            approval_output: ApprovalOutput = approval_results[i]
            approval_id = approval_output.approval_id
            state.pending_approval_branches[approval_id] = (
                step,
                token,
                params["timeout_seconds"],
            )
            self._note_approval_deadline(state, approval_id)
            watch = self._start_approval_watch(
                step, _node_id, token, approval_id, params["timeout_seconds"]
            )
            if watch is not None:
                state.approval_watches[approval_id] = watch

        # Phase 3: Emit all events and update statuses concurrently
        event_tasks = []

        # Events for regular activity steps
        for node_id, step, handler_name, _token in started_activities:
            step_run_id = step["step_run_id"]
            node_name = step["name"]
            tags = node_tags(step)

            event_tasks.append(
                workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        node_id,
                        tags.get("phase"),
                        "stage_change",
                        f"Step '{node_name}' started",
                        {"handler": handler_name, "kind": tags.get("kind")},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )

            event_tasks.append(
                workflow.execute_activity(
                    update_step_status,
                    args=[step_run_id, StepStatus.RUNNING.value, None, None],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )

        # Events for approval steps (two events each: started + approval required)
        for i, (node_id, step, _token, params) in enumerate(approval_info):
            step_run_id = step["step_run_id"]
            node_name = step["name"]
            tags = node_tags(step)
            approval_id = approval_results[i].approval_id
            # The text the request was created with (templates rendered).
            title = approval_results[i].title or params["title"]
            message = (
                approval_results[i].message if approval_results[i].title else params["message"]
            )

            # Started event
            event_tasks.append(
                workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        node_id,
                        tags.get("phase"),
                        "stage_change",
                        f"Step '{node_name}' started (waiting for approval, parallel branch)",
                        {"handler": step["handler"], "kind": tags.get("kind")},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )

            # Status update
            event_tasks.append(
                workflow.execute_activity(
                    update_step_status,
                    args=[step_run_id, StepStatus.RUNNING.value, None, None],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )

            # Approval required event
            event_tasks.append(
                workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        node_id,
                        tags.get("phase"),
                        "log",
                        f"Approval required: {title}",
                        {"approval_id": approval_id, "title": title, "message": message},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            )

        # Run all events concurrently
        if event_tasks:
            await asyncio.gather(*event_tasks)

        # Wait for the until-join monitors to start (the other activities run
        # on meanwhile); one that did not start fails like any parallel step.
        if until_join_starts and workflow.patched(_PATCH_UNTIL_JOIN_MONITOR_START_RESULT):
            failures = await asyncio.gather(
                *(self._until_join_monitor_start_failure(h) for _, h, _, _ in until_join_starts)
            )
            for (monitor_key, _handle, step, token), failure in zip(
                until_join_starts, failures, strict=True
            ):
                if failure is not None:
                    state.pop_until_join_monitor(monitor_key)
                    await self._fail_unstarted_until_join_monitor(state, step, token, failure)

        workflow.logger.info(
            f"Batch-started {len(pending_steps)} parallel steps "
            f"({len(activity_steps)} activities, {len(approval_steps)} approvals)"
        )

    @staticmethod
    def _uses_durable_sleep(handler_name: str) -> bool:
        """Whether this step's wait runs as a workflow timer (see the patch)."""
        return handler_name == SLEEP_HANDLER_ID and workflow.patched(_PATCH_DURABLE_GENERAL_SLEEP)

    def _start_step_activity(
        self,
        step_input: StepInput,
        node_id: str,
        step_timeout: int,
        max_attempts: int,
        handler_name: str,
    ) -> Any:
        """Start a step without waiting for it; returns the handle the engine tracks.

        An ``execute_step`` activity handle, or for a durable sleep a workflow
        task that ends the same ways: with the step's result, or with an
        error the drain records as the step's failure.
        """
        raise_if_run_cancelled()
        if self._uses_durable_sleep(handler_name):
            return asyncio.create_task(
                self._run_parallel_durable_sleep(step_input, node_id, step_timeout)
            )
        return workflow.start_activity(
            execute_step,
            step_input,
            task_queue=self._resolve_step_task_queue(node_id),
            start_to_close_timeout=timedelta(seconds=step_timeout + 30),
            heartbeat_timeout=self._get_activity_heartbeat_timeout(handler_name, step_timeout),
            retry_policy=RetryPolicy(maximum_attempts=max_attempts),
        )

    def _start_approval_watch(
        self,
        step: dict[str, Any],
        node_id: str,
        token: Token | None,
        approval_id: str,
        timeout_seconds: int | None,
    ) -> Any | None:
        """Start the ``flow.approval_watch`` step for an externally decided approval.

        Returns the task that runs the watch (and starts it again if it ends
        on its own), or None when a person decides the approval. The watch runs next to the approval's wait, under its step
        run, and is not tracked as branch work: the approval's own wait
        decides when the branch moves on, and the caller cancels the watch
        when the approval ends. Each check happens inside this one activity,
        so a long wait adds nothing to the run's history.

        Histories recorded before external approvals existed never reach
        this (their nodes have no ``external`` setting), so no patch marker
        is needed.
        """
        external = external_approval_setting(step)
        if external is None:
            return None
        watch_step = {
            **step,
            "handler": APPROVAL_WATCH_HANDLER,
            "config": {},
            "params": approval_watch_params(
                external,
                approval_id,
                "decision" if step.get("options") else "approval",
                step.get("options"),
            ),
        }
        # The watch lasts as long as the approval can wait, plus a margin;
        # the workflow cancels it as soon as the approval ends.
        watch_timeout = (timeout_seconds or DEFAULT_APPROVAL_WAIT_SECONDS) + 300
        step_input = self._build_step_input(watch_step, node_id, step["name"], token)
        step_input.timeout_seconds = watch_timeout
        task_queue = self._resolve_step_task_queue(node_id)

        def start() -> Any:
            return workflow.start_activity(
                execute_step,
                step_input,
                task_queue=task_queue,
                start_to_close_timeout=timedelta(seconds=watch_timeout + 30),
                # Short, so the cancel sent when the approval ends reaches the
                # watch within about a minute (the SDK delivers it with a heartbeat).
                heartbeat_timeout=timedelta(seconds=APPROVAL_WATCH_HEARTBEAT_TIMEOUT_SECONDS),
                # A worker that dies mid-watch: the heartbeat timeout notices and
                # a retry carries on checking. The watch never decides on its
                # own, so retrying until the approval ends is always safe.
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=10),
                    maximum_interval=timedelta(minutes=5),
                    maximum_attempts=0,
                ),
            )

        # A watch that ends on its own while the approval waits starts again
        # (_keep_watching); nobody awaits the task, the caller cancels it.
        return asyncio.create_task(_keep_watching(start, approval_id))

    async def _run_durable_sleep(
        self, step_input: StepInput, node_id: str, step_timeout: int
    ) -> StepOutput:
        """Run a ``general.sleep`` step: its wait is a Temporal timer.

        The timer is part of the workflow's history, so a worker that restarts
        or a run that is replayed mid-sleep waits only for what is left of it.
        Settings are rendered on a worker (templates and secrets never run in
        the workflow) and the result is recorded there, as ``execute_step``
        would. A wait longer than the step's timeout (a duration from a
        template the engine could not read up front) waits for the timeout
        and fails the step, as an activity stopped at its timeout would.
        Cancelling the run cancels the timer.
        """
        task_queue = self._resolve_step_task_queue(node_id)
        plan: SleepPlan = await workflow.execute_activity(
            prepare_sleep_step,
            step_input,
            task_queue=task_queue,
            start_to_close_timeout=_SLEEP_ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if plan.failure is not None:
            return plan.failure
        if plan.seconds > step_timeout:
            needed = handler_run_timeout_seconds(
                step_input.handler, {"duration_seconds": plan.seconds}
            )
            await workflow.sleep(step_timeout)
            return StepOutput(
                success=False,
                summary="Step timed out",
                error=(
                    f"Sleep of {plan.seconds} s did not finish within the step's timeout "
                    f"of {step_timeout} s; set the step's timeout override to at least "
                    f"{needed or plan.seconds} s"
                ),
                metrics={},
                evidence_count=0,
            )
        await workflow.sleep(plan.seconds)
        return await workflow.execute_activity(
            finish_sleep_step,
            args=[step_input, plan],
            task_queue=task_queue,
            start_to_close_timeout=_SLEEP_ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _run_parallel_durable_sleep(
        self, step_input: StepInput, node_id: str, step_timeout: int
    ) -> StepOutput:
        """:meth:`_run_durable_sleep` for a step the engine tracks as a handle.

        Cancelled by its join (``cancel_others``), its loop or the run's end,
        it fails like a cancelled activity: with an error the drain records as
        the step's failure. Left cancelled, the drain would skip the handle
        and wait on it again on every pass.
        """
        try:
            return await self._run_durable_sleep(step_input, node_id, step_timeout)
        except asyncio.CancelledError:
            raise TemporalCancelledError("Sleep cancelled") from None

    async def _execute_foreground_step(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        node_id: str,
        token: Token | None,
        exec_key: str,
        step_input: StepInput,
        step_timeout: int,
        max_attempts: int,
        handler_name: str,
    ) -> tuple[str, Token | None]:
        """Execute a foreground step and wait for result."""
        run_id = self.run_id
        step_run_id = step["step_run_id"]
        node_name = step["name"]

        heartbeat_timeout = self._get_activity_heartbeat_timeout(handler_name, step_timeout)

        raise_if_run_cancelled()
        try:
            if self._uses_durable_sleep(handler_name):
                result = await self._run_durable_sleep(step_input, node_id, step_timeout)
            else:
                result: StepOutput = await workflow.execute_activity(
                    execute_step,
                    step_input,
                    task_queue=self._resolve_step_task_queue(node_id),
                    start_to_close_timeout=timedelta(seconds=step_timeout + 30),
                    heartbeat_timeout=heartbeat_timeout,
                    retry_policy=RetryPolicy(maximum_attempts=max_attempts),
                )
        except ActivityError as error:
            # Every attempt failed without a step result: the step timed out,
            # stopped heartbeating, or its worker went away. That is this
            # step's failure, routed like a failed result. Cancelling the run
            # still cancels it.
            if _is_run_cancel(error) or not workflow.patched(_PATCH_FOREGROUND_STEP_ACTIVITY_ERROR):
                raise
            error_text = _activity_error_text(error)
            workflow.logger.error(f"Foreground activity {node_id} failed: {error_text}")
            await workflow.execute_activity(
                update_step_status,
                args=[step_run_id, StepStatus.FAILED.value, error_text, None],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "error",
                    f"Step '{node_name}' failed: {error_text}",
                    {"error": error_text},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            return self._finalize_step_token(token, OUTCOME_FAILURE, node_id)

        if result.success:
            # All foreground steps (including count/duration monitors) update status normally
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.SUCCESS.value,
                    None,
                    {"summary": result.summary, "metrics": result.metrics, "output": result.output},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "log",
                    f"Step '{node_name}' completed: {result.summary}",
                    result.metrics,
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            outcome = OUTCOME_SUCCESS
        else:
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    result.error,
                    {"summary": result.summary, "metrics": result.metrics, "output": result.output},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "error",
                    f"Step '{node_name}' failed: {result.error}",
                    {"error": result.error},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            outcome = OUTCOME_FAILURE

        # Note: No pop_activity needed - foreground steps don't call track_activity
        return self._finalize_step_token(token, outcome, node_id)

    def _finalize_step_token(
        self, token: Token | None, outcome: str, node_id: str
    ) -> tuple[str, Token | None]:
        """Update token state and return outcome for successor queuing."""
        if token:
            token.state = (
                TokenState.COMPLETED if _outcome_completes_token(outcome) else TokenState.FAILED
            )
            token.result = {"outcome": outcome, "node_id": node_id}
        return (outcome, token)

    @staticmethod
    def _note_unrouted_failure(
        state: GraphExecutionState, node_id: str, outcome: str, error: str | None = None
    ) -> None:
        """Remember a step whose failure outcome had no edge to follow.

        Its token is dropped there. If the run then ends without reaching a
        terminal, the first such step is the one the run failed at. A
        successful outcome with no edge is not a failure and is not noted.
        ``error``, when given, becomes the error of a run that ends that way.
        """
        if _outcome_completes_token(outcome) or state.unrouted_failure_step_id is not None:
            return
        state.unrouted_failure_step_id = node_id
        state.unrouted_failure_error = error

    def _failed_wait_retires_iteration(self, token: Token | None) -> bool:
        """Whether a failed wait on ``token`` goes to its parallel loop's policy."""
        return self.runtime.parallel_loop_frame(token) is not None and workflow.patched(
            _PATCH_FAILED_WAIT_RETIRES_ITERATION
        )

    async def _settle_unrouted_failure(
        self,
        state: GraphExecutionState,
        node_id: str,
        token: Token | None,
        outcome: str,
        error: str | None = None,
    ) -> None:
        """Account a wait (Pause, approval, window) that failed with no edge to follow.

        Inside a parallel loop its iteration fails and the loop's policy
        decides what follows; elsewhere the step is noted, for a run that then
        ends without reaching a terminal.
        """
        if _outcome_completes_token(outcome):
            return
        if self._failed_wait_retires_iteration(
            token
        ) and await self._note_parallel_iteration_failure(
            state, node_id, token, error or f"ended as '{outcome}'"
        ):
            return
        self._note_unrouted_failure(state, node_id, outcome, error)

    # -------------------------------------------------------------------------
    # Monitor termination helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _until_join_monitor_key(node_id: str, step_run_id: str) -> str:
        """Key an until-join monitor is tracked under until its join stops it.

        The step run, so each execution of the node is tracked on its own —
        unless the run tracked its first until-join monitor before
        :data:`_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN`, which keeps node keys
        (the patch answer is fixed for the run once asked).
        """
        if workflow.patched(_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN):
            return step_run_id
        return node_id

    @staticmethod
    def _until_join_monitor_started(handle: Any) -> bool:
        """Whether the start activity of an until-join monitor has started it."""
        if not handle.done() or handle.cancelled() or handle.exception() is not None:
            return False
        result: StepOutput = handle.result()
        return result.success

    async def _stop_monitors_for_join(self, state: GraphExecutionState, join_id: str) -> None:
        """Stop until-join monitors attached to this join via termination edges.

        Called when a join fires (completes). Monitors connected via termination
        edges are stopped gracefully, each by the step run that started it —
        the stop reaches the monitor on whichever worker runs it.
        """
        run_id = self.run_id
        runtime = self.runtime

        # Check termination targets from runtime
        runtime_monitors = runtime.termination_targets.get(join_id, [])
        workflow.logger.info(f"Join {join_id} - runtime termination_targets: {runtime_monitors}")

        # Check monitors registered in state
        monitor_keys = state.get_monitors_for_join(join_id)
        workflow.logger.info(
            f"Join {join_id} - state monitors_by_termination_target: {monitor_keys}, "
            f"all until_join_monitors: {list(state.until_join_monitors.keys())}"
        )

        if not monitor_keys:
            return

        per_step_run = workflow.patched(_PATCH_UNTIL_JOIN_MONITORS_PER_STEP_RUN)
        if per_step_run:
            # A snapshot: popping each monitor edits this join's list, and
            # iterating the live list skipped every other monitor. Runs
            # tracked before the patch keep the live list, as they recorded.
            monitor_keys = list(monitor_keys)

        workflow.logger.info(
            f"Join {join_id} firing - stopping {len(monitor_keys)} attached monitors: "
            f"{monitor_keys}"
        )

        for monitor_key in monitor_keys:
            monitor_data = state.pop_until_join_monitor(monitor_key)
            if not monitor_data:
                continue

            handle, step = monitor_data
            monitor_node_id = step["step_id"]
            step_run_id = step.get("step_run_id")
            node_name = step.get("name", monitor_node_id)

            # Stop the monitor via activity (signals the MonitorManager to stop the
            # loop): by its step run, or — for a run tracked before the patch,
            # whose monitor rows predate step runs — by node id, as recorded.
            stop_args = [run_id, monitor_node_id, f"join_fired:{join_id}"]
            if per_step_run:
                stop_args.append(step_run_id)
            stopped: bool | None = None
            try:
                stopped = await workflow.execute_activity(
                    stop_monitor_by_id,
                    args=stop_args,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                workflow.logger.info(f"Stopped until-join monitor {monitor_node_id} via activity")
            except Exception as e:
                if swallows_run_cancel(e):
                    raise
                workflow.logger.warning(
                    f"Failed to stop monitor {monitor_node_id} via activity: {e}, "
                    "falling back to handle cancel"
                )
                # Fallback: cancel the Temporal activity handle
                with contextlib.suppress(Exception):
                    handle.cancel()

            # Nothing left to stop although the monitor started: it had ended
            # already (its worker shut down), and recorded its step's status
            # then. A success here would overwrite that failure.
            if (
                step_run_id
                and stopped is False
                and self._until_join_monitor_started(handle)
                and workflow.patched(_PATCH_JOIN_KEEPS_ENDED_MONITOR_STATUS)
            ):
                await workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        monitor_node_id,
                        node_tags(step).get("phase"),
                        "log",
                        f"Monitor '{node_name}' had already ended when join '{join_id}' fired",
                        {"join_id": join_id},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                continue

            # Update step status
            if step_run_id:
                await workflow.execute_activity(
                    update_step_status,
                    args=[
                        step_run_id,
                        StepStatus.SUCCESS.value,
                        None,
                        {"stopped_by_join": join_id},
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                await workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        monitor_node_id,
                        node_tags(step).get("phase"),
                        "log",
                        f"Monitor '{node_name}' stopped by join '{join_id}'",
                        {"stopped_by_join": join_id},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

    # -------------------------------------------------------------------------
    # Completion and cleanup helpers
    # -------------------------------------------------------------------------

    def _trigger_limit_absorbs(
        self, state: GraphExecutionState, node_id: str, token: Token | None
    ) -> bool:
        """Whether the trigger limit absorbs this arrival, so the node does not run."""
        trigger_limit = self.runtime.get_trigger_limit(node_id)
        if trigger_limit <= 0:
            return False
        return state.trigger_counts.get(self._state_key(node_id, token), 0) >= trigger_limit

    async def _pause_for_step_mode(self, node_id: str, node: dict[str, Any]) -> None:
        """Pause the run before a step, as step mode asks (``FlowInput.step_mode``).

        The run goes PAUSED as a pause step makes it, so the resume endpoint
        lets the next step start. The event names that step for the run
        page. No run.paused notification is sent: someone is stepping
        through the run, and a message for every step would be noise.
        """
        wf = self.wf
        wf._is_paused = True
        wf._step_mode_paused = True
        node_name = node.get("name", node_id)
        workflow.logger.info(f"Step mode: pausing before step {node_id}")
        # Both strict, and the event first. The resume endpoint accepts only a
        # run recorded as paused, so a lost status write would leave the run
        # parked with nothing to wake it. And it reads the event to tell that
        # step mode made the pause, so the event must exist before a resume can.
        await workflow.execute_activity(
            emit_run_event_strict,
            args=[
                self.run_id,
                node_id,
                node_tags(node).get("phase"),
                f"Step mode: paused before step '{node_name}'",
                {
                    "milestone": "step_mode_pause",
                    "next_step_id": node_id,
                    "next_step_name": node_name,
                },
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=STRICT_RETRY,
        )
        await workflow.execute_activity(
            set_run_status_strict,
            args=[self.run_id, RunStatus.PAUSED.value],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=STRICT_RETRY,
        )

    async def _fail_max_executions(self, state: GraphExecutionState) -> dict[str, Any]:
        """Fail the run due to max executions exceeded."""
        run_id = self.run_id
        runtime = self.runtime
        wf = self.wf

        workflow.logger.error(
            f"Max total executions ({runtime.max_total_node_executions}) exceeded"
        )
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[
                run_id,
                RunStatus.FAILED.value,
                f"Max executions exceeded ({runtime.max_total_node_executions})",
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await wf._stop_monitors(run_id)
        # Dispatch notifications if any
        await wf._dispatch_notifications_if_needed(run_id, result.notification)
        return {
            "success": False,
            "error": f"Max executions exceeded ({runtime.max_total_node_executions})",
        }

    async def _fail_run(self, error: str) -> dict[str, Any]:
        """Fail the run with a diagnostic message and stop monitors."""
        run_id = self.run_id
        wf = self.wf
        workflow.logger.error(error)
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.FAILED.value, error, None],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await wf._stop_monitors(run_id)
        await wf._dispatch_notifications_if_needed(run_id, result.notification)
        return {"success": False, "error": error}

    async def _fail_history_budget(self, state: GraphExecutionState) -> dict[str, Any]:
        """Fail cleanly when the run would grow Temporal history past a safe size."""
        return await self._fail_run(
            "Run exceeded the workflow history budget (likely too many loop "
            f"iterations x body size; ~{state.estimated_events} estimated events). "
            "Reduce max_iterations or the loop body size.",
        )

    async def _drain_pending_at_terminal(self, state: GraphExecutionState) -> None:
        """Wait for pending parallel activities at terminal node."""
        if not state.pending_parallel:
            return

        run_id = self.run_id
        wf = self.wf

        workflow.logger.info(
            f"Waiting for {len(state.pending_parallel)} pending parallel "
            f"activities before terminating"
        )
        wait_deadline = 30.0
        while state.pending_parallel and wait_deadline > 0:
            tasks = [
                asyncio.create_task(wf._wait_for_activity(k, h, s, t))
                for k, (h, s, t) in state.pending_parallel.items()
            ]
            done, pending_tasks = await workflow.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=min(5.0, wait_deadline),
            )
            wait_deadline -= 5.0
            for task in pending_tasks:
                task.cancel()

            for task in done:
                try:
                    exec_key, result, step, _, error = task.result()
                except Exception:
                    continue

                if exec_key in state.pending_parallel:
                    del state.pending_parallel[exec_key]
                if exec_key in state.active_activities:
                    del state.active_activities[exec_key]

                step_run_id = step.get("step_run_id")
                node_id_done = step.get("step_id")
                node_name_done = step.get("name")

                if error:
                    workflow.logger.warning(
                        f"Parallel activity {exec_key} failed at terminal: {error}"
                    )
                    await workflow.execute_activity(
                        update_step_status,
                        args=[step_run_id, StepStatus.FAILED.value, str(error), None],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                elif result and result.success:
                    workflow.logger.info(
                        f"Parallel activity {node_name_done} "
                        f"completed at terminal: {result.summary}"
                    )
                    await workflow.execute_activity(
                        update_step_status,
                        args=[
                            step_run_id,
                            StepStatus.SUCCESS.value,
                            None,
                            {
                                "summary": result.summary,
                                "metrics": result.metrics,
                                "output": result.output,
                            },
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                    await workflow.execute_activity(
                        emit_run_event,
                        args=[
                            run_id,
                            step_run_id,
                            node_id_done,
                            node_tags(step).get("phase"),
                            "log",
                            f"Step '{node_name_done}' completed: {result.summary}",
                            result.metrics,
                            None,
                            None,
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                elif result:
                    await workflow.execute_activity(
                        update_step_status,
                        args=[
                            step_run_id,
                            StepStatus.FAILED.value,
                            result.error,
                            {
                                "summary": result.summary,
                                "metrics": result.metrics,
                                "output": result.output,
                            },
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )

    async def _cancel_remaining_activities(self, state: GraphExecutionState) -> None:
        """Cancel remaining active activities at terminal."""
        run_id = self.run_id

        for exec_key, handle in list(state.active_activities.items()):
            workflow.logger.warning(f"Cancelling unfinished activity {exec_key} at terminal")
            if exec_key in state.pending_parallel:
                _, step, _ = state.pending_parallel[exec_key]
                step_run_id = step.get("step_run_id")
                node_id_cancelled = step.get("step_id")
                node_name_cancelled = step.get("name")
                if step_run_id:
                    await workflow.execute_activity(
                        update_step_status,
                        args=[
                            step_run_id,
                            StepStatus.CANCELLED.value,
                            "Cancelled at run termination",
                            None,
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                    await workflow.execute_activity(
                        emit_run_event,
                        args=[
                            run_id,
                            step_run_id,
                            node_id_cancelled,
                            node_tags(step).get("phase"),
                            "warning",
                            f"Step '{node_name_cancelled}' cancelled at run termination",
                            {"reason": "Run reached terminal node"},
                            None,
                            None,
                        ],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
            with contextlib.suppress(Exception):
                handle.cancel()

    async def _cancel_pending_approvals(
        self,
        state: GraphExecutionState,
        *,
        reason: str = "Run reached terminal node",
    ) -> None:
        """Cancel pending approval branches at terminal node."""
        if not state.pending_approval_branches:
            return

        run_id = self.run_id

        workflow.logger.info(
            f"Cancelling {len(state.pending_approval_branches)} pending approval branches "
            "at terminal"
        )

        for approval_id, (step, _token, _timeout) in list(state.pending_approval_branches.items()):
            step_run_id = step.get("step_run_id")
            node_id = step.get("step_id")
            node_name = step.get("name")

            workflow.logger.info(
                f"Cancelling pending approval '{node_name}' (approval_id={approval_id})"
            )

            # Update approval status to CANCELLED
            await workflow.execute_activity(
                update_approval_status,
                args=[approval_id, "CANCELLED", None, reason],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Update step status to CANCELLED
            if step_run_id:
                await workflow.execute_activity(
                    update_step_status,
                    args=[
                        step_run_id,
                        StepStatus.CANCELLED.value,
                        "Cancelled at run termination",
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

                # Emit cancellation event
                await workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        node_id,
                        node_tags(step).get("phase"),
                        "warning",
                        f"Approval '{node_name}' cancelled at run termination",
                        {"reason": reason, "approval_id": approval_id},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

        # Clear the pending approvals, stopping the watches of external ones
        for watch in state.approval_watches.values():
            if not watch.done():
                watch.cancel()
        state.approval_watches.clear()
        state.pending_approval_branches.clear()
        state.approval_deadlines.clear()

    def _note_approval_deadline(self, state: GraphExecutionState, approval_id: str | None) -> None:
        """Record the expiry deadline for a just-registered approval branch."""
        if not approval_id:
            return
        entry = state.pending_approval_branches.get(approval_id)
        if entry is None:
            return
        timeout_seconds = entry[2]
        if timeout_seconds:
            state.approval_deadlines[approval_id] = workflow.now() + timedelta(
                seconds=timeout_seconds
            )

    def _next_approval_deadline_timeout(self, state: GraphExecutionState) -> timedelta | None:
        """Time until the earliest pending approval branch expires, if any.

        Bounds the approval park so gate expiry (timeout_seconds) still fires
        without polling: one timer per park, not one every few seconds. None
        (an unbounded wait) when no pending branch has a timeout.
        """
        deadlines = [
            state.approval_deadlines[approval_id]
            for approval_id in state.pending_approval_branches
            if approval_id in state.approval_deadlines
        ]
        if not deadlines:
            return None
        return max(min(deadlines) - workflow.now(), timedelta(seconds=1))

    async def _expire_due_approvals(self, state: GraphExecutionState) -> None:
        """Expire parallel approval branches whose timeout_seconds elapsed.

        Mirrors the sequential approval path's expiry (EXPIRED status, then
        the token routes through the node's ``expired`` outcome). Without
        this, a timed branch approval would only be expired in the DB by the
        approval_timeouts maintenance job — which never signals the workflow,
        and the API refuses decisions on non-PENDING approvals — leaving the
        parked run hung forever.
        """
        if not state.pending_approval_branches or not state.approval_deadlines:
            return

        run_id = self.run_id
        runtime = self.runtime
        now = workflow.now()
        due = [
            approval_id
            for approval_id in list(state.pending_approval_branches.keys())
            if approval_id in state.approval_deadlines
            and state.approval_deadlines[approval_id] <= now
        ]

        for approval_id in due:
            pending_result = state.pop_pending_approval(approval_id)
            if pending_result is None:
                continue
            step, p_token, timeout_seconds = pending_result
            node_id = step["step_id"]
            step_run_id = step["step_run_id"]

            workflow.logger.info(
                f"Approval {approval_id} for step {node_id} timed out "
                f"after {timeout_seconds} seconds"
            )

            expiry = await workflow.execute_activity(
                update_approval_status,
                args=[approval_id, "EXPIRED", "system", "Timed out"],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if isinstance(expiry, dict) and workflow.patched(
                _PATCH_TIMED_OUT_APPROVAL_TAKES_KEPT_DECISION
            ):
                # The approval was decided before it timed out, but its signal
                # never arrived: the API kept that decision and sent it back.
                # Park the branch again, without a deadline, and hand the
                # decision to _process_approval_decisions like a signal.
                workflow.logger.info(
                    f"Approval {approval_id} timed out on a decision it never heard; "
                    "acting on the saved decision"
                )
                state.track_pending_approval(approval_id, step, p_token, timeout_seconds)
                self.wf._parallel_approval_decisions[approval_id] = expiry
                continue
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    f"Approval timed out after {timeout_seconds} seconds",
                    {"decision": "expired", "actor": "system", "comment": "Timed out"},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "error",
                    f"Approval '{step.get('name', node_id)}' timed out "
                    f"after {timeout_seconds} seconds",
                    {"decision": "expired", "approval_id": approval_id},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            if p_token:
                p_token.state = TokenState.FAILED
                p_token.result = {"outcome": OUTCOME_EXPIRED, "node_id": node_id}
            # Finalize trigger cache for trigger-limited approvals
            if runtime.get_trigger_limit(node_id) > 0:
                state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_EXPIRED
            next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_EXPIRED, p_token)
            for next_id, next_token in next_nodes:
                state.enqueue(next_id, next_token)
            if not next_nodes:
                await self._settle_unrouted_failure(
                    state, node_id, p_token, OUTCOME_EXPIRED, "Approval timed out"
                )

    # -------------------------------------------------------------------------
    # Maintenance-window waits
    # -------------------------------------------------------------------------

    def _window_waits_need_attention(self, state: GraphExecutionState) -> bool:
        """Whether a parked window wait has a signal to read or is due."""
        if not state.pending_window_waits:
            # A signal with no wait to act on is dropped by the next
            # _process_window_waits; it must not keep waking the park.
            return False
        return self._windows.has_signal() or self._windows.is_due(state.pending_window_waits)

    def _next_park_timeout(self, state: GraphExecutionState) -> timedelta | None:
        """Time until the park has something to do without a signal.

        The earliest of the next approval expiry and the next window start;
        None (an unbounded wait) when neither exists.
        """
        timeouts = [
            timeout
            for timeout in (
                self._next_approval_deadline_timeout(state),
                self._windows.next_wake(state.pending_window_waits),
            )
            if timeout is not None
        ]
        return min(timeouts) if timeouts else None

    async def _set_run_status_for_window(self, status: RunStatus) -> None:
        """Move the run into or out of WAITING_WINDOW, retrying until it is recorded.

        Unlike the other status updates, this one may not be lost: the status
        decides whether the run holds a concurrency slot, and a run must not
        do its work under the status of one that still waits.
        """
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            set_run_status_strict,
            args=[self.run_id, status.value],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=STRICT_RETRY,
        )
        await self.wf._dispatch_notifications_if_needed(self.run_id, result.notification)

    async def _reconcile_waiting_window_status(self, only_pending_windows: bool) -> None:
        """Keep the run status in sync with "all that is left is a window wait".

        ``WAITING_WINDOW`` only then: a run whose other branches still work,
        or that also waits for an approval, keeps the status that says so
        (and its concurrency slot). Not while the run is paused: the pause
        holds it, and its status is the pause's.
        """
        if only_pending_windows == self._waiting_window_reported:
            return
        if only_pending_windows:
            if self.wf._is_paused:
                return
            await self._set_run_status_for_window(RunStatus.WAITING_WINDOW)
            self._waiting_window_reported = True
            return
        self._waiting_window_reported = False
        if self._waiting_approval_reported:
            # An approval gate was reached meanwhile and reported its own status.
            return
        await self._set_run_status_for_window(RunStatus.RUNNING)

    async def _run_is_running_before_window_work(self) -> None:
        """Put the run back to RUNNING before a window wait is settled."""
        if self._waiting_window_reported:
            self._waiting_window_reported = False
            await self._set_run_status_for_window(RunStatus.RUNNING)

    async def _process_window_waits(self, state: GraphExecutionState) -> None:
        """Apply moved windows and "start now", and end the waits that are due."""
        wf = self.wf
        if not state.pending_window_waits:
            # Nothing to act on: a signal that raced the wait's end is dropped
            # (the API refused it, or records it for nobody).
            wf._window_moves = []
            wf._window_start_now = False
            return
        runtime = self.runtime
        await self._windows.apply_signals(state.pending_window_waits)
        finished = await self._windows.settle_due(
            state.pending_window_waits, self._run_is_running_before_window_work
        )
        for wait, outcome in finished:
            node_id = wait.step["step_id"]
            token = wait.token
            if token:
                token.state = (
                    TokenState.COMPLETED if _outcome_completes_token(outcome) else TokenState.FAILED
                )
                token.result = {"outcome": outcome, "node_id": node_id}
            # Finalize trigger cache (wait_window nodes are single-fire)
            if runtime.get_trigger_limit(node_id) > 0:
                state.trigger_outcomes[self._state_key(node_id, token)] = outcome
            next_nodes = runtime.get_next_nodes_with_tokens(node_id, outcome, token)
            if not next_nodes:
                # A missed or cancelled window with no failure edge: the run
                # fails here if it reaches no terminal.
                await self._settle_unrouted_failure(state, node_id, token, outcome)
            for next_id, next_token in next_nodes:
                state.enqueue(next_id, next_token)

    async def _reconcile_waiting_approval_status(self, only_pending_approvals: bool) -> None:
        """Keep the run status in sync with "blocked solely on an approval gate".

        Reports ``WAITING_APPROVAL`` when the run's only outstanding work is a
        pending approval branch, and ``RUNNING`` again once work resumes.
        Deduped via ``_waiting_approval_reported`` so each transition costs one
        history event even though the scheduling loop re-evaluates it every
        iteration. (WAITING_APPROVAL emits no notification of its own — the
        approval-requested event is dispatched at gate creation; the resume
        maps to RUN_RESUMED, matching the sequential approval path.)
        """
        if only_pending_approvals == self._waiting_approval_reported:
            return
        new_status = RunStatus.WAITING_APPROVAL if only_pending_approvals else RunStatus.RUNNING
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[self.run_id, new_status.value, None, None],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        self._waiting_approval_reported = only_pending_approvals
        await self.wf._dispatch_notifications_if_needed(self.run_id, result.notification)

    def _has_actionable_approval_decision(self, state: GraphExecutionState) -> bool:
        """Check whether a received approval decision matches a pending branch.

        Only decisions that _process_approval_decisions can actually consume
        may wake the approval park in run(): a stale decision (a duplicate
        submission, or one raced against gate cancellation) stays in the
        signal buffers, and waking on it would spin the scheduler loop
        forever without yielding to the Temporal event loop.
        """
        wf = self.wf
        decision = wf._approval_decision
        if decision is not None and decision.get("approval_id") in state.pending_approval_branches:
            return True
        return any(
            approval_id in state.pending_approval_branches
            for approval_id in wf._parallel_approval_decisions
        )

    async def _process_approval_decisions(self, state: GraphExecutionState) -> None:
        """Process pending approval decisions for parallel branches."""
        if not state.pending_approval_branches:
            return

        run_id = self.run_id
        runtime = self.runtime
        wf = self.wf

        matching_approval_id: str | None = None
        decision: dict[str, Any] | None = None

        # Check parallel approval decisions dict
        for approval_id in list(wf._parallel_approval_decisions.keys()):
            if approval_id in state.pending_approval_branches:
                matching_approval_id = approval_id
                decision = wf._parallel_approval_decisions.pop(approval_id)
                break

        # Single (non-parallel) blocking approval path
        if not decision and wf._approval_decision:
            approval_id = wf._approval_decision.get("approval_id")
            if approval_id and approval_id in state.pending_approval_branches:
                matching_approval_id = approval_id
                decision = wf._approval_decision
                wf._approval_decision = None
                wf._pending_approval_id = None

        if not decision or not matching_approval_id:
            return

        if matching_approval_id not in state.pending_approval_branches:
            return

        decision_type = decision.get("decision")
        actor = decision.get("actor")
        comment = decision.get("comment")
        pending_result = state.pop_pending_approval(matching_approval_id)
        if pending_result is None:
            return
        step, p_token, _timeout = pending_result
        node_id = step["step_id"]
        step_run_id = step["step_run_id"]

        workflow.logger.info(
            f"Processing parallel approval decision: {decision_type} for step {node_id}"
        )

        if decision_type == "choose":
            await self._apply_decision_choice(state, step, p_token, decision)
        elif decision_type == "approve":
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.SUCCESS.value,
                    None,
                    {"decision": "approved", "actor": actor, "comment": comment},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "log",
                    f"Approval approved by {actor or 'unknown'}",
                    {"decision": "approved", "actor": actor, "comment": comment},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            if p_token:
                p_token.state = TokenState.COMPLETED
                p_token.result = {"outcome": OUTCOME_APPROVED, "node_id": node_id}
            # Finalize trigger cache for trigger-limited approvals
            if runtime.get_trigger_limit(node_id) > 0:
                state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_APPROVED
            next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_APPROVED, p_token)
            for next_id, next_token in next_nodes:
                state.enqueue(next_id, next_token)
        else:
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    f"Rejected by {actor or 'unknown'}: {comment or 'No reason'}",
                    {"decision": "rejected", "actor": actor, "comment": comment},
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    node_id,
                    node_tags(step).get("phase"),
                    "error",
                    f"Approval rejected by {actor or 'unknown'}",
                    {"decision": "rejected", "actor": actor, "comment": comment},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            if p_token:
                p_token.state = TokenState.FAILED
                p_token.result = {"outcome": OUTCOME_REJECTED, "node_id": node_id}
            # Finalize trigger cache for trigger-limited approvals
            if runtime.get_trigger_limit(node_id) > 0:
                state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_REJECTED
            next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_REJECTED, p_token)
            for next_id, next_token in next_nodes:
                state.enqueue(next_id, next_token)
            if not next_nodes:
                await self._settle_unrouted_failure(
                    state,
                    node_id,
                    p_token,
                    OUTCOME_REJECTED,
                    f"Approval rejected: {comment or 'No reason given'}",
                )

    async def _apply_decision_choice(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        p_token: Token | None,
        decision: dict[str, Any],
    ) -> None:
        """Finish a decision node on a parallel branch with the option a person picked.

        Every option is a successful answer: the step succeeds and the token
        leaves on ``case:<option>``. An option the node does not offer (the
        API refuses those, so only a flow changed under a running request)
        fails the step and leaves on ``cancelled``.
        """
        runtime = self.runtime
        node_id = step["step_id"]
        step_run_id = step["step_run_id"]
        option = str(decision.get("option") or "")
        label = decision.get("option_label") or option
        actor = decision.get("actor")
        comment = decision.get("comment")
        node = runtime.get_node(node_id) or {}
        offered = option in decision_option_ids(node)
        step_result = decision_step_result(option, label, actor, comment)
        output = step_result["output"]
        outcome = case_outcome(option) if offered else OUTCOME_CANCELLED
        await workflow.execute_activity(
            update_step_status,
            args=[
                step_run_id,
                StepStatus.SUCCESS.value if offered else StepStatus.FAILED.value,
                None if offered else f"Option '{option}' is not offered by this decision",
                step_result,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await workflow.execute_activity(
            emit_run_event,
            args=[
                self.run_id,
                step_run_id,
                node_id,
                node_tags(step).get("phase"),
                "log" if offered else "error",
                f"Decision: '{label}' chosen by {actor or 'unknown'}",
                output,
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if p_token:
            p_token.state = TokenState.COMPLETED if offered else TokenState.FAILED
            p_token.result = {"outcome": outcome, "node_id": node_id}
        if runtime.get_trigger_limit(node_id) > 0:
            state.trigger_outcomes[self._state_key(node_id, p_token)] = outcome
        next_nodes = runtime.get_next_nodes_with_tokens(node_id, outcome, p_token)
        for next_id, next_token in next_nodes:
            state.enqueue(next_id, next_token)
        if not next_nodes:
            await self._settle_unrouted_failure(
                state,
                node_id,
                p_token,
                outcome,
                f"Option '{option}' is not offered by this decision",
            )

    async def _drain_parallel_completions(self, state: GraphExecutionState) -> None:
        """Process completed parallel activities."""
        if not state.pending_parallel:
            return

        async def wait_for_handle(
            key: str, handle: Any, step_data: dict, tok: Token | None
        ) -> tuple[str, Any, dict, Token | None, Exception | None]:
            try:
                res = await asyncio.shield(handle)
                return (key, res, step_data, tok, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return (key, None, step_data, tok, exc)

        tasks = [
            asyncio.create_task(wait_for_handle(k, h, s, t))
            for k, (h, s, t) in state.pending_parallel.items()
        ]

        if not tasks:
            return

        # Approval decisions and pause wake this wait through a condition task
        # instead of a fast poll: the old 0.5s timeout while an approval
        # branch was pending burned history events at ~10/s — the same
        # failure mode as the approval park in run(), just with a parallel
        # activity still in flight. A short timeout remains only when ready
        # nodes can actually be scheduled right now; when the parallelism
        # slots are full, only an activity completion can free one, and those
        # completions are already tasks in this wait.
        wake_task = asyncio.create_task(
            workflow.wait_condition(
                lambda: (
                    self._has_actionable_approval_decision(state)
                    or self.wf._is_paused
                    or self._window_waits_need_attention(state)
                )
            )
        )
        can_schedule_now = state.has_ready_nodes() and state.activity_count() < (
            self.runtime.max_parallelism or DEFAULT_MAX_PARALLELISM
        )
        timeout_secs = 0.5 if can_schedule_now else 30.0
        # A window wait on another branch: its window can open before any of
        # these activities ends, and must not wait for one of them.
        window_wake = self._windows.next_wake(state.pending_window_waits)
        if window_wake is not None:
            timeout_secs = min(timeout_secs, window_wake.total_seconds())
        done, pending_tasks = await workflow.wait(
            cast("list[Any]", [*tasks, wake_task]),
            return_when=asyncio.FIRST_COMPLETED,
            timeout=timeout_secs,
        )

        for task in pending_tasks:
            task.cancel()

        for task in done:
            if task is wake_task:
                continue
            try:
                exec_key, result, step, p_token, error = task.result()
            except asyncio.CancelledError:
                workflow.logger.warning("Task was cancelled, skipping")
                continue
            except Exception as task_exc:
                workflow.logger.error(f"Failed to get task result: {task_exc}")
                continue

            state.pop_parallel_activity(exec_key)

            node_id = step["step_id"]

            workflow.logger.info(
                f"Processing parallel completion for {node_id} (exec_key={exec_key})"
            )

            if error:
                await self._handle_parallel_error(state, step, p_token, error)
            elif result and result.success:
                await self._handle_parallel_success(state, step, p_token, result)
            elif result:
                await self._handle_parallel_failure(state, step, p_token, result)

    async def _handle_parallel_error(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        p_token: Token | None,
        error: Exception,
    ) -> None:
        """Handle parallel activity that raised an exception."""
        run_id = self.run_id
        runtime = self.runtime
        node_id = step["step_id"]
        node_name = step["name"]
        step_run_id = step["step_run_id"]

        error_text = _activity_error_text(error)
        workflow.logger.error(f"Parallel activity {node_id} failed: {error_text}")
        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.FAILED.value, error_text, None],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                node_id,
                node_tags(step).get("phase"),
                "error",
                f"Step '{node_name}' failed: {error_text}",
                {"error": error_text},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        if p_token:
            p_token.state = TokenState.FAILED
            p_token.result = {"outcome": OUTCOME_FAILURE, "node_id": node_id}

        # Cache trigger outcome for trigger-limited nodes
        if runtime.get_trigger_limit(node_id) > 0:
            state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_FAILURE

        next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_FAILURE, p_token)
        for next_id, next_token in next_nodes:
            state.enqueue(next_id, next_token)
        if not next_nodes and not await self._note_parallel_iteration_failure(
            state, node_id, p_token, error_text
        ):
            self._note_unrouted_failure(state, node_id, OUTCOME_FAILURE)

    async def _handle_parallel_success(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        p_token: Token | None,
        result: StepOutput,
    ) -> None:
        """Handle successful parallel activity completion."""
        run_id = self.run_id
        runtime = self.runtime
        node_id = step["step_id"]
        node_name = step["name"]
        step_run_id = step["step_run_id"]

        # Check if this is a background monitor that just started
        # Background monitors return success=True with background_monitor flag
        # They should NOT be marked as completed - they're still running
        is_background_monitor = result.metrics and result.metrics.get("background_monitor")

        if is_background_monitor:
            # Don't mark as completed - the monitor is still running in the background
            # It will be stopped by the run termination or join node
            workflow.logger.info(f"Background monitor {node_id} started, will run until terminated")
            # Route token immediately - don't wait for monitor to finish
            if p_token:
                p_token.state = TokenState.COMPLETED
                p_token.result = {"outcome": OUTCOME_SUCCESS, "node_id": node_id}

            next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_SUCCESS, p_token)
            for next_id, next_token in next_nodes:
                state.enqueue(next_id, next_token)
            return

        # Regular parallel step completion
        await workflow.execute_activity(
            update_step_status,
            args=[
                step_run_id,
                StepStatus.SUCCESS.value,
                None,
                {"summary": result.summary, "metrics": result.metrics, "output": result.output},
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                node_id,
                node_tags(step).get("phase"),
                "log",
                f"Step '{node_name}' completed: {result.summary}",
                result.metrics,
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        if p_token:
            p_token.state = TokenState.COMPLETED
            p_token.result = {"outcome": OUTCOME_SUCCESS, "node_id": node_id}

        # Cache trigger outcome for trigger-limited nodes
        if runtime.get_trigger_limit(node_id) > 0:
            state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_SUCCESS

        next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_SUCCESS, p_token)
        for next_id, next_token in next_nodes:
            state.enqueue(next_id, next_token)

    async def _handle_parallel_failure(
        self,
        state: GraphExecutionState,
        step: dict[str, Any],
        p_token: Token | None,
        result: StepOutput,
    ) -> None:
        """Handle failed parallel activity (result.success=False)."""
        run_id = self.run_id
        runtime = self.runtime
        node_id = step["step_id"]
        node_name = step["name"]
        step_run_id = step["step_run_id"]

        await workflow.execute_activity(
            update_step_status,
            args=[
                step_run_id,
                StepStatus.FAILED.value,
                result.error,
                {"summary": result.summary, "metrics": result.metrics, "output": result.output},
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                node_id,
                node_tags(step).get("phase"),
                "error",
                f"Step '{node_name}' failed: {result.error}",
                {"error": result.error},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        if p_token:
            p_token.state = TokenState.FAILED
            p_token.result = {"outcome": OUTCOME_FAILURE, "node_id": node_id}

        # Cache trigger outcome for trigger-limited nodes
        if runtime.get_trigger_limit(node_id) > 0:
            state.trigger_outcomes[self._state_key(node_id, p_token)] = OUTCOME_FAILURE

        next_nodes = runtime.get_next_nodes_with_tokens(node_id, OUTCOME_FAILURE, p_token)
        for next_id, next_token in next_nodes:
            state.enqueue(next_id, next_token)
        if not next_nodes and not await self._note_parallel_iteration_failure(
            state, node_id, p_token, result.error
        ):
            self._note_unrouted_failure(state, node_id, OUTCOME_FAILURE)
