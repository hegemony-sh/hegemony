# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that reconciles non-terminal runs with Temporal."""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import Run
from ...run_status_sync import sync_run_status_from_temporal
from ...statuses import SYNCABLE_RUN_STATUSES
from .. import JobResult

STALE_RUN_AGE_SECONDS = 60


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Sync stale non-terminal run rows from Temporal workflow state."""
    settings = get_settings()
    cutoff = now - timedelta(seconds=STALE_RUN_AGE_SECONDS)
    batch_size = settings.maintenance_run_status_sync_batch_size
    stale = (Run.status.in_(list(SYNCABLE_RUN_STATUSES)),) + (
        func.coalesce(Run.started_at, Run.created_at) <= cutoff,
    )
    # Runs can stay unfinished for days (waiting for an approval or for a
    # maintenance window). With more of them than one batch holds, always
    # taking the oldest would never reach the newer ones, so each tick starts
    # the batch somewhere else in the list; the tick's own milliseconds spread
    # the starts evenly.
    total = await db.scalar(select(func.count()).select_from(Run).where(*stale)) or 0
    offset = 0 if total <= batch_size else int(now.timestamp() * 1000) % (total - batch_size + 1)
    result = await db.execute(
        select(Run)
        .where(*stale)
        .order_by(Run.created_at.asc(), Run.id.asc())
        .offset(offset)
        .limit(batch_size)
    )
    runs = list(result.scalars().all())

    affected = 0
    for run_model in runs:
        old_status = run_model.status
        old_error = run_model.error_message
        old_finished_at = run_model.finished_at
        await sync_run_status_from_temporal(run_model, db, commit=False)
        if (
            run_model.status != old_status
            or run_model.error_message != old_error
            or run_model.finished_at != old_finished_at
        ):
            affected += 1

    return JobResult(scanned=len(runs), affected=affected)
