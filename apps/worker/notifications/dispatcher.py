# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker-side notification dispatcher.

Entry point for dispatching notifications from the worker.
This replaces API-side dispatch for both explicit flow-step notifications
and flow-level subscription dispatch.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

from hegemony_notification_sdk import NotificationSendContext

from .format import format_notification_message, splice_destination_message
from .registry import get_notification_provider
from .services import WorkerNotificationServices

logger = logging.getLogger(__name__)


def _apply_destination_message_overrides(
    config: dict[str, Any], title: str, body: str
) -> tuple[str, str]:
    """Apply a destination's optional title/body override templates.

    The base ``title``/``body`` come from the flow's notification templates; a destination
    may override either with its own template (which can reference ``{{ title }}`` /
    ``{{ body }}``). Applied uniformly here so every transport — built-in or plugin —
    receives the final title/body and never has to handle these overrides itself.
    """
    base_title, base_body = title, body
    title_tpl = config.get("title")
    if isinstance(title_tpl, str) and title_tpl.strip():
        title = splice_destination_message(title_tpl, title=base_title, body=base_body)
    body_tpl = config.get("body")
    if isinstance(body_tpl, str) and body_tpl.strip():
        body = splice_destination_message(body_tpl, title=base_title, body=base_body)
    return title, body


def _normalize_destination_type(destination_type: Any) -> str:
    """Normalize destination type inputs from API/Temporal payloads.

    Accepts raw strings, enum instances, and enum-like string representations
    such as "NotificationDestinationType.OUTGOING_WEBHOOK".
    """
    value = destination_type
    if hasattr(value, "value"):
        value = value.value

    normalized = str(value).strip()
    if "." in normalized:
        normalized = normalized.rsplit(".", 1)[-1]

    lowered = normalized.lower()
    if lowered == "outgoing_webhook":
        return "outgoing_webhook"
    if lowered == "email":
        return "email"
    if lowered == "shoutrrr":
        return "shoutrrr"

    return lowered


@dataclass
class DispatchFailure:
    """Details of a failed notification send."""

    destination_id: str
    destination_name: str
    error: str


@dataclass
class DispatchResult:
    """Result of dispatching notifications."""

    sent: int = 0
    failed: int = 0
    failures: list[DispatchFailure] = field(default_factory=list)


async def dispatch_to_destination(
    destination_type: str,
    destination_config: dict[str, Any],
    title: str,
    body: str,
) -> None:
    """Send a notification to a specific destination.

    Args:
        destination_type: Destination type ("email", "shoutrrr", or "outgoing_webhook")
        destination_config: Provider-specific configuration
        title: Notification title
        body: Notification body

    Raises:
        ValueError: If destination type is unknown
        Exception: If sending fails
    """
    normalized_destination_type = _normalize_destination_type(destination_type)

    provider = get_notification_provider(normalized_destination_type)
    if provider is None:
        raise ValueError(f"Unknown destination type: {destination_type}")
    title, body = _apply_destination_message_overrides(destination_config, title, body)
    provider_config = {
        key: value for key, value in destination_config.items() if key not in {"title", "body"}
    }
    ctx = NotificationSendContext(
        config=provider_config,
        title=title,
        body=body,
        services=WorkerNotificationServices(),
    )
    await provider.send(ctx)


async def format_and_send(
    destination_id: str,
    destination_name: str,
    destination_type: str,
    destination_config: dict[str, Any],
    event: str,
    *,
    run_context: dict[str, Any] | None = None,
    approval_context: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    custom_title: str | None = None,
    custom_message: str | None = None,
    notification_templates: dict[str, str] | None = None,
    default_notification_templates: dict[str, str] | None = None,
) -> DispatchResult:
    """Format and send a notification to a destination.

    This is the main entry point for sending notifications from handlers
    or activities. It formats the message and sends it to the destination.

    Args:
        destination_id: UUID of the destination (for logging/result)
        destination_name: Human-readable destination name
        destination_type: Destination type ("email", "shoutrrr", or "outgoing_webhook")
        destination_config: Provider-specific configuration
        event: Notification event (e.g., "run.completed")
        run_context: Run context for message formatting
        approval_context: Approval context for message formatting
        extra: Additional context for message formatting
        custom_title: Override the formatted title
        custom_message: Override the formatted message body

    Returns:
        DispatchResult with sent/failed counts
    """
    result = DispatchResult()

    # Format message if not using custom content
    if custom_title and custom_message:
        title = custom_title
        body = custom_message
    else:
        # Resolve message templates with the full notification scope (secrets,
        # env, global vars) plus the per-event context, in a single JIT pass.
        # Falls back to event-context-only rendering if the resolver is
        # unavailable so notifications never hard-fail on resolver hiccups.
        resolver = None
        try:
            from apps.worker.template_resolver import get_template_resolver

            resolver = await get_template_resolver()
        except Exception as exc:  # pragma: no cover - defensive
            run_id = run_context.get("id") if isinstance(run_context, dict) else None
            logger.warning(
                "Notification template resolver unavailable, rendering without it: %s",
                exc,
                extra={
                    "run_id": run_id,
                    "destination_id": destination_id,
                    "destination_name": destination_name,
                    "event": event,
                },
            )

        title, body = format_notification_message(
            event,
            run_context=run_context,
            approval_context=approval_context,
            extra=extra,
            resolver=resolver,
            notification_templates=notification_templates,
            default_notification_templates=default_notification_templates,
        )
        # Apply overrides if provided
        if custom_title:
            title = custom_title
        if custom_message:
            body = custom_message

    try:
        await dispatch_to_destination(destination_type, destination_config, title, body)
        result.sent = 1
        logger.info(
            f"Notification sent: event={event}, destination={destination_name}, "
            f"type={destination_type}"
        )
    except Exception as e:
        result.failed = 1
        result.failures.append(
            DispatchFailure(
                destination_id=destination_id,
                destination_name=destination_name,
                error=str(e),
            )
        )
        logger.warning(
            f"Notification failed: event={event}, destination={destination_name}, error={e}"
        )

    return result
