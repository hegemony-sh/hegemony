# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: one finished line when two paths end a run at once.

The worker reporting a run's end, the run page reconciling it with Temporal,
and a person cancelling it each move the run to a final status and write its
finished line. Two of them can overlap, each having seen the run still going.
``append_run_finished_event`` (``apps/api/services/run_events.py``) looks for
an existing finished line under the run's row lock, so the second waits for
the first to commit, finds its line and writes nothing.

SQLite, which the rest of the suite runs on, ignores ``FOR UPDATE`` and runs
one writer at a time, so the wait is not exercised there. Like
``tests/db/test_tf_state_postgresql.py``, this runs only against the migrated
PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skips otherwise.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import Organization, Run, RunEvent
from apps.api.services.run_events import RUN_FINISHED_MILESTONE, append_run_finished_event
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else using the database.
_APPLICATION_NAME = f"hegemony-test-run-events-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the migrated PostgreSQL database (which has the default org)."""
    engine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    created: list[UUID] = []
    try:
        async with factory() as session:
            assert await session.get(Organization, DEFAULT_ORG_ID) is not None, (
                "HEGEMONY_TEST_DATABASE_URL must name a migrated database"
            )
        factory.created = created  # type: ignore[attr-defined]
        yield factory
    finally:
        async with factory() as session:
            await session.execute(delete(RunEvent).where(RunEvent.run_id.in_(created)))
            await session.execute(delete(Run).where(Run.id.in_(created)))
            await session.commit()
        await engine.dispose()


async def _running_run(sessions: SessionFactory) -> UUID:
    run_id = uuid4()
    async with sessions() as db:
        db.add(
            Run(
                id=run_id,
                name=f"race-{run_id.hex[:8]}",
                flow_name="flow",
                flow_version=1,
                workflow_id=f"wf-{run_id}",
                status=RunStatus.RUNNING,
                org_id=DEFAULT_ORG_ID,
            )
        )
        await db.commit()
    sessions.created.append(run_id)  # type: ignore[attr-defined]
    return run_id


async def _blocked_on_lock(sessions: SessionFactory) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL row lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :app AND wait_event_type = 'Lock'"
                ),
                {"app": _APPLICATION_NAME},
            )
            await observer.rollback()
            if waiting:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


async def _cancel(sessions: SessionFactory, run_id: UUID) -> RunEvent | None:
    """A person cancelling the run, in a session of its own."""
    async with sessions() as db:
        run = await db.get(Run, run_id)
        assert run is not None
        assert run.status == RunStatus.RUNNING, "the canceller must see the run still going"
        run.status = RunStatus.CANCELLED
        event = await append_run_finished_event(db, run, actor="alice")
        await db.commit()
        return event


@pytest.mark.asyncio
async def test_two_paths_ending_a_run_together_write_one_finished_line(sessions):
    """The worker has written its line but not committed when a cancel comes in.

    The cancel saw the run still going. It must wait for the worker's
    transaction, then find that line and write none of its own.
    """
    run_id = await _running_run(sessions)

    async with sessions() as worker:
        run = await worker.get(Run, run_id)
        assert run is not None
        run.status = RunStatus.SUCCESS
        assert await append_run_finished_event(worker, run, terminal_name="Already compliant")
        cancel = asyncio.create_task(_cancel(sessions, run_id))
        await _blocked_on_lock(sessions)
        await worker.commit()

    assert await asyncio.wait_for(cancel, _LOCK_WAIT_SECONDS) is None
    async with sessions() as db:
        finished = (
            await db.scalars(
                select(RunEvent.message).where(
                    RunEvent.run_id == run_id,
                    RunEvent.attrs["milestone"].as_string() == RUN_FINISHED_MILESTONE,
                )
            )
        ).all()
    assert finished == ["Run succeeded at terminal 'Already compliant'"]
