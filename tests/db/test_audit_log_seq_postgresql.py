# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: revision 013 adds ``audit_logs.seq``, and the sequencer fills it.

- the upgrade numbers the entries that exist, oldest first, and the downgrade
  takes the column and the trigger's exception away again;
- the append-only trigger lets an UPDATE set ``seq`` once on an entry that has
  none, and refuses every other UPDATE as before;
- the sequencer numbers only committed entries, and two passes at once never
  hand out the same number or leave a gap;
- after retention deletes the highest-numbered entries, numbering continues
  above them;
- an export reads its headers and its page from one snapshot, so a retention
  delete committing in between cannot hide the gap it made.

Builds an empty database of its own on the server ``HEGEMONY_TEST_DATABASE_URL``
names and drops it afterwards; the test skips without one.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import apps.api.routers.audit_log as audit_log_router
from apps.api.services.audit_sequence import sequence_audit_entries
from apps.api.tenancy import OrgContext
from tests.db.test_migration_baseline_postgresql import _run

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a PostgreSQL server to run",
)
_BEFORE = "012_file_uploads"
_REVISION = "013_add_audit_log_seq"

_INSERT = (
    "INSERT INTO audit_logs (id, ts, event_type, action, outcome, details_json)"
    " VALUES (gen_random_uuid(), now() - make_interval(mins => :age), 'entity.created',"
    " :action, 'success', '{}')"
)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """An engine on a new, empty database of the server; dropped afterwards."""
    name = f"hegemony_audit_seq_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(_PG_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        database = create_async_engine(make_url(_PG_URL).set(database=name))
        try:
            yield database
        finally:
            await database.dispose()
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


async def _migrate(engine: AsyncEngine, destination: str, *, downgrade: bool = False) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, destination, downgrade=downgrade)


async def _numbered(engine: AsyncEngine) -> list[tuple[str, int | None]]:
    async with engine.connect() as connection:
        rows = await connection.execute(text("SELECT action, seq FROM audit_logs ORDER BY ts"))
        return [(action, seq) for action, seq in rows]


@pytest.mark.asyncio
async def test_the_upgrade_numbers_existing_entries_and_the_downgrade_drops_seq(
    engine: AsyncEngine,
) -> None:
    await _migrate(engine, _BEFORE)
    async with engine.begin() as connection:
        for action, age in (("second", 20), ("third", 10), ("first", 30)):
            await connection.execute(text(_INSERT), {"action": action, "age": age})

    await _migrate(engine, _REVISION)
    assert await _numbered(engine) == [("first", 1), ("second", 2), ("third", 3)]
    async with engine.connect() as connection:
        mark = await connection.execute(text("SELECT id, last_seq FROM audit_log_sequence"))
        assert mark.all() == [(1, 3)]

    await _migrate(engine, _BEFORE, downgrade=True)
    async with engine.connect() as connection:
        columns = await connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'audit_logs' AND column_name = 'seq'"
            )
        )
        assert columns.all() == []
        rows = await connection.execute(text("SELECT count(*) FROM audit_logs"))
        assert rows.scalar_one() == 3


@pytest.mark.asyncio
async def test_the_trigger_lets_seq_be_set_once_and_nothing_else(engine: AsyncEngine) -> None:
    await _migrate(engine, "head")
    async with engine.begin() as connection:
        await connection.execute(text(_INSERT), {"action": "create", "age": 0})

    refused = (
        # Another column, alone or together with the number.
        "UPDATE audit_logs SET action = 'update'",
        "UPDATE audit_logs SET seq = 1, action = 'update'",
    )
    for statement in refused:
        with pytest.raises(DBAPIError, match="append-only"):
            async with engine.begin() as connection:
                await connection.execute(text(statement))

    async with engine.begin() as connection:
        await connection.execute(text("UPDATE audit_logs SET seq = 1"))
    assert await _numbered(engine) == [("create", 1)]

    # Numbered once: a new number, or taking it away, is refused.
    for statement in ("UPDATE audit_logs SET seq = 2", "UPDATE audit_logs SET seq = NULL"):
        with pytest.raises(DBAPIError, match="append-only"):
            async with engine.begin() as connection:
                await connection.execute(text(statement))
    assert await _numbered(engine) == [("create", 1)]


@pytest.mark.asyncio
async def test_the_sequencer_skips_entries_whose_transaction_is_still_open(
    engine: AsyncEngine,
) -> None:
    await _migrate(engine, "head")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.execute(text(_INSERT), {"action": "early", "age": 5})

    async with engine.connect() as slow:
        transaction = await slow.begin()
        # Older than "early", and not committed while the sequencer runs.
        await slow.execute(text(_INSERT), {"action": "slow", "age": 10})
        async with sessions() as db:
            assert await sequence_audit_entries(db) == 1
            await db.commit()
        await transaction.commit()

    async with sessions() as db:
        assert await sequence_audit_entries(db) == 1
        await db.commit()
    assert await _numbered(engine) == [("slow", 2), ("early", 1)]


@pytest.mark.asyncio
async def test_passes_at_once_hand_out_each_number_once(engine: AsyncEngine) -> None:
    await _migrate(engine, "head")
    async with engine.begin() as connection:
        for age in range(200):
            await connection.execute(text(_INSERT), {"action": "create", "age": age})
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def one_pass() -> int:
        async with sessions() as db:
            numbered = await sequence_audit_entries(db, batch_size=7)
            await db.commit()
            return numbered

    while sum(await asyncio.gather(*(one_pass() for _ in range(8)))):
        pass

    numbered = await _numbered(engine)
    assert all(seq is not None for _, seq in numbered)
    seqs = sorted(seq for _, seq in numbered if seq is not None)
    assert seqs == list(range(1, 201))


@pytest.mark.asyncio
async def test_numbering_continues_above_entries_retention_deleted(engine: AsyncEngine) -> None:
    await _migrate(engine, "head")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        for age in (30, 20):
            await connection.execute(text(_INSERT), {"action": "old", "age": age})
    async with sessions() as db:
        await sequence_audit_entries(db)
        await db.commit()

    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL hegemony.audit_maintenance = 'on'"))
        await connection.execute(text("DELETE FROM audit_logs"))
        await connection.execute(text(_INSERT), {"action": "new", "age": 0})
    async with sessions() as db:
        await sequence_audit_entries(db)
        await db.commit()

    assert await _numbered(engine) == [("new", 3)]


@pytest.mark.asyncio
async def test_an_export_reads_its_headers_and_page_from_one_snapshot(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _migrate(engine, "head")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        for age in (30, 20, 10):
            await connection.execute(text(_INSERT), {"action": "kept", "age": age})

    retention_ran: list[bool] = []

    async with sessions() as db:
        execute = db.execute

        async def _execute(statement, *args, **kwargs):
            # Retention deletes the two oldest entries after the export read
            # the oldest seq, just before it reads the page.
            if not retention_ran and "ORDER BY audit_logs.seq" in str(statement):
                retention_ran.append(True)
                async with engine.begin() as connection:
                    await connection.execute(text("SET LOCAL hegemony.audit_maintenance = 'on'"))
                    await connection.execute(text("DELETE FROM audit_logs WHERE seq <= 2"))
            return await execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", _execute)
        response = await audit_log_router.export_audit_logs(
            org=OrgContext(
                org_id=uuid.uuid4(),
                org_slug="default",
                org_name="Default",
                role=None,
                is_platform_admin=True,
            ),
            db=db,
            after_seq=0,
            limit=500,
            format="ndjson",
            start_date=None,
            end_date=None,
            actions=None,
            outcomes=None,
            resource_types=None,
            event_types=None,
            org_ids=None,
        )

    assert retention_ran
    seqs = [json.loads(line)["seq"] for line in bytes(response.body).decode().splitlines()]
    # The page starts where the header says the log starts, so no gap is hidden.
    assert seqs == list(range(int(response.headers["X-Hegemony-Oldest-Seq"]), 4))
