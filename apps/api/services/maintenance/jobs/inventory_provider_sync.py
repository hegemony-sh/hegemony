# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job: trigger due automatic inventory provider syncs."""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import InventoryProviderConfig
from ...inventory.sync import (
    SyncConflictError,
    SyncProviderNotFoundError,
    release_expired_sync_claims,
    run_provider_sync,
)
from .. import JobResult

logger = logging.getLogger(__name__)


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Run provider syncs whose ``next_sync_at`` has elapsed.

    Claims whose lease has expired are released first, so a provider whose
    last run died mid-sync is retried on this tick rather than parked until
    the API restarts. A claim whose lease is still ahead of ``now`` belongs to
    a live run and is not a candidate.
    """
    settings = get_settings()
    batch_size = settings.maintenance_inventory_provider_sync_batch_size

    released = await release_expired_sync_claims(db, now=now)

    not_running = or_(
        InventoryProviderConfig.last_sync_status.is_(None),
        InventoryProviderConfig.last_sync_status != "running",
    )
    lease_expired = and_(
        InventoryProviderConfig.last_sync_status == "running",
        InventoryProviderConfig.sync_lease_expires_at.is_not(None),
        InventoryProviderConfig.sync_lease_expires_at <= now,
    )
    candidates = (
        (
            await db.execute(
                select(InventoryProviderConfig.id)
                .where(InventoryProviderConfig.deleted_at.is_(None))
                .where(InventoryProviderConfig.enabled.is_(True))
                .where(InventoryProviderConfig.sync_interval_seconds > 0)
                .where(or_(not_running, lease_expired))
                .where(
                    or_(
                        InventoryProviderConfig.next_sync_at.is_(None),
                        InventoryProviderConfig.next_sync_at <= now,
                    )
                )
                .order_by(
                    InventoryProviderConfig.next_sync_at.is_not(None).asc(),
                    InventoryProviderConfig.next_sync_at.asc(),
                    InventoryProviderConfig.id.asc(),
                )
                .limit(batch_size)
            )
        )
        .scalars()
        .all()
    )

    success = 0
    failed = 0
    skipped = 0
    failed_ids: list[str] = []

    for provider_id in candidates:
        try:
            result = await run_provider_sync(db, provider_id=provider_id, trigger_source="tick")
            if result.status == "ok":
                success += 1
            else:
                failed += 1
                failed_ids.append(provider_id)
            logger.info(
                "inventory_provider_sync_tick_processed",
                extra={
                    "provider_id": provider_id,
                    "status": result.status,
                    "items_added": result.counts.items_added,
                    "items_updated": result.counts.items_updated,
                    "items_stale": result.counts.items_stale,
                    "items_restored": result.counts.items_restored,
                    "sites_stale": result.counts.sites_stale,
                    "sites_restored": result.counts.sites_restored,
                    "duration_ms": result.duration_ms,
                },
            )
        except SyncConflictError:
            skipped += 1
            logger.info(
                "inventory_provider_sync_tick_skipped_running",
                extra={"provider_id": provider_id},
            )
        except SyncProviderNotFoundError:
            skipped += 1
            logger.info(
                "inventory_provider_sync_tick_skipped_missing",
                extra={"provider_id": provider_id},
            )
        except Exception:
            await db.rollback()
            failed += 1
            failed_ids.append(provider_id)
            logger.exception(
                "inventory_provider_sync_tick_failed",
                extra={"provider_id": provider_id},
            )

    notes: dict[str, object] = {
        "candidates": len(candidates),
        "success": success,
        "failed": failed,
        "skipped": skipped,
        "released": len(released),
    }
    if failed_ids:
        notes["failed_ids"] = failed_ids[:10]
    return JobResult(
        scanned=len(candidates),
        affected=success + failed,
        notes=notes,
    )
