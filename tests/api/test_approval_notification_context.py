# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for approval notification context helpers."""

from datetime import UTC, datetime
from uuid import uuid4

from apps.api.models import ApprovalRequest
from apps.api.services.notifications import build_approval_context
from packages.core.enums import ApprovalStatus


def _approval(meta_json: dict) -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid4(),
        run_id=uuid4(),
        step_run_id=uuid4(),
        step_id="approval-gate",
        title="Approve deployment",
        message="Review the change",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=600,
        meta_json=meta_json,
    )


def test_build_approval_context_includes_notification_templates() -> None:
    approval = _approval(
        {
            "notification_templates": {
                "title": "{{ approval.title }}",
                "body": "{{ run.name }}",
            }
        }
    )

    context = build_approval_context(approval)

    assert context["notification_templates"] == {
        "title": "{{ approval.title }}",
        "body": "{{ run.name }}",
    }


def test_build_approval_context_ignores_invalid_notification_templates() -> None:
    approval = _approval(
        {
            "notification_templates": {
                "title": "",
                "body": 12,
            }
        }
    )

    context = build_approval_context(approval)

    assert "notification_templates" not in context


def test_build_approval_context_injects_default_notification_templates() -> None:
    from apps.api.services.approval_node_templates import (
        APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES,
    )

    approval = _approval({})

    context = build_approval_context(approval)

    # API-owned defaults always travel with the context so the worker renderer
    # has a fallback without hardcoding approval template strings.
    assert context["default_notification_templates"] == APPROVAL_NOTIFICATION_DEFAULT_TEMPLATES
    assert "notification_templates" not in context


def test_build_approval_context_allows_status_overrides() -> None:
    approval = _approval({})

    context = build_approval_context(
        approval,
        status=ApprovalStatus.EXPIRED.value,
        decided_by="system",
        decision_comment="Timed out",
    )

    assert context["status"] == ApprovalStatus.EXPIRED.value
    assert context["decided_by"] == "system"
    assert context["decision_comment"] == "Timed out"
