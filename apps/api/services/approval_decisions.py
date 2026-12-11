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

The worker's report of an external system's verdict
(``POST /internal/approvals/{approval_id}/external-check``) decides through the
same UPDATE, with the provider's actor in place of a principal. All three then
finish alike (:func:`finish_committed_decision`): signal the workflow, record a
failed signal, and dispatch the notification.

An approval that an external system decides (``source`` ``external``) takes a
person's decision only through the override route, whose action
(``approval:override``) the RBAC middleware enforces with its step-up
setting (:func:`check_human_may_decide`); that decision is recorded as an
override.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.approval_providers import get_approval_provider
from packages.core.enums import (
    ApprovalKind,
    ApprovalSource,
    ApprovalStatus,
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    NotificationEvent,
)

from ..audit import emit_audit_log_now
from ..auth.principal import Principal
from ..models import ApprovalRequest, Run
from ..schemas import ApprovalDecisionRequest
from ..temporal_client import get_temporal_client
from ..tenancy import OrgContext
from ..tenancy_orm import org_filter
from .approvals_audit import approval_snapshot, emit_approval_audit
from .notifications import build_approval_context, trigger_notification_workflow

logger = logging.getLogger(__name__)

#: The route of ``approval:override``. A person's decision on an external
#: approval is allowed to whoever may call it, so an allocation of the action
#: moves both with it.
OVERRIDE_ROUTE = "/approvals/{approval_id}/override"

SIGNAL_FAILED_DETAIL = "Approval decision saved, but workflow notification failed."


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
    actor: str,
) -> dict[str, Any]:
    """The ``approval_decision`` signal the workflow receives for a committed decision."""
    payload: dict[str, Any] = {
        "approval_id": str(approval.id),
        "decision": request.decision,
        "actor": actor,
        "comment": request.comment,
    }
    if resolved.option is not None:
        payload["option"] = resolved.option
        payload["option_label"] = resolved.option_label
    return payload


#: The decision request a saved decision stands for, to tell the workflow again.
DECISION_BY_STATUS = {
    ApprovalStatus.APPROVED: "approve",
    ApprovalStatus.REJECTED: "reject",
    ApprovalStatus.DECIDED: "choose",
}


def saved_decision(approval: ApprovalRequest) -> tuple[dict[str, Any], ResolvedDecision] | None:
    """The ``approval_decision`` signal for ``approval``'s saved decision, and what it decides.

    None while ``approval`` is undecided (pending, expired or cancelled).

    Rebuilt from the row, never decided again: the watch's re-send uses it
    after a failed signal, and the expiry route returns it to a workflow that
    timed out on a decision it never heard.
    """
    decision = DECISION_BY_STATUS.get(ApprovalStatus(approval.status))
    if decision is None:
        return None
    request = ApprovalDecisionRequest(
        decision=decision,
        option=approval.chosen_option if approval.status == ApprovalStatus.DECIDED else None,
        comment=approval.decision_comment,
    )
    resolved = resolve_decision(approval, request)
    if approval.decided_by:
        actor = approval.decided_by
    elif approval.external_provider:
        actor = f"{approval.external_provider}:unknown"
    else:
        actor = "unknown"
    return decision_signal_payload(approval, request, resolved, actor), resolved


#: Kept in ``meta_json`` of an external approval once decided: False until the
#: workflow is told about the decision, then True. While False, the watch's
#: next report re-sends the signal
#: (:func:`apps.api.services.external_approvals.record_external_check`).
EXTERNAL_SIGNAL_SENT_META_KEY = "external_signal_sent"


async def mark_external_signal_sent(db: AsyncSession, approval: ApprovalRequest) -> None:
    """Record that the workflow heard ``approval``'s decision, so it is not sent again."""
    approval.meta_json = {**(approval.meta_json or {}), EXTERNAL_SIGNAL_SENT_META_KEY: True}
    await db.commit()


async def decide_pending_approval(
    db: AsyncSession,
    approval: ApprovalRequest,
    *,
    status: ApprovalStatus,
    comment: str | None,
    org: OrgContext | UUID,
    principal: Principal | None = None,
    actor_name: str | None = None,
    chosen_option: str | None = None,
    audit_extra: dict[str, Any] | None = None,
) -> None:
    """Record the decision and its audit entry, and commit, if ``approval`` is still pending.

    ``approval`` is the row the caller read and found pending. On return it
    holds the decided row. When another writer decided or expired it since
    that read, nothing is written and :func:`approval_not_pending` is raised
    with the row's current status. When the row is not in ``org``, nothing is
    written and :func:`approval_not_found` is raised, so the status of another
    organization's approval is never disclosed.

    The decider is ``principal`` (a person) or, with no principal,
    ``actor_name`` (an external system's actor, as ``<provider>:<actor>``);
    it is recorded as ``decided_by`` and as the audit entry's actor.
    ``audit_extra`` goes into the entry's details.
    """
    if principal is not None:
        decided_by = principal.username
    elif actor_name:
        decided_by = actor_name
    else:
        raise ValueError("decide_pending_approval needs a principal or an actor_name")
    before_state = approval_snapshot(approval)
    meta_update: dict[str, Any] = {}
    if is_external(approval):
        # An external approval's decision is undelivered until its signal gets
        # through; the watch's next report re-sends it until then. meta_json
        # is written whole, so merge into the row as it is now, locked: a
        # check report writing it at the same moment either commits first
        # (and is kept) or waits for this decision.
        current_meta = await db.scalar(
            select(ApprovalRequest.meta_json)
            .where(ApprovalRequest.id == approval.id)
            .with_for_update()
        )
        base_meta = current_meta if isinstance(current_meta, dict) else approval.meta_json
        meta_update["meta_json"] = {**(base_meta or {}), EXTERNAL_SIGNAL_SENT_META_KEY: False}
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
            # The decider is the authenticated principal (or the external
            # system's actor); the request's actor field is ignored.
            decided_by=decided_by,
            decision_comment=comment,
            chosen_option=chosen_option,
            **meta_update,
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
        org_id = org.org_id if isinstance(org, OrgContext) else org
        if approval.org_id != org_id or approval.status == ApprovalStatus.PENDING:
            raise approval_not_found()
        raise approval_not_pending(approval)

    # The audit entry commits with the decision, so the two never disagree.
    if principal is not None:
        await emit_approval_audit(
            db, approval, before=before_state, actor=principal, extra=audit_extra
        )
    else:
        await emit_approval_audit(
            db,
            approval,
            before=before_state,
            actor_sub=decided_by,
            actor_username=decided_by,
            extra=audit_extra,
        )
    await db.commit()


async def dispatch_approval_notification(
    run_id: UUID | None, event: str, approval_context: dict[str, Any]
) -> None:
    """Start the notification workflow for an approval event; a background task.

    It opens a session of its own, apart from the request's, and never raises:
    a notification that fails is logged and leaves the decision as it is.
    """
    from ..db import async_session_factory

    if not run_id:
        return
    try:
        async with async_session_factory() as bg_db:
            run = (await bg_db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
            if run:
                await trigger_notification_workflow(
                    run=run, event=event, db=bg_db, approval_context=approval_context
                )
                logger.info("Triggered approval notification workflow: event=%s", event)
    except Exception:
        logger.exception(
            "Approval notification dispatch failed: run_id=%s, event=%s", run_id, event
        )


async def finish_committed_decision(
    db: AsyncSession,
    approval: ApprovalRequest,
    *,
    workflow_id: str | None,
    signal_payload: dict[str, Any],
    resolved: ResolvedDecision,
    background_tasks: BackgroundTasks,
) -> None:
    """Tell the workflow about a committed decision, then schedule its notification.

    Call it right after :func:`decide_pending_approval`. The signal goes only
    once the decision is durable, so a write the database refuses can never
    reach the workflow, and before anything else touches the database, so a
    later failure cannot keep the workflow waiting. A signal that fails is
    recorded as ``approval.signal_failed`` and answered with 500: the decision
    stays saved. With no ``workflow_id`` there is nothing to signal.
    """
    if workflow_id:
        try:
            client = await get_temporal_client()
            handle = client.get_workflow_handle(workflow_id)
            await handle.signal("approval_decision", signal_payload)
            logger.info(
                "Sent approval decision signal: workflow=%s, approval=%s, decision=%s",
                workflow_id,
                approval.id,
                signal_payload.get("decision"),
            )
        except Exception as e:
            logger.error(
                "Failed to signal workflow for approval decision: approval=%s (%s)",
                approval.id,
                type(e).__name__,
            )
            # The decision is already durable (committed); record that the
            # workflow never heard about it instead of pretending to roll back.
            await emit_audit_log_now(
                event_type="approval.signal_failed",
                action=resolved.audit_action,
                outcome=AuditOutcome.FAILURE,
                resource_type=AuditResourceType.APPROVAL,
                entity=approval,
                extra_details={
                    "stage": "temporal_signal",
                    "run_id": str(approval.run_id),
                    "code": "APPROVAL_SIGNAL_FAILED",
                },
                db=db,
            )
            raise HTTPException(status_code=500, detail=SIGNAL_FAILED_DETAIL) from e

    await db.refresh(approval)
    background_tasks.add_task(
        dispatch_approval_notification,
        approval.run_id,
        resolved.notification_event.value,
        build_approval_context(approval),
    )


# ---------------------------------------------------------------------------
# A person's decision on an approval an external system decides
# ---------------------------------------------------------------------------


def is_external(approval: ApprovalRequest) -> bool:
    """Whether an external system decides ``approval``."""
    return approval.source == ApprovalSource.EXTERNAL.value


def external_decider_label(approval: ApprovalRequest) -> str:
    """``<Provider title> (<ref>)``, or ``<provider id>`` when the provider is unknown."""
    provider_id = approval.external_provider or "external system"
    try:
        title = getattr(get_approval_provider(provider_id), "title", "") or provider_id
    except KeyError:
        title = provider_id
    return f"{title} ({approval.external_ref})" if approval.external_ref else title


def check_human_may_decide(approval: ApprovalRequest, *, via_override: bool) -> bool:
    """Whether a person's decision on ``approval`` is an override; 403 if not allowed.

    An internal approval: ``False``, decided as usual. An external one is
    decided by a person only through the override route (``via_override``),
    which the RBAC middleware guards with ``approval:override`` and that
    action's step-up setting; the decision is then an override (``True``).
    The ordinary decision routes refuse it with 403: deciding it there would
    pass only ``approval:decide``'s checks.
    """
    if not is_external(approval):
        return False
    if not via_override:
        raise HTTPException(
            status_code=403,
            detail=(
                f"This approval is decided by {external_decider_label(approval)}; "
                "only an admin can override it in Hegemony, with "
                + OVERRIDE_ROUTE.format(approval_id=approval.id)
            ),
        )
    return True


def override_request(
    approval: ApprovalRequest, request: ApprovalDecisionRequest
) -> ApprovalDecisionRequest:
    """``request`` with a comment that says the decision overrode the external system."""
    note = f"Overridden in Hegemony (external approval: {external_decider_label(approval)})"
    comment = f"{note}: {request.comment}" if request.comment else note
    return request.model_copy(update={"comment": comment})


def override_audit_extra(approval: ApprovalRequest) -> dict[str, Any]:
    """The audit details that mark a person's decision as an override."""
    return {
        "override": True,
        "external_provider": approval.external_provider,
        "external_ref": approval.external_ref,
    }


async def decide_as_person(
    db: AsyncSession,
    approval: ApprovalRequest,
    request: ApprovalDecisionRequest,
    *,
    principal: Principal,
    org: OrgContext,
    workflow_id: str | None,
    background_tasks: BackgroundTasks,
    via_override: bool = False,
) -> None:
    """Decide ``approval``, read pending, as ``principal``; then signal and notify.

    What the decision routes and the override route do once they found the
    approval pending. A decision on an approval an external system decides
    is an override: taken only through the override route (``via_override``,
    403 otherwise) and recorded as one, in the comment and in the audit
    entry's details. Its delivery is recorded too: if the signal fails, the
    approval's watch re-sends the saved override at its next check.
    """
    override = check_human_may_decide(approval, via_override=via_override)
    if override:
        request = override_request(approval, request)
    resolved = resolve_decision(approval, request)
    # Decides only while the row is still pending, so of two approvers at the
    # same moment one gets 409 here and sends no signal.
    await decide_pending_approval(
        db,
        approval,
        status=resolved.status,
        comment=request.comment,
        principal=principal,
        org=org,
        chosen_option=resolved.option,
        audit_extra=override_audit_extra(approval) if override else None,
    )
    await finish_committed_decision(
        db,
        approval,
        workflow_id=workflow_id,
        signal_payload=decision_signal_payload(approval, request, resolved, principal.username),
        resolved=resolved,
        background_tasks=background_tasks,
    )
    if override:
        await mark_external_signal_sent(db, approval)
