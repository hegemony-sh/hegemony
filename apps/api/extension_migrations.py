# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tables of an extension's own: its Alembic revisions, applied and checked.

An extension declares a directory of Alembic revisions
(``Extension.migrations``, with one head). The platform's migrate command
(:mod:`apps.api.migrate`) applies them after its own migrations, each
extension's version kept in a table of its own (``alembic_version_<prefix>``),
under one advisory lock so that two runs never overlap. Each revision has a
``downgrade()`` too, as the platform's own do; the migrate command's
``downgrade`` takes one extension's tables back to a revision.

The API never changes the schema itself. At its start it compares each
extension's version table with the extension's newest revision and refuses
an extension whose tables are behind (or whose revisions do not load), so
none of its routes, hooks or step access runs on tables it does not expect,
until the migrate command has run.

The platform's own revisions leave these tables alone: ``task db:revision``
compares the database with the platform's models only, and
:func:`platform_autogenerate_includes` keeps it from proposing to drop them.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from packages.core.extensions import (
    InstalledExtension,
    extension_name_prefix,
    get_extension,
    installed_extensions,
    refuse_extension,
    refused_extensions,
)

logger = logging.getLogger(__name__)

#: The PostgreSQL advisory lock the migrate command holds while it upgrades
#: the extensions' tables ("hgmx").
MIGRATE_LOCK_KEY = 0x68676D78

#: An extension's version table is this and its name prefix; the platform's
#: own is Alembic's ``alembic_version``.
_VERSION_TABLE_PREFIX = "alembic_version_"

#: Alembic's ``include_object``: (object, name, type, reflected, compare_to) -> keep it.
IncludeObject = Callable[[Any, str | None, str, bool, Any], bool]


@dataclass(frozen=True)
class Migrated:
    """One extension's tables after the migrate command: where they were and are."""

    extension_id: str
    before: str | None
    after: str | None


def version_table(extension_id: str) -> str:
    """The table holding the revision an extension's tables are at."""
    return f"{_VERSION_TABLE_PREFIX}{extension_name_prefix(extension_id)}"


def platform_autogenerate_includes(connection: Connection | None) -> IncludeObject:
    """Alembic's ``include_object`` for the platform's own revisions (``task db:revision``).

    Autogenerate compares the database with the platform's models
    (``Base.metadata``) only, so it would propose dropping every table an
    extension's migrations made. A table the models do not have is left out
    of the revision when it is an extension's:

    - a version table, ``alembic_version_<prefix>`` (Alembic itself leaves the
      platform's ``alembic_version`` alone);
    - a table named ``<prefix>_...``, for the prefix of an installed or
      refused extension, or of one a version table in the database names: an
      extension not installed where autogenerate runs keeps its tables too.

    Every other table that left the models is still proposed for dropping.
    Alembic asks nothing more about a table left out: its indexes and
    constraints stay out with it. The version tables are read from
    ``connection`` at the first question, which only autogenerate asks;
    without a connection (offline), only installed and refused extensions count.
    """
    prefixes: frozenset[str] | None = None

    def include(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
        nonlocal prefixes
        if type_ != "table" or not reflected or compare_to is not None or name is None:
            return True
        if name.startswith(_VERSION_TABLE_PREFIX):
            return False
        if prefixes is None:
            prefixes = _extension_prefixes(connection)
        return not any(name.startswith(f"{prefix}_") for prefix in prefixes)

    return include


def _extension_prefixes(connection: Connection | None) -> frozenset[str]:
    """The name prefixes of the extensions whose tables the database may hold."""
    ids = [item.id for item in installed_extensions()]
    ids += [item.id for item in refused_extensions()]
    found = {extension_name_prefix(extension_id) for extension_id in ids}
    if connection is not None:
        found.update(
            name.removeprefix(_VERSION_TABLE_PREFIX)
            for name in inspect(connection).get_table_names()
            if name.startswith(_VERSION_TABLE_PREFIX)
        )
    return frozenset(found)


def _script(installed: InstalledExtension) -> ScriptDirectory:
    path = os.fspath(installed.extension.migrations or "")
    return ScriptDirectory(path, version_locations=[path])


def migrations_problem(installed: InstalledExtension) -> str | None:
    """Why the extension's revisions cannot be applied, or None (also when it has none)."""
    if installed.extension.migrations is None:
        return None
    try:
        heads = _script(installed).get_heads()
    except Exception as exc:
        logger.exception("Extension %s: its migrations do not load", installed.id)
        return f"its migrations do not load: {type(exc).__name__}: {exc}"
    if len(heads) != 1:
        return f"its migrations have {len(heads)} heads, not one"
    return None


def head_revision(installed: InstalledExtension) -> str:
    """The newest revision of the extension's tables."""
    [head] = _script(installed).get_heads()
    return head


def current_revision(connection: Connection, installed: InstalledExtension) -> str | None:
    """The revision the extension's tables are at, None when never migrated (sync)."""
    context = MigrationContext.configure(
        connection, opts={"version_table": version_table(installed.id)}
    )
    return context.get_current_revision()


def _migrate(
    connection: Connection, installed: InstalledExtension, revision: str, *, downgrade: bool
) -> Migrated:
    script = _script(installed)
    config = Config()
    config.set_main_option("script_location", os.fspath(installed.extension.migrations or ""))
    before = current_revision(connection, installed)

    # What `alembic upgrade` and `alembic downgrade` call.
    def _steps(rev: Any, _context: Any) -> Any:
        if downgrade:
            return script._downgrade_revs(revision, rev)  # noqa: SLF001
        return script._upgrade_revs(revision, rev)  # noqa: SLF001

    with EnvironmentContext(config, script, fn=_steps, destination_rev=revision) as env:
        env.configure(connection=connection, version_table=version_table(installed.id))
        with env.begin_transaction():
            env.run_migrations()
    if connection.in_transaction():
        connection.commit()
    return Migrated(installed.id, before, current_revision(connection, installed))


def upgrade_extension(
    connection: Connection, installed: InstalledExtension, revision: str = "heads"
) -> Migrated:
    """Apply the extension's revisions up to ``revision`` (sync).

    They run in one transaction, committed at the end: on PostgreSQL a
    revision that fails leaves the extension's tables as they were.
    """
    return _migrate(connection, installed, revision, downgrade=False)


def downgrade_extension(
    connection: Connection, installed: InstalledExtension, revision: str
) -> Migrated:
    """Take the extension's tables back to ``revision`` (``base``: none of them; sync)."""
    return _migrate(connection, installed, revision, downgrade=True)


@asynccontextmanager
async def migrate_lock(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A connection holding :data:`MIGRATE_LOCK_KEY` (on PostgreSQL) while in use."""
    async with engine.connect() as connection:
        postgresql = connection.dialect.name == "postgresql"
        if postgresql:
            await connection.execute(
                text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATE_LOCK_KEY}
            )
            await connection.commit()
        try:
            yield connection
        finally:
            if postgresql:
                await connection.rollback()
                await connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATE_LOCK_KEY}
                )
                await connection.commit()


async def upgrade_extensions(engine: AsyncEngine) -> tuple[list[Migrated], dict[str, str]]:
    """Apply every installed extension's revisions under :func:`migrate_lock`."""
    async with migrate_lock(engine) as connection:
        return await upgrade_extensions_locked(connection)


async def upgrade_extensions_locked(
    connection: AsyncConnection,
) -> tuple[list[Migrated], dict[str, str]]:
    """Apply every installed extension's revisions; the upgraded ones and the failures.

    ``connection`` holds :data:`MIGRATE_LOCK_KEY` (on PostgreSQL), so two
    migrate commands never change the same tables at once. One extension's
    failure leaves the others to run; its reason is returned.
    """
    upgraded: list[Migrated] = []
    failed: dict[str, str] = {}
    for installed in installed_extensions():
        if installed.extension.migrations is None:
            continue
        problem = migrations_problem(installed)
        if problem is not None:
            failed[installed.id] = problem
            continue
        try:
            upgraded.append(await connection.run_sync(upgrade_extension, installed))
        except Exception as exc:
            logger.exception("Extension %s: its migrations failed", installed.id)
            await connection.rollback()
            failed[installed.id] = f"its migrations failed: {type(exc).__name__}: {exc}"
    return upgraded, failed


class DowngradeRefused(Exception):
    """The extension's tables cannot be taken back: it is not installed, or has none."""


async def downgrade_extensions(engine: AsyncEngine, extension_id: str, revision: str) -> Migrated:
    """Take one installed extension's tables back to ``revision``, under the lock.

    The API refuses the extension from its next start until the migrate
    command has upgraded its tables again.
    """
    installed = get_extension(extension_id)
    if installed is None:
        raise DowngradeRefused(f"{extension_id!r} is not an installed extension")
    if installed.extension.migrations is None:
        raise DowngradeRefused(f"{extension_id!r} has no tables of its own")
    problem = migrations_problem(installed)
    if problem is not None:
        raise DowngradeRefused(problem)
    async with migrate_lock(engine) as connection:
        return await connection.run_sync(downgrade_extension, installed, revision)


async def refuse_extensions_behind(engine: AsyncEngine) -> list[str]:
    """At API start: refuse each extension whose tables are not at its newest revision.

    Also refuses one whose revisions do not load. A database that cannot be
    read refuses them all: none of them runs on tables nobody checked.
    Returns the ids refused.
    """
    candidates = [item for item in installed_extensions() if item.extension.migrations is not None]
    refused: list[str] = []
    checked: list[InstalledExtension] = []
    for installed in candidates:
        problem = migrations_problem(installed)
        if problem is None:
            checked.append(installed)
        else:
            refuse_extension(installed.id, problem)
            refused.append(installed.id)
    if not checked:
        return refused
    try:
        async with engine.connect() as connection:
            revisions = {
                installed.id: await connection.run_sync(current_revision, installed)
                for installed in checked
            }
    except Exception as exc:
        logger.exception("Could not read the extensions' table versions")
        for installed in checked:
            refuse_extension(installed.id, f"its tables could not be checked: {type(exc).__name__}")
            refused.append(installed.id)
        return refused
    for installed in checked:
        current, head = revisions[installed.id], head_revision(installed)
        if current != head:
            refuse_extension(
                installed.id,
                f"its tables are at revision {current or '(none)'}, not its newest {head}: "
                "run the migrate command",
            )
            refused.append(installed.id)
    return refused
