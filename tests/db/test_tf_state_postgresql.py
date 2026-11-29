# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: managed Terraform/OpenTofu state under concurrent clients.

Two plans that start together both try to lock a state that may not exist
yet, and an apply persists the state while other clients read and write it.
The store serializes all of this on the state row: ``SELECT ... FOR UPDATE``
around every lock and write, and a savepoint around the first insert so a
losing concurrent creator falls back to the winner's row
(``apps/api/services/tf_state/store.py``).

SQLite, which the rest of the suite runs on, ignores ``FOR UPDATE`` and runs
one writer at a time, so none of this is exercised there. Like
``tests/db/test_inventory_schema_cache_postgresql.py``, these run only against
the migrated PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and
skip otherwise.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import Organization, Run, RunAccessToken, TfState, TfStateVersion
from apps.api.services import run_tokens
from apps.api.services.tf_state import crypto, store
from apps.api.services.tf_state.store import StateActor, StateLimits, TfStateError
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: More clients than the connection pool's default size would hide a missing
#: lock only if they queued; each task gets its own session, so they overlap.
_CLIENTS = 8
_LIMITS = StateLimits(max_bytes=1024 * 1024, keep_versions=0)
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else that is using the database, including
#: this file running in another pytest worker process.
_APPLICATION_NAME = f"hegemony-test-tf-state-concurrency-{os.getpid()}"
#: Prefix of the state names this process creates, and cleans up.
_NAME_PREFIX = f"race-{os.getpid()}-"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]


class _Keys(store.KeyResolver):
    def __init__(self) -> None:
        self.wrapper = crypto.LocalKeyWrapper(os.urandom(32))

    async def for_new_version(self, org_id: UUID) -> crypto.KeyWrapper:
        return self.wrapper

    async def for_key_ref(self, org_id: UUID, key_ref: str) -> crypto.KeyWrapper:
        return self.wrapper


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the migrated PostgreSQL database (which has the default org)."""
    engine = create_async_engine(
        _PG_URL,
        pool_size=_CLIENTS + 2,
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
        async with factory() as session:
            await session.execute(delete(TfState).where(TfState.name.like(f"{_NAME_PREFIX}%")))
            await session.commit()
        await engine.dispose()


def _name() -> str:
    return f"{_NAME_PREFIX}{uuid4().hex[:12]}"


def _lock_info(lock_id: str) -> dict:
    return {"ID": lock_id, "Operation": "OperationTypePlan", "Who": f"client-{lock_id}"}


def _state(serial: int, lineage: str = "race-lineage") -> bytes:
    return json.dumps(
        {"version": 4, "serial": serial, "lineage": lineage, "outputs": {}, "resources": []}
    ).encode()


async def _try_lock(sessions: SessionFactory, name: str, lock_id: str) -> str:
    async with sessions() as db:
        try:
            await store.lock_state(
                db, DEFAULT_ORG_ID, name, _lock_info(lock_id), actor=StateActor(ref=lock_id)
            )
            await db.commit()
            return "locked"
        except TfStateError as exc:
            await db.rollback()
            assert exc.status_code == 423, exc.detail
            assert exc.lock_info is not None
            return f"refused:{exc.lock_info['ID']}"


@pytest.mark.asyncio
async def test_concurrent_first_locks_create_one_state_and_one_holder(sessions):
    """Clients racing to lock a state nobody created yet: one row, one winner."""
    name = _name()
    results = await asyncio.gather(*(_try_lock(sessions, name, f"L{i}") for i in range(_CLIENTS)))

    winners = [i for i, result in enumerate(results) if result == "locked"]
    assert len(winners) == 1, results
    holder = f"L{winners[0]}"
    # Everyone else was told who holds it: what the tools print and retry on.
    assert all(result == f"refused:{holder}" for i, result in enumerate(results) if i != winners[0])

    async with sessions() as db:
        rows = (await db.execute(select(TfState).where(TfState.name == name))).scalars().all()
    assert len(rows) == 1
    assert rows[0].lock_id == holder


async def _try_import(sessions: SessionFactory, keys: _Keys, name: str, serial: int) -> str:
    async with sessions() as db:
        try:
            await store.write_state(
                db,
                DEFAULT_ORG_ID,
                name,
                _state(serial),
                lock_id=None,
                actor=StateActor(ref=f"importer-{serial}"),
                keys=keys,
                limits=_LIMITS,
                source="import",
                new_state=True,
            )
            await db.commit()
            return "imported"
        except TfStateError as exc:
            await db.rollback()
            return f"refused:{exc.status_code}"


@pytest.mark.asyncio
async def test_concurrent_imports_of_one_name_create_one_state(sessions):
    """Imports racing for a name nobody uses yet: one first version, every other one 409.

    Each brings a newer serial of the same lineage, so without the check
    under the row lock a later import would pass as a newer version.
    """
    name = _name()
    keys = _Keys()
    results = await asyncio.gather(
        *(_try_import(sessions, keys, name, serial) for serial in range(1, _CLIENTS + 1))
    )

    assert sorted(results) == ["imported"] + ["refused:409"] * (_CLIENTS - 1), results
    async with sessions() as db:
        versions = (
            await db.execute(
                select(TfStateVersion.version, TfStateVersion.source)
                .join(TfState, TfState.id == TfStateVersion.state_id)
                .where(TfState.name == name)
            )
        ).all()
    assert [tuple(row) for row in versions] == [(1, "import")]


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


async def _write(
    db: AsyncSession, keys: _Keys, name: str, serial: int, lock_id: str | None = None
) -> None:
    await store.write_state(
        db,
        DEFAULT_ORG_ID,
        name,
        _state(serial),
        lock_id=lock_id,
        actor=StateActor(ref=f"writer-{serial}"),
        keys=keys,
        limits=_LIMITS,
    )


@pytest.mark.asyncio
async def test_a_second_locker_waits_for_the_first_and_sees_its_lock(sessions):
    """The lock check and the lock write are one step: no two holders.

    Client A has taken the lock but not committed; client B tries while A's
    transaction is open. B must wait for A and then be refused with A's lock
    info, not read the old "unlocked" row and take the lock as well.
    """
    name = _name()
    keys = _Keys()
    async with sessions() as db:
        await _write(db, keys, name, 1)
        await db.commit()

    async with sessions() as a:
        await store.lock_state(a, DEFAULT_ORG_ID, name, _lock_info("A"), actor=StateActor(ref="A"))
        await a.flush()
        b = asyncio.create_task(_try_lock(sessions, name, "B"))
        await _blocked_on_lock(sessions)
        await a.commit()

    assert await asyncio.wait_for(b, _LOCK_WAIT_SECONDS) == "refused:A"
    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
    assert state.lock_id == "A"


@pytest.mark.asyncio
async def test_a_rollback_waits_for_a_lock_being_taken_and_is_refused(sessions):
    """Rollback checks the lock under the row lock, like the backend's own writes.

    Client A has taken the lock but not committed; a rollback started now must
    wait for A and then see its lock, not read the old "unlocked" row and add
    a version under A's feet.
    """
    name = _name()
    keys = _Keys()
    async with sessions() as db:
        await _write(db, keys, name, 1)
        await _write(db, keys, name, 2)
        await db.commit()

    async def rollback() -> str:
        async with sessions() as db:
            state = await store.lock_row(db, DEFAULT_ORG_ID, name)
            assert state is not None
            try:
                await store.rollback_state(
                    db, state, 1, actor=StateActor(ref="admin"), keys=keys, limits=_LIMITS
                )
            except TfStateError as exc:
                return f"refused:{exc.status_code}"
            await db.commit()
            return "rolled back"

    async with sessions() as a:
        await store.lock_state(a, DEFAULT_ORG_ID, name, _lock_info("A"), actor=StateActor(ref="A"))
        await a.flush()
        b = asyncio.create_task(rollback())
        await _blocked_on_lock(sessions)
        await a.commit()

    assert await asyncio.wait_for(b, _LOCK_WAIT_SECONDS) == "refused:423"
    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
    assert (state.lock_id, state.latest_version) == ("A", 2)


@pytest.mark.asyncio
async def test_a_write_waits_for_the_version_being_written(sessions):
    """Version numbers are taken under the row lock: a concurrent write gets the next one."""
    name = _name()
    keys = _Keys()
    async with sessions() as db:
        await _write(db, keys, name, 1)
        await db.commit()

    async def second() -> None:
        async with sessions() as db:
            await _write(db, keys, name, 3)
            await db.commit()

    async with sessions() as a:
        await _write(a, keys, name, 2)
        b = asyncio.create_task(second())
        await _blocked_on_lock(sessions)
        await a.commit()
    await asyncio.wait_for(b, _LOCK_WAIT_SECONDS)

    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
        versions = (
            await db.execute(
                select(TfStateVersion.version, TfStateVersion.serial)
                .where(TfStateVersion.state_id == state.id)
                .order_by(TfStateVersion.version)
            )
        ).all()
    assert [tuple(row) for row in versions] == [(1, 1), (2, 2), (3, 3)]
    assert (state.latest_version, state.serial) == (3, 3)


@pytest.mark.asyncio
async def test_a_stale_write_that_waited_is_refused(sessions):
    """A writer that waited behind a newer serial is refused, not written over it."""
    name = _name()
    keys = _Keys()
    async with sessions() as db:
        await _write(db, keys, name, 1)
        await db.commit()

    async def stale() -> str:
        async with sessions() as db:
            try:
                await _write(db, keys, name, 2)
                await db.commit()
                return "stored"
            except TfStateError as exc:
                return f"{exc.status_code}"

    async with sessions() as a:
        await _write(a, keys, name, 5)
        b = asyncio.create_task(stale())
        await _blocked_on_lock(sessions)
        await a.commit()
    assert await asyncio.wait_for(b, _LOCK_WAIT_SECONDS) == "409"
    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
    assert state.serial == 5


async def _holder_write(sessions: SessionFactory, keys: _Keys, name: str, serial: int) -> None:
    async with sessions() as db:
        await store.write_state(
            db,
            DEFAULT_ORG_ID,
            name,
            _state(serial),
            lock_id="apply",
            actor=StateActor(ref="apply"),
            keys=keys,
            limits=_LIMITS,
        )
        await db.commit()


@pytest.mark.asyncio
async def test_an_apply_persisting_under_its_lock_keeps_one_version(sessions):
    """Many writes under one lock (an apply persisting often) coalesce, even overlapping."""
    name = _name()
    keys = _Keys()
    assert await _try_lock(sessions, name, "apply") == "locked"

    for serial in range(1, _CLIENTS + 1):
        # Overlapping pairs, as a slow request and its retry would.
        await asyncio.gather(
            _holder_write(sessions, keys, name, serial),
            _holder_write(sessions, keys, name, serial),
        )
    lockers = await asyncio.gather(*(_try_lock(sessions, name, f"other-{i}") for i in range(3)))

    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
        count = (
            await db.execute(
                select(func.count())
                .select_from(TfStateVersion)
                .where(TfStateVersion.state_id == state.id)
            )
        ).scalar_one()
        content = await store.read_latest(db, DEFAULT_ORG_ID, name, keys, _LIMITS)
    assert count == 1
    assert state.serial == _CLIENTS
    assert content == _state(_CLIENTS)
    assert lockers == ["refused:apply"] * 3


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


@pytest.mark.asyncio
async def test_no_locker_gets_in_between_a_held_plan_and_its_unlock(sessions, run_id):
    """The hold is taken with the plan's lock, not at its unlock: lockers racing
    the plan's unlock never find the state free, so the plan stays valid."""
    name = _name()
    async with sessions() as db:
        run = await db.get(Run, run_id)
        assert run is not None
        _, minted = await run_tokens.mint_run_token(
            db,
            run,
            step_id="plan",
            scope=store.state_scope(name),
            ttl_seconds=900,
            hold_until_apply=True,
        )
        await db.commit()
        plan = StateActor(
            ref=f"run:{run_id}/plan",
            run_id=run_id,
            step_id="plan",
            token_id=minted.id,
            hold_until_apply=True,
        )
        await store.lock_state(db, DEFAULT_ORG_ID, name, _lock_info("P"), actor=plan)
        await db.commit()

    async def unlock() -> str:
        async with sessions() as db:
            await store.unlock_state(
                db, DEFAULT_ORG_ID, name, _lock_info("P"), actor=plan, may_force=False
            )
            await db.commit()
            return "unlocked"

    results = await asyncio.gather(
        unlock(), *(_try_lock(sessions, name, f"L{i}") for i in range(_CLIENTS))
    )

    assert results[0] == "unlocked"
    # Refused by the plan's lock or, once it is gone, by the run's hold.
    assert all(result in ("refused:P", f"refused:hold-{run_id}") for result in results[1:]), results
    async with sessions() as db:
        state = (await db.execute(select(TfState).where(TfState.name == name))).scalar_one()
    assert state.lock_id is None and state.held_by_run_id == run_id
