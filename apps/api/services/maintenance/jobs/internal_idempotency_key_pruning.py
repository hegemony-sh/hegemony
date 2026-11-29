# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that deletes the kept answers of services' internal writes.

The answers ``apps/api/internal_idempotency.py`` keeps for writes named with
an ``Idempotency-Key`` only need to outlive the worker's retries of them;
``HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS`` says how long that is.
Nothing is committed here; the maintenance runner commits the pass.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....internal_idempotency import ABANDONED_AFTER
from ....models import InternalIdempotencyKey
from .. import JobResult, get_rowcount


def _prunable(now: datetime, cutoff: datetime) -> tuple[Any, ...]:
    """A finished answer goes after the retention window; an unfinished claim
    only once it is also abandoned by the takeover rule, so a long write still
    being processed keeps its key."""
    return (
        InternalIdempotencyKey.created_at < cutoff,
        or_(
            InternalIdempotencyKey.completed_at.is_not(None),
            InternalIdempotencyKey.alive_at < now - ABANDONED_AFTER,
        ),
    )


def _delete_batch(keys: list[tuple[str, str]], prunable: tuple[Any, ...]) -> Any:
    """The delete of one batch: two bound parameters per key, plus the predicates'."""
    return (
        delete(InternalIdempotencyKey)
        .where(
            tuple_(InternalIdempotencyKey.service, InternalIdempotencyKey.key).in_(keys),
            *prunable,  # again: a claim may have been renewed or taken over since
        )
        .execution_options(synchronize_session=False)
    )


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Delete kept answers older than the retention window, in bounded batches.

    Oldest first by ``created_at`` (its index), each batch selected by key and
    then deleted, so a large backlog never becomes one long delete; what is
    left goes in the next pass.
    """
    settings = get_settings()
    hours = settings.internal_idempotency_retention_hours
    batch_size = int(settings.maintenance_internal_idempotency_key_pruning_batch_size)
    max_batches = int(settings.maintenance_internal_idempotency_key_pruning_max_batches)
    cutoff = now - timedelta(hours=hours)
    prunable = _prunable(now, cutoff)
    deleted = 0
    batches = 0
    for _ in range(max_batches):
        keys = (
            await db.execute(
                select(InternalIdempotencyKey.service, InternalIdempotencyKey.key)
                .where(*prunable)
                .order_by(InternalIdempotencyKey.created_at.asc())
                .limit(batch_size)
            )
        ).all()
        if not keys:
            break
        result = await db.execute(_delete_batch([tuple(row) for row in keys], prunable))
        deleted += get_rowcount(result) or 0
        batches += 1
        if len(keys) < batch_size:
            break
    return JobResult(
        scanned=deleted,
        affected=deleted,
        notes={"retention_hours": hours, "batches": batches, "cutoff": cutoff.isoformat()},
    )
