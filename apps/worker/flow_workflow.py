# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow execution workflow for Temporal.

This workflow executes a FlowDefinition by:
1. Iterating through steps in order
2. Executing each step's handler
3. Supporting background steps that run concurrently with subsequent steps
4. Tracking status and events
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from packages.core.enums import ApprovalStatus, EventKind, RunStatus, StepStatus
    from packages.core.step_tags import node_tags
    from packages.core.targeting import StepTargetsResolvedByNode

    from .flow_activities import (
        APPROVAL_CREATE_MAX_ATTEMPTS,
        MONITOR_PAUSE_MAX_ATTEMPTS,
        ApprovalInput,
        ApprovalOutput,
        AssignSharedWorkerInput,
        DispatchNotificationInput,
        DispatchNotificationOutput,
        NotificationDestinationInfo,
        UpdateRunStatusOutput,
        approval_prompt_defaults,
        assign_run_shared_worker,
        build_approval_meta_json,
        cleanup_shared_workspace,
        create_approval_request,
        dispatch_notification,
        emit_run_event,
        external_approval_setting,
        pause_run_monitors,
        record_notification_event,
        resume_run_monitors,
        stop_run_monitors,
        update_approval_status,
        update_run_status,
        update_step_status,
    )
    from .flow_graph_runtime import (
        OUTCOME_CANCELLED,
        OUTCOME_EXPIRED,
        OUTCOME_REJECTED,
        GraphRuntime,
        case_outcome,
        decision_step_result,
    )
    from .graph_engine.engine import (
        _PATCH_TIMED_OUT_APPROVAL_TAKES_KEPT_DECISION,
        GraphExecutionEngine,
        raise_if_run_cancelled,
        swallows_run_cancel,
    )
    from .graph_engine.state import GraphExecutionState

logger = logging.getLogger(__name__)

# Workflow patch: a blocking approval or decision takes over a decision that
# arrived while its request was being created (the signal handler buffered it
# with the parallel decisions). Before the patch such a step waited until its
# timeout; a run that did so replays, and carries on, as it recorded.
_PATCH_BLOCKING_APPROVAL_TAKES_EARLY_DECISION = "blocking-approval-takes-early-decision"

# Workflow patch: a blocking approval rejected while its Rejected output is
# wired puts the run back to RUNNING and follows that output, as an approval
# does with Approved. Before the patch the rejection marked the run FAILED (a
# "Run failed" event and the failure notification) and still followed the
# output; a run rejected that way replays, and carries on, as it recorded.
# With nothing wired the rejection fails the run either way.
_PATCH_WIRED_REJECTION_KEEPS_RUN_GOING = "wired-rejection-keeps-run-going"

# Workflow patch: a rejection with nothing wired to Rejected names its outcome.
# Before it the engine read the outcome from the error text, which holds the
# approver's comment, so a comment saying "timed out" was routed as Expired and
# a failed run went on down a wired Expired output; such a run replays as it ran.
_PATCH_REJECTION_NAMES_ITS_OUTCOME = "rejection-names-its-outcome"

# Workflow patch: the same for a blocking approval that times out while its
# Expired output is wired: the run goes back to RUNNING and follows that
# output instead of being marked FAILED on the way. A run that timed out that
# way before the patch replays, and carries on, as it recorded. With nothing
# wired the timeout fails the run either way.
_PATCH_WIRED_EXPIRY_KEEPS_RUN_GOING = "wired-expiry-keeps-run-going"

# Workflow patch: a Pause step records its pause_wait event before it marks the
# run PAUSED, so a resume that comes at once finds it (see _execute_pause_step).
# A run that paused before the patch replays the old order.
_PATCH_PAUSE_EVENT_BEFORE_PAUSED_STATUS = "pause-event-before-paused-status"

# Workflow patch: a Pause step that times out while the run goes on (its
# Failure output is wired, or other branches still have work) puts the run back
# to RUNNING. Before the patch the timeout marked the run FAILED (a "Run
# failed" event, the failure notification, and an error left on a run that then
# succeeded); a run that timed out that way replays, and carries on, as it
# recorded. When nothing is left to run the timeout fails the run either way.
_PATCH_TIMED_OUT_PAUSE_KEEPS_RUN_GOING = "timed-out-pause-keeps-run-going"


@dataclass
class FlowInput:
    """Input for flow execution workflow."""

    # Required fields (no defaults)
    run_id: str
    flow_name: str
    # Target devices grouped by role: role_name -> list of devices
    target_devices_by_role: dict[str, list[dict[str, Any]]]
    # Run parameters
    params: dict[str, Any]
    # Graph definition (required - v1 linear steps removed)
    graph: dict[str, Any]

    # Optional fields (with defaults)
    flow_id: str = ""
    # The flow's version (the run's flow_version), for notification messages.
    # None in workflow histories started before the API sent it.
    flow_version: int | None = None
    run_name: str = ""  # User-facing run name for templating
    # Organization the run belongs to. Scopes worker-side template resolution
    # (per-org variables, org-confined secret paths). Empty only in workflow
    # histories started before multi-tenancy, which belong to the default org.
    org_id: str = ""
    org_slug: str = ""
    # Designated shared org at run creation (empty = none): its secret
    # namespace is additionally readable during template resolution.
    shared_org_slug: str = ""
    # Flow-level worker-placement default and explicit worker (see ExecutionAffinity)
    execution_affinity: str = "distributed"
    execution_worker: str = ""
    # Optional flow-level default for step execution timeouts
    step_timeout_seconds: int | None = None
    # Resolved inputs for templating
    resolved_inputs: dict[str, Any] | None = None
    # Inputs a webhook or a parent flow sent: data, never rendered as templates
    # (see apps/api/services/run_input_templates.py)
    literal_input_keys: list[str] = field(default_factory=list)
    # Resolved targets by node_id
    step_targets_resolved: StepTargetsResolvedByNode | None = None
    # Flow-level network policy (definition_json["network_policy"], absent when
    # inert). Steps intersect it with their own egress params at dispatch.
    network_policy: dict[str, Any] | None = None
    # Step mode: the run pauses before each step node, and a resume runs one
    # step. Set only for hand-started runs by a caller with ``run:debug``.
    step_mode: bool = False

    def __post_init__(self):
        if self.resolved_inputs is None:
            self.resolved_inputs = {}
        if self.step_targets_resolved is None:
            self.step_targets_resolved = {}


@workflow.defn
class FlowExecutionWorkflow:
    """Temporal workflow for executing a flow definition.

    This workflow:
    1. Iterates steps in sequence order
    2. Executes each step via handler
    3. Supports pause/resume via signals
    4. Supports approval steps with wait_condition + signal
    """

    def __init__(self) -> None:
        """Initialize workflow state."""
        self._is_paused = False
        self._monitors_paused = False  # Track if we paused monitors during wait states
        self._pause_monitors_on_pause = False  # Whether to pause monitors when workflow pauses
        self._pending_monitor_pause = False  # Flag: monitors need to be paused ASAP
        # Approval state (for non-parallel blocking approvals)
        self._pending_approval_id: str | None = None
        self._approval_decision: dict[str, Any] | None = None
        # Parallel approval decisions: approval_id -> decision payload
        # Stores decisions for parallel branches where we don't know which are pending
        self._parallel_approval_decisions: dict[str, dict[str, Any]] = {}
        # Run-scoped variables (set by set_vars nodes). Authoritative in-memory
        # copy for deterministic replay; also persisted for the UI.
        self._run_vars: dict[str, Any] = {}
        # Maintenance-window waits (wait_window nodes): moved windows and
        # "start now" arrive as signals; the engine reads them between passes
        # (see apps/worker/wait_window_step.py).
        self._window_moves: list[dict[str, Any]] = []
        self._window_start_now = False
        # Step mode (FlowInput.step_mode): on until the step_mode_off signal.
        # The run pauses before each step node; a resume of such a pause lets
        # exactly one step start (_step_budget) before the next pause.
        self._step_mode = False
        # Set by step_mode_off for good, so a signal that arrives before
        # run() starts is not undone by run() reading the input.
        self._step_mode_turned_off = False
        self._step_mode_paused = False
        self._step_budget = 0

    @workflow.signal
    async def pause(self, payload: dict[str, Any] | None = None) -> None:
        """Signal to pause the workflow before the next step.

        payload (optional):
        - pause_monitors: bool - whether to pause monitors too (default: False)
        """
        pause_monitors = False
        if payload:
            pause_monitors = payload.get("pause_monitors", False)
        workflow.logger.info(f"Received pause signal (pause_monitors={pause_monitors})")

        was_already_paused = self._is_paused
        self._is_paused = True
        self._pause_monitors_on_pause = pause_monitors

        # If already paused and requesting monitor pause, set pending flag
        # The wait loop will pick this up
        if was_already_paused and pause_monitors and not self._monitors_paused:
            self._pending_monitor_pause = True

    @workflow.signal
    async def resume(self) -> None:
        """Signal to resume a paused workflow.

        In step mode, resuming a pause that step mode made lets one step
        start; the run pauses again before the step after it.
        """
        workflow.logger.info("Received resume signal")
        self._is_paused = False
        if self._step_mode_paused:
            self._step_mode_paused = False
            self._step_budget = 1
        # Note: Monitor resume will happen in _wait_if_paused when it exits

    @workflow.signal
    async def step_mode_off(self) -> None:
        """Signal to turn step mode off: later steps run without pausing.

        A pause step mode already made stays until the resume signal.
        """
        workflow.logger.info("Received step_mode_off signal")
        self._step_mode = False
        self._step_mode_turned_off = True

    def _step_mode_holds(self) -> bool:
        """Whether step mode pauses the run before the step about to start.

        Consumes the one step a resume allowed, so the caller must start the
        step when this returns False.
        """
        if not self._step_mode:
            return False
        if self._step_budget > 0:
            self._step_budget -= 1
            return False
        return True

    @workflow.signal
    async def window_update(self, payload: dict[str, Any]) -> None:
        """Signal a moved maintenance window for the run's pending waits.

        payload: ``{"input": <run input name or None>, "window": {...}}``, the
        window as ``core.time_window`` stores it (UTC instants). The API has
        recorded it on the waiting step runs before it signals, so this only
        tells the workflow sooner what settling the wait would tell it.
        """
        workflow.logger.info(f"Received window_update signal: {payload}")
        self._window_moves.append(dict(payload))

    @workflow.signal
    async def window_start_now(self) -> None:
        """Signal the run's pending window waits to stop waiting and carry on."""
        workflow.logger.info("Received window_start_now signal")
        self._window_start_now = True

    @workflow.signal
    async def approval_decision(self, payload: dict[str, Any]) -> None:
        """Signal with approval decision from API.

        payload should contain:
        - approval_id: str
        - decision: "approve" | "reject"
        - actor: str | None
        - comment: str | None
        """
        approval_id = payload.get("approval_id")
        workflow.logger.info(f"Received approval_decision signal: {payload}")

        # For non-parallel (blocking) approvals, check if this matches the pending one
        if self._pending_approval_id and approval_id == self._pending_approval_id:
            self._approval_decision = payload
        elif approval_id:
            # Store for parallel approvals - the run loop will pick it up
            # if it matches a pending parallel approval branch
            self._parallel_approval_decisions[approval_id] = payload
            workflow.logger.info(
                f"Stored parallel approval decision for {approval_id}, "
                f"pending non-parallel: {self._pending_approval_id}"
            )
        else:
            workflow.logger.warning(f"Ignoring approval decision with no approval_id: {payload}")

    async def _wait_if_paused(self, run_id: str | None = None) -> None:
        """Wait if the workflow is paused until resumed.

        Args:
            run_id: Run ID (needed if pause_monitors is enabled)
        """
        if self._is_paused:
            workflow.logger.info("Workflow is paused, waiting for resume signal...")

            # Pause monitors if requested and run_id provided
            if self._pause_monitors_on_pause and run_id and not self._monitors_paused:
                await workflow.execute_activity(
                    pause_run_monitors,
                    args=[run_id],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
                )
                self._monitors_paused = True
                self._pending_monitor_pause = False
                workflow.logger.info("Monitors paused during workflow pause")

            # Wait for resume OR for pending monitor pause request
            # Using a loop so we can handle monitor pause requests while paused
            while self._is_paused:
                # Check if we need to pause monitors (requested after initial pause)
                if self._pending_monitor_pause and run_id and not self._monitors_paused:
                    await workflow.execute_activity(
                        pause_run_monitors,
                        args=[run_id],
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
                    )
                    self._monitors_paused = True
                    self._pending_monitor_pause = False
                    workflow.logger.info("Monitors paused (requested while already paused)")

                # Wait for either: resume OR pending monitor pause request
                await workflow.wait_condition(
                    lambda: not self._is_paused or self._pending_monitor_pause
                )

            workflow.logger.info("Workflow resumed")

            # Resume monitors if we paused them
            if self._monitors_paused and run_id:
                await workflow.execute_activity(
                    resume_run_monitors,
                    args=[run_id],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
                )
                self._monitors_paused = False
                self._pause_monitors_on_pause = False
                workflow.logger.info("Monitors resumed after workflow resume")

    async def _stop_monitors(self, run_id: str) -> None:
        """Stop all monitors for a run. Called at workflow end."""
        try:
            await workflow.execute_activity(
                stop_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception as e:
            if swallows_run_cancel(e):
                raise
            workflow.logger.warning(f"Failed to stop monitors: {e}")

    async def _dispatch_notifications_if_needed(
        self,
        run_id: str,
        notification_info: dict[str, Any] | None,
    ) -> None:
        """Dispatch notifications if the API returned notification info.

        This is called after run status updates to handle flow-level
        subscription notifications via the worker.

        Args:
            run_id: The run ID
            notification_info: Notification info from API response, containing:
                - event: The notification event type
                - destinations: List of destination info dicts
                - run_context: Run context for message formatting
        """
        if not notification_info:
            return

        event: str = notification_info.get("event", "")
        destinations = notification_info.get("destinations", [])
        run_context = notification_info.get("run_context")
        notification_templates = notification_info.get("notification_templates")
        default_notification_templates = notification_info.get("default_notification_templates")

        if not destinations:
            workflow.logger.debug(
                f"No destinations for notification event {event}, run_id={run_id}"
            )
            return

        workflow.logger.info(
            f"Dispatching notification: run_id={run_id}, event={event}, destinations={len(destinations)}"
        )

        try:
            # Build destination info list with validation
            required_keys = {"id", "name", "type", "config_json"}
            dest_infos = []
            for d in destinations:
                missing = required_keys - d.keys()
                if missing:
                    workflow.logger.warning(
                        f"Skipping destination with missing keys: run_id={run_id}, missing={missing}, dest={d}"
                    )
                    continue
                dest_infos.append(
                    NotificationDestinationInfo(
                        id=d["id"],
                        name=d["name"],
                        type=d["type"],
                        config_json=d["config_json"],
                    )
                )

            if not dest_infos:
                workflow.logger.warning(f"No valid destinations after validation: run_id={run_id}")
                return

            # Dispatch notifications
            dispatch_input = DispatchNotificationInput(
                run_id=run_id,
                event=event,
                destinations=dest_infos,
                run_context=run_context,
                notification_templates=notification_templates,
                default_notification_templates=default_notification_templates,
                org_id=getattr(self, "_org_id", ""),
                org_slug=getattr(self, "_org_slug", ""),
                shared_org_slug=getattr(self, "_shared_org_slug", ""),
            )

            result: DispatchNotificationOutput = await workflow.execute_activity(
                dispatch_notification,
                args=[dispatch_input],
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Record notification event in run timeline
            dest_names = [d.name for d in dest_infos]
            await workflow.execute_activity(
                record_notification_event,
                args=[run_id, event, dest_names, result.sent, result.failed, result.failures],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            workflow.logger.info(
                f"Notification dispatch complete: run_id={run_id}, event={event}, "
                f"sent={result.sent}, failed={result.failed}"
            )
        except Exception as e:
            if swallows_run_cancel(e):
                raise
            workflow.logger.warning(f"Notification dispatch failed: run_id={run_id}, error={e}")

    async def _wait_for_activity(
        self,
        key: str,
        handle: Any,
        step_data: dict,
        tok: Any,
    ) -> tuple[str, Any, dict, Any, Exception | None]:
        """Wait for an activity handle and return result with context.

        Uses shield() to protect the activity from cancellation.
        """
        try:
            result = await asyncio.shield(handle)
            return (key, result, step_data, tok, None)
        except asyncio.CancelledError:
            # Wrapper cancelled but activity still running - re-raise
            raise
        except Exception as exc:
            return (key, None, step_data, tok, exc)

    def _approval_input(
        self,
        flow_input: FlowInput,
        step: dict[str, Any],
        step_params: dict[str, Any],
        title: str,
        message: str | None,
        timeout_seconds: int | None,
        token: Any,
    ) -> ApprovalInput:
        """The approval request, with the context its title/message templates render in."""
        frames = getattr(token, "loop_frames", None) or []
        return ApprovalInput(
            run_id=flow_input.run_id,
            step_run_id=step["step_run_id"],
            step_id=step["step_id"],
            title=title,
            message=message,
            timeout_seconds=timeout_seconds,
            meta_json=build_approval_meta_json(
                step["name"], node_tags(step).get("phase"), step_params, step.get("options")
            ),
            resolved_inputs=flow_input.resolved_inputs,
            run_vars=dict(self._run_vars),
            loop_frames=[{"loop_id": f.loop_id, "index": f.index, "item": f.item} for f in frames]
            or None,
            targets=flow_input.target_devices_by_role,
            flow_name=flow_input.flow_name,
            run_name=flow_input.run_name,
            org_id=flow_input.org_id or "",
            org_slug=flow_input.org_slug or "",
            kind="decision" if step.get("options") else "approval",
            external_provider=(external_approval_setting(step) or {}).get("provider"),
        )

    async def _execute_approval_step(
        self,
        step: dict[str, Any],
        flow_input: FlowInput,
        start_watch: Callable[[str, int | None], Any] | None = None,
        rejected_wired: bool = False,
        expired_wired: bool = False,
    ) -> dict[str, Any]:
        """Execute an approval step (control.approval handler).

        This method:
        1. Creates the approval request via API
        2. Updates run status to WAITING_APPROVAL
        3. Emits event "Run is pending approval"
        4. Waits for approval_decision signal (or timeout)
        5. Returns result based on decision

        ``start_watch(approval_id, timeout_seconds)`` starts the
        ``flow.approval_watch`` step when an external system decides the
        approval (the engine passes it); the watch is cancelled as soon as the
        wait ends, however it ends.

        ``rejected_wired`` / ``expired_wired`` say the step's Rejected /
        Expired output leads somewhere: a rejection / timeout then puts the run
        back to RUNNING for the engine to follow it, instead of failing the run.

        Returns:
            dict with success, error, and optional failed_at_step_id
        """
        run_id = flow_input.run_id
        step_id = step["step_id"]
        step_run_id = step["step_run_id"]
        step_name = step["name"]
        tags = node_tags(step)

        # Get approval params from step config/params
        # Note: For approval steps, only use timeout_seconds from params (explicitly configured)
        # NOT from the step's general timeout_seconds field
        step_params = {**step.get("config", {}), **step.get("params", {})}
        default_title, default_message = approval_prompt_defaults(step)
        title = step_params.get("title", default_title)
        message = step_params.get("message", default_message)
        timeout_seconds = step_params.get("timeout_seconds")  # Can be None = no timeout

        workflow.logger.info(
            f"Executing approval step: {step_id}, title={title}, timeout={timeout_seconds}s"
        )

        # Emit step start event
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "stage_change",
                f"Step '{step_name}' started (waiting for approval)",
                {"handler": step["handler"], "kind": tags.get("kind")},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Update step status to RUNNING
        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Create approval request in API
        approval_input = self._approval_input(
            flow_input, step, step_params, title, message, timeout_seconds, None
        )

        approval_output: ApprovalOutput = await workflow.execute_activity(
            create_approval_request,
            approval_input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=APPROVAL_CREATE_MAX_ATTEMPTS),
        )
        # The text the request was created with (templates rendered).
        title = approval_output.title or title
        message = approval_output.message if approval_output.title else message

        # Store approval ID for signal matching
        self._pending_approval_id = approval_output.approval_id
        self._approval_decision = None
        # A decision can arrive while the request is being created, before the
        # ID above is set: the signal handler then buffers it with the
        # parallel decisions, where this wait never looks. Take it over, so
        # the step does not wait for a decision already made.
        if approval_output.approval_id in self._parallel_approval_decisions and workflow.patched(
            _PATCH_BLOCKING_APPROVAL_TAKES_EARLY_DECISION
        ):
            self._approval_decision = self._parallel_approval_decisions.pop(
                approval_output.approval_id
            )

        workflow.logger.info(f"Created approval request: {approval_output.approval_id}")

        # Update run status to WAITING_APPROVAL
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.WAITING_APPROVAL.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._dispatch_notifications_if_needed(run_id, result.notification)

        # Emit event: Run is pending approval
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "log",
                f"Run is pending approval: {title}",
                {"approval_id": approval_output.approval_id, "title": title, "message": message},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Pause monitors if configured (default: False for approval steps)
        pause_monitors = step_params.get("pause_monitors", False)
        if pause_monitors:
            await workflow.execute_activity(
                pause_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
            )
            self._monitors_paused = True
            workflow.logger.info("Monitors paused during approval wait")

        raise_if_run_cancelled()
        # Wait for approval decision signal (with optional timeout)
        wait_timeout = timedelta(seconds=timeout_seconds) if timeout_seconds else timedelta(days=7)

        watch = start_watch(approval_output.approval_id, timeout_seconds) if start_watch else None
        try:
            await workflow.wait_condition(
                lambda: self._approval_decision is not None,
                timeout=wait_timeout,
            )
        except TimeoutError:
            # Timeout - mark as expired
            actual_timeout = timeout_seconds or "7 days"
            workflow.logger.warning(f"Approval step {step_id} timed out after {actual_timeout}")

            # Update approval status to EXPIRED
            expiry = await workflow.execute_activity(
                update_approval_status,
                args=[
                    approval_output.approval_id,
                    ApprovalStatus.EXPIRED.value,
                    "system",
                    "Timed out",
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # The approval was decided before it timed out, but its signal never
            # arrived: the API kept that decision and sent it back. Act on it
            # instead of failing the step.
            if isinstance(expiry, dict) and workflow.patched(
                _PATCH_TIMED_OUT_APPROVAL_TAKES_KEPT_DECISION
            ):
                workflow.logger.info(
                    f"Approval step {step_id} timed out on a decision it never heard; "
                    "acting on the saved decision"
                )
                self._approval_decision = expiry
            else:
                # Mark step FAILED
                await workflow.execute_activity(
                    update_step_status,
                    args=[step_run_id, StepStatus.FAILED.value, "Approval timed out", None],
                    start_to_close_timeout=timedelta(seconds=20),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

                # Emit timeout event
                await workflow.execute_activity(
                    emit_run_event,
                    args=[
                        run_id,
                        step_run_id,
                        step_id,
                        tags.get("phase"),
                        "error",
                        f"Approval '{title}' timed out after {actual_timeout}",
                        {"approval_id": approval_output.approval_id},
                        None,
                        None,
                    ],
                    start_to_close_timeout=timedelta(seconds=20),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

                if expired_wired and workflow.patched(_PATCH_WIRED_EXPIRY_KEEPS_RUN_GOING):
                    # The engine follows the Expired output: the run goes on.
                    await self._resume_run_after_wait(run_id, "timeout")
                    # The outcome is named, not read from the error text.
                    return {
                        "success": False,
                        "error": "Approval timed out",
                        "outcome": OUTCOME_EXPIRED,
                    }

                # Nothing wired to Expired: the run stops here, failed.
                result: UpdateRunStatusOutput = await workflow.execute_activity(
                    update_run_status,
                    args=[run_id, RunStatus.FAILED.value, "Approval timed out", step_id],
                    start_to_close_timeout=timedelta(seconds=20),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                await self._dispatch_notifications_if_needed(run_id, result.notification)

                # Clear approval state (monitors stay stopped - run is failing)
                self._pending_approval_id = None
                self._approval_decision = None
                self._monitors_paused = False

                return {
                    "success": False,
                    "failed_at_step_id": step_id,
                    "error": "Approval timed out",
                }

        finally:
            # The approval is settled (decided, or timed out): stop checking.
            if watch is not None and not watch.done():
                watch.cancel()

        # Decision received - process it
        decision = self._approval_decision
        if decision is None:
            # Mark step as failed
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    None,
                    {"error": "Approval decision not set"},
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Emit error event for the step
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    EventKind.ERROR.value,
                    f"Approval decision not set for step {step_id}",
                    step_id,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Mark run as failed
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await self._dispatch_notifications_if_needed(run_id, result.notification)

            # Clear approval state and resume monitors
            self._pending_approval_id = None
            self._approval_decision = None
            self._monitors_paused = False

            return {
                "success": False,
                "failed_at_step_id": step_id,
                "error": "Approval decision not set",
            }
        decision_type = decision.get("decision")
        actor = decision.get("actor")
        comment = decision.get("comment")

        workflow.logger.info(f"Approval decision received: {decision_type} by {actor}")

        if decision_type == "choose":
            return await self._finish_decision_choice(step, flow_input, title, decision)

        if decision_type == "approve":
            # Mark step SUCCESS
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.SUCCESS.value,
                    None,
                    {"decision": "approved", "actor": actor, "comment": comment},
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Emit approved event
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    step_id,
                    tags.get("phase"),
                    "log",
                    f"Approval '{title}' approved by {actor or 'unknown'}",
                    {"decision": "approved", "actor": actor, "comment": comment},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Back to RUNNING, monitors resumed, approval state cleared.
            await self._resume_run_after_wait(run_id, "approval")
            return {"success": True}

        else:  # reject
            # Mark step FAILED
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    f"Rejected by {actor or 'unknown'}: {comment or 'No reason given'}",
                    {"decision": "rejected", "actor": actor, "comment": comment},
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Emit rejected event
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    step_id,
                    tags.get("phase"),
                    "error",
                    f"Approval '{title}' rejected by {actor or 'unknown'}",
                    {"decision": "rejected", "actor": actor, "comment": comment},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            rejected_error = f"Approval rejected: {comment or 'No reason given'}"
            if rejected_wired and workflow.patched(_PATCH_WIRED_REJECTION_KEEPS_RUN_GOING):
                # The engine follows the Rejected output: the run goes on.
                await self._resume_run_after_wait(run_id, "rejection")
                # Named, not read from the error text: a comment that says
                # "timed out" must not send the run down the Expired output.
                return {"success": False, "error": rejected_error, "outcome": OUTCOME_REJECTED}

            # Nothing wired to Rejected: the run stops here, failed.
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value, rejected_error, step_id],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await self._dispatch_notifications_if_needed(run_id, result.notification)

            # Clear approval state (monitors stay stopped - run is failing)
            self._pending_approval_id = None
            self._approval_decision = None
            self._monitors_paused = False

            failed: dict[str, Any] = {
                "success": False,
                "failed_at_step_id": step_id,
                "error": rejected_error,
            }
            if workflow.patched(_PATCH_REJECTION_NAMES_ITS_OUTCOME):
                # Named, so a comment that says "timed out" does not send the
                # failed run down a wired Expired output.
                failed["outcome"] = OUTCOME_REJECTED
            return failed

    async def _resume_run_after_wait(self, run_id: str, reason: str) -> None:
        """Put the run back to RUNNING after a blocking wait it goes on from.

        For an approval's decision, and for a rejection or timeout (of an
        approval or a Pause) the run goes on from: the step failed, but the
        run did not. Monitors the step paused resume and the approval state
        clears.
        """
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._dispatch_notifications_if_needed(run_id, result.notification)
        if self._monitors_paused:
            await workflow.execute_activity(
                resume_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
            )
            self._monitors_paused = False
            workflow.logger.info(f"Monitors resumed after {reason}")
        self._pending_approval_id = None
        self._approval_decision = None

    async def _finish_decision_choice(
        self,
        step: dict[str, Any],
        flow_input: FlowInput,
        title: str,
        decision: dict[str, Any],
    ) -> dict[str, Any]:
        """Finish a blocking decision node with the option a person picked.

        Every offered option is a successful answer: the step succeeds, the run
        goes back to RUNNING and the result names the ``case:<option>`` outcome
        to follow. An option the node does not offer (only a flow changed under
        a running request; the API refuses others) fails the step and follows
        ``cancelled``.
        """
        run_id = flow_input.run_id
        step_id = step["step_id"]
        step_run_id = step["step_run_id"]
        option = str(decision.get("option") or "")
        label = decision.get("option_label") or option
        actor = decision.get("actor")
        comment = decision.get("comment")
        offered_ids = [
            str(o["id"]) for o in step.get("options") or [] if isinstance(o, dict) and o.get("id")
        ]
        offered = option in offered_ids
        step_result = decision_step_result(option, label, actor, comment)
        output = step_result["output"]
        await workflow.execute_activity(
            update_step_status,
            args=[
                step_run_id,
                StepStatus.SUCCESS.value if offered else StepStatus.FAILED.value,
                None if offered else f"Option '{option}' is not offered by this decision",
                step_result,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                node_tags(step).get("phase"),
                "log" if offered else "error",
                f"Decision '{title}': '{label}' chosen by {actor or 'unknown'}",
                output,
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._dispatch_notifications_if_needed(run_id, result.notification)

        if self._monitors_paused:
            await workflow.execute_activity(
                resume_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
            )
            self._monitors_paused = False

        self._pending_approval_id = None
        self._approval_decision = None
        return {
            "success": offered,
            "outcome": case_outcome(option) if offered else OUTCOME_CANCELLED,
        }

    async def _execute_pause_step(
        self,
        step: dict[str, Any],
        flow_input: FlowInput,
        run_goes_on: bool = False,
    ) -> dict[str, Any]:
        """Execute a pause step (control.pause handler).

        This method:
        1. Marks the step RUNNING and pauses the run (same flag as the pause signal)
        2. Updates run status to PAUSED
        3. Waits for the resume signal (or optional timeout)
        4. Completes the step SUCCESS on resume, FAILED on timeout

        ``run_goes_on`` says the run has somewhere to go after a timeout (the
        step's Failure output is wired, or other branches still have work): the
        timeout then puts the run back to RUNNING instead of failing it.

        Returns:
            dict with success, error, and optional failed_at_step_id
        """
        run_id = flow_input.run_id
        step_id = step["step_id"]
        step_run_id = step["step_run_id"]
        step_name = step["name"]
        tags = node_tags(step)

        # Note: only use timeout_seconds from params/config (explicitly configured),
        # NOT from the step's general timeout_seconds field
        step_params = {**step.get("config", {}), **step.get("params", {})}
        message = step_params.get("message") or f"Run paused at '{step_name}'. Resume to continue."
        timeout_seconds = step_params.get("timeout_seconds")  # Can be None = wait indefinitely

        workflow.logger.info(f"Executing pause step: {step_id}, timeout={timeout_seconds}s")

        # Emit step start event
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "stage_change",
                f"Step '{step_name}' started (run paused, waiting for resume)",
                {"handler": step["handler"], "kind": tags.get("kind")},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Update step status to RUNNING
        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Engage the same pause flag the pause signal sets, so the existing
        # resume signal (POST /runs/{id}/resume) unblocks this step
        self._is_paused = True

        async def emit_pause_event() -> None:
            # Milestone marker lets the run page surface the pause message in
            # a banner while the run waits.
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    step_id,
                    tags.get("phase"),
                    "log",
                    f"Run paused: {message}",
                    {
                        "message": message,
                        "timeout_seconds": timeout_seconds,
                        "milestone": "pause_wait",
                    },
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        # The event goes before the PAUSED status. A resume can come as soon as
        # the run shows PAUSED, and the resume route reads the newest pause
        # event to choose whether to send run.resumed: written later, an
        # earlier step-mode pause would still be the newest, and run.resumed
        # would be dropped.
        event_first = workflow.patched(_PATCH_PAUSE_EVENT_BEFORE_PAUSED_STATUS)
        if event_first:
            await emit_pause_event()

        # Update run status to PAUSED (the internal API also syncs is_paused/paused_at)
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.PAUSED.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        # Per-node notification template overrides (node > flow > default),
        # mirroring the approval node's notification_*_template params
        notification = result.notification
        title_template = step_params.get("notification_title_template")
        body_template = step_params.get("notification_body_template")
        if notification and (title_template or body_template):
            templates = dict(notification.get("notification_templates") or {})
            if title_template:
                templates["title"] = title_template
            if body_template:
                templates["body"] = body_template
            notification = {**notification, "notification_templates": templates}
        await self._dispatch_notifications_if_needed(run_id, notification)

        if not event_first:
            await emit_pause_event()

        # Pause monitors if configured (default: False for pause steps)
        pause_monitors = step_params.get("pause_monitors", False)
        if pause_monitors:
            await workflow.execute_activity(
                pause_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
            )
            self._monitors_paused = True
            workflow.logger.info("Monitors paused during pause step")

        raise_if_run_cancelled()
        # Wait for resume signal (with optional timeout; None = wait indefinitely)
        wait_timeout = timedelta(seconds=timeout_seconds) if timeout_seconds else None

        try:
            await workflow.wait_condition(
                lambda: not self._is_paused,
                timeout=wait_timeout,
            )
        except TimeoutError:
            workflow.logger.warning(f"Pause step {step_id} timed out after {timeout_seconds}s")

            # Clear the pause flag ourselves - otherwise the engine loop's
            # _wait_if_paused check would deadlock the run after we return
            self._is_paused = False

            # Mark step FAILED
            await workflow.execute_activity(
                update_step_status,
                args=[
                    step_run_id,
                    StepStatus.FAILED.value,
                    "Pause timed out",
                    {"timeout_seconds": timeout_seconds},
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            # Emit timeout event
            await workflow.execute_activity(
                emit_run_event,
                args=[
                    run_id,
                    step_run_id,
                    step_id,
                    tags.get("phase"),
                    "error",
                    f"Pause '{step_name}' timed out after {timeout_seconds}s",
                    {"timeout_seconds": timeout_seconds},
                    None,
                    None,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

            if run_goes_on and workflow.patched(_PATCH_TIMED_OUT_PAUSE_KEEPS_RUN_GOING):
                await self._resume_run_after_wait(run_id, "pause timeout")
                return {"success": False, "error": "Pause timed out"}

            # Nothing left to run: the run stops here, failed.
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value, "Pause timed out", step_id],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            await self._dispatch_notifications_if_needed(run_id, result.notification)

            # Monitors stay stopped - run is failing
            self._monitors_paused = False

            return {
                "success": False,
                "failed_at_step_id": step_id,
                "error": "Pause timed out",
            }

        workflow.logger.info(f"Pause step {step_id} resumed")

        # Mark step SUCCESS
        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.SUCCESS.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Emit resumed event
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "log",
                f"Run resumed, step '{step_name}' completed",
                {},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Update run status back to RUNNING (no-op when the resume endpoint
        # already flipped the DB; syncs status when resumed via raw signal)
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._dispatch_notifications_if_needed(run_id, result.notification)

        # Resume monitors if we paused them
        if self._monitors_paused:
            await workflow.execute_activity(
                resume_run_monitors,
                args=[run_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=MONITOR_PAUSE_MAX_ATTEMPTS),
            )
            self._monitors_paused = False
            workflow.logger.info("Monitors resumed after pause step")

        return {"success": True}

    async def _start_parallel_approval(
        self,
        step: dict[str, Any],
        flow_input: FlowInput,
        token: Any,
        pending_approval_branches: dict[str, tuple[dict[str, Any], Any, int | None]],
    ) -> str:
        """Start an approval step on a parallel branch without blocking.

        This creates the approval request and tracks it for later processing,
        allowing other parallel branches to continue execution.

        Returns:
            The approval_id that was created
        """
        run_id = flow_input.run_id
        step_id = step["step_id"]
        step_run_id = step["step_run_id"]
        step_name = step["name"]
        tags = node_tags(step)

        # Get approval params from step config/params
        step_params = {**step.get("config", {}), **step.get("params", {})}
        default_title, default_message = approval_prompt_defaults(step)
        title = step_params.get("title", default_title)
        message = step_params.get("message", default_message)
        timeout_seconds = step_params.get("timeout_seconds")  # Can be None = no timeout

        workflow.logger.info(
            f"Starting parallel approval step: {step_id}, title={title}, timeout={timeout_seconds}s"
        )

        # Emit step start event
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "stage_change",
                f"Step '{step_name}' started (waiting for approval, parallel branch)",
                {"handler": step["handler"], "kind": tags.get("kind")},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Update step status to RUNNING
        await workflow.execute_activity(
            update_step_status,
            args=[step_run_id, StepStatus.RUNNING.value, None, None],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Create approval request in API
        approval_input = self._approval_input(
            flow_input, step, step_params, title, message, timeout_seconds, token
        )

        approval_output: ApprovalOutput = await workflow.execute_activity(
            create_approval_request,
            approval_input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=APPROVAL_CREATE_MAX_ATTEMPTS),
        )
        title = approval_output.title or title
        message = approval_output.message if approval_output.title else message

        approval_id = approval_output.approval_id
        workflow.logger.info(f"Created parallel approval request: {approval_id}")

        # Track this approval for later processing
        pending_approval_branches[approval_id] = (step, token, timeout_seconds)

        # Emit event: Step is pending approval (parallel)
        await workflow.execute_activity(
            emit_run_event,
            args=[
                run_id,
                step_run_id,
                step_id,
                tags.get("phase"),
                "log",
                f"Approval required: {title}",
                {"approval_id": approval_id, "title": title, "message": message},
                None,
                None,
            ],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Note: We do NOT update run status to WAITING_APPROVAL here
        # because other parallel branches are still running

        return approval_id

    async def _run_graph(self, flow_input: FlowInput) -> dict[str, Any]:
        """Execute a graph-based flow using token-based scheduling.

        This method:
        1. Compiles the graph into a runtime structure
        2. Initializes execution state
        3. Delegates to GraphExecutionEngine for the main loop
        """
        run_id = flow_input.run_id
        graph = flow_input.graph

        if not graph:
            workflow.logger.error("Flow has no graph definition")
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value, "No graph definition", None],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Dispatch notifications if any
            await self._dispatch_notifications_if_needed(run_id, result.notification)
            return {"success": False, "error": "No graph definition"}

        # Update run status to RUNNING
        result: UpdateRunStatusOutput = await workflow.execute_activity(
            update_run_status,
            args=[run_id, RunStatus.RUNNING.value, None, None, True],
            start_to_close_timeout=timedelta(seconds=20),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        # Dispatch notifications if any (RUN_STARTED event)
        await self._dispatch_notifications_if_needed(run_id, result.notification)

        # Compile graph runtime
        runtime = GraphRuntime.compile(graph)
        workflow.logger.info(
            f"Compiled graph: {len(runtime.nodes_by_id)} nodes, "
            f"has_cycle={runtime.has_cycle}, "
            f"edges={len(runtime.out_edges)}"
        )
        # Log all edges for debugging
        for (source, outcome), targets in runtime.out_edges.items():
            workflow.logger.info(f"Edge: {source} --[{outcome}]--> {targets}")
        # Log termination edges
        for join_id, monitors in runtime.termination_targets.items():
            workflow.logger.info(f"Termination: join {join_id} stops monitors {monitors}")

        # Initialize execution state
        state = GraphExecutionState()

        # Initialize: get nodes from start node's 'start' outcome
        initial_nodes = runtime.get_initial_nodes()
        for node_id in initial_nodes:
            state.enqueue(node_id, None)

        if not state.has_ready_nodes():
            workflow.logger.error("No initial nodes from start node")
            result: UpdateRunStatusOutput = await workflow.execute_activity(
                update_run_status,
                args=[run_id, RunStatus.FAILED.value, "No initial nodes from start", None],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Dispatch notifications if any
            await self._dispatch_notifications_if_needed(run_id, result.notification)
            return {"success": False, "error": "No initial nodes from start"}

        workflow.logger.info(f"Initial nodes: {[n for n, _ in state.ready_queue]}")

        # Resolve a shared host worker once if the flow (or any step) requests
        # 'shared'/'explicit' placement. Done before the engine loop so the
        # assignment is deterministic across replays.
        shared_task_queue = await self._resolve_shared_task_queue(flow_input, runtime)

        # Create engine and delegate execution
        engine = GraphExecutionEngine(
            wf=self,
            runtime=runtime,
            flow_input=flow_input,
            shared_task_queue=shared_task_queue,
        )
        try:
            return await engine.run(state)
        finally:
            # Best-effort: free the run's shared workspace on the pinned worker.
            if shared_task_queue:
                try:
                    await workflow.execute_activity(
                        cleanup_shared_workspace,
                        flow_input.run_id,
                        task_queue=shared_task_queue,
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                except Exception:
                    workflow.logger.warning(
                        "Shared workspace cleanup failed; janitor will reclaim it",
                        exc_info=True,
                    )

    async def _resolve_shared_task_queue(
        self, flow_input: FlowInput, runtime: GraphRuntime
    ) -> str | None:
        """Pin the run to a shared worker when shared/explicit placement is requested.

        Returns the host task queue to route shared/explicit steps to, or None
        when the whole run is distributed.
        """
        flow_affinity = flow_input.execution_affinity or "distributed"
        shared_kinds = {"shared", "explicit"}

        node_affinities = [
            (runtime.get_node_affinity(node_id) or flow_affinity) for node_id in runtime.nodes_by_id
        ]
        needs_shared = flow_affinity in shared_kinds or any(
            affinity in shared_kinds for affinity in node_affinities
        )
        if not needs_shared:
            return None

        # v1 pins the whole run to a single worker, so explicit flow/node
        # requests must agree before the shared task queue is chosen.
        requested_workers: set[str] = set()
        if flow_affinity == "explicit":
            candidate = flow_input.execution_worker.strip()
            if not candidate:
                raise ValueError(
                    f"Run {flow_input.run_id} has explicit flow affinity but no execution worker"
                )
            requested_workers.add(candidate)
        for node_id, node in runtime.nodes_by_id.items():
            if runtime.get_node_affinity(node_id) != "explicit":
                continue
            raw_candidate = node.get("execution_worker")
            candidate = raw_candidate.strip() if isinstance(raw_candidate, str) else ""
            if not candidate:
                raise ValueError(
                    f"Run {flow_input.run_id} has explicit affinity for node {node_id} "
                    "but no execution worker"
                )
            requested_workers.add(candidate)
        if len(requested_workers) > 1:
            raise ValueError(
                f"Run {flow_input.run_id} has conflicting explicit workers: "
                f"{sorted(requested_workers)}"
            )
        requested_worker = next(iter(requested_workers), "")

        try:
            assignment = await workflow.execute_activity(
                assign_run_shared_worker,
                AssignSharedWorkerInput(
                    run_id=flow_input.run_id,
                    requested_worker=requested_worker or None,
                    required_capability="containers",
                ),
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except Exception:
            workflow.logger.warning(
                "Shared-worker assignment failed; cannot satisfy requested placement",
                exc_info=True,
            )
            raise

        queue = assignment.shared_task_queue or None
        workflow.logger.info(
            f"Run pinned to shared worker {assignment.shared_worker_id!r} on task queue {queue!r}"
        )
        return queue

    @workflow.run
    async def run(self, flow_input: FlowInput) -> dict[str, Any]:
        """Execute the flow using graph-based execution."""
        workflow.logger.info(
            f"Starting FlowExecutionWorkflow: run_id={flow_input.run_id}, "
            f"flow={flow_input.flow_name}"
        )
        # Keep the run's org on the instance so notification dispatches (which
        # only receive the API's notification_info payload) can scope template
        # resolution to it.
        self._org_id = flow_input.org_id
        self._org_slug = flow_input.org_slug
        self._shared_org_slug = flow_input.shared_org_slug
        self._step_mode = flow_input.step_mode and not self._step_mode_turned_off
        return await self._run_graph(flow_input)
