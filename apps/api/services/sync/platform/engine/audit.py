# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit entries for platform sync operations.

Every export is recorded whether a person or the scheduler started it; ``trigger_source`` in the details says which, and
scheduled runs are attributed to ``system:scheduler`` by the audit
context the maintenance jobs bind.

The entry joins the engine's session, so it commits with the run state it
describes; callers that have already finalised the run keep ``commit=True``
so the entry is durable at once. An entry a rollback would lose is written to
the ``hegemony.audit`` log by the audit session guards, so nothing here needs
to swallow errors to protect the operation.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncTriggerSource

from .....audit import emit_audit_log
from .....models import PlatformSyncProfile, PlatformSyncRun


async def _emit_sync_operation_audit(
    db: AsyncSession,
    *,
    action: str,
    outcome: str,
    profile: PlatformSyncProfile,
    run: PlatformSyncRun | None,
    trigger_source: PlatformSyncTriggerSource,
    actor_sub: str | None,
    actor_username: str | None,
    message: str | None,
    commit: bool = True,
) -> None:
    """Record one sync operation (an export) against its profile."""
    await emit_audit_log(
        db=db,
        event_type="platform_sync.operation",
        action=action,
        outcome=outcome,
        resource_type="platform_sync_profile",
        resource_id=str(profile.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        entity=profile,
        extra_details={
            "profile_id": str(profile.id),
            "run_id": str(run.id) if run else None,
            "operation": action,
            "trigger_source": trigger_source.value,
            "git_repo_id": str(profile.git_repo_id),
            "git_branch": profile.branch,
            "git_path": profile.base_path,
            "status": run.status.value if run else None,
            "message": message,
        },
    )
    if commit:
        await db.commit()
