# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: extensions' own tables, as the migrate command leaves them.

What SQLite (the rest of the suite) cannot show:

- the registry's first revision created ``registry_image_transfers`` with its
  indexes and constraints, and its downgrade to base drops it with them;
- a revision that fails leaves the extension's tables as they were, since
  PostgreSQL rolls DDL back;
- a second migrate command waits for the first one's advisory lock;
- the platform's autogenerate filter leaves out the registry's tables on the
  migrated database itself.

Like ``tests/db/test_platform_extensions_postgresql.py``, these run only
against the PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, after
``python -m apps.api.migrate`` ran on it, and skip otherwise. The sample
extensions' tables go in a schema of their own, dropped afterwards.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Table, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from apps.api import migrate
from apps.api.extension_migrations import (
    MIGRATE_LOCK_KEY,
    Migrated,
    downgrade_extension,
    head_revision,
    platform_autogenerate_includes,
    upgrade_extension,
    upgrade_extensions,
)
from apps.api.models import Base
from hegemony_registry import EXTENSION_ID as REGISTRY_ID
from packages.core.extensions import (
    Extension,
    ExtensionRegistry,
    InstalledExtension,
    get_extension,
    registry as registry_module,
    reset_extensions_for_tests,
)

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
_APPLICATION_NAME = f"hegemony-test-extension-migrations-{os.getpid()}"
#: The schema the sample extensions' tables go in, and the registry's created one.
_SCHEMA = f"ext_migrations_{os.getpid()}"
_LOCK_WAIT_SECONDS = 10.0
_DEMO_SHOP = Path(__file__).parents[1] / "api" / "extension_migrations" / "demo_shop"
_REGISTRY_TABLE = "registry_image_transfers"

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)


def _engine(search_path: str | None = None) -> AsyncEngine:
    settings = {"application_name": _APPLICATION_NAME}
    if search_path is not None:
        settings["search_path"] = search_path
    return create_async_engine(_PG_URL, connect_args={"server_settings": settings})


@pytest_asyncio.fixture
async def platform() -> AsyncIterator[AsyncEngine]:
    """The migrated database, as the platform sees it."""
    engine = _engine()
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def scratch() -> AsyncIterator[AsyncEngine]:
    """A schema of its own, alone on the search path: none of the platform's tables."""
    admin = _engine()
    async with admin.begin() as connection:
        await connection.execute(text(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE"))
        await connection.execute(text(f"CREATE SCHEMA {_SCHEMA}"))
    engine = _engine(_SCHEMA)
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE"))
        await admin.dispose()


@dataclass
class _EntryPoint:
    name: str
    extension: Extension
    dist: Any = None

    def load(self) -> Callable[[ExtensionRegistry], None]:
        def register(registry: ExtensionRegistry) -> None:
            registry.register_extension(self.extension)

        return register


@pytest.fixture
def install(monkeypatch) -> Iterator[Callable[[str, Path], InstalledExtension]]:
    """Install sample extensions in place of the real ones."""
    points: list[_EntryPoint] = []
    monkeypatch.setattr(registry_module, "_entry_points", lambda: points)

    def _install(extension_id: str, migrations: Path) -> InstalledExtension:
        points.append(
            _EntryPoint(
                extension_id,
                Extension(
                    id=extension_id, name=extension_id, description="", migrations=migrations
                ),
            )
        )
        reset_extensions_for_tests()
        installed = get_extension(extension_id)
        assert installed is not None
        return installed

    yield _install
    reset_extensions_for_tests()


async def _tables(engine: AsyncEngine, schema: str) -> set[str]:
    async with engine.connect() as connection:
        return set(
            await connection.run_sync(lambda sync: inspect(sync).get_table_names(schema=schema))
        )


def _registry() -> InstalledExtension:
    installed = get_extension(REGISTRY_ID)
    assert installed is not None
    return installed


def _shape(sync: Any, schema: str) -> dict[str, Any]:
    """Columns, indexes and constraints of the registry's table in ``schema``."""
    found = inspect(sync)
    columns = [
        (column["name"], str(column["type"]), column["nullable"], column["default"])
        for column in found.get_columns(_REGISTRY_TABLE, schema=schema)
    ]
    foreign_keys = [
        (key["name"], key["referred_table"], key["constrained_columns"], key["options"])
        for key in found.get_foreign_keys(_REGISTRY_TABLE, schema=schema)
    ]
    return {
        "columns": columns,
        "primary_key": found.get_pk_constraint(_REGISTRY_TABLE, schema=schema),
        "indexes": sorted(
            (index["name"], tuple(index["column_names"]))
            for index in found.get_indexes(_REGISTRY_TABLE, schema=schema)
        ),
        "checks": sorted(
            (check["name"], check["sqltext"])
            for check in found.get_check_constraints(_REGISTRY_TABLE, schema=schema)
        ),
        "foreign_keys": foreign_keys,
    }


@pytest.mark.asyncio
async def test_the_registrys_first_revision_created_its_table(platform: AsyncEngine) -> None:
    tables = await _tables(platform, "public")
    assert _REGISTRY_TABLE in tables and "image_transfers" not in tables
    async with platform.connect() as connection:
        version = await connection.scalar(text("SELECT version_num FROM alembic_version_registry"))
        shape = await connection.run_sync(_shape, "public")
    assert version == head_revision(_registry())
    assert shape["primary_key"]["name"] == f"{_REGISTRY_TABLE}_pkey"
    assert shape["indexes"] == [
        (f"ix_{_REGISTRY_TABLE}_namespace_created", ("namespace", "created_at")),
        (f"ix_{_REGISTRY_TABLE}_org_created", ("org_id", "created_at")),
        (f"ix_{_REGISTRY_TABLE}_status", ("status",)),
    ]
    assert [name for name, _ in shape["checks"]] == [f"ck_{_REGISTRY_TABLE}_status"]
    assert shape["foreign_keys"] == [
        (
            f"fk_{_REGISTRY_TABLE}_org_id_organizations",
            "organizations",
            ["org_id"],
            {"ondelete": "CASCADE"},
        )
    ]


def _proposed(sync: Any, *, filtered: bool) -> dict[str, set[str]]:
    """What the platform's autogenerate proposes: the kinds of change, by table."""
    opts = {"include_object": platform_autogenerate_includes(sync)} if filtered else {}
    proposed: dict[str, set[str]] = {}
    for diff in compare_metadata(MigrationContext.configure(sync, opts=opts), Base.metadata):
        for change in diff if isinstance(diff, list) else [diff]:
            target = change[1]
            # A table, an index or constraint on one, or a column's (kind, schema, table, ...).
            table = target if isinstance(target, Table) else getattr(target, "table", None)
            proposed.setdefault(change[2] if table is None else table.name, set()).add(change[0])
    return proposed


@pytest.mark.asyncio
async def test_the_platforms_autogenerate_leaves_the_registrys_tables_alone(
    platform: AsyncEngine,
) -> None:
    registry = {_REGISTRY_TABLE, "registry_retention_policies", "alembic_version_registry"}
    async with platform.connect() as connection:
        unfiltered = await connection.run_sync(_proposed, filtered=False)
        filtered = await connection.run_sync(_proposed, filtered=True)
    # Without the filter, the platform's revision would drop them.
    assert {name for name, kinds in unfiltered.items() if "remove_table" in kinds} >= registry
    assert registry.isdisjoint(filtered)
    assert "alembic_version" not in filtered


@pytest.mark.asyncio
async def test_the_registrys_downgrade_to_base_drops_its_table(scratch: AsyncEngine) -> None:
    async with scratch.begin() as connection:
        # What the foreign key refers to.
        await connection.execute(text("CREATE TABLE organizations (id UUID PRIMARY KEY)"))
    async with scratch.connect() as connection:
        upgraded = await connection.run_sync(upgrade_extension, _registry())
    assert upgraded == Migrated(REGISTRY_ID, None, head_revision(_registry()))
    assert _REGISTRY_TABLE in await _tables(scratch, _SCHEMA)

    async with scratch.connect() as connection:
        taken_back = await connection.run_sync(downgrade_extension, _registry(), "base")
        names = (
            await connection.execute(
                text(
                    "SELECT conname FROM pg_constraint"
                    " JOIN pg_namespace ON pg_namespace.oid = connamespace"
                    " WHERE nspname = :schema"
                    " UNION ALL SELECT indexname FROM pg_indexes WHERE schemaname = :schema"
                ),
                {"schema": _SCHEMA},
            )
        ).scalars()
        left = sorted(name for name in names if "image_transfers" in name)
    assert taken_back.after is None
    # The version table stays, empty, as Alembic leaves it. Nothing is handed back to the
    # platform under the table's old name, ``image_transfers``.
    assert await _tables(scratch, _SCHEMA) == {"organizations", "alembic_version_registry"}
    assert left == []


@pytest.mark.asyncio
async def test_an_extension_adds_then_upgrades_its_table(install, scratch: AsyncEngine) -> None:
    installed = install("demo-shop", _DEMO_SHOP)
    async with scratch.connect() as connection:
        await connection.run_sync(upgrade_extension, installed, "0001_items")

    assert await upgrade_extensions(scratch) == (
        [Migrated("demo-shop", "0001_items", "0002_price")],
        {},
    )
    async with scratch.connect() as connection:
        columns = await connection.run_sync(
            lambda sync: [
                column["name"]
                for column in inspect(sync).get_columns("demo_shop_items", schema=_SCHEMA)
            ]
        )
        version = await connection.scalar(
            text(f"SELECT version_num FROM {_SCHEMA}.alembic_version_demo_shop")
        )
    assert columns == ["id", "name", "price"]
    assert version == "0002_price"


_FIRST = '''"""Revision ID: 0001_items"""
import sqlalchemy as sa
from alembic import op

revision = "0001_items"
down_revision = None


def upgrade():
    op.create_table("demo_broken_items", sa.Column("id", sa.Integer, primary_key=True))
'''

_SECOND = '''"""Revision ID: 0002_broken"""
import sqlalchemy as sa
from alembic import op

revision = "0002_broken"
down_revision = "0001_items"


def upgrade():
    op.add_column("demo_broken_items", sa.Column("price", sa.Integer))
    op.execute("SELECT 1 / 0")
'''


@pytest.mark.asyncio
async def test_a_failing_revision_leaves_the_tables_as_they_were(
    install, scratch: AsyncEngine, tmp_path: Path
) -> None:
    (tmp_path / "0001_items.py").write_text(_FIRST)
    (tmp_path / "0002_broken.py").write_text(_SECOND)
    install("demo-broken", tmp_path)

    upgraded, failed = await upgrade_extensions(scratch)
    assert upgraded == []
    assert failed["demo-broken"].startswith("its migrations failed: ")
    assert "division by zero" in failed["demo-broken"]
    # Neither the first revision's table nor the version table stayed.
    assert await _tables(scratch, _SCHEMA) == set()


async def _waiting_on_advisory_lock(engine: AsyncEngine) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    while True:
        async with engine.connect() as observer:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :app"
                    " AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
                ),
                {"app": _APPLICATION_NAME},
            )
        if waiting:
            return
        assert loop.time() < deadline, f"no run waited on the lock in {_LOCK_WAIT_SECONDS}s"
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_second_run_waits_for_the_first(
    install, platform: AsyncEngine, scratch: AsyncEngine
) -> None:
    install("demo-shop", _DEMO_SHOP)
    async with platform.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATE_LOCK_KEY})
        await holder.commit()
        run = asyncio.create_task(upgrade_extensions(scratch))
        try:
            await _waiting_on_advisory_lock(platform)
            assert not run.done()
            assert "demo_shop_items" not in await _tables(scratch, _SCHEMA)
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATE_LOCK_KEY})
            await holder.commit()
    upgraded, failed = await asyncio.wait_for(run, _LOCK_WAIT_SECONDS)
    assert failed == {}
    assert upgraded == [Migrated("demo-shop", None, "0002_price")]


async def _waiting_for_the_migrate_lock(engine: AsyncEngine) -> None:
    """Return once a session waits for :data:`MIGRATE_LOCK_KEY`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    while True:
        async with engine.connect() as observer:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                    " AND NOT granted AND classid = 0 AND objid = :key"
                ),
                {"key": MIGRATE_LOCK_KEY},
            )
        if waiting:
            return
        assert loop.time() < deadline, f"no run waited on the lock in {_LOCK_WAIT_SECONDS}s"
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_the_platforms_migrations_wait_for_the_lock_too(
    monkeypatch, platform: AsyncEngine
) -> None:
    """Two migrate jobs never run the platform's migrations at once either."""
    monkeypatch.setattr(registry_module, "_entry_points", lambda: [])
    reset_extensions_for_tests()
    ran: list[str] = []
    monkeypatch.setattr(migrate, "upgrade_platform", lambda: ran.append("platform"))
    try:
        async with platform.connect() as holder:
            await holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATE_LOCK_KEY})
            await holder.commit()
            run = asyncio.create_task(migrate._upgrade(_PG_URL))
            try:
                await _waiting_for_the_migrate_lock(platform)
                assert ran == [] and not run.done()
            finally:
                await holder.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATE_LOCK_KEY}
                )
                await holder.commit()
        assert await asyncio.wait_for(run, _LOCK_WAIT_SECONDS) == 0
        assert ran == ["platform"]
    finally:
        reset_extensions_for_tests()
