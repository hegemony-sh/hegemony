# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: a run's end and the mint of one of its tokens, at the same time.

A run token is minted under a lock on its run's row (``lock_run_for_token``)
and a run's end shortens the run's tokens under the same lock
(``end_run_access``), so neither misses the other. SQLite, which the rest of
the suite runs on, ignores ``FOR UPDATE``. Like
``tests/db/test_tf_state_postgresql.py``, these run only against the migrated
PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skip otherwise.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import Organization, Run, RunAccessToken
from apps.api.services import run_tokens
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus
from packages.core.settings import get_settings

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else that is using the database, including
#: this file running in another pytest worker process.
_APPLICATION_NAME = f"hegemony-test-run-tokens-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0
#: Any feature's scope: a run's end shortens every token of the run.
_SCOPE = "tf_state:core"

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the migrated PostgreSQL database (which has the default org)."""
    engine = create_async_engine(
        _PG_URL,
        pool_size=4,
        connect_args={"server_settings": {"application_name": _APPLICATION_NAME}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        async with factory() as session:
            assert await session.get(Organization, DEFAULT_ORG_ID) is not None, (
                "HEGEMONY_TEST_DATABASE_URL must name a migrated database"
            )
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def run_id(sessions: SessionFactory) -> AsyncIterator[UUID]:
    """A running run in the default organization, deleted with its tokens afterwards."""
    new_id = uuid4()
    async with sessions() as db:
        db.add(
            Run(
                id=new_id,
                org_id=DEFAULT_ORG_ID,
                name="race",
                flow_version=1,
                flow_name="IaC",
                workflow_id=f"run-{new_id}",
                status=RunStatus.RUNNING,
            )
        )
        await db.commit()
    try:
        yield new_id
    finally:
        async with sessions() as db:
            await db.execute(delete(RunAccessToken).where(RunAccessToken.run_id == new_id))
            await db.execute(delete(Run).where(Run.id == new_id))
            await db.commit()


async def _blocked_on_lock(sessions: SessionFactory) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL row lock.

    Polling ``pg_stat_activity`` makes "it waited" deterministic: a sleep would
    only show that the waiter had not finished *yet*.
    """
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


async def _end_run(sessions: SessionFactory, run_id: UUID) -> None:
    async with sessions() as db:
        run = await db.get(Run, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED
        run.finished_at = datetime.now(UTC)
        await run_tokens.end_run_access(db, run_id)
        await db.commit()


@pytest.mark.asyncio
async def test_a_run_ending_while_its_token_is_minted_still_shortens_it(sessions, run_id):
    """The run's end waits for the token being minted, then shortens it with the others.

    Without that, the end's update of the run's tokens misses the uncommitted
    one, which keeps its full lifetime (and its lock) long after the run.
    """
    async with sessions() as a:
        run = await run_tokens.lock_run_for_token(a, run_id)
        assert run is not None and run.status == RunStatus.RUNNING
        _, minted = await run_tokens.mint_run_token(
            a, run, step_id="apply", scope=_SCOPE, ttl_seconds=24 * 3600
        )
        token_id = minted.id
        end = asyncio.create_task(_end_run(sessions, run_id))
        await _blocked_on_lock(sessions)
        await a.commit()
    await asyncio.wait_for(end, _LOCK_WAIT_SECONDS)

    grace = timedelta(seconds=get_settings().run_token_end_grace_seconds)
    async with sessions() as db:
        token = await db.get(RunAccessToken, token_id)
    assert token is not None
    assert token.expires_at <= datetime.now(UTC) + grace


@pytest.mark.asyncio
async def test_a_token_minted_while_the_run_ends_sees_it_ended(sessions, run_id):
    async with sessions() as b:
        run = await b.get(Run, run_id)
        assert run is not None
        run.status = RunStatus.CANCELLED
        run.finished_at = datetime.now(UTC)
        await run_tokens.end_run_access(b, run_id)

        async def mint_check() -> RunStatus | str | None:
            async with sessions() as a:
                locked = await run_tokens.lock_run_for_token(a, run_id)
                return locked.status if locked is not None else None

        mint = asyncio.create_task(mint_check())
        await _blocked_on_lock(sessions)
        await b.commit()
    assert await asyncio.wait_for(mint, _LOCK_WAIT_SECONDS) == RunStatus.CANCELLED
