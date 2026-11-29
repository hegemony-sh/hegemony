# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An extension's own tables: the migrate command applies them, the API checks them.

A sample extension (``demo-shop``) adds a table in its first revision and
upgrades it in its second (``tests/api/extension_migrations/demo_shop``). The
platform's autogenerate leaves the extensions' tables alone.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, create_engine, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import hegemony_registry
from apps.api import extension_migrations, migrate
from apps.api.extension_migrations import (
    IncludeObject,
    Migrated,
    platform_autogenerate_includes,
    refuse_extensions_behind,
    upgrade_extension,
    upgrade_extensions,
    version_table,
)
from apps.api.models import Base
from packages.core.extensions import (
    Extension,
    ExtensionRegistry,
    InstalledExtension,
    get_extension,
    refuse_extension,
    refused_extensions,
    registry as registry_module,
    reset_extensions_for_tests,
)
from packages.core.settings import reset_settings

MIGRATIONS = Path(__file__).parent / "extension_migrations"
REGISTRY_MIGRATIONS = Path(hegemony_registry.__file__).parent / "migrations"
#: The platform's own revisions and the env.py that ``task db:revision`` runs.
PLATFORM_ALEMBIC = Path(migrate.__file__).parent / "alembic"


@dataclass
class _EntryPoint:
    name: str
    extension: Extension
    dist: Any = None

    def load(self):
        def register(registry: ExtensionRegistry) -> None:
            registry.register_extension(self.extension)

        return register


@pytest.fixture
def install(monkeypatch) -> Iterator[Any]:
    points: list[Any] = []
    monkeypatch.setattr(registry_module, "_entry_points", lambda: points)
    reset_extensions_for_tests()

    def _install(extension_id: str = "demo-shop", migrations: Any = MIGRATIONS / "demo_shop"):
        points.append(
            _EntryPoint(
                extension_id,
                Extension(id=extension_id, name="Demo Shop", description="", migrations=migrations),
            )
        )
        reset_extensions_for_tests()
        installed = get_extension(extension_id)
        assert installed is not None, refused_extensions()
        return installed

    yield _install
    reset_extensions_for_tests()


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'platform.db'}")
    yield engine
    await engine.dispose()


async def _columns(engine: AsyncEngine, table: str) -> list[str]:
    async with engine.connect() as connection:
        return await connection.run_sync(
            lambda sync: [column["name"] for column in inspect(sync).get_columns(table)]
        )


@pytest.mark.asyncio
async def test_the_migrate_command_adds_then_upgrades_an_extensions_table(install, engine):
    installed = install()
    # An earlier platform release shipped the first revision only.
    async with engine.connect() as connection:
        first = await connection.run_sync(upgrade_extension, installed, "0001_items")
    assert first == Migrated("demo-shop", None, "0001_items")
    assert await _columns(engine, "demo_shop_items") == ["id", "name"]

    upgraded, failed = await upgrade_extensions(engine)
    assert failed == {}
    assert upgraded == [Migrated("demo-shop", "0001_items", "0002_price")]
    assert await _columns(engine, "demo_shop_items") == ["id", "name", "price"]
    async with engine.connect() as connection:
        stored = (
            (
                await connection.execute(
                    text(f"SELECT version_num FROM {version_table('demo-shop')}")
                )
            )
            .scalars()
            .all()
        )
    assert stored == ["0002_price"]

    # Run again, nothing to do.
    assert await upgrade_extensions(engine) == (
        [Migrated("demo-shop", "0002_price", "0002_price")],
        {},
    )


def test_each_extension_keeps_its_version_in_a_table_of_its_own() -> None:
    assert version_table("demo-shop") == "alembic_version_demo_shop"
    assert version_table("registry") == "alembic_version_registry"


def _table_of(change: tuple[Any, ...]) -> str:
    target = change[1]
    if isinstance(target, Table):
        return target.name
    if getattr(target, "table", None) is not None:  # an index or a constraint
        return target.table.name
    return change[2]  # a column's change: (kind, schema, table, ...)


def _autogenerate(sync: Connection, include_object: IncludeObject | None) -> dict[str, set[str]]:
    """What autogenerate proposes against the platform's models: the kinds of change, by table."""
    opts = {} if include_object is None else {"include_object": include_object}
    proposed: dict[str, set[str]] = {}
    for diff in compare_metadata(MigrationContext.configure(sync, opts=opts), Base.metadata):
        for change in diff if isinstance(diff, list) else [diff]:
            proposed.setdefault(_table_of(change), set()).add(change[0])
    return proposed


def _platform_and_extensions(sync: Connection, registry: InstalledExtension) -> None:
    Base.metadata.create_all(sync)
    sync.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) PRIMARY KEY)"))
    # No extension's: one the platform's models dropped, one only looking like the registry's.
    sync.execute(text("CREATE TABLE zz_leftover (id INTEGER PRIMARY KEY)"))
    sync.execute(text("CREATE TABLE registryx_leftover (id INTEGER PRIMARY KEY)"))
    sync.commit()
    upgrade_extension(sync, registry)
    # demo-shop's tables, with demo-shop not installed here.
    not_installed = Extension(
        id="demo-shop", name="", description="", migrations=MIGRATIONS / "demo_shop"
    )
    upgrade_extension(sync, InstalledExtension(not_installed, None, None))


@pytest.mark.asyncio
# SQLite reflects no expression-based index, so autogenerate cannot compare those.
@pytest.mark.filterwarnings("ignore:.*expression-based index")
async def test_the_platforms_autogenerate_leaves_the_extensions_tables_alone(install, engine):
    """With the filter, autogenerate proposes no change to extensions' tables or version tables."""
    registry = install("registry", migrations=REGISTRY_MIGRATIONS)
    extensions = {
        "registry_image_transfers",
        "registry_retention_policies",
        "alembic_version_registry",
        "demo_shop_items",
        "alembic_version_demo_shop",
    }
    async with engine.connect() as connection:
        await connection.run_sync(_platform_and_extensions, registry)
        unfiltered = await connection.run_sync(_autogenerate, None)
        filtered = await connection.run_sync(
            lambda sync: _autogenerate(sync, platform_autogenerate_includes(sync))
        )

    # Without the filter, the platform's revision would drop them.
    assert {name for name, kinds in unfiltered.items() if "remove_table" in kinds} == {
        *extensions,
        "zz_leftover",
        "registryx_leftover",
    }
    assert extensions.isdisjoint(filtered)
    assert "alembic_version" not in filtered
    # A table no extension's name prefix covers is still proposed for dropping.
    assert {name for name, kinds in filtered.items() if "remove_table" in kinds} == {
        "zz_leftover",
        "registryx_leftover",
    }


@pytest.mark.filterwarnings("ignore:.*expression-based index")
def test_task_db_revision_runs_autogenerate_with_the_filter(install, tmp_path, monkeypatch):
    """The platform's ``alembic/env.py`` passes the filter to the autogenerate it runs."""
    registry = install("registry", migrations=REGISTRY_MIGRATIONS)
    database = tmp_path / "platform.db"
    head = ScriptDirectory(str(PLATFORM_ALEMBIC)).get_current_head()
    engine = create_engine(f"sqlite:///{database}")
    with engine.connect() as sync:
        _platform_and_extensions(sync, registry)
        # Autogenerate runs only on a database at the platform's newest revision.
        sync.execute(text("INSERT INTO alembic_version VALUES (:head)"), {"head": head})
        sync.commit()
    engine.dispose()

    proposed: dict[str, set[str]] = {}

    def capture(context: Any, revision: Any, directives: list[Any]) -> None:
        for op in directives[0].upgrade_ops.ops:
            proposed.setdefault(getattr(op, "table_name", ""), set()).add(type(op).__name__)
        directives[:] = []  # write no revision file

    # No ini file: Alembic's logging setup would replace the test run's.
    config = Config()
    config.set_main_option("script_location", str(PLATFORM_ALEMBIC))
    monkeypatch.setenv("HEGEMONY_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    reset_settings()
    try:
        command.revision(
            config, message="probe", autogenerate=True, process_revision_directives=capture
        )
    finally:
        reset_settings()

    extensions = {
        "registry_image_transfers",
        "registry_retention_policies",
        "alembic_version_registry",
        "demo_shop_items",
        "alembic_version_demo_shop",
    }
    assert extensions.isdisjoint(proposed)
    assert "alembic_version" not in proposed
    assert {name for name, kinds in proposed.items() if "DropTableOp" in kinds} == {
        "zz_leftover",
        "registryx_leftover",
    }


@pytest.mark.parametrize(
    ("name", "type_", "reflected", "compare_to", "included"),
    [
        ("registry_image_transfers", "table", True, None, False),
        # A refused extension's.
        ("demo_shop_items", "table", True, None, False),
        # Any extension's version table, installed or not.
        ("alembic_version_gone", "table", True, None, False),
        # No longer kept for the registry: a table of this name is a leftover like any other.
        ("image_transfers", "table", True, None, True),
        ("registryx_items", "table", True, None, True),
        ("zz_leftover", "table", True, None, True),
        # In the platform's models: compared as usual.
        ("registry_credentials", "table", False, Table("registry_credentials", MetaData()), True),
        ("registry_credentials", "table", False, None, True),
        # Alembic asks about the indexes of the tables it keeps only.
        ("ix_zz_leftover_id", "index", True, None, True),
    ],
)
def test_the_filter_leaves_out_only_the_extensions_tables_the_models_lack(
    install, name: str, type_: str, reflected: bool, compare_to: Any, included: bool
) -> None:
    install("registry", migrations=None)
    install("demo-shop")
    refuse_extension("demo-shop", "its settings do not validate: token_key")
    include = platform_autogenerate_includes(None)
    assert include(None, name, type_, reflected, compare_to) is included


@pytest.mark.asyncio
async def test_the_api_refuses_an_extension_whose_tables_are_behind(install, engine):
    installed = install()
    async with engine.connect() as connection:
        await connection.run_sync(upgrade_extension, installed, "0001_items")

    assert await refuse_extensions_behind(engine) == ["demo-shop"]
    assert get_extension("demo-shop") is None
    [refused] = refused_extensions()
    assert refused.reason == (
        "its tables are at revision 0001_items, not its newest 0002_price: run the migrate command"
    )


@pytest.mark.asyncio
async def test_tables_never_migrated_count_as_behind(install, engine):
    install()
    assert await refuse_extensions_behind(engine) == ["demo-shop"]
    [refused] = refused_extensions()
    assert refused.reason.startswith("its tables are at revision (none), not its newest")


@pytest.mark.asyncio
async def test_tables_at_the_newest_revision_keep_the_extension(install, engine):
    install()
    await upgrade_extensions(engine)
    assert await refuse_extensions_behind(engine) == []
    assert get_extension("demo-shop") is not None


@pytest.mark.asyncio
async def test_migrations_with_two_heads_are_refused_and_not_applied(install, engine):
    install(migrations=MIGRATIONS / "forked")
    assert await upgrade_extensions(engine) == (
        [],
        {"demo-shop": "its migrations have 2 heads, not one"},
    )
    assert await refuse_extensions_behind(engine) == ["demo-shop"]
    [refused] = refused_extensions()
    assert refused.reason == "its migrations have 2 heads, not one"


@pytest.mark.asyncio
async def test_a_failing_revision_is_reported_and_the_run_goes_on(install, engine, monkeypatch):
    install()

    def _fails(connection, installed, revision="heads"):
        connection.execute(text("CREATE TABLE demo_shop_half (id INTEGER)"))
        raise RuntimeError("revision 0002 broke")

    monkeypatch.setattr(extension_migrations, "upgrade_extension", _fails)
    upgraded, failed = await upgrade_extensions(engine)
    assert upgraded == []
    assert failed == {"demo-shop": "its migrations failed: RuntimeError: revision 0002 broke"}


def test_a_migrations_directory_that_does_not_exist_refuses_at_discovery(install, tmp_path):
    with pytest.raises(AssertionError):
        install(migrations=tmp_path / "missing")
    [refused] = refused_extensions()
    assert (
        refused.reason == f"its migrations directory {str(tmp_path / 'missing')!r} does not exist"
    )


def test_the_command_runs_the_platforms_migrations_then_the_extensions(
    install, tmp_path, monkeypatch, capsys
):
    install()
    order: list[str] = []
    monkeypatch.setattr(migrate, "upgrade_platform", lambda: order.append("platform"))
    database = f"sqlite+aiosqlite:///{tmp_path / 'command.db'}"
    monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=database))

    assert migrate.main([]) == 0
    assert order == ["platform"]
    assert "Extension demo-shop: tables upgraded from (none) to 0002_price" in (
        capsys.readouterr().out
    )
    assert migrate.main([]) == 0
    assert "Extension demo-shop: tables at 0002_price" in capsys.readouterr().out


def test_the_command_fails_when_an_extensions_tables_cannot_be_upgraded(
    install, tmp_path, monkeypatch, capsys
):
    install(migrations=MIGRATIONS / "forked")
    monkeypatch.setattr(migrate, "upgrade_platform", lambda: None)
    database = f"sqlite+aiosqlite:///{tmp_path / 'command.db'}"
    monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=database))

    assert migrate.main([]) == 1
    assert "Extension demo-shop: its migrations have 2 heads, not one" in capsys.readouterr().err


def test_the_command_takes_one_extensions_tables_back(install, tmp_path, monkeypatch, capsys):
    install()
    monkeypatch.setattr(migrate, "upgrade_platform", lambda: None)
    database = f"sqlite+aiosqlite:///{tmp_path / 'command.db'}"
    monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=database))
    assert migrate.main([]) == 0
    capsys.readouterr()

    assert migrate.main(["downgrade", "demo-shop", "0001_items"]) == 0
    assert "Extension demo-shop: tables taken back from 0002_price to 0001_items" in (
        capsys.readouterr().out
    )
    assert migrate.main(["downgrade", "demo-shop", "base"]) == 0
    assert "Extension demo-shop: tables taken back from 0001_items to (none)" in (
        capsys.readouterr().out
    )
    with closing(sqlite3.connect(tmp_path / "command.db")) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "demo_shop_items" not in tables


@pytest.mark.parametrize(
    ("extension_id", "reason"),
    [
        ("missing", "'missing' is not an installed extension"),
        ("plain", "'plain' has no tables of its own"),
    ],
)
def test_the_command_refuses_to_take_back_what_is_not_there(
    install, tmp_path, monkeypatch, capsys, extension_id, reason
):
    install("plain", migrations=None)
    database = f"sqlite+aiosqlite:///{tmp_path / 'command.db'}"
    monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=database))
    assert migrate.main(["downgrade", extension_id, "base"]) == 1
    assert f"Extension {extension_id}: {reason}" in capsys.readouterr().err


def test_the_command_names_a_refused_extension(install, tmp_path, monkeypatch, capsys):
    install()
    refuse_extension("demo-shop", "its settings do not validate: token_key")
    monkeypatch.setattr(migrate, "upgrade_platform", lambda: None)
    database = f"sqlite+aiosqlite:///{tmp_path / 'command.db'}"
    monkeypatch.setattr(migrate, "get_settings", lambda: SimpleNamespace(database_url=database))

    assert migrate.main([]) == 0
    assert (
        "Extension demo-shop: refused, its tables were left alone: "
        "its settings do not validate: token_key"
    ) in capsys.readouterr().err
