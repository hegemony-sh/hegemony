# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Default approval-node notification templates.

The approval flow node owns the default Jinja templates used to render approval
notifications (title + body). They live here -- in the approval domain -- rather
than in the worker notification renderer (which stays generic and should not know
what an approval message looks like) or the UI (which would drift from the
backend).

The API is the single source of truth for these defaults:

* ``GET /approvals/node-defaults`` exposes them so the approval node editor can
  prefill/reset the template fields.
* :func:`apps.api.services.notifications.build_approval_context` injects them into
  the approval notification context as ``default_notification_templates`` so the
  worker renderer has a fallback without hardcoding approval-specific strings.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from typing import Final

DEFAULT_APPROVAL_NOTIFICATION_TITLE_TEMPLATE: Final = (
    "Hegemony: {{ run.flow_name }} / {{ run.name }}"
)

DEFAULT_APPROVAL_NOTIFICATION_BODY_TEMPLATE: Final = """Event: {{ event_display }}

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

View Run: {{ ui_base_url }}/runs/{{ run.id }}

=== Approval Request ===
Title: {{ approval.title }}
{% if approval.message %}Message: {{ approval.message }}
{% endif %}Status: {{ approval.status }}
{% if approval.decided_by %}Decided by: {{ approval.decided_by }}
{% endif %}{% if approval.chosen_option_label %}Choice: {{ approval.chosen_option_label }}
{% endif %}{% if approval.decision_comment %}Comment: {{ approval.decision_comment }}
{% endif %}"""

APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES: Final[dict[str, str]] = {
    "title": DEFAULT_APPROVAL_NOTIFICATION_TITLE_TEMPLATE,
    "body": DEFAULT_APPROVAL_NOTIFICATION_BODY_TEMPLATE,
}


def approval_node_notification_templates() -> dict[str, str]:
    """Return a fresh copy of the default approval notification templates."""
    return dict(APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES)
