# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's reports of an external approval's checks, and the verdicts they carry.

Hegemony is never reachable from outside, so an external system (Jira,
ServiceNow) never calls in. A hidden watcher step in the run asks the approval
provider on a schedule and reports every check here
(``POST /internal/approvals/{approval_id}/external-check``). Each report
updates the row's bookkeeping: the ticket reference and link, when it was
checked, and the error of a failed check. The first failure, a failure turning
permanent (or no longer), and the recovery are appended to the run's event log
once each, so a repeated error does not flood it.

A report with a verdict decides a pending approval exactly as a person's
decision does (:mod:`apps.api.services.approval_decisions`): the same
race-safe UPDATE, an audit entry, the workflow signal and the notification.
The decider is recorded as ``<provider>:<actor>``. A verdict that does not
fit the approval (a rejection of a decision, an option it does not offer) is
not applied: it is recorded as the check's permanent error, so people see why
the approval still waits. A verdict on an approval that is no longer pending
changes nothing: the watcher only stops. The one
exception is a decision whose workflow signal failed, the provider's or an
admin's override: the next report sends the saved decision again
(:func:`_redeliver_decision`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import ApprovalStatus, EventKind

from ..models import ApprovalRequest, Run
from ..schemas import (
    MAX_EXTERNAL_ERROR_LENGTH,
    ApprovalDecisionRequest,
    ExternalApprovalCheckPayload,
)
from .approval_decisions import (
    EXTERNAL_SIGNAL_SENT_META_KEY,
    decide_pending_approval,
    decision_signal_payload,
    finish_committed_decision,
    is_external,
    mark_external_signal_sent,
    resolve_decision,
)
from .run_events import append_run_event

logger = logging.getLogger(__name__)

#: Kept in ``meta_json``: whether the last check's error was permanent, so a
#: change of it is reported once.
ERROR_PERMANENT_META_KEY = "external_error_permanent"

#: Kept in ``meta_json``: the workflow was told about the decision, the
#: provider's or an override. Until then the next report re-sends the signal
#: (and the notification).
SIGNAL_SENT_META_KEY = EXTERNAL_SIGNAL_SENT_META_KEY

#: The decision request each verdict state stands for.
_DECISION_BY_STATE = {"approved": "approve", "rejected": "reject", "decided": "choose"}

#: The decision request a saved decision stands for, to tell the workflow again.
_DECISION_BY_STATUS = {
    ApprovalStatus.APPROVED: "approve",
    ApprovalStatus.REJECTED: "reject",
    ApprovalStatus.DECIDED: "choose",
}


@dataclass(frozen=True)
class ExternalCheckOutcome:
    """The approval's status after a check, and whether the check's verdict decided it."""

    status: ApprovalStatus
    applied: bool


def _as_utc(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def _verdict_request(
    approval: ApprovalRequest, payload: ExternalApprovalCheckPayload
) -> ApprovalDecisionRequest | None:
    """The verdict as a decision request for ``approval``; HTTPException when it does not fit.

    :func:`record_external_check` records the exception's detail as the
    check's error rather than answering with it.
    """
    verdict = payload.verdict
    if verdict is None:
        return None
    request = ApprovalDecisionRequest(
        decision=_DECISION_BY_STATE[verdict.state],
        option=verdict.option if verdict.state == "decided" else None,
        comment=verdict.comment,
    )
    if verdict.state != "decided" and verdict.option is not None:
        raise HTTPException(status_code=422, detail="Only a 'decided' verdict names an option")
    try:
        resolve_decision(approval, request)
    except HTTPException as refused:
        raise HTTPException(status_code=422, detail=refused.detail) from refused
    return request


async def _note_error_change(
    db: AsyncSession,
    approval: ApprovalRequest,
    *,
    previous_error: str | None,
    previous_permanent: bool,
    error: str | None,
    permanent: bool,
) -> None:
    """Append a run event when the check's error state changed; nothing on a repeat."""
    provider = approval.external_provider
    attrs = {
        "approval_id": str(approval.id),
        "external_provider": provider,
        "external_ref": approval.external_ref,
    }
    if error is not None and (previous_error is None or permanent != previous_permanent):
        level = "error" if permanent else "warning"
        message = (
            f"Approval '{approval.title}': {provider} cannot be checked; checking it "
            f"again less often until it works: {error}"
            if permanent
            else f"Approval '{approval.title}': checking {provider} failed, retrying: {error}"
        )
        kind = EventKind.ERROR if permanent else EventKind.LOG
        attrs |= {"level": level, "error": error, "error_permanent": permanent}
    elif error is None and previous_error is not None:
        kind = EventKind.LOG
        message = f"Approval '{approval.title}': checking {provider} works again"
        attrs |= {"level": "info"}
    else:
        return
    await append_run_event(
        db,
        approval.run_id,
        kind=kind,
        message=message,
        step_run_id=approval.step_run_id,
        step_id=approval.step_id,
        attrs=attrs,
    )


def _undelivered_decision(approval: ApprovalRequest) -> bool:
    """Whether ``approval`` was decided and the workflow may never have heard it.

    The decision's own write marks it undelivered (False), and a signal that
    gets through marks it delivered: the provider's decision and an admin's
    override alike. An override's failed signal cannot be retried by its
    route (the approval is no longer pending there), so the watch's next
    report delivers it.
    """
    return (
        approval.status in _DECISION_BY_STATUS
        and (approval.meta_json or {}).get(SIGNAL_SENT_META_KEY) is False
    )


async def _redeliver_decision(
    db: AsyncSession, approval: ApprovalRequest, background_tasks: BackgroundTasks
) -> None:
    """Signal the workflow again with the saved decision (never re-decide it).

    The first signal failed after the decision was committed (the route
    answered 500). The watch reports again, whatever the external system says
    now, and this retries the delivery from the saved decision, the
    provider's or an override: no second decision and no second decision
    audit entry. A signal that fails again answers 500 again.
    """
    request = ApprovalDecisionRequest(
        decision=_DECISION_BY_STATUS[ApprovalStatus(approval.status)],
        option=approval.chosen_option if approval.status == ApprovalStatus.DECIDED else None,
        comment=approval.decision_comment,
    )
    resolved = resolve_decision(approval, request)
    actor = approval.decided_by or f"{approval.external_provider}:unknown"
    workflow_id = await db.scalar(select(Run.workflow_id).where(Run.id == approval.run_id))
    await finish_committed_decision(
        db,
        approval,
        workflow_id=workflow_id,
        signal_payload=decision_signal_payload(approval, request, resolved, actor),
        resolved=resolved,
        background_tasks=background_tasks,
    )
    await mark_external_signal_sent(db, approval)
    logger.info(
        "Re-sent external approval decision: approval=%s provider=%s",
        approval.id,
        approval.external_provider,
    )


async def record_external_check(
    db: AsyncSession,
    approval: ApprovalRequest,
    payload: ExternalApprovalCheckPayload,
    background_tasks: BackgroundTasks,
) -> ExternalCheckOutcome:
    """Record one check of an external ``approval`` and apply its verdict if it has one.

    409 for an approval a person in Hegemony decides, 403 for a report from
    any step run but the approval's own (nothing is written then). A verdict
    that does not fit the approval's kind or options is not applied: it is
    recorded as the check's permanent error, and the approval still waits.

    The row is re-read under a lock before it is written: an override that
    commits meanwhile is seen (its undelivered-decision mark in ``meta_json``
    is kept), and the override's own write waits for this one.
    """
    if not is_external(approval):
        raise HTTPException(
            status_code=409, detail="This approval is not decided by an external system"
        )
    if approval.step_run_id is None or payload.step_run_id != approval.step_run_id:
        # Only the watch the workflow started under the approval's own step
        # run may report: a watch step placed anywhere else (another run,
        # another node) must not decide it. Nothing is written.
        raise HTTPException(
            status_code=403, detail="This report does not come from the approval's own step"
        )
    # meta_json is rewritten whole below: read the row as it is now, and keep
    # a concurrent decision's write waiting until this one commits.
    await db.refresh(approval, with_for_update=True)
    pending = approval.status == ApprovalStatus.PENDING
    request: ApprovalDecisionRequest | None = None
    error = payload.error
    permanent = bool(error) and payload.error_permanent
    if pending:
        try:
            request = _verdict_request(approval, payload)
        except HTTPException as refused:
            # Applying it would fail on every check. Say so on the approval,
            # where people look, instead of refusing the report: the watch
            # cannot tell a refusal from an outage and would retry unseen.
            verdict_state = payload.verdict.state if payload.verdict else "verdict"
            error = (
                f"{approval.external_provider} answered '{verdict_state}', which this "
                f"approval cannot take: {refused.detail}"
            )[:MAX_EXTERNAL_ERROR_LENGTH]
            permanent = True
            logger.warning(
                "External approval verdict not applied: approval=%s provider=%s (%s)",
                approval.id,
                approval.external_provider,
                refused.detail,
            )

    # Bookkeeping, committed on its own: it stands whatever the verdict does.
    previous_error = approval.external_error
    previous_permanent = bool((approval.meta_json or {}).get(ERROR_PERMANENT_META_KEY))
    if payload.ref is not None:
        approval.external_ref = payload.ref
    if payload.url is not None:
        approval.external_url = payload.url
    approval.external_checked_at = _as_utc(payload.checked_at)
    approval.external_error = error
    if permanent != previous_permanent:
        approval.meta_json = {**(approval.meta_json or {}), ERROR_PERMANENT_META_KEY: permanent}
    await _note_error_change(
        db,
        approval,
        previous_error=previous_error,
        previous_permanent=previous_permanent,
        error=error,
        permanent=permanent,
    )
    await db.commit()

    if not pending:
        if _undelivered_decision(approval):
            await _redeliver_decision(db, approval, background_tasks)
        return ExternalCheckOutcome(status=approval.status, applied=False)
    if request is None or payload.verdict is None:
        return ExternalCheckOutcome(status=approval.status, applied=False)

    verdict = payload.verdict
    resolved = resolve_decision(approval, request)
    actor = f"{approval.external_provider}:{verdict.actor or 'unknown'}"
    try:
        await decide_pending_approval(
            db,
            approval,
            status=resolved.status,
            comment=request.comment,
            org=approval.org_id,
            actor_name=actor,
            chosen_option=resolved.option,
            audit_extra={
                "external_provider": approval.external_provider,
                "external_ref": approval.external_ref,
                "external_actor": verdict.actor,
                "external_decided_at": (
                    _as_utc(verdict.decided_at).isoformat() if verdict.decided_at else None
                ),
            },
        )
    except HTTPException as refused:
        # A person (an override) or the timeout got there first.
        if refused.status_code != 409:
            raise
        return ExternalCheckOutcome(status=approval.status, applied=False)

    workflow_id = await db.scalar(select(Run.workflow_id).where(Run.id == approval.run_id))
    await finish_committed_decision(
        db,
        approval,
        workflow_id=workflow_id,
        signal_payload=decision_signal_payload(approval, request, resolved, actor),
        resolved=resolved,
        background_tasks=background_tasks,
    )
    await mark_external_signal_sent(db, approval)
    logger.info(
        "External approval decided: approval=%s provider=%s status=%s",
        approval.id,
        approval.external_provider,
        approval.status.value,
    )
    return ExternalCheckOutcome(status=approval.status, applied=True)
