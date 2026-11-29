# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit entries for flow Git data movement (pull from Git, push to Git).

One entry per operation, written when its ``GitSyncHistory`` row is final,
whatever the outcome: a pull that changed the draft, one that was skipped
as up to date, one rejected as a dirty-draft conflict, and one that failed
are all recorded, because each says something about where the flow's
definition came from. The entry is written through an independent session
so it lands even on the paths that raise.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ....audit import emit_audit_log_now
from ....models import FlowDefinition, GitSyncHistory

# GitSyncHistory.status -> audit outcome. A skipped operation is a success
# that changed nothing; the ``status`` detail keeps the distinction.
logger = logging.getLogger(__name__)

_OUTCOME_BY_STATUS: dict[str, AuditOutcome] = {
    "succeeded": AuditOutcome.SUCCESS,
    "skipped": AuditOutcome.SUCCESS,
    "conflict": AuditOutcome.CONFLICT,
    "failed": AuditOutcome.FAILURE,
}

_EVENT_BY_OPERATION: dict[str, tuple[str, AuditAction]] = {
    "pull": ("entity.git_pulled", AuditAction.SYNC),
    "push": ("entity.git_pushed", AuditAction.EXPORT),
}


async def record_git_sync_audit(
    db: AsyncSession,
    *,
    flow: FlowDefinition,
    history: GitSyncHistory,
    requested_by: str | None,
    trigger_source: str,
) -> None:
    """Record a finished pull or push against its flow; never raises.

    Callers invoke this from a ``finally``, so anything raised here would
    replace the failure the caller was already handling. An operation the
    map does not know is therefore logged and dropped rather than indexed
    into a KeyError.
    """
    known = _EVENT_BY_OPERATION.get(history.operation or "")
    if known is None:
        logger.warning(
            "Not recording git sync audit for unknown operation %r (history %s)",
            history.operation,
            history.id,
        )
        return
    event_type, action = known
    details: dict[str, Any] = {
        "operation": history.operation,
        "status": history.status,
        "trigger_source": trigger_source,
        "history_id": str(history.id),
        "git_repo_id": str(history.git_repo_id),
        "git_branch": history.git_branch,
        "git_path": history.git_path,
        "base_sha": history.base_sha,
        "remote_head_sha": history.remote_head_sha,
        "result_sha": history.result_sha,
        "sync_changes": history.changes_json or {},
        "error": history.error_message,
    }
    await emit_audit_log_now(
        event_type,
        action,
        _OUTCOME_BY_STATUS.get(history.status or "", AuditOutcome.FAILURE),
        AuditResourceType.FLOW,
        actor_sub=requested_by,
        extra_details=details,
        entity=flow,
        db=db,
    )
