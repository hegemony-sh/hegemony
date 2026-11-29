# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Async push dispatcher.

Claims queued git_sync_history rows and executes push operations
in the background. Uses FOR UPDATE SKIP LOCKED for concurrency safety.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ....models import FlowDefinition, GitSyncHistory
from ....tenancy import current_org_id

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
BACKOFF_CAP_MINUTES = 30


async def _resolve_flow_org_id(db: AsyncSession, flow_id: UUID) -> UUID | None:
    """Return the owning org of ``flow_id`` (ignoring soft-delete), or None.

    The dispatcher runs unscoped, so the push below must be confined to the
    flow's own organization before any org-scoped resource (notification
    subscriptions, secrets, variables) is serialized into Git — otherwise a
    push for one tenant would pull in another tenant's resources that happen to
    share a flow name.
    """
    return (
        await db.execute(select(FlowDefinition.org_id).where(FlowDefinition.id == flow_id))
    ).scalar_one_or_none()


async def claim_and_process_one(db: AsyncSession) -> bool:
    """Claim one queued push job and execute it.

    Returns True if a job was processed, False if queue is empty.
    """
    now = datetime.now(UTC)

    # Claim a queued row
    result = await db.execute(
        select(GitSyncHistory)
        .where(
            GitSyncHistory.status == "queued",
            (GitSyncHistory.next_retry_at.is_(None)) | (GitSyncHistory.next_retry_at <= now),
        )
        .order_by(GitSyncHistory.next_retry_at.asc().nulls_first())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    row = result.scalar_one_or_none()
    if not row:
        return False

    row.status = "running"
    row.started_at = now
    row.attempt_count += 1
    await db.flush()

    try:
        from .push import push_flow_to_git

        if not row.flow_id:
            row.status = "failed"
            row.error_message = "No flow_id on queued push"
            row.finished_at = datetime.now(UTC)
            await db.commit()
            return True

        org_id = await _resolve_flow_org_id(db, row.flow_id)
        if org_id is None:
            row.status = "failed"
            row.error_message = "Flow for queued push no longer exists"
            row.finished_at = datetime.now(UTC)
            await db.commit()
            return True

        org_token = current_org_id.set(org_id)
        try:
            push_result = await push_flow_to_git(
                db,
                flow_id=row.flow_id,
                force=False,
                requested_by=row.requested_by,
                trigger_source="system",
                existing_history_id=row.id,
            )
            # push_flow_to_git may have already finalized the history row
            # (e.g. status=skipped when nothing to commit). Only overwrite if
            # the row is still "running".
            if row.status == "running":
                row.status = "succeeded"
                row.result_sha = push_result.get("pushed_sha")
                row.finished_at = datetime.now(UTC)
            await db.commit()
        finally:
            current_org_id.reset(org_token)

    except Exception as e:
        error_msg = str(e)[:2000]
        row.finished_at = datetime.now(UTC)

        # Classify error for retry decisions
        status_code: int | None = getattr(getattr(e, "response", None), "status_code", None)
        if status_code is None and hasattr(e, "status_code"):
            status_code = e.status_code  # type: ignore[union-attr]

        detail = getattr(e, "detail", None)
        detail_text = ""
        detail_code = ""
        if isinstance(detail, dict):
            detail_text = str(detail.get("message") or detail)
            detail_code = str(detail.get("code") or "")
        elif detail is not None:
            detail_text = str(detail)

        combined_error = " ".join(
            part for part in [error_msg, detail_text, detail_code] if part
        ).lower()
        is_operation_in_progress = (
            detail_code.upper() == "OPERATION_IN_PROGRESS"
            or "operation_in_progress" in combined_error
            or "operation in progress" in combined_error
        )

        is_conflict = status_code == 409 or (
            status_code is None and ("409" in error_msg or "conflict" in error_msg.lower())
        )
        if is_operation_in_progress:
            is_conflict = False

        if status_code is not None:
            is_transient = status_code >= 500 or status_code == 429
        else:
            is_transient = isinstance(e, (OSError, TimeoutError, ConnectionError))

        is_retryable = (
            (is_operation_in_progress or is_transient)
            and not is_conflict
            and row.attempt_count < MAX_ATTEMPTS
        )

        if is_retryable:
            backoff = min(2 ** (row.attempt_count - 1), BACKOFF_CAP_MINUTES)
            row.status = "queued"
            row.next_retry_at = datetime.now(UTC) + timedelta(minutes=backoff)
            row.error_message = error_msg
        elif is_conflict:
            row.status = "conflict"
            row.error_message = error_msg
        else:
            row.status = "failed"
            row.error_message = error_msg

        await db.commit()
        logger.warning(
            "async_push_attempt_failed",
            extra={
                "history_id": str(row.id),
                "attempt": row.attempt_count,
                "retryable": is_retryable,
                "error": error_msg[:200],
            },
        )

    return True


async def run_dispatcher_loop(
    get_db_session, *, interval: float = 5.0, error_backoff: float = 1.0
) -> None:
    """Background loop that processes the async push queue.

    get_db_session should be an async callable returning an AsyncSession.
    On unexpected errors, sleep for ``error_backoff`` seconds (shorter than
    ``interval``) so transient infrastructure issues recover quickly.
    """
    logger.info("git_sync_queue_dispatcher_started")
    while True:
        try:
            async with get_db_session() as db:
                processed = await claim_and_process_one(db)
            if not processed:
                await asyncio.sleep(interval)
        except Exception:
            logger.exception("git_sync_queue_dispatcher_error")
            await asyncio.sleep(error_backoff)
