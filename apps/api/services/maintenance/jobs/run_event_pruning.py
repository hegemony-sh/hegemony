# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that prunes old run events for terminal runs."""

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import Run, RunEvent
from ...statuses import TERMINAL_RUN_STATUSES
from .. import JobResult, get_rowcount


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Delete old RunEvent rows for terminal parent runs in bounded batches."""
    settings = get_settings()
    cutoff = now - timedelta(days=settings.maintenance_run_event_retention_days)
    scanned = 0
    affected = 0
    batches = 0

    for _ in range(settings.maintenance_run_event_pruning_max_batches):
        result = await db.execute(
            select(RunEvent.id)
            .join(Run, RunEvent.run_id == Run.id)
            .where(RunEvent.ts < cutoff)
            .where(Run.status.in_(list(TERMINAL_RUN_STATUSES)))
            .order_by(RunEvent.ts.asc())
            .limit(settings.maintenance_run_event_pruning_batch_size)
        )
        event_ids = list(result.scalars().all())
        if not event_ids:
            break

        delete_result = await db.execute(delete(RunEvent).where(RunEvent.id.in_(event_ids)))
        scanned += len(event_ids)
        deleted_count = get_rowcount(delete_result)
        affected += deleted_count if deleted_count is not None else len(event_ids)
        batches += 1

    return JobResult(scanned=scanned, affected=affected, notes={"batches": batches})
