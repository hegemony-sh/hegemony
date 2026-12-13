# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Notification message formatting with rich context.

This module provides formatting functions for notification messages,
adapted for use in the worker where we don't have direct access
to ORM models. Instead, we work with simple dictionaries.
"""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from jinja2 import Environment, Undefined

from packages.core.settings import get_settings
from packages.core.templates.resolver import TemplateResolver, create_jinja_env
from packages.core.templates.sandbox import BoundedSandboxedEnvironment

logger = logging.getLogger(__name__)


def _full_scope_env(resolver: TemplateResolver) -> BoundedSandboxedEnvironment:
    """Jinja env for notification templates with the full resolution scope.

    Reuses the resolver's ``secret()``/``env()``/``file()``/``vars`` globals and
    custom filters, but renders with *lenient* undefined (missing fields become
    empty / falsy ``{% if %}`` rather than raising) and ``trim_blocks`` so the
    notification templates' conditional blocks format cleanly.
    """
    base = create_jinja_env(resolver)
    env = BoundedSandboxedEnvironment(
        undefined=Undefined,
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals.update(base.globals)
    env.filters.update(base.filters)
    return env


def _get_ui_base_url() -> str:
    """Get UI base URL from settings, without a trailing slash."""
    return get_settings().ui_base_url.rstrip("/")


# One pattern for both placeholders, so a single pass splices them: a title
# that contains the text "{{ body }}" (or a body "{{ title }}") stays literal.
_MESSAGE_PLACEHOLDER_RE = re.compile(r"{{\s*(title|body)\s*}}")


def splice_destination_message(
    template: str,
    *,
    title: str,
    body: str,
    escape_json_strings: bool = False,
) -> str:
    """Splice the already-rendered title/body into a destination message template.

    Destinations add local wrapping (a prefix, an enclosure, a JSON envelope) on
    top of the upstream-rendered notification via simple, single-pass textual
    replacement of the ``{{ title }}`` / ``{{ body }}`` placeholders -- no Jinja
    and no further resolution, so the upstream render stays the single JIT point.
    Both placeholders are replaced in the same pass: text spliced in for one is
    never searched for the other.
    """
    title_value = json.dumps(title)[1:-1] if escape_json_strings else title
    body_value = json.dumps(body)[1:-1] if escape_json_strings else body
    values = {"title": title_value, "body": body_value}
    return _MESSAGE_PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)


def _normalize_status(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    return value


def _normalize_timestamp(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _build_target_lines(run: dict[str, Any] | None) -> list[str]:
    if not run:
        return []

    targets = run.get("display_targets_json")
    if not targets:
        return []

    lines: list[str] = []
    for role, devices in targets.items():
        if isinstance(devices, list):
            lines.append(f"  {role}: {', '.join(str(d) for d in devices)}")
        else:
            lines.append(f"  {role}: {devices}")
    return lines


def _template_context(
    event: str,
    *,
    run_context: dict[str, Any] | None,
    approval_context: dict[str, Any] | None,
    extra: dict[str, Any] | None,
    steps: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event_display = event.replace(".", " ").replace("_", " ").title()
    run = dict(run_context or {})
    approval = dict(approval_context or {})

    if run:
        run["status"] = _normalize_status(run.get("status"))
        run["started_at"] = _normalize_timestamp(run.get("started_at"))
        run["finished_at"] = _normalize_timestamp(run.get("finished_at"))
    if approval:
        approval["status"] = _normalize_status(approval.get("status"))

    return {
        "event": event,
        "event_display": event_display,
        "ui_base_url": _get_ui_base_url(),
        "run": run,
        "approval": approval,
        "target_lines": _build_target_lines(run),
        "extra": extra or {},
        # Preceding step outputs ({{ steps['node'].summary }}) -- populated for
        # the in-flow notification handler; empty for run/approval events.
        "steps": steps or {},
    }


def _string_template_pair(raw: Any) -> dict[str, str]:
    """Extract non-empty string ``title``/``body`` templates from a mapping."""
    if not isinstance(raw, dict):
        return {}

    templates: dict[str, str] = {}
    for key in ("title", "body"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            templates[key] = value
    return templates


def _render_template(
    template_str: str,
    context: dict[str, Any],
    *,
    resolver: TemplateResolver | None = None,
) -> str:
    """Render a notification template -- the single JIT resolution point.

    When ``resolver`` is supplied the template is rendered with the full
    notification scope: the per-event ``context`` (run/approval/...) *and* the
    ``secret()``/``env()``/``file()``/``vars`` helpers. Without a resolver it
    falls back to a plain env (event context only) -- used in tests and as a
    safety net when the resolver is unavailable.
    """
    if resolver is not None:
        env: Environment = _full_scope_env(resolver)
    else:
        env = BoundedSandboxedEnvironment(
            undefined=Undefined,
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )
    return env.from_string(template_str).render(**context).strip()


def _render_message_part(
    part: str,
    override: str | None,
    default: str | None,
    context: dict[str, Any],
    *,
    resolver: TemplateResolver | None,
    template_errors: dict[str, str] | None,
) -> str | None:
    """Render one part (``title`` or ``body``): its override, else its default.

    An override that fails to render falls back to the default for this part
    only; the failure is logged and, when ``template_errors`` is given,
    recorded there under the part's name. ``None`` when no default renders.
    """
    if override:
        try:
            return _render_template(override, context, resolver=resolver)
        except Exception as exc:
            logger.warning(
                "Notification template render failed (%s); using the default: %s", part, exc
            )
            if template_errors is not None:
                template_errors[part] = str(exc)
    if not default:
        return None
    try:
        return _render_template(default, context, resolver=resolver)
    except Exception as exc:
        logger.warning("Default notification template render failed (%s): %s", part, exc)
        return None


def _render_message_templates(
    event: str,
    *,
    run_context: dict[str, Any] | None,
    approval_context: dict[str, Any] | None,
    extra: dict[str, Any] | None,
    override: dict[str, str],
    defaults: dict[str, str],
    resolver: TemplateResolver | None = None,
    steps: dict[str, Any] | None = None,
    template_errors: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """Render a notification's title/body from supplied templates (single JIT point).

    Per-source overrides take precedence over the API-owned defaults. Both come
    from the dispatch context (approval node, flow subscription defaults, ...), so
    this renderer holds no domain-specific template strings of its own. Title
    and body render on their own: an override that fails to render is replaced
    by the default for that part alone, and recorded in ``template_errors``
    (part name -> error) when given. Returns ``None`` when no usable templates
    are available (or rendering fails irrecoverably) so the caller can fall
    back to the generic manual builder.
    """
    title_template = override.get("title") or defaults.get("title")
    body_template = override.get("body") or defaults.get("body")
    if not title_template or not body_template:
        return None

    context = _template_context(
        event,
        run_context=run_context,
        approval_context=approval_context,
        extra=extra,
        steps=steps,
    )

    title = _render_message_part(
        "title",
        override.get("title"),
        defaults.get("title"),
        context,
        resolver=resolver,
        template_errors=template_errors,
    )
    body = _render_message_part(
        "body",
        override.get("body"),
        defaults.get("body"),
        context,
        resolver=resolver,
        template_errors=template_errors,
    )
    if title is None or body is None:
        return None
    return title, body


def _format_approval_notification_message(
    event: str,
    *,
    run_context: dict[str, Any] | None,
    approval_context: dict[str, Any],
    extra: dict[str, Any] | None,
    resolver: TemplateResolver | None = None,
) -> tuple[str, str] | None:
    """Render an approval notification from the templates nested in its context."""
    return _render_message_templates(
        event,
        run_context=run_context,
        approval_context=approval_context,
        extra=extra,
        override=_string_template_pair(approval_context.get("notification_templates")),
        defaults=_string_template_pair(approval_context.get("default_notification_templates")),
        resolver=resolver,
    )


def format_notification_message(
    event: str,
    *,
    run_context: dict[str, Any] | None = None,
    approval_context: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    resolver: TemplateResolver | None = None,
    notification_templates: dict[str, str] | None = None,
    default_notification_templates: dict[str, str] | None = None,
    steps: dict[str, Any] | None = None,
    template_errors: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Format a notification message with rich context.

    Args:
        event: The notification event string (e.g., "run.completed")
        run_context: Run context dict with fields like:
            - id, name, flow_name, flow_version
            - status, error_message, failed_at_step_id
            - started_at, finished_at
            - display_targets_json
        approval_context: Approval context dict with fields like:
            - title, message, status
            - decided_by, decision_comment
        extra: Additional context to include in message
        template_errors: Filled with the parts (``title``/``body``) whose
            run-event template override failed to render and was replaced
            by the default, mapped to the error, so the caller can report it.

    Returns:
        Tuple of (title, body) for the notification.
    """
    if approval_context:
        rendered = _format_approval_notification_message(
            event,
            run_context=run_context,
            approval_context=approval_context,
            extra=extra,
            resolver=resolver,
        )
        if rendered is not None:
            return rendered
        # No usable templates in the context (e.g. a notification enqueued before
        # the API started injecting defaults) -- fall through to the manual builder.
    elif notification_templates or default_notification_templates:
        # Run-event notifications (flow subscriptions): render the flow's override
        # or the API-owned default template, with the full single-JIT scope.
        rendered = _render_message_templates(
            event,
            run_context=run_context,
            approval_context=None,
            extra=extra,
            override=_string_template_pair(notification_templates),
            defaults=_string_template_pair(default_notification_templates),
            resolver=resolver,
            steps=steps,
            template_errors=template_errors,
        )
        if rendered is not None:
            return rendered

    ui_base = _get_ui_base_url()
    run = run_context

    # Build title
    if run:
        title = f"Hegemony: {run.get('flow_name', 'Unknown')} / {run.get('name', 'Unknown')}"
    else:
        title = "Hegemony Notification"

    # Build body parts
    lines = []

    # Event name (human-readable)
    event_display = event.replace(".", " ").replace("_", " ").title()
    lines.append(f"Event: {event_display}")
    lines.append("")

    # Run context
    if run:
        lines.append("=== Run Details ===")
        lines.append(f"Run ID: {run.get('id', 'Unknown')}")
        lines.append(f"Run Name: {run.get('name', 'Unknown')}")
        lines.append(f"Flow: {run.get('flow_name', 'Unknown')} (v{run.get('flow_version', '?')})")
        status = run.get("status")
        if hasattr(status, "value"):
            status = status.value
        lines.append(f"Status: {status}")

        # Timestamps
        if run.get("started_at"):
            started = run["started_at"]
            if hasattr(started, "isoformat"):
                started = started.isoformat()
            lines.append(f"Started: {started}")
        if run.get("finished_at"):
            finished = run["finished_at"]
            if hasattr(finished, "isoformat"):
                finished = finished.isoformat()
            lines.append(f"Finished: {finished}")

        # Error info
        if run.get("error_message"):
            lines.append(f"Error: {run['error_message']}")
        if run.get("failed_at_step_id"):
            lines.append(f"Failed at step: {run['failed_at_step_id']}")

        # Targets summary
        targets = run.get("display_targets_json")
        if targets:
            lines.append("")
            lines.append("Targets:")
            for role, devices in targets.items():
                if isinstance(devices, list):
                    lines.append(f"  {role}: {', '.join(str(d) for d in devices)}")
                else:
                    lines.append(f"  {role}: {devices}")

        # UI link
        lines.append("")
        lines.append(f"View Run: {ui_base}/runs/{run.get('id', '')}")

    # Approval context
    approval = approval_context
    if approval:
        lines.append("")
        lines.append("=== Approval Request ===")
        lines.append(f"Title: {approval.get('title', 'Unknown')}")
        if approval.get("message"):
            lines.append(f"Message: {approval['message']}")
        status = approval.get("status")
        if hasattr(status, "value"):
            status = status.value
        lines.append(f"Status: {status}")
        if approval.get("chosen_option_label"):
            lines.append(f"Choice: {approval['chosen_option_label']}")
        if approval.get("decided_by"):
            lines.append(f"Decided by: {approval['decided_by']}")
        if approval.get("decision_comment"):
            lines.append(f"Comment: {approval['decision_comment']}")

    # Extra context
    if extra:
        lines.append("")
        lines.append("=== Additional Info ===")
        for key, value in extra.items():
            lines.append(f"{key}: {value}")

    body = "\n".join(lines)
    return title, body


def format_test_message() -> tuple[str, str]:
    """Format a test notification message."""
    title = "Hegemony: Test Notification"
    body = """This is a test notification from Hegemony.

If you received this message, your notification destination is configured correctly.

Timestamp: {timestamp}
""".format(timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))

    return title, body
