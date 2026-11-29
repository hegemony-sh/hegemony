# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that applies the inventory sync history retention window.

Every provider sync writes one ``inventory_sync_history`` row: 48 a day per
provider at the default interval, and nothing removed them. Rows older than
``HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS`` go in bounded batches, with
two exceptions the window never overrides: the newest
``HEGEMONY_INVENTORY_SYNC_HISTORY_KEEP_LAST`` rows of each provider stay
however old they are, so a provider that has not synced in months keeps the
record of what happened last, and a ``running`` row is never deleted, because
the run that owns it will still write to it.

Nothing is committed here; the maintenance runner commits the pass.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import InventorySyncHistory
from .. import JobResult, get_rowcount


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Delete history rows past the window, keeping each provider's newest and any running row."""
    settings = get_settings()
    retention_days = int(settings.inventory_sync_history_retention_days)
    if retention_days <= 0:
        return JobResult(notes={"retention_days": retention_days, "skipped": "retention disabled"})
    keep_last = int(settings.inventory_sync_history_keep_last)
    batch_size = int(settings.maintenance_inventory_sync_history_retention_batch_size)
    max_batches = int(settings.maintenance_inventory_sync_history_retention_max_batches)
    cutoff = now - timedelta(days=retention_days)

    # Rank every row within its provider, newest first; anything ranked past
    # keep_last is outside the protected tail. Ranked over the whole table
    # rather than the expired part, so the newest rows count whether or not
    # they are themselves past the cutoff.
    ranked = select(
        InventorySyncHistory.id.label("id"),
        func.row_number()
        .over(
            partition_by=InventorySyncHistory.provider_config_id,
            order_by=(InventorySyncHistory.started_at.desc(), InventorySyncHistory.id.desc()),
        )
        .label("rank"),
    ).subquery()

    deleted = 0
    batches = 0
    for _ in range(max_batches):
        ids = (
            (
                await db.execute(
                    select(InventorySyncHistory.id)
                    .join(ranked, ranked.c.id == InventorySyncHistory.id)
                    .where(InventorySyncHistory.started_at < cutoff)
                    .where(InventorySyncHistory.status != "running")
                    .where(ranked.c.rank > keep_last)
                    .order_by(InventorySyncHistory.started_at.asc(), InventorySyncHistory.id.asc())
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        result = await db.execute(
            delete(InventorySyncHistory).where(InventorySyncHistory.id.in_(list(ids)))
        )
        deleted += get_rowcount(result) or 0
        batches += 1
        if len(ids) < batch_size:
            break

    return JobResult(
        scanned=deleted,
        affected=deleted,
        notes={
            "retention_days": retention_days,
            "keep_last": keep_last,
            "batches": batches,
            "cutoff": cutoff.isoformat(),
        },
    )
