# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that reconciles elapsed approval timeouts."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import cast, extract, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.types import Integer

from packages.core.enums import ApprovalStatus, AuditAction, EventKind, NotificationEvent
from packages.core.settings import get_settings

from ....models import ApprovalRequest
from ...approvals_audit import approval_snapshot, emit_approval_audit
from ...notifications import build_approval_context, trigger_notification_workflow
from ...run_events import append_run_event
from .. import JobResult, get_rowcount

logger = logging.getLogger(__name__)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Expire pending approvals whose DB timeout has elapsed.

    Temporal normally expires active approval steps itself. This job is a
    defensive reconciliation pass for DB drift or interrupted workflows.
    """
    settings = get_settings()
    now_epoch = int(now.timestamp())
    deadline_epoch = cast(extract("epoch", ApprovalRequest.requested_at), Integer) + cast(
        ApprovalRequest.timeout_seconds, Integer
    )
    result = await db.execute(
        select(ApprovalRequest)
        .options(selectinload(ApprovalRequest.run))
        .where(ApprovalRequest.status == ApprovalStatus.PENDING)
        .where(ApprovalRequest.timeout_seconds.is_not(None))
        .where(deadline_epoch <= now_epoch)
        .order_by(ApprovalRequest.requested_at.asc())
        .limit(settings.maintenance_approval_timeouts_batch_size)
    )
    approvals = list(result.scalars().all())

    affected = 0
    notification_errors: list[str] = []
    for approval in approvals:
        timeout_seconds = approval.timeout_seconds
        if timeout_seconds is None:
            continue
        requested_at = _as_utc(approval.requested_at)
        if requested_at + timedelta(seconds=timeout_seconds) > now:
            continue

        before_state = approval_snapshot(approval)
        update_result = await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == approval.id)
            .where(ApprovalRequest.status == ApprovalStatus.PENDING)
            .values(
                status=ApprovalStatus.EXPIRED,
                decided_at=now,
                decided_by="system",
                decision_comment="Timed out",
            )
        )
        if get_rowcount(update_result) != 1:
            continue

        # The row object is stale after the Core UPDATE; the after-state is
        # what that UPDATE wrote.
        await emit_approval_audit(
            db,
            approval,
            before=before_state,
            event="approval.expired",
            action=AuditAction.EXPIRE,
            after={
                **before_state,
                "status": ApprovalStatus.EXPIRED.value,
                "decided_at": now.isoformat(),
                "decided_by": "system",
                "decision_comment": "Timed out",
            },
            extra={"timeout_seconds": timeout_seconds, "maintenance_job": "approval_timeouts"},
        )
        await append_run_event(
            db,
            approval.run_id,
            step_run_id=approval.step_run_id,
            step_id=approval.step_id,
            kind=EventKind.ERROR,
            message=f"Approval '{approval.title}' timed out after {timeout_seconds} seconds",
            attrs={
                "approval_id": str(approval.id),
                "title": approval.title,
                "timeout_seconds": timeout_seconds,
                "maintenance_job": "approval_timeouts",
            },
            ts=now,
        )
        # Commit the expiration and domain event before starting the external
        # notification workflow so retries cannot emit duplicate notifications
        # for an approval that was never durably expired.
        await db.commit()
        affected += 1

        try:
            notification_result = await trigger_notification_workflow(
                run=approval.run,
                event=NotificationEvent.APPROVAL_EXPIRED.value,
                db=db,
                approval_context=build_approval_context(
                    approval,
                    status=ApprovalStatus.EXPIRED.value,
                    decided_by="system",
                    decision_comment="Timed out",
                ),
            )
            if "error" in notification_result:
                raise RuntimeError(str(notification_result["error"]))
        except Exception as exc:  # pragma: no cover - trigger function is best-effort
            logger.warning(
                "Approval expiry notification failed",
                extra={
                    "action": "approval_expiry_notification_failed",
                    "approval_id": str(approval.id),
                    "run_id": str(approval.run_id),
                    "step_id": approval.step_id,
                    "error": str(exc),
                },
            )
            notification_errors.append(f"approval_id={approval.id}: {exc}")

    notes: dict[str, object] = {}
    if notification_errors:
        notes["notification_errors"] = notification_errors
    return JobResult(scanned=len(approvals), affected=affected, notes=notes)
