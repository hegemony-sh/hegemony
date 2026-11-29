# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: switches of one extension never overlap, the first one included.

``set_enabled`` locks the extension's switch row before it runs the
``on_enable`` or ``on_disable`` hook, and creates that row (disabled) first
when the extension was never switched, so two first-time enables in separate
sessions (two requests, or two API replicas) cannot both run ``on_enable``.

SQLite, which the rest of the suite runs on, ignores ``FOR UPDATE`` and runs
one writer at a time, so none of this is exercised there. Like
``tests/db/test_tf_state_postgresql.py``, these run only against the migrated
PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skip otherwise.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import PlatformExtension
from apps.api.services import extensions as extension_service
from apps.api.services.extensions import set_enabled
from packages.core.extensions import (
    Extension,
    ExtensionContext,
    InstalledExtension,
    get_extension,
    registry as registry_module,
    reset_extensions_for_tests,
)

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else using the database.
_APPLICATION_NAME = f"hegemony-test-extension-switch-{os.getpid()}"
#: The switch row these tests create, and clean up.
_EXTENSION_ID = f"race-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the migrated PostgreSQL database."""
    engine = create_async_engine(
        _PG_URL,
        pool_size=6,
        connect_args={"server_settings": {"application_name": _APPLICATION_NAME}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        async with factory() as session:
            await session.execute(
                delete(PlatformExtension).where(PlatformExtension.id == _EXTENSION_ID)
            )
            await session.commit()
        await engine.dispose()


async def _blocked_on_lock(sessions: SessionFactory, count: int = 1) -> None:
    """Return once ``count`` of these tests' sessions are queued on a PostgreSQL lock."""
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
            if waiting is not None and waiting >= count:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


class _External:
    """What the hooks set up outside the database (a key file, a service)."""

    def __init__(self) -> None:
        self.on = False
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def on_enable(self, context: ExtensionContext) -> None:
        self.calls.append("on_enable")
        self.entered.set()
        await self.release.wait()
        self.on = True

    async def on_disable(self, context: ExtensionContext) -> None:
        self.calls.append("on_disable")
        self.on = False

    def extension(self) -> InstalledExtension:
        return InstalledExtension(
            Extension(
                id=_EXTENSION_ID,
                name="Race",
                description="",
                on_enable=self.on_enable,
                on_disable=self.on_disable,
            ),
            None,
            None,
        )


async def _switch(sessions: SessionFactory, installed: InstalledExtension, enabled: bool):
    async with sessions() as session:
        result = await set_enabled(session, installed, enabled, updated_by="t", settings=None)
        await session.commit()
        return result


@pytest.mark.asyncio
async def test_concurrent_first_enables_run_on_enable_once(sessions: SessionFactory) -> None:
    external = _External()
    installed = external.extension()

    first = asyncio.create_task(_switch(sessions, installed, True))
    await asyncio.wait_for(external.entered.wait(), _LOCK_WAIT_SECONDS)
    second = asyncio.create_task(_switch(sessions, installed, True))
    # The second waits on the first's switch row instead of entering on_enable.
    await _blocked_on_lock(sessions)
    assert external.calls == ["on_enable"] and not second.done()

    external.release.set()
    first_result, second_result = await asyncio.wait_for(
        asyncio.gather(first, second), _LOCK_WAIT_SECONDS
    )
    assert first_result is not None
    assert second_result is None  # already enabled when its turn came
    assert external.calls == ["on_enable"]


@pytest.mark.asyncio
async def test_replicas_starting_with_the_enable_setting_run_on_enable_once(
    sessions: SessionFactory, monkeypatch
) -> None:
    """HEGEMONY_EXTENSIONS_ENABLE in two API replicas that start together."""
    external = _External()
    installed = external.extension()
    monkeypatch.setattr(extension_service, "async_session_factory", sessions)
    monkeypatch.setattr(
        extension_service,
        "get_extension",
        lambda extension_id: installed if extension_id == _EXTENSION_ID else None,
    )
    settings = SimpleNamespace(extensions_enable=_EXTENSION_ID)

    first = asyncio.create_task(extension_service.enable_listed_extensions(settings))
    await asyncio.wait_for(external.entered.wait(), _LOCK_WAIT_SECONDS)
    second = asyncio.create_task(extension_service.enable_listed_extensions(settings))
    # The second replica waits on the switch row the first one inserted.
    await _blocked_on_lock(sessions)
    assert external.calls == ["on_enable"] and not second.done()

    external.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), _LOCK_WAIT_SECONDS)
    assert external.calls == ["on_enable"]
    async with sessions() as session:
        row = await session.get(PlatformExtension, _EXTENSION_ID)
    assert row is not None
    assert (row.enabled, row.updated_by) == (True, "HEGEMONY_EXTENSIONS_ENABLE")


@pytest.mark.asyncio
async def test_a_disable_queued_behind_a_first_enable_wins(sessions: SessionFactory) -> None:
    """The review's sequence: enable A in its hook, enable B, then a disable."""
    external = _External()
    installed = external.extension()

    enable_a = asyncio.create_task(_switch(sessions, installed, True))
    await asyncio.wait_for(external.entered.wait(), _LOCK_WAIT_SECONDS)
    enable_b = asyncio.create_task(_switch(sessions, installed, True))
    await _blocked_on_lock(sessions, count=1)
    # The disable queues too, rather than finding the extension "already off".
    disable = asyncio.create_task(_switch(sessions, installed, False))
    await _blocked_on_lock(sessions, count=2)

    external.release.set()
    await asyncio.wait_for(asyncio.gather(enable_a, enable_b, disable), _LOCK_WAIT_SECONDS)

    async with sessions() as session:
        row = await session.get(PlatformExtension, _EXTENSION_ID)
    assert row is not None
    # The stored switch and what the hooks set up agree, whichever order the
    # two queued requests got the lock in.
    assert row.enabled is external.on
    assert external.calls.count("on_enable") == external.calls.count("on_disable") + int(
        row.enabled
    )


@pytest.mark.asyncio
async def test_a_committed_switch_wakes_the_other_replicas_at_once(
    sessions: SessionFactory, monkeypatch
) -> None:
    """The loop polls once an hour here, so only the notification can start it in time."""
    started = asyncio.Event()

    async def startup(context: ExtensionContext) -> None:
        started.set()

    extension = Extension(id=_EXTENSION_ID, name="Race", description="", startup=startup)

    class _EntryPoint:
        name = _EXTENSION_ID
        dist = None

        def load(self):
            return lambda registry: registry.register_extension(extension)

    monkeypatch.setattr(registry_module, "_entry_points", lambda: [_EntryPoint()])
    reset_extensions_for_tests()
    extension_service.reset_started_for_tests()
    monkeypatch.setattr(extension_service, "async_session_factory", sessions)
    passes = asyncio.Event()
    reconcile = extension_service.reconcile_extensions

    async def _counted(settings: Any) -> None:
        await reconcile(settings)
        passes.set()

    monkeypatch.setattr(extension_service, "reconcile_extensions", _counted)
    settings = SimpleNamespace(database_url=_PG_URL, extension_reconcile_seconds=3600)
    installed = get_extension(_EXTENSION_ID)
    assert installed is not None

    loop = asyncio.create_task(extension_service.reconcile_loop(settings))
    try:
        # The listener runs one pass as soon as it listens.
        await asyncio.wait_for(passes.wait(), _LOCK_WAIT_SECONDS)
        assert not started.is_set()
        # Another replica switches it on and commits.
        await _switch(sessions, installed, True)
        await asyncio.wait_for(started.wait(), _LOCK_WAIT_SECONDS)
        assert extension_service.started_extension_ids() == {_EXTENSION_ID}
    finally:
        loop.cancel()
        with suppress(asyncio.CancelledError):
            await loop
        extension_service.reset_started_for_tests()
        reset_extensions_for_tests()
