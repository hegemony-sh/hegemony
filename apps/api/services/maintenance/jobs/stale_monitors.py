# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that stops monitor rows for terminal parent runs."""

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import MonitorStatus
from packages.core.settings import get_settings

from ....models import Monitor, Run
from ...statuses import NON_TERMINAL_MONITOR_STATUSES, TERMINAL_RUN_STATUSES
from .. import JobResult, get_rowcount


def _as_utc(dt: datetime) -> datetime:
    """Normalize datetimes to timezone-aware UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Mark stale monitors stopped when their parent run is terminal."""
    settings = get_settings()
    result = await db.execute(
        select(Monitor.id)
        .join(Run, Monitor.run_id == Run.id)
        .where(Monitor.status.in_(list(NON_TERMINAL_MONITOR_STATUSES)))
        .where(Run.status.in_(list(TERMINAL_RUN_STATUSES)))
        .order_by(Monitor.created_at.asc())
        .limit(settings.maintenance_stale_monitors_batch_size)
    )
    monitor_ids = list(result.scalars().all())
    if not monitor_ids:
        return JobResult(scanned=0, affected=0)

    update_result = await db.execute(
        update(Monitor)
        .where(Monitor.id.in_(monitor_ids))
        .where(Monitor.status.in_(list(NON_TERMINAL_MONITOR_STATUSES)))
        .values(status=MonitorStatus.STOPPED, stopped_at=_as_utc(now))
    )
    return JobResult(scanned=len(monitor_ids), affected=get_rowcount(update_result) or 0)
