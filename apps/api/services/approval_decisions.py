# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A person's decision on an approval, written only while it is still pending.

Both decision routes, ``POST /approvals/{approval_id}/decision`` and
``POST /runs/{run_id}/approvals/{approval_id}/decision``, read the approval and
check that it is pending before they decide it. Two approvers who click at the
same moment both pass that check, and the worker can expire the approval in
between. So the write repeats the check in the database: a single UPDATE that
changes the row only while its status is still pending. Exactly one writer
wins. The others change nothing and record nothing, and their route answers
409 like any other decision on an approval that is no longer pending.

The UPDATE also names the caller's organization. A Core UPDATE skips the
session's flush-time guards, including the one that refuses writes to the
shared organization's rows (``apps/api/tenancy_orm.py``), so the org filter
has to be in the statement itself, as on every other write.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import ApprovalKind, ApprovalStatus, AuditAction, NotificationEvent

from ..auth.principal import Principal
from ..models import ApprovalRequest
from ..schemas import ApprovalDecisionRequest
from ..tenancy import OrgContext
from ..tenancy_orm import org_filter
from .approvals_audit import approval_snapshot, emit_approval_audit


def approval_not_found() -> HTTPException:
    """The 404 both decision routes answer for an approval outside the caller's org."""
    return HTTPException(status_code=404, detail="Approval request not found")


def approval_not_pending(approval: ApprovalRequest) -> HTTPException:
    """The 409 both decision routes answer for an approval that is not pending."""
    return HTTPException(
        status_code=409,
        detail=f"Approval is not pending (current status: {approval.status.value})",
    )


@dataclass(frozen=True)
class ResolvedDecision:
    """What a decision request means for one approval: its new status and choice."""

    status: ApprovalStatus
    option: str | None = None
    option_label: str | None = None

    @property
    def audit_action(self) -> AuditAction:
        """The audit action the decision records."""
        if self.status == ApprovalStatus.DECIDED:
            return AuditAction.DECIDE
        if self.status == ApprovalStatus.APPROVED:
            return AuditAction.APPROVE
        return AuditAction.REJECT

    @property
    def notification_event(self) -> NotificationEvent:
        """The notification event the decision fires."""
        if self.status == ApprovalStatus.DECIDED:
            return NotificationEvent.APPROVAL_DECIDED
        if self.status == ApprovalStatus.APPROVED:
            return NotificationEvent.APPROVAL_APPROVED
        return NotificationEvent.APPROVAL_REJECTED


def resolve_decision(
    approval: ApprovalRequest, request: ApprovalDecisionRequest
) -> ResolvedDecision:
    """Check ``request`` fits ``approval``'s kind and return what it decides.

    An approval takes ``approve`` or ``reject`` and no option. A decision
    request takes ``choose`` and one of the options it was created with. A
    request that does not fit answers 400, before anything is written.
    """
    if approval.kind == ApprovalKind.DECISION.value:
        if request.decision != "choose":
            raise HTTPException(
                status_code=400,
                detail="This is a decision request: answer it with 'choose' and an option",
            )
        labels = {o["id"]: o["label"] for o in approval.options}
        if not request.option or request.option not in labels:
            offered = ", ".join(labels) or "none"
            raise HTTPException(
                status_code=400,
                detail=f"Unknown option '{request.option or ''}' (offered: {offered})",
            )
        return ResolvedDecision(
            status=ApprovalStatus.DECIDED,
            option=request.option,
            option_label=labels[request.option],
        )

    if request.decision == "choose" or request.option is not None:
        raise HTTPException(
            status_code=400,
            detail="This is an approval: answer it with 'approve' or 'reject' and no option",
        )
    if request.decision == "approve":
        return ResolvedDecision(status=ApprovalStatus.APPROVED)
    return ResolvedDecision(status=ApprovalStatus.REJECTED)


def decision_signal_payload(
    approval: ApprovalRequest,
    request: ApprovalDecisionRequest,
    resolved: ResolvedDecision,
    principal: Principal,
) -> dict[str, Any]:
    """The ``approval_decision`` signal the workflow receives for a committed decision."""
    payload: dict[str, Any] = {
        "approval_id": str(approval.id),
        "decision": request.decision,
        "actor": principal.username,
        "comment": request.comment,
    }
    if resolved.option is not None:
        payload["option"] = resolved.option
        payload["option_label"] = resolved.option_label
    return payload


async def decide_pending_approval(
    db: AsyncSession,
    approval: ApprovalRequest,
    *,
    status: ApprovalStatus,
    comment: str | None,
    principal: Principal,
    org: OrgContext,
    chosen_option: str | None = None,
) -> None:
    """Record the decision and its audit entry, and commit, if ``approval`` is still pending.

    ``approval`` is the row the caller read and found pending. On return it
    holds the decided row. When another writer decided or expired it since
    that read, nothing is written and :func:`approval_not_pending` is raised
    with the row's current status. When the row is not in ``org``, nothing is
    written and :func:`approval_not_found` is raised, so the status of another
    organization's approval is never disclosed.
    """
    before_state = approval_snapshot(approval)
    result = await db.execute(
        update(ApprovalRequest)
        .where(
            ApprovalRequest.id == approval.id,
            org_filter(ApprovalRequest, org),
            ApprovalRequest.status == ApprovalStatus.PENDING,
        )
        .values(
            status=status,
            decided_at=datetime.now(UTC),
            # The decider is the authenticated principal; the request's actor
            # field is ignored.
            decided_by=principal.username,
            decision_comment=comment,
            chosen_option=chosen_option,
        )
        .returning(ApprovalRequest.id)
        # Copies the new values onto ``approval`` only when its row was
        # updated, so nothing has to be read back before the commit.
        .execution_options(synchronize_session="fetch")
    )
    if result.scalar_one_or_none() is None:
        await db.rollback()
        await db.refresh(approval)
        # A row still pending was left alone only because of the org filter.
        if approval.org_id != org.org_id or approval.status == ApprovalStatus.PENDING:
            raise approval_not_found()
        raise approval_not_pending(approval)

    # The audit entry commits with the decision, so the two never disagree.
    await emit_approval_audit(db, approval, before=before_state, actor=principal)
    await db.commit()
