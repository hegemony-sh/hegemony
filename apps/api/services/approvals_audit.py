# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit entries for approval requests, shared by every path that touches one.

Approvals change hands in four places: the two user-facing decision routes,
the worker's internal route (expiry, cancellation), and the timeout
maintenance job. Each used to build its own entry, two of them with a
hard-coded "before" state and two with none at all. This module is the one
implementation: a real snapshot of the row before and after, the event and
action derived from the resulting status, and ``entity=`` so the id, title,
and organization come from the row itself.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import ApprovalStatus, AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log, entity_to_dict
from ..models import ApprovalRequest, AuditLog

APPROVAL_AUDIT_FIELDS = [
    "id",
    "org_id",
    "run_id",
    "step_run_id",
    "step_id",
    "title",
    "status",
    "requested_at",
    "decided_at",
    "decided_by",
    "decision_comment",
    "timeout_seconds",
    "kind",
    "chosen_option",
    "source",
    "external_provider",
    "external_ref",
    "external_url",
    "external_error",
]

# Event type and action recorded when an approval reaches each status.
EVENT_BY_STATUS: dict[ApprovalStatus, tuple[str, AuditAction]] = {
    ApprovalStatus.PENDING: ("approval.requested", AuditAction.REQUEST),
    ApprovalStatus.APPROVED: ("approval.approved", AuditAction.APPROVE),
    ApprovalStatus.REJECTED: ("approval.rejected", AuditAction.REJECT),
    ApprovalStatus.DECIDED: ("approval.decided", AuditAction.DECIDE),
    ApprovalStatus.EXPIRED: ("approval.expired", AuditAction.EXPIRE),
    ApprovalStatus.CANCELLED: ("approval.cancelled", AuditAction.CANCEL),
}


def approval_snapshot(approval: ApprovalRequest) -> dict[str, Any]:
    """The audited fields of an approval, JSON-ready."""
    return entity_to_dict(approval, APPROVAL_AUDIT_FIELDS)


async def emit_approval_audit(
    db: AsyncSession,
    approval: ApprovalRequest,
    *,
    before: dict[str, Any] | None,
    event: str | None = None,
    action: AuditAction | str | None = None,
    outcome: AuditOutcome | str = AuditOutcome.SUCCESS,
    after: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    actor: Any | None = None,
    actor_sub: str | None = None,
    actor_username: str | None = None,
) -> AuditLog:
    """Record a change to ``approval`` in the caller's transaction.

    Args:
        db: The session the change is being made in.
        approval: The row, already mutated to its new state.
        before: :func:`approval_snapshot` taken before the mutation; ``None``
            for a freshly created request.
        event: Event type; derived from the row's status when omitted, or
            ``approval.updated`` for a change that left the status alone.
        action: Likewise derived from the status when omitted.
        outcome: Defaults to success.
        after: Explicit after-state when the row object is stale (a Core
            UPDATE ran); defaults to a fresh snapshot of ``approval``.
        extra: Event-specific details.
        actor, actor_sub, actor_username: Who acted; the request context
            fills these in when omitted.
    """
    if event is None or action is None:
        status = approval.status
        derived_event, derived_action = EVENT_BY_STATUS.get(
            status, ("approval.updated", AuditAction.UPDATE)
        )
        if before is not None and before.get("status") == status:
            derived_event, derived_action = "approval.updated", AuditAction.UPDATE
        event = event or derived_event
        action = action or derived_action
    return await emit_audit_log(
        db,
        event_type=event,
        action=action,
        outcome=outcome,
        resource_type=AuditResourceType.APPROVAL,
        before_state=before,
        after_state=after if after is not None else approval_snapshot(approval),
        extra_details=extra,
        entity=approval,
        actor=actor,
        actor_sub=actor_sub,
        actor_username=actor_username,
    )
