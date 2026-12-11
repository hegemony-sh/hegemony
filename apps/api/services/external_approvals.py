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
The decider is recorded as ``<provider>:<actor>``. A verdict on an approval
that is no longer pending changes nothing: the watcher only stops.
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
from ..schemas import ApprovalDecisionRequest, ExternalApprovalCheckPayload
from .approval_decisions import (
    decide_pending_approval,
    decision_signal_payload,
    finish_committed_decision,
    is_external,
    resolve_decision,
)
from .run_events import append_run_event

logger = logging.getLogger(__name__)

#: Kept in ``meta_json``: whether the last check's error was permanent, so a
#: change of it is reported once.
ERROR_PERMANENT_META_KEY = "external_error_permanent"

#: The decision request each verdict state stands for.
_DECISION_BY_STATE = {"approved": "approve", "rejected": "reject", "decided": "choose"}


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
    """The verdict as a decision request for ``approval``; 422 when it does not fit."""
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
    payload: ExternalApprovalCheckPayload,
) -> None:
    """Append a run event when the check's error state changed; nothing on a repeat."""
    error = payload.error
    permanent = bool(error) and payload.error_permanent
    provider = approval.external_provider
    attrs = {
        "approval_id": str(approval.id),
        "external_provider": provider,
        "external_ref": approval.external_ref,
    }
    if error is not None and (previous_error is None or permanent != previous_permanent):
        level = "error" if permanent else "warning"
        message = (
            f"Approval '{approval.title}': {provider} cannot be checked and will not be "
            f"retried: {error}"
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


async def record_external_check(
    db: AsyncSession,
    approval: ApprovalRequest,
    payload: ExternalApprovalCheckPayload,
    background_tasks: BackgroundTasks,
) -> ExternalCheckOutcome:
    """Record one check of an external ``approval`` and apply its verdict if it has one.

    409 for an approval a person in Hegemony decides, 422 for a verdict that
    does not fit the approval's kind or options (nothing is written then).
    """
    if not is_external(approval):
        raise HTTPException(
            status_code=409, detail="This approval is not decided by an external system"
        )
    pending = approval.status == ApprovalStatus.PENDING
    request = _verdict_request(approval, payload) if pending else None

    # Bookkeeping, committed on its own: it stands whatever the verdict does.
    previous_error = approval.external_error
    previous_permanent = bool((approval.meta_json or {}).get(ERROR_PERMANENT_META_KEY))
    if payload.ref is not None:
        approval.external_ref = payload.ref
    if payload.url is not None:
        approval.external_url = payload.url
    approval.external_checked_at = _as_utc(payload.checked_at)
    approval.external_error = payload.error
    permanent = bool(payload.error) and payload.error_permanent
    if permanent != previous_permanent:
        approval.meta_json = {**(approval.meta_json or {}), ERROR_PERMANENT_META_KEY: permanent}
    await _note_error_change(
        db,
        approval,
        previous_error=previous_error,
        previous_permanent=previous_permanent,
        payload=payload,
    )
    await db.commit()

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
    logger.info(
        "External approval decided: approval=%s provider=%s status=%s",
        approval.id,
        approval.external_provider,
        approval.status.value,
    )
    return ExternalCheckOutcome(status=approval.status, applied=True)
