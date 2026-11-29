# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the platform's baseline revision, and the migrate command around it.

The platform's migration chain starts at ``001_baseline_1_0_0`` (for the public 1.0.0).
What SQLite (the rest of the suite) cannot show:

- an empty database upgraded with the chain is what ``Base.metadata`` declares,
  compared through Alembic's autogenerate comparison, with an empty diff. That
  comparison covers tables, columns, column types, nullability, foreign keys, unique
  constraints, indexes (their columns, order and uniqueness) and the server defaults a
  model declares;
- what that comparison cannot see is compared with the models through PostgreSQL by
  tests of their own (PostgreSQL normalises both sides): the CHECK constraints (the same
  names in both, equal definitions), the predicates of partial indexes (the same indexes
  in both, equal predicates) and the labels of the enum types;
- what no model declares is asserted to be there: the view, the trigger (it fires BEFORE
  UPDATE OR DELETE FOR EACH ROW, and refuses both unless the retention path lifts it) and
  the two organizations; so are the two circular foreign keys, which the models declare
  with ``use_alter`` and the baseline adds after both tables exist;
- the keyset and tag indexes, which the models declare, are asserted with their whole
  definition too: access method, columns in order, and no predicate, uniqueness or storage
  parameters, of which the comparison sees only the columns, their order and uniqueness;
- compared by nothing here, so a revision that changes one of them asserts it itself:
  primary keys, the access method of an index a model declares, server defaults no model
  declares, triggers and functions other than the audit log's, and the definition of the
  view (the test only selects from it);
- the baseline downgrades to an empty database;
- the migrate command upgrades an empty database, and refuses a database at a revision
  the chain does not have (any of the chains the baseline replaced included), changing
  nothing and saying that databases from before 1.0.0 are not supported; it reads the
  revision only once it holds the migrate lock.

Each test builds an empty database of its own on the server
``HEGEMONY_TEST_DATABASE_URL`` names (it needs the right to create databases) and
drops it afterwards; the tests skip otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, Enum, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from apps.api import models  # noqa: F401  (registers the tables on Base.metadata)
from apps.api.db import Base
from apps.api.extension_migrations import MIGRATE_LOCK_KEY
from apps.api.migrate import BASELINE_REVISION

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "apps" / "api"
_MIGRATE_SECONDS = 180.0
_LOCK_WAIT_SECONDS = 60.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a PostgreSQL server to run",
)

#: Tables the comparison leaves out: Alembic's own. Every other table the baseline creates
#: has a model.
_NOT_MODELLED_TABLES = frozenset({"alembic_version"})
#: The view the Configuration Exchange router reads. Alembic does not reflect views, so
#: the comparison never sees it; it is named here so that a release that does cannot turn
#: the test red over an object no model declares. ``test_what_the_comparison_leaves_out_is_there``
#: asserts it exists instead.
_VIEWS = frozenset({"v_config_exchange_operations"})
#: The keyset-pagination indexes under the view's three sources, and the GIN index on a step
#: run's tags. The models declare them, so the comparison checks their columns and order, but
#: not their access method or storage parameters. They are asserted below to have exactly this
#: definition (the access method and the columns in this order are what the keyset queries and
#: the tag filter depend on; a predicate, UNIQUE, INCLUDE or storage parameters would change
#: what they can use), as ``pg_indexes.indexdef`` words it after ``CREATE INDEX <name>``.
_KEYSET_AND_TAG_INDEXES = {
    "ix_platform_sync_runs_started_at_id": (
        "ON public.platform_sync_runs USING btree (started_at DESC, id)"
    ),
    "ix_git_sync_history_started_at_id": (
        "ON public.git_sync_history USING btree (started_at DESC, id)"
    ),
    "ix_config_exchange_runs_started_at_id": (
        "ON public.config_exchange_runs USING btree (started_at DESC, id)"
    ),
    "ix_config_exchange_runs_op_started_at": (
        "ON public.config_exchange_runs USING btree (operation, started_at DESC)"
    ),
    "ix_step_runs_tags_json": "ON public.step_runs USING gin (tags_json)",
    "ix_stored_files_tags_gin": "ON public.stored_files USING gin (tags)",
}
_CIRCULAR_FOREIGN_KEYS = frozenset(
    {"fk_platform_sync_profiles_last_run_id", "fk_runs_parent_step_run_id"}
)
#: The bits of ``pg_trigger.tgtype`` that say when and how often a trigger fires.
_TRIGGER_FOR_EACH_ROW = 1
_TRIGGER_BEFORE = 2
_TRIGGER_DELETE = 8
_TRIGGER_UPDATE = 16


@pytest_asyncio.fixture
async def database() -> AsyncIterator[str]:
    """The URL of a new, empty database on the server; dropped afterwards."""
    name = f"hegemony_baseline_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(_PG_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield make_url(_PG_URL).set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture
async def engine(database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database)
    yield engine
    await engine.dispose()


def _config() -> Config:
    """The platform's Alembic configuration, with its scripts found from any directory."""
    config = Config(str(_API_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(_API_DIR / "alembic"))
    config.set_main_option("path_separator", "os")
    return config


#: The newest revision of the platform's chain: where the command leaves a database. It
#: upgrades a database at the baseline to it.
_HEAD = ScriptDirectory.from_config(_config()).get_current_head()


def _run(connection: Connection, destination: str, *, downgrade: bool = False) -> None:
    """Run the platform's revisions to ``destination``, as ``alembic upgrade`` would.

    Not through ``env.py``: that one reconfigures the logging of the whole test process
    and reads the settings, and the database here is not the one they name.
    """
    config = _config()
    script = ScriptDirectory.from_config(config)

    def steps(revision: Any, _context: Any) -> Any:
        if downgrade:
            return script._downgrade_revs(destination, revision)  # noqa: SLF001
        return script._upgrade_revs(destination, revision)  # noqa: SLF001

    with EnvironmentContext(config, script, fn=steps, destination_rev=destination) as env:
        env.configure(connection=connection)
        with env.begin_transaction():
            env.run_migrations()
    connection.commit()


def _include_object(
    _obj: Any, name: str | None, type_: str, _reflected: bool, _compare_to: Any
) -> bool:
    """Leave out of the comparison what no model declares (see the constants above).

    Alembic passes the arguments by position.
    """
    if type_ == "table":
        return name not in _NOT_MODELLED_TABLES and name not in _VIEWS
    return True


def _compare_declared_defaults(
    _context: Any,
    _inspected_column: Any,
    metadata_column: Any,
    _inspected_default: Any,
    _metadata_default: Any,
    _rendered_metadata_default: Any,
) -> bool | None:
    """Compare a server default only where the model declares one.

    ``None`` leaves the comparison to Alembic, which asks the server whether the two
    expressions are equal (so ``now()`` and ``CURRENT_TIMESTAMP`` are the same default);
    ``False`` says there is no difference. A few dozen columns have a default in the
    database that no model declares (the value a migration backfilled with, or a default
    the application always overrides). They are not compared: the baseline is where those
    defaults live, and the models have nothing to say about them. Alembic passes the
    arguments by position.
    """
    return False if metadata_column.server_default is None else None


def _differences(connection: Connection) -> list[Any]:
    context = MigrationContext.configure(
        connection,
        opts={
            "compare_type": True,
            "compare_server_default": _compare_declared_defaults,
            "include_object": _include_object,
        },
    )
    return compare_metadata(context, Base.metadata)


async def _scalars(engine: AsyncEngine, statement: str, **parameters: Any) -> list[Any]:
    async with engine.connect() as connection:
        return list((await connection.execute(text(statement), parameters)).scalars())


async def _rows(engine: AsyncEngine, statement: str, **parameters: Any) -> list[tuple[Any, ...]]:
    async with engine.connect() as connection:
        return [tuple(row) for row in (await connection.execute(text(statement), parameters)).all()]


@pytest.mark.asyncio
async def test_the_baseline_creates_what_the_models_declare(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")
        differences = await connection.run_sync(_differences)
    assert differences == []


@pytest.mark.asyncio
async def test_what_the_comparison_leaves_out_is_there(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")

    assert set(
        await _scalars(engine, "SELECT viewname FROM pg_views WHERE schemaname = 'public'")
    ) == (_VIEWS)
    assert await _scalars(engine, "SELECT count(*) FROM v_config_exchange_operations") == [0]
    definitions = dict(
        await _rows(
            engine, "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
        )
    )
    assert set(definitions) >= set(_KEYSET_AND_TAG_INDEXES)
    for name, expected in _KEYSET_AND_TAG_INDEXES.items():
        assert definitions[name] == f"CREATE INDEX {name} {expected}"
    foreign_keys = set(
        await _scalars(engine, "SELECT conname FROM pg_constraint WHERE contype = 'f'")
    )
    assert foreign_keys >= _CIRCULAR_FOREIGN_KEYS
    tables = set(
        await _scalars(engine, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    assert tables >= _NOT_MODELLED_TABLES

    async with engine.connect() as connection:
        rows = (
            await connection.execute(
                text("SELECT id::text, slug, is_active, is_shared FROM organizations ORDER BY slug")
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        ("00000000-0000-0000-0000-000000000001", "default", True, False),
        ("00000000-0000-0000-0000-000000000002", "shared", False, True),
    ]


@pytest.mark.asyncio
async def test_the_audit_log_is_append_only(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")
    # BEFORE UPDATE OR DELETE, FOR EACH ROW: not INSERT, TRUNCATE or INSTEAD OF.
    assert await _rows(
        engine,
        "SELECT tgname, tgtype FROM pg_trigger"
        " WHERE tgrelid = CAST('audit_logs' AS regclass) AND NOT tgisinternal",
    ) == [
        (
            "trg_audit_logs_immutable",
            _TRIGGER_FOR_EACH_ROW | _TRIGGER_BEFORE | _TRIGGER_DELETE | _TRIGGER_UPDATE,
        )
    ]
    insert = (
        "INSERT INTO audit_logs (id, ts, event_type, action, outcome, details_json)"
        " VALUES (gen_random_uuid(), now(), 'test', 'create', 'success', '{}')"
    )
    async with engine.begin() as connection:
        await connection.execute(text(insert))
    with pytest.raises(DBAPIError, match="append-only"):
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE audit_logs SET action = 'update'"))
    assert await _scalars(engine, "SELECT action FROM audit_logs") == ["create"]
    # A DELETE without the maintenance setting is refused as well, and the row stays.
    with pytest.raises(DBAPIError, match="append-only"):
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM audit_logs"))
    assert await _scalars(engine, "SELECT count(*) FROM audit_logs") == [1]
    # Retention lifts it, for its own transaction.
    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL hegemony.audit_maintenance = 'on'"))
        await connection.execute(text("DELETE FROM audit_logs"))
    assert await _scalars(engine, "SELECT count(*) FROM audit_logs") == [0]


def _compare_what_alembic_skips(connection: Connection) -> list[str]:
    """Where a CHECK constraint or a partial index differs from the model's, in PostgreSQL's words.

    Alembic's comparison does not look at either. The model's own definition is added
    under another name, PostgreSQL's normal form of it is read back next to the baseline's,
    and the transaction is rolled back. Both are compared both ways: the database has no
    CHECK constraint (outside the tables no model declares) that a model does not name, and
    no index with a predicate that a model does not declare with a ``postgresql_where``.
    """
    dialect = connection.dialect
    problems: list[str] = []
    declared_checks: set[tuple[str, str]] = set()
    declared_partial: set[str] = set()

    def compiled(clause: Any) -> str:
        return str(clause.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))

    def definition(statement: str, **parameters: Any) -> str | None:
        return connection.execute(text(statement), parameters).scalar()

    for table in Base.metadata.sorted_tables:
        for constraint in table.constraints:
            if not isinstance(constraint, CheckConstraint) or constraint.name is None:
                continue
            declared_checks.add((table.name, str(constraint.name)))
            statement = (
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = CAST(:table AS regclass) AND conname = :name"
            )
            actual = definition(statement, table=table.name, name=constraint.name)
            connection.exec_driver_sql(
                f'ALTER TABLE "{table.name}" ADD CONSTRAINT zz_probe '
                f"CHECK ({compiled(constraint.sqltext)})"
            )
            declared = definition(statement, table=table.name, name="zz_probe")
            connection.exec_driver_sql(f'ALTER TABLE "{table.name}" DROP CONSTRAINT zz_probe')
            if actual != declared:
                problems.append(f"{table.name}.{constraint.name}: {actual!r}, model {declared!r}")
        for index in table.indexes:
            where = index.dialect_options["postgresql"]["where"]
            if where is None:
                continue
            declared_partial.add(str(index.name))
            statement = (
                "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
            )
            actual = definition(statement, name=index.name)
            connection.exec_driver_sql(
                f'CREATE INDEX zz_probe ON "{table.name}" ("{table.primary_key.columns.keys()[0]}")'
                f" WHERE {compiled(where)}"
            )
            declared = definition(statement, name="zz_probe")
            connection.exec_driver_sql("DROP INDEX zz_probe")
            if actual != declared:
                problems.append(f"{table.name}.{index.name}: {actual!r}, model {declared!r}")
    in_database = {
        (str(table), str(name))
        for table, name in connection.execute(
            text(
                "SELECT c.relname, k.conname FROM pg_constraint k"
                " JOIN pg_class c ON c.oid = k.conrelid"
                " WHERE k.contype = 'c' AND k.connamespace = CAST('public' AS regnamespace)"
            )
        )
        if table not in _NOT_MODELLED_TABLES
    }
    if in_database != declared_checks:
        problems.append(
            f"CHECK constraints no model names: {sorted(in_database - declared_checks)}; "
            f"named by a model and missing: {sorted(declared_checks - in_database)}"
        )
    partial_in_database = {
        str(name)
        for name, table in connection.execute(
            text(
                "SELECT c.relname, t.relname FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indexrelid"
                " JOIN pg_class t ON t.oid = i.indrelid"
                " WHERE i.indpred IS NOT NULL"
                " AND t.relnamespace = CAST('public' AS regnamespace)"
            )
        )
        if table not in _NOT_MODELLED_TABLES
    }
    if partial_in_database - declared_partial:
        problems.append(
            f"indexes with a predicate that no model declares: "
            f"{sorted(partial_in_database - declared_partial)}"
        )
    connection.rollback()
    return problems


@pytest.mark.asyncio
async def test_checks_and_partial_indexes_equal_the_models(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")
        problems = await connection.run_sync(_compare_what_alembic_skips)
    assert problems == []


def _declared_enums() -> dict[str, set[str]]:
    """The PostgreSQL enum types the models declare: type name to labels.

    A type several columns share is declared once; those columns must agree on its labels.
    """
    declared: dict[str, set[str]] = {}
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, Enum) and column.type.native_enum:
                name = str(column.type.name)
                labels = set(column.type.enums)
                assert declared.setdefault(name, labels) == labels, (
                    f"{table.name}.{column.name} gives {name} other labels"
                )
    return declared


@pytest.mark.asyncio
async def test_enum_labels_equal_the_models(engine: AsyncEngine) -> None:
    """Alembic's comparison does not read enum labels; ``ALTER TYPE ... ADD VALUE`` has to match.

    Compared as sets: PostgreSQL keeps the order that ``ADD VALUE`` gave the labels, which
    the models do not declare.
    """
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")
    in_database: dict[str, set[str]] = {}
    for name, label in await _rows(
        engine,
        "SELECT t.typname, e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid"
        " WHERE t.typnamespace = CAST('public' AS regnamespace)",
    ):
        in_database.setdefault(name, set()).add(label)
    assert in_database == _declared_enums()


@pytest.mark.asyncio
async def test_the_baseline_downgrades_to_an_empty_database(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, "head")
        await connection.run_sync(_run, "base", downgrade=True)
        tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
    # The version table stays, empty, as Alembic leaves it.
    assert tables == ["alembic_version"]
    assert await _scalars(engine, "SELECT version_num FROM alembic_version") == []
    assert await _scalars(engine, "SELECT typname FROM pg_type WHERE typtype = 'e'") == []
    assert (
        await _scalars(
            engine,
            "SELECT proname FROM pg_proc JOIN pg_namespace ON pg_namespace.oid = pronamespace"
            " WHERE nspname = 'public'",
        )
        == []
    )
    assert await _scalars(engine, "SELECT viewname FROM pg_views WHERE schemaname = 'public'") == []


async def _migrate(database: str) -> tuple[int, str, str]:
    """``python -m apps.api.migrate`` against ``database``: exit status, stdout, stderr."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "apps.api.migrate",
        cwd=_REPO_ROOT,
        env={**os.environ, "HEGEMONY_DATABASE_URL": database},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), _MIGRATE_SECONDS)
    except BaseException:
        # Timed out, or the test is over before the command: do not leave it running.
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


async def _baseline_database(engine: AsyncEngine) -> None:
    """Bring the database to the baseline, as a migrate job would have."""
    async with engine.connect() as connection:
        await connection.run_sync(_run, BASELINE_REVISION)


@pytest.mark.asyncio
async def test_the_command_upgrades_an_empty_database(database: str, engine: AsyncEngine) -> None:
    status, _stdout, stderr = await _migrate(database)

    assert status == 0, stderr
    assert await _scalars(engine, "SELECT version_num FROM alembic_version") == [_HEAD]
    assert await _scalars(engine, "SELECT slug FROM organizations ORDER BY slug") == [
        "default",
        "shared",
    ]
    # The registry extension made its own table; the platform makes none for it.
    tables = set(
        await _scalars(engine, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    assert "registry_image_transfers" in tables
    assert "image_transfers" not in tables


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revision",
    [
        # The release candidates' chain, its first and last revision.
        "001_baseline",
        "004_add_platform_setting_overrides",
        # The internal chain's head.
        "085_rename_interface_graph_to_form",
        "999_from_a_newer_version",
    ],
)
async def test_the_command_refuses_any_other_revision(
    database: str, engine: AsyncEngine, revision: str
) -> None:
    await _baseline_database(engine)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE alembic_version SET version_num = :revision"), {"revision": revision}
        )

    status, _stdout, stderr = await _migrate(database)

    assert status == 1
    assert f"revision '{revision}', which this version of Hegemony does not have" in stderr
    assert (
        "Databases created before 1.0.0 are not supported: start from an empty database"
    ) in stderr
    # Nothing changed: not the revision, and not the extensions' tables either.
    assert await _scalars(engine, "SELECT version_num FROM alembic_version") == [revision]
    tables = set(
        await _scalars(engine, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    assert not {name for name in tables if name.startswith("alembic_version_")}


async def _waiting_for_the_migrate_lock(
    engine: AsyncEngine, run: asyncio.Task[tuple[int, str, str]]
) -> None:
    """Return once a session of this database waits for :data:`MIGRATE_LOCK_KEY`.

    Fails at once, with what the command printed, when ``run`` (the command) ends first:
    while the test holds the lock the command cannot finish by asking for it.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    while True:
        waiting = await _scalars(
            engine,
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            " AND classid = 0 AND objid = :key"
            " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
            key=MIGRATE_LOCK_KEY,
        )
        if waiting[0]:
            return
        if run.done():
            status, stdout, stderr = run.result()
            pytest.fail(
                f"the command ended ({status}) before it waited for the lock:\n{stdout}{stderr}"
            )
        assert loop.time() < deadline, (
            f"the command did not wait for the lock in {_LOCK_WAIT_SECONDS}s"
        )
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_the_command_reads_the_revision_under_its_lock(
    database: str, engine: AsyncEngine
) -> None:
    """A job that waited for the lock acts on the revision the job before it left.

    The database is at a revision the chain does not have when the command starts, and at
    the baseline when it gets the lock: a command that read the revision before the lock
    would refuse a database it can upgrade.
    """
    await _baseline_database(engine)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": "004_add_platform_setting_overrides"},
        )
    async with engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATE_LOCK_KEY})
        await holder.commit()
        run = asyncio.create_task(_migrate(database))
        try:
            await _waiting_for_the_migrate_lock(engine, run)
            async with engine.begin() as connection:
                await connection.execute(
                    text("UPDATE alembic_version SET version_num = :revision"),
                    {"revision": BASELINE_REVISION},
                )
        except BaseException:
            # Failed before the command was let go: stop it, rather than leave it to the
            # fixture's DROP DATABASE.
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            raise
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATE_LOCK_KEY})
            await holder.commit()

    status, _stdout, stderr = await asyncio.wait_for(run, _MIGRATE_SECONDS)

    assert status == 0, stderr
    assert await _scalars(engine, "SELECT version_num FROM alembic_version") == [_HEAD]
