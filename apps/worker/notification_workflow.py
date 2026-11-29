# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Notification workflow for API-triggered notifications.

This workflow is used for user-initiated events (cancel, pause, resume, approval)
where the main flow workflow is not running or has ended.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from .flow_activities import (
        DispatchNotificationInput,
        DispatchNotificationOutput,
        NotificationDestinationInfo,
        dispatch_notification,
        record_notification_event,
    )


@dataclass
class NotificationWorkflowInput:
    """Input for notification dispatch workflow."""

    run_id: str
    event: str
    destinations: list[dict[str, Any]]
    run_context: dict[str, Any] | None = None
    approval_context: dict[str, Any] | None = None
    custom_title: str | None = None
    custom_message: str | None = None
    notification_templates: dict[str, str] | None = None
    default_notification_templates: dict[str, str] | None = None
    skip_recording: bool = False
    # Organization the run belongs to; scopes template resolution during
    # message formatting. Empty only for pre-tenancy histories.
    org_id: str = ""
    org_slug: str = ""
    # Designated shared org at run creation (empty = none).
    shared_org_slug: str = ""


@workflow.defn
class NotificationDispatchWorkflow:
    """Simple workflow for dispatching notifications.

    This is a lightweight workflow that just dispatches notifications
    and records the event in the run timeline.

    Used for user-initiated events like cancel, pause, resume, approval
    where the main flow workflow is not available to dispatch.
    """

    @workflow.run
    async def run(self, input: NotificationWorkflowInput) -> dict[str, Any]:
        """Execute notification dispatch."""
        workflow.logger.info(
            f"Dispatching notification: run_id={input.run_id}, event={input.event}, "
            f"destinations={len(input.destinations)}"
        )

        if not input.destinations:
            workflow.logger.debug(
                f"No destinations for notification, exiting: run_id={input.run_id}"
            )
            return {"sent": 0, "failed": 0, "failures": []}

        # Build destination info list with validation
        required_keys = {"id", "name", "type", "config_json"}
        dest_infos = []
        for d in input.destinations:
            missing = required_keys - d.keys()
            if missing:
                workflow.logger.warning(
                    f"Skipping destination with missing keys: run_id={input.run_id}, missing={missing}, dest={d}"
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
            workflow.logger.warning(
                f"No valid destinations after validation: run_id={input.run_id}"
            )
            return {"sent": 0, "failed": 0, "failures": []}

        # Dispatch notifications
        dispatch_input = DispatchNotificationInput(
            run_id=input.run_id,
            event=input.event,
            destinations=dest_infos,
            run_context=input.run_context,
            approval_context=input.approval_context,
            custom_title=input.custom_title,
            custom_message=input.custom_message,
            notification_templates=input.notification_templates,
            default_notification_templates=input.default_notification_templates,
            org_id=input.org_id,
            org_slug=input.org_slug,
            shared_org_slug=input.shared_org_slug,
        )

        result: DispatchNotificationOutput = await workflow.execute_activity(
            dispatch_notification,
            args=[dispatch_input],
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # Record notification event in run timeline (skip for test sends)
        if not input.skip_recording and input.run_id:
            dest_names = [d["name"] for d in input.destinations]
            await workflow.execute_activity(
                record_notification_event,
                args=[
                    input.run_id,
                    input.event,
                    dest_names,
                    result.sent,
                    result.failed,
                    result.failures,
                ],
                start_to_close_timeout=timedelta(seconds=20),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        workflow.logger.info(
            f"Notification dispatch complete: run_id={input.run_id}, event={input.event}, "
            f"sent={result.sent}, failed={result.failed}"
        )

        return {
            "sent": result.sent,
            "failed": result.failed,
            "failures": result.failures,
        }
