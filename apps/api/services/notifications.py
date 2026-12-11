# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Notification services for triggering worker-based dispatch.

This module provides functions for the API to trigger notification dispatch
via the worker (using Temporal workflow) instead of dispatching directly.
"""

import logging
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core.enums import ApprovalKind, ApprovalSource
from packages.core.settings import get_settings

from ..models import (
    ApprovalRequest,
    FlowDefinition,
    FlowNotificationSubscription,
    NotificationDestination,
    Organization,
    Run,
)
from ..temporal_client import TASK_QUEUE, get_temporal_client
from .approval_node_templates import approval_node_notification_templates
from .flow_notification_templates import (
    flow_notification_default_templates,
    flow_notification_override,
)

logger = logging.getLogger(__name__)


def _destination_type_value(destination_type: Any) -> str:
    """Return canonical destination type string value."""
    if hasattr(destination_type, "value"):
        return str(destination_type.value)
    return str(destination_type)


async def get_notification_destinations_for_event(
    db: AsyncSession,
    flow_id: UUID,
    event: str,
    *,
    org_id: UUID,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Get enabled notification destinations for a flow event.

    Args:
        db: Database session
        flow_id: The flow ID
        event: Notification event type (e.g., "run.cancelled")
        org_id: Organization that owns the run and its local subscriptions

    Returns:
        Tuple of (destinations list, destination names list)
    """
    # Query subscriptions with destinations
    result = await db.execute(
        select(FlowNotificationSubscription)
        .options(selectinload(FlowNotificationSubscription.destination))
        .where(
            FlowNotificationSubscription.flow_id == flow_id,
            FlowNotificationSubscription.org_id == org_id,
            FlowNotificationSubscription.event == event,
            FlowNotificationSubscription.enabled.is_(True),
        )
    )
    subscriptions = result.scalars().all()

    # Build destination list
    destinations = []
    dest_names = []
    for sub in subscriptions:
        dest = sub.destination
        if dest and dest.enabled and dest.deleted_at is None:
            destinations.append(
                {
                    "id": str(dest.id),
                    "name": dest.name,
                    "type": _destination_type_value(dest.type),
                    "config_json": dest.config_json,
                }
            )
            dest_names.append(dest.name)

    return destinations, dest_names


async def flow_notification_destination_org_ids(
    db: AsyncSession, flow_id: UUID, *, org_id: UUID
) -> list[UUID]:
    """Owners of the live destinations the flow's subscriptions in ``org_id`` notify.

    Every event counts. Run creation uses this to decide whether the shared
    org's secret namespace must be admitted to the run: the worker dispatches
    the run-lifecycle notifications with the run's stamp instead of
    re-checking per dispatch, so a shared-org destination the flow notifies
    is a shared resource the run touches.
    """
    rows = await db.execute(
        select(NotificationDestination.org_id)
        .join(
            FlowNotificationSubscription,
            FlowNotificationSubscription.destination_id == NotificationDestination.id,
        )
        .where(
            FlowNotificationSubscription.flow_id == flow_id,
            FlowNotificationSubscription.org_id == org_id,
            FlowNotificationSubscription.enabled.is_(True),
            NotificationDestination.enabled.is_(True),
            NotificationDestination.deleted_at.is_(None),
        )
        .distinct()
    )
    return list(rows.scalars().all())


def build_run_context(run: Run) -> dict[str, Any]:
    """Build run context dict for notification formatting.

    Args:
        run: The Run model

    Returns:
        Run context dictionary
    """
    return {
        "id": str(run.id),
        "name": run.name,
        "flow_name": run.flow_name,
        "flow_version": run.flow_version,
        "status": run.status.value if hasattr(run.status, "value") else str(run.status),
        "error_message": run.error_message,
        "failed_at_step_id": run.failed_at_step_id,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "display_targets_json": run.display_targets_json,
    }


async def load_flow_notification_override(db: AsyncSession, flow_id: Any) -> dict[str, str]:
    """Load a flow's per-flow notification template override from its settings JSON.

    The override lives in
    ``FlowDefinition.definition_json["notification_templates"]`` (no migration).
    Returns ``{}`` when absent.
    """
    import json

    result = await db.execute(
        select(FlowDefinition.definition_json).where(
            FlowDefinition.id == flow_id,
            FlowDefinition.deleted_at.is_(None),
        )
    )
    row = result.one_or_none()
    if row is None:
        return {}
    (definition_json,) = row
    if isinstance(definition_json, str):
        try:
            definition_json = json.loads(definition_json)
        except json.JSONDecodeError:
            return {}
    return flow_notification_override(definition_json)


def _approval_status_value(status: Any) -> str | None:
    if status is None:
        return None
    if hasattr(status, "value"):
        return str(status.value)
    return str(status)


def _approval_notification_templates(meta_json: Any) -> dict[str, str]:
    if not isinstance(meta_json, dict):
        return {}

    raw_templates = meta_json.get("notification_templates")
    if not isinstance(raw_templates, dict):
        return {}

    templates: dict[str, str] = {}
    for source_key, context_key in (
        ("title", "title"),
        ("body", "body"),
        ("notification_title_template", "title"),
        ("notification_body_template", "body"),
    ):
        value = raw_templates.get(source_key)
        if isinstance(value, str) and value.strip():
            templates[context_key] = value

    return templates


def build_approval_context(
    approval: ApprovalRequest,
    *,
    status: Any | None = None,
    decided_by: str | None = None,
    decision_comment: str | None = None,
) -> dict[str, Any]:
    """Build approval context dict for notification formatting."""
    context = {
        "id": str(approval.id),
        "title": approval.title,
        "message": approval.message,
        "status": _approval_status_value(status if status is not None else approval.status),
        "decided_by": decided_by if decided_by is not None else approval.decided_by,
        "decision_comment": (
            decision_comment if decision_comment is not None else approval.decision_comment
        ),
    }

    # A decision request: what was offered and, once decided, what was picked.
    if getattr(approval, "kind", None) == ApprovalKind.DECISION.value:
        options = approval.options
        context["kind"] = ApprovalKind.DECISION.value
        context["options"] = options
        chosen = approval.chosen_option
        context["chosen_option"] = chosen
        context["chosen_option_label"] = next(
            (o["label"] for o in options if o["id"] == chosen), chosen
        )

    # Decided by an external system (Jira, ServiceNow): name it and its ticket.
    if getattr(approval, "source", None) == ApprovalSource.EXTERNAL.value:
        context["source"] = ApprovalSource.EXTERNAL.value
        context["external_provider"] = approval.external_provider
        context["external_ref"] = approval.external_ref
        context["external_url"] = approval.external_url

    # User-supplied per-node overrides (optional).
    templates = _approval_notification_templates(approval.meta_json)
    if templates:
        context["notification_templates"] = templates

    # API-owned defaults so the worker renderer has a fallback without hardcoding
    # approval-specific template strings. See approval_node_templates.
    context["default_notification_templates"] = approval_node_notification_templates()

    return context


async def notification_org_scope(
    db: AsyncSession,
    org_id: UUID | None,
    *,
    flow_id: UUID | None = None,
    destination_ids: list[UUID] | None = None,
) -> tuple[str, str]:
    """Return ``(org_slug, shared_org_slug)`` for a notification dispatch.

    The worker binds these as the run-org context, which scopes template
    resolution (per-org variables, org-confined secret paths). The shared
    org's slug is set only when ``shared_secret_namespace_admitted`` allows
    it for this org, flow and destinations; otherwise it is empty. With no
    ``org_id`` both are empty and the worker fails closed.
    """
    from .shared_org import resolve_shared_org, shared_secret_namespace_admitted

    if org_id is None:
        return "", ""
    org_slug = await db.scalar(select(Organization.slug).where(Organization.id == org_id)) or ""
    shared = await resolve_shared_org(db)
    if shared is None:
        return org_slug, ""
    shared_id, shared_slug = shared
    flow_org_id = (
        await db.scalar(select(FlowDefinition.org_id).where(FlowDefinition.id == flow_id))
        if flow_id is not None
        else None
    )
    destination_org_ids = (
        (
            await db.execute(
                select(NotificationDestination.org_id).where(
                    NotificationDestination.id.in_(destination_ids)
                )
            )
        )
        .scalars()
        .all()
        if destination_ids
        else []
    )
    admitted = shared_secret_namespace_admitted(
        scope=get_settings().shared_org_secret_scope,
        shared_org_id=shared_id,
        run_org_id=org_id,
        flow_org_id=flow_org_id,
        resource_org_ids=destination_org_ids,
    )
    return org_slug, shared_slug if admitted else ""


async def trigger_notification_workflow(
    run: Run,
    event: str,
    db: AsyncSession,
    approval_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trigger the notification dispatch workflow for a run event.

    This function is used by API endpoints to trigger worker-based notification
    dispatch for user-initiated events (cancel, pause, resume, approval).

    Args:
        run: The Run model
        event: Notification event type
        db: Database session
        approval_context: Optional approval context for approval events

    Returns:
        Dict with workflow_id if started, or empty if no destinations
    """
    if not run.flow_id:
        logger.debug(f"No flow_id for run {run.id}, skipping notification")
        return {}

    # Get destinations for this event
    destinations, dest_names = await get_notification_destinations_for_event(
        db,
        run.flow_id,
        event,
        org_id=run.org_id,
    )

    if not destinations:
        logger.debug(f"No destinations for event {event} on flow {run.flow_id}, run_id={run.id}")
        return {}

    # Build run context
    run_context = build_run_context(run)

    # For run events (no approval context) supply the flow's notification message
    # templates: the per-flow override plus the API-owned defaults. Approval events
    # carry their own templates inside ``approval_context``.
    notification_templates: dict[str, str] | None = None
    default_notification_templates: dict[str, str] | None = None
    if approval_context is None:
        default_notification_templates = flow_notification_default_templates()
        notification_templates = await load_flow_notification_override(db, run.flow_id)

    # The run's org scopes worker-side template resolution during message
    # formatting (per-org variables, org-confined secret paths); the shared
    # org's namespace is additionally admitted when one is designated - under
    # HEGEMONY_SHARED_ORG_SECRET_SCOPE=shared_resources only when the flow or
    # one of the destinations belongs to the shared org.
    org_slug, shared_org_slug = await notification_org_scope(
        db,
        run.org_id,
        flow_id=run.flow_id,
        destination_ids=[UUID(str(dest["id"])) for dest in destinations],
    )

    # Start notification workflow
    client = await get_temporal_client()

    workflow_id = f"notification-{run.id}-{event.replace('.', '-')}-{uuid4().hex[:8]}"

    try:
        await client.start_workflow(
            "NotificationDispatchWorkflow",
            {
                "run_id": str(run.id),
                "event": event,
                "destinations": destinations,
                "run_context": run_context,
                "approval_context": approval_context,
                "notification_templates": notification_templates,
                "default_notification_templates": default_notification_templates,
                "org_id": str(run.org_id) if run.org_id is not None else "",
                "org_slug": org_slug,
                "shared_org_slug": shared_org_slug,
            },
            id=workflow_id,
            task_queue=TASK_QUEUE,
        )

        logger.info(
            f"Started notification workflow: run_id={run.id}, workflow_id={workflow_id}, "
            f"event={event}, destinations={dest_names}"
        )

        return {"workflow_id": workflow_id}

    except Exception as e:
        logger.error(f"Failed to start notification workflow: run_id={run.id}, error={e}")
        # Don't fail the main operation if notification fails
        return {"error": str(e)}


async def test_notification_via_worker(
    destination_type: str,
    destination_name: str,
    destination_config: dict[str, Any],
    *,
    org_id: UUID | None = None,
    org_slug: str = "",
    shared_org_slug: str = "",
) -> dict[str, Any]:
    """Test a notification destination by sending a test message via the worker.

    This routes test notifications through the same Temporal workflow used for
    production dispatch, ensuring real end-to-end validation of the destination.

    Uses ``execute_workflow`` (synchronous) so the caller receives
    an immediate success/failure result.

    Args:
        destination_type: Destination type ("email", "shoutrrr", or "outgoing_webhook")
        destination_name: Human-readable destination name (for logging)
        destination_config: Provider-specific configuration dict
        org_id: Organization the destination belongs to (or is being created in).
        org_slug: That organization's slug; scopes ``vars`` and ``secret()``.
        shared_org_slug: Shared org's slug when its secrets are admitted, else empty.

    Returns:
        Dict with ``sent``, ``failed``, ``failures`` keys

    Raises:
        Exception: If the workflow execution fails
    """
    from datetime import UTC, datetime

    client = await get_temporal_client()

    # Build test message content
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    test_title = "Hegemony: Test Notification"
    test_body = (
        "This is a test notification from Hegemony.\n\n"
        "If you received this message, your notification destination "
        "is configured correctly.\n\n"
        f"Timestamp: {timestamp}\n"
    )

    workflow_id = f"test-notification-{uuid4().hex[:12]}"

    destination_type_value = _destination_type_value(destination_type)

    # Fail-fast test semantics: skip retries so the UI test button does not
    # spin through multiple backoff cycles on an unreachable endpoint.
    # The configured timeout_seconds is preserved so the test behaves like a
    # single real delivery attempt.
    test_destination_config = dict(destination_config)
    if destination_type_value == "outgoing_webhook":
        test_destination_config["retry_count"] = 0

    result = await client.execute_workflow(
        "NotificationDispatchWorkflow",
        {
            "run_id": "",
            "event": "test",
            "destinations": [
                {
                    "id": "test",
                    "name": destination_name,
                    "type": destination_type_value,
                    "config_json": test_destination_config,
                }
            ],
            "custom_title": test_title,
            "custom_message": test_body,
            "skip_recording": True,
            "org_id": str(org_id) if org_id is not None else "",
            "org_slug": org_slug,
            "shared_org_slug": shared_org_slug,
        },
        id=workflow_id,
        task_queue=TASK_QUEUE,
    )

    logger.info(
        f"Test notification result: destination={destination_name}, "
        f"type={destination_type_value}, sent={result.get('sent', 0)}, "
        f"failed={result.get('failed', 0)}"
    )

    return result
