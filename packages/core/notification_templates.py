# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Default notification message templates (shared title/body).

These are the run-event default templates used by flow notification subscriptions
*and* the in-flow ``flow.notify`` handler. They live in ``packages.core`` so
both the API (which exposes/injects them) and the worker (whose notification
handler renders them directly) can import a single source of truth.

The templates render with the notification context: ``event``, ``event_display``,
``ui_base_url``, ``run.*``, ``approval.*``, ``target_lines`` and -- for the handler
-- ``steps`` (preceding step outputs), plus ``vars`` / ``secret()`` / ``env()``.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from typing import Final

DEFAULT_NOTIFICATION_TITLE_TEMPLATE: Final = "Hegemony: {{ run.flow_name }} / {{ run.name }}"

DEFAULT_NOTIFICATION_BODY_TEMPLATE: Final = """Event: {{ event_display }}

=== Run Details ===
Run ID: {{ run.id }}
Run Name: {{ run.name }}
Flow: {{ run.flow_name }} (v{{ run.flow_version }})
Status: {{ run.status }}
{% if run.started_at %}Started: {{ run.started_at }}
{% endif %}{% if run.finished_at %}Finished: {{ run.finished_at }}
{% endif %}{% if run.error_message %}Error: {{ run.error_message }}
{% endif %}{% if run.failed_at_step_id %}Failed at step: {{ run.failed_at_step_id }}
{% endif %}{% if target_lines %}

Targets:
{% for line in target_lines %}{{ line }}
{% endfor %}{% endif %}

View Run: {{ ui_base_url }}/runs/{{ run.id }}"""

NOTIFICATION_DEFAULT_TEMPLATES: Final[dict[str, str]] = {
    "title": DEFAULT_NOTIFICATION_TITLE_TEMPLATE,
    "body": DEFAULT_NOTIFICATION_BODY_TEMPLATE,
}


def notification_default_templates() -> dict[str, str]:
    """Return a fresh copy of the default notification templates."""
    return dict(NOTIFICATION_DEFAULT_TEMPLATES)
