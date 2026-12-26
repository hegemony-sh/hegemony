# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job: test secret backends and file repositories whose last test is old.

Inventory providers show their health as a by-product of their sync. Nothing
visits these two on a schedule, so an expired credential would stay unseen
until a run needs it. A service that fails its test does not fail the job: the
job did its work, and the row says what is wrong.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import FileRepository, SecretBackend
from ...connection_checks import (
    check_secret_backends,
    prepare_repository_test,
    record_connection_test,
    run_repository_test,
)
from ...storage import StorageConnectionTestOutcome
from .. import JobResult

#: How often the job looks for connections whose test is due.
POLL_SECONDS = 60

#: Rows of each kind tested per pass; the rest are due at the next one. With
#: the bounds below a pass stays well inside the scheduler's tick timeout
#: (HEGEMONY_MAINTENANCE_TICK_TIMEOUT_SECONDS), also when everything is down.
BATCH_SIZE = 32
SECRET_CHECK_TIMEOUT_SECONDS = 10.0
#: Repositories tested at the same time.
REPOSITORY_CONCURRENCY = 16
#: Reading repository credentials goes one by one and can wait on a slow secret
#: backend: after this long the remaining repositories are left for the next pass.
PREPARE_BUDGET_SECONDS = 20.0


def _due(model: type[SecretBackend] | type[FileRepository], cutoff: datetime) -> Any:
    """The rows never tested or last tested before ``cutoff``, the longest waiting first."""
    return (
        select(model)
        .where(or_(model.last_tested_at.is_(None), model.last_tested_at <= cutoff))
        .order_by(model.last_tested_at.is_not(None), model.last_tested_at, model.id)
        .limit(BATCH_SIZE)
    )


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Test what is due and keep each outcome."""
    # The columns are timestamptz: compare with an aware UTC time.
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    interval = get_settings().maintenance_connection_check_interval_seconds
    cutoff = now - timedelta(seconds=interval)

    backends = list(
        (await db.execute(_due(SecretBackend, cutoff).where(SecretBackend.enabled.is_(True))))
        .scalars()
        .all()
    )
    repositories = list((await db.execute(_due(FileRepository, cutoff))).scalars().all())

    failing = 0
    recorded = 0

    failures = await check_secret_backends(db, backends, timeout=SECRET_CHECK_TIMEOUT_SECONDS)
    for backend in backends:
        error = failures[backend.id]
        failing += error is not None
        recorded += await record_connection_test(db, backend, error)

    slots = asyncio.Semaphore(REPOSITORY_CONCURRENCY)

    async def test(
        repository: FileRepository, prepared: tuple[Any, Any] | StorageConnectionTestOutcome
    ) -> StorageConnectionTestOutcome:
        if isinstance(prepared, StorageConnectionTestOutcome):
            return prepared
        async with slots:
            return await run_repository_test(repository, *prepared)

    ready = []
    started = time.monotonic()
    for repository in repositories:
        if time.monotonic() - started > PREPARE_BUDGET_SECONDS:
            break
        ready.append((repository, await prepare_repository_test(db, repository)))
    outcomes = await asyncio.gather(*(test(repository, prepared) for repository, prepared in ready))
    for (repository, _), outcome in zip(ready, outcomes, strict=True):
        error = None if outcome.ok else outcome.message or "Connection test failed"
        failing += error is not None
        recorded += await record_connection_test(db, repository, error)

    return JobResult(
        scanned=len(backends) + len(ready),
        affected=recorded,
        notes={
            "secret_backends": len(backends),
            "file_repositories": len(ready),
            "failing": failing,
            "deferred": len(repositories) - len(ready),
        },
    )
