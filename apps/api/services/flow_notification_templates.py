# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Default flow-notification message templates (run events).

Flow notification subscriptions (run.completed / .failed / .cancelled / ...) share
a single default title/body template that adapts based on the event. The default
constants live in :mod:`packages.core.notification_templates` (a single source of
truth shared with the worker's ``flow.notify`` handler); this module exposes
them for the API -- via ``GET /notifications/flow-defaults`` and injected into the
dispatch context as ``default_notification_templates`` -- plus the per-flow override
reader.

A per-flow override may be stored at the top level of the flow definition JSON
under ``notification_templates`` (alongside ``step_timeout_seconds`` /
``execution_affinity`` -- no migration needed). :func:`flow_notification_override`
extracts it.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from typing import Any

from packages.core.notification_templates import (
    NOTIFICATION_DEFAULT_TEMPLATES,
    notification_default_templates,
)

# Backwards-compatible alias for the shared defaults.
FLOW_NOTIFICATION_DEFAULT_TEMPLATES = NOTIFICATION_DEFAULT_TEMPLATES


def flow_notification_default_templates() -> dict[str, str]:
    """Return a fresh copy of the default flow notification templates."""
    return notification_default_templates()


def flow_notification_override(definition_json: Any) -> dict[str, str]:
    """Extract a per-flow notification template override from the flow definition.

    Reads the top-level ``definition_json["notification_templates"]`` and returns
    the non-empty string ``title``/``body`` entries. Returns ``{}`` when absent or
    malformed.
    """
    if not isinstance(definition_json, dict):
        return {}
    raw = definition_json.get("notification_templates")
    if not isinstance(raw, dict):
        return {}

    override: dict[str, str] = {}
    for key in ("title", "body"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            override[key] = value
    return override
