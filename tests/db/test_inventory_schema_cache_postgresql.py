# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the schema cache lock and the sync guard under concurrency.

Two NetBox providers pointed at one instance share one schema cache entry: the
key is derived from the instance, not from the provider. ``SchemaCache.get``
takes a transaction-scoped advisory lock on that key, so a first load or a
refresh by one provider serializes with the other's across API and worker
processes, and the one that waited reads the document the other stored instead
of fetching the schema again (``apps/api/services/inventory/schema_cache.py``).
A running sync, for its part, guards each write phase with ``_guard_sync``,
which locks the provider row and raises ``SyncSupersededError`` when the
configuration it claimed is no longer the one stored
(``apps/api/services/inventory/sync.py``).

Neither is observable on the SQLite the rest of the suite runs on: the advisory
lock is PostgreSQL's alone, and SQLite ignores ``SELECT ... FOR UPDATE``. So,
like ``tests/api/test_inventory_upsert_paging.py``, these run only against the
migrated PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skip
otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from apps.api.models import InventoryProviderConfig, InventorySchemaCache, Organization
from apps.api.services.inventory.schema_cache import SchemaCache
from apps.api.services.inventory.sync import SyncSupersededError, _claim_provider, _guard_sync
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG, current_org_id

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else that is using the database.
_APPLICATION_NAME = "hegemony-test-schema-cache-concurrency"
#: Generous: a lock wait on an idle database shows up within milliseconds, and
#: the deadline only bounds a test that has already gone wrong.
_LOCK_WAIT_SECONDS = 10.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the PostgreSQL database, with the default org present."""
    engine: AsyncEngine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    created_org = False
    try:
        async with factory() as session:
            if await session.get(Organization, DEFAULT_ORG_ID) is None:
                session.add(
                    Organization(
                        id=DEFAULT_ORG_ID,
                        slug=DEFAULT_ORG_SLUG,
                        name=DEFAULT_ORG_NAME,
                        is_active=True,
                    )
                )
                await session.commit()
                created_org = True
        yield factory
    finally:
        if created_org:
            async with factory() as session:
                await session.execute(delete(Organization).where(Organization.id == DEFAULT_ORG_ID))
                await session.commit()
        await engine.dispose()


@contextlib.contextmanager
def _default_org() -> Iterator[None]:
    """Activate the default org for the test body and the tasks it spawns.

    Set inside the test rather than in a fixture: a task created with
    ``asyncio.create_task`` copies the context it is created from, and the test
    body is what creates the tasks below.
    """
    token = current_org_id.set(DEFAULT_ORG_ID)
    try:
        yield
    finally:
        current_org_id.reset(token)


def _fresh_key() -> str:
    """A cache key no other test or stack shares: 64 hex digits, like the real ones."""
    return (uuid4().hex + uuid4().hex)[:64]


async def _blocked_on_lock(sessions: SessionFactory, *, wait_events: tuple[str, ...]) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL lock.

    Polling ``pg_stat_activity`` is what makes the "it blocked" assertions
    deterministic: a sleep would only show that the waiter had not finished
    *yet*. ``advisory`` is the wait on ``pg_advisory_xact_lock``; a row locked
    ``FOR UPDATE`` by another transaction shows as ``transactionid`` (or
    ``tuple`` when the queue is longer than one).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :app AND wait_event_type = 'Lock'"
                    " AND wait_event = ANY(:events)"
                ),
                {"app": _APPLICATION_NAME, "events": list(wait_events)},
            )
            await observer.rollback()
            if waiting:
                return
            assert loop.time() < deadline, (
                f"no session queued on a {'/'.join(wait_events)} lock in {_LOCK_WAIT_SECONDS}s"
            )
            await asyncio.sleep(0.05)


async def _settle(task: asyncio.Task[object]) -> None:
    """Never leave a task using a session that is about to be rolled back."""
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_providers_on_one_instance_serialize_on_the_schema_lock(
    sessions: SessionFactory,
) -> None:
    """The second provider waits for the first's transaction, then adopts its refresh.

    ``first`` and ``second`` stand for two provider configs that derive the same
    ``discovery_cache_key`` -- one NetBox, two tenants -- and discover at once.
    """
    key = _fresh_key()
    document = {"openapi": "3.0.3", "paths": {"/api/dcim/devices/": {}}}
    with _default_org():
        async with sessions() as first, sessions() as second:
            waiting: asyncio.Task[dict[str, object] | None] | None = None
            try:
                # A misses, and now holds the key: this is where it would fetch the schema.
                assert await SchemaCache(first).get(key) is None
                # B, same instance, same moment: queues on the lock instead of fetching too.
                waiting = asyncio.create_task(SchemaCache(second).get(key))
                await _blocked_on_lock(sessions, wait_events=("advisory",))
                assert not waiting.done()
                # A stores what it fetched. Its commit is what releases the key ...
                await SchemaCache(first).put(key, document)
                await first.commit()
                # ... and B wakes holding A's document, with no fetch of its own to make.
                assert await asyncio.wait_for(waiting, timeout=_LOCK_WAIT_SECONDS) == document
                stored = await SchemaCache(second).entry(key)
                assert stored is not None and dict(stored.schema) == document
                await second.commit()

                # A refresh by either side lands in the shared row, and is what
                # the other reads on its next pass.
                refreshed = {**document, "info": {"version": "4.3"}}
                await SchemaCache(second).put(key, refreshed)
                await second.commit()
                assert await SchemaCache(first).get(key) == refreshed
                await first.commit()
            finally:
                if waiting is not None:
                    await _settle(waiting)
                await first.rollback()
                await second.rollback()
        async with sessions() as cleanup:
            await cleanup.execute(
                delete(InventorySchemaCache).where(InventorySchemaCache.key == key)
            )
            await cleanup.commit()


async def test_configuration_edit_during_a_sync_supersedes_its_next_guard(
    sessions: SessionFactory,
) -> None:
    """An edit queues behind a phase's guard, and the next phase's guard stops the run.

    ``sync`` is a running provider sync between two write phases; ``editor`` is
    the update route bumping ``config_version`` under it, as the route does.
    """
    provider_id = f"netbox:pg-guard-{uuid4().hex[:8]}"
    with _default_org():
        async with sessions() as setup:
            setup.add(
                InventoryProviderConfig(
                    id=provider_id,
                    provider_type="netbox",
                    name=provider_id.split(":", 1)[1],
                    enabled=True,
                    config={"url": "https://netbox.example.test"},
                    org_id=DEFAULT_ORG_ID,
                )
            )
            await setup.commit()

        async with sessions() as sync, sessions() as editor:
            edit: asyncio.Task[object] | None = None
            try:
                row, token = await _claim_provider(sync, provider_id)
                claimed_version = row.config_version
                await sync.commit()

                # Between two phases the guard passes: nothing has changed ...
                await _guard_sync(sync, provider_id, claimed_version, token)
                # ... and it holds the row until the phase commits, so an edit
                # landing now queues behind the writes it would invalidate.
                edit = asyncio.create_task(
                    editor.execute(
                        update(InventoryProviderConfig)
                        .where(InventoryProviderConfig.id == provider_id)
                        .values(
                            config_version=InventoryProviderConfig.config_version + 1,
                            next_sync_at=None,
                        )
                    )
                )
                await _blocked_on_lock(sessions, wait_events=("transactionid", "tuple"))
                assert not edit.done()
                await sync.commit()
                await asyncio.wait_for(edit, timeout=_LOCK_WAIT_SECONDS)
                await editor.commit()

                # The next phase's guard sees a configuration the run never
                # claimed, and the run stops rather than writing under it.
                with pytest.raises(SyncSupersededError):
                    await _guard_sync(sync, provider_id, claimed_version, token)
            finally:
                if edit is not None:
                    await _settle(edit)
                await sync.rollback()
                await editor.rollback()
        async with sessions() as cleanup:
            await cleanup.execute(
                delete(InventoryProviderConfig).where(InventoryProviderConfig.id == provider_id)
            )
            await cleanup.commit()
