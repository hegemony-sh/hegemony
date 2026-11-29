# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow-notification default templates and the per-flow override reader."""

from apps.api.services.flow_notification_templates import (
    FLOW_NOTIFICATION_DEFAULT_TEMPLATES,
    flow_notification_default_templates,
    flow_notification_override,
)


def test_default_templates_returns_independent_copy() -> None:
    templates = flow_notification_default_templates()
    assert templates == FLOW_NOTIFICATION_DEFAULT_TEMPLATES
    templates["title"] = "mutated"
    assert FLOW_NOTIFICATION_DEFAULT_TEMPLATES["title"] != "mutated"


def test_override_reads_top_level_notification_templates() -> None:
    definition = {"notification_templates": {"title": "T {{ run.name }}", "body": "B"}}
    assert flow_notification_override(definition) == {
        "title": "T {{ run.name }}",
        "body": "B",
    }


def test_override_keeps_only_non_empty_strings() -> None:
    definition = {"notification_templates": {"title": "Only title", "body": "  "}}
    assert flow_notification_override(definition) == {"title": "Only title"}


def test_override_ignores_malformed_input() -> None:
    assert flow_notification_override({"notification_templates": {"title": 5}}) == {}
    assert flow_notification_override({"notification_templates": "nope"}) == {}
    assert flow_notification_override({}) == {}
    assert flow_notification_override(None) == {}
