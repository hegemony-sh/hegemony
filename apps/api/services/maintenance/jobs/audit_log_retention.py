# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that applies the audit log retention window.

A no-op while ``HEGEMONY_AUDIT_RETENTION_DAYS`` is unset (keep forever). The
deletion itself is recorded as an ``audit_log.pruned`` entry attributed to
``system:maintenance``; see :func:`apps.api.audit.cleanup_old_audit_logs`.
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....audit import cleanup_old_audit_logs
from .. import JobResult


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Delete audit entries older than the retention window, in bounded batches."""
    settings = get_settings()
    if settings.audit_retention_days is None:
        return JobResult(notes={"retention_days": None, "skipped": "retention not configured"})

    result = await cleanup_old_audit_logs(
        db,
        now=now,
        batch_size=settings.maintenance_audit_log_retention_batch_size,
        max_batches=settings.maintenance_audit_log_retention_max_batches,
    )
    return JobResult(
        scanned=result.deleted,
        affected=result.deleted,
        notes={
            "retention_days": result.retention_days,
            "batches": result.batches,
            "cutoff": result.cutoff.isoformat() if result.cutoff else None,
        },
    )
