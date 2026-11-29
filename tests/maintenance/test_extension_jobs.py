# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Extensions' jobs in the maintenance runner, and asking a job to run now."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import MaintenanceJob
from apps.api.services import extensions as extensions_service, maintenance
from apps.api.services.maintenance import (
    JobResult,
    JobSpec,
    extension_job_specs,
    list_job_states,
    request_job_run,
    run_due_jobs,
)
from packages.core.enums import MaintenanceJobStatus
from packages.core.extensions import (
    Extension,
    ExtensionContext,
    ExtensionJob,
    ExtensionJobResult,
    InstalledExtension,
)

NOW = datetime(2026, 10, 10, 3, 0, tzinfo=UTC)


async def _row(db: AsyncSession, name: str) -> MaintenanceJob:
    """The job's row as stored now, detached.

    Kept in the session, SQLite's naive times would meet the runner's aware
    ones when SQLAlchemy evaluates its claim's WHERE clause on it.
    """
    db.expire_all()
    row = await db.get(MaintenanceJob, name)
    assert row is not None
    db.expunge(row)
    return row


@pytest.mark.asyncio
async def test_a_requested_run_is_due_whatever_the_interval(db_session: AsyncSession) -> None:
    calls: list[datetime] = []

    async def handler(_db: AsyncSession, now: datetime) -> JobResult:
        calls.append(now)
        return JobResult()

    registry = {
        "demo": JobSpec(name="demo", interval_seconds=86400, handler=handler, lease_seconds=60)
    }
    await run_due_jobs(db_session, now=NOW, registry=registry)
    finished = (await _row(db_session, "demo")).last_finished_at
    later = NOW + timedelta(minutes=5)
    assert (await run_due_jobs(db_session, now=later, registry=registry)).skipped[0].reason == (
        "not_due"
    )

    await request_job_run(db_session, "demo", now=later)
    await db_session.commit()
    row = await _row(db_session, "demo")
    # The last run's times stay until the requested run happens.
    assert row.run_requested_at is not None and row.last_finished_at == finished
    [state] = await list_job_states(db_session, now=later, registry=registry)
    assert state.run_requested_at == later

    ran = await run_due_jobs(db_session, now=later + timedelta(seconds=30), registry=registry)
    assert [item.name for item in ran.ran] == ["demo"]
    assert len(calls) == 2
    # Claiming the run cleared the request: the next tick waits for the interval again.
    assert (await _row(db_session, "demo")).run_requested_at is None
    again = await run_due_jobs(db_session, now=later + timedelta(minutes=1), registry=registry)
    assert again.skipped[0].reason == "not_due"


@pytest.mark.asyncio
async def test_a_request_made_while_the_job_runs_runs_it_once_more(
    db_session: AsyncSession,
) -> None:
    calls: list[datetime] = []

    async def handler(db: AsyncSession, now: datetime) -> JobResult:
        calls.append(now)
        if len(calls) == 1:
            # Someone presses Run now while this run is under way.
            await request_job_run(db, "demo", now=now)
            await db.commit()
        return JobResult()

    registry = {
        "demo": JobSpec(name="demo", interval_seconds=86400, handler=handler, lease_seconds=60)
    }
    await run_due_jobs(db_session, now=NOW, registry=registry)
    second = await run_due_jobs(db_session, now=NOW + timedelta(seconds=30), registry=registry)
    third = await run_due_jobs(db_session, now=NOW + timedelta(seconds=60), registry=registry)

    assert len(calls) == 2
    assert [item.name for item in second.ran] == ["demo"]
    assert third.skipped[0].reason == "not_due"


@pytest.mark.asyncio
async def test_a_request_waits_while_the_job_is_running(db_session: AsyncSession) -> None:
    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult()

    registry = {
        "demo": JobSpec(name="demo", interval_seconds=86400, handler=handler, lease_seconds=600)
    }
    await run_due_jobs(db_session, now=NOW, registry=registry)
    # Another API is running it now, its lease good for ten more minutes.
    await db_session.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.name == "demo")
        .values(
            last_status=MaintenanceJobStatus.RUNNING,
            lease_expires_at=NOW + timedelta(minutes=10),
        )
    )
    await db_session.commit()
    await request_job_run(db_session, "demo", now=NOW + timedelta(seconds=10))
    await db_session.commit()

    tick = await run_due_jobs(db_session, now=NOW + timedelta(seconds=20), registry=registry)
    assert tick.skipped[0].reason == "running"
    assert (await _row(db_session, "demo")).run_requested_at is not None


# ---------------------------------------------------------------------------
# Extensions' jobs
# ---------------------------------------------------------------------------


class _Settings:
    greeting = "hello"


def _installed(*jobs: ExtensionJob) -> InstalledExtension:
    return InstalledExtension(
        Extension(id="demo-shop", name="Demo shop", description="", jobs=jobs),
        "hegemony-demo-shop",
        "1.0.0",
        _Settings(),
    )


@pytest.fixture
def enabled(monkeypatch) -> list[InstalledExtension]:
    """The extensions the runner sees enabled (none until a test adds one)."""
    found: list[InstalledExtension] = []

    async def enabled_extensions(_db: Any) -> list[InstalledExtension]:
        return list(found)

    monkeypatch.setattr(extensions_service, "enabled_extensions", enabled_extensions)
    return found


@pytest.mark.asyncio
async def test_an_enabled_extensions_jobs_run_with_its_context(
    db_session: AsyncSession, enabled: list[InstalledExtension]
) -> None:
    seen: list[tuple[str, str, datetime]] = []

    async def cleanup(context: ExtensionContext, db: Any, now: datetime) -> ExtensionJobResult:
        seen.append((context.extension_id, context.extension_settings.greeting, now))
        assert isinstance(db, AsyncSession)
        return ExtensionJobResult(scanned=4, affected=2, notes={"removed": 2})

    enabled.append(
        _installed(ExtensionJob("cleanup", "Cleans the shop.", cleanup, interval_seconds=3600))
    )
    specs = await extension_job_specs(db_session)
    assert list(specs) == ["demo-shop:cleanup"]
    spec = specs["demo-shop:cleanup"]
    assert (spec.interval_seconds, spec.description) == (3600, "Cleans the shop.")

    tick = await run_due_jobs(db_session, now=NOW, registry=specs)

    assert seen == [("demo-shop", "hello", NOW)]
    [ran] = tick.ran
    assert (ran.name, ran.status, ran.scanned, ran.affected) == (
        "demo-shop:cleanup",
        MaintenanceJobStatus.SUCCESS,
        4,
        2,
    )
    assert (await _row(db_session, "demo-shop:cleanup")).last_notes_json == {"removed": 2}


@pytest.mark.asyncio
async def test_a_job_that_returns_something_else_fails(
    db_session: AsyncSession, enabled: list[InstalledExtension]
) -> None:
    async def sloppy(_context: ExtensionContext, _db: Any, _now: datetime) -> Any:
        return {"removed": 2}

    enabled.append(_installed(ExtensionJob("cleanup", "Cleans the shop.", sloppy)))
    tick = await run_due_jobs(db_session, now=NOW, registry=await extension_job_specs(db_session))

    [ran] = tick.ran
    assert ran.status == MaintenanceJobStatus.FAILED
    assert "returned dict, not an ExtensionJobResult" in (ran.error or "")


@pytest.mark.asyncio
async def test_the_runner_lists_and_runs_enabled_extensions_jobs_after_its_own(
    db_session: AsyncSession, enabled: list[InstalledExtension], monkeypatch
) -> None:
    calls: list[str] = []

    async def own(_db: AsyncSession, _now: datetime) -> JobResult:
        calls.append("platform")
        return JobResult()

    async def cleanup(_context: ExtensionContext, _db: Any, _now: datetime) -> ExtensionJobResult:
        calls.append("extension")
        return ExtensionJobResult()

    platform_jobs = {"own": JobSpec(name="own", interval_seconds=60, handler=own, lease_seconds=60)}
    monkeypatch.setattr(maintenance, "MAINTENANCE_REGISTRY", platform_jobs)

    # Disabled: its job is neither listed nor run.
    assert [state.name for state in await list_job_states(db_session, now=NOW)] == ["own"]
    await run_due_jobs(db_session, now=NOW)
    assert calls == ["platform"]

    enabled.append(_installed(ExtensionJob("cleanup", "Cleans the shop.", cleanup)))
    names = [state.name for state in await list_job_states(db_session, now=NOW)]
    assert names == ["own", "demo-shop:cleanup"]
    # The runner stamps a finished run with the wall clock, so the platform job
    # is due again an interval after whichever is later, NOW or that stamp.
    await run_due_jobs(db_session, now=max(NOW, datetime.now(UTC)) + timedelta(seconds=61))
    assert calls == ["platform", "platform", "extension"]
