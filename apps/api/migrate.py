# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform's migrate command: its own migrations, then each extension's.

``python -m apps.api.migrate`` (what the compose ``migrate`` service runs)
first applies the platform's migrations (``alembic upgrade head`` with
``apps/api/alembic.ini``), then every installed extension's own revisions
(:mod:`apps.api.extension_migrations`), all under one PostgreSQL advisory
lock. It exits 1 when an extension's revisions could not be applied; the
platform's are applied by then, and the API refuses that extension until a
later run succeeds.

The platform's chain starts at the 1.0.0 baseline (``001_baseline_1_0_0``).
Before it upgrades, the command reads the revision the database is at: one the
chain does not have stops it with exit status 1 and nothing changed. That
includes every revision of the chains the baseline replaced (the internal one
and the release candidates' ``001_baseline`` to ``004_*``): databases from
before 1.0.0 are not supported, and such an installation starts from an empty
database.

``python -m apps.api.migrate downgrade EXTENSION REVISION`` takes one
extension's tables back to ``REVISION`` (``base``: none of them), and leaves
the platform's alone.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Collection, Sequence
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from packages.core.extensions import refused_extensions
from packages.core.settings import get_settings

from .extension_migrations import (
    DowngradeRefused,
    downgrade_extensions,
    migrate_lock,
    upgrade_extensions_locked,
)

_API_DIR = Path(__file__).resolve().parent

#: The revision the platform's chain starts at, for the public 1.0.0.
BASELINE_REVISION = "001_baseline_1_0_0"


class UnsupportedRevision(Exception):
    """The database is at a revision this version of the platform does not have."""


def _alembic_config() -> Config:
    config = Config(str(_API_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(_API_DIR / "alembic"))
    config.set_main_option("path_separator", "os")
    return config


def upgrade_platform() -> None:
    """Apply the platform's own migrations (``alembic upgrade head``)."""
    command.upgrade(_alembic_config(), "head")


def known_revisions() -> set[str]:
    """The revisions of the platform's chain."""
    script = ScriptDirectory.from_config(_alembic_config())
    return {revision.revision for revision in script.walk_revisions()}


def check_platform_revision(current: Sequence[str], known: Collection[str]) -> None:
    """Refuse a database at a revision the platform's chain does not have.

    An empty database (``current`` is empty) and one at a revision of the
    chain pass; any other raises :class:`UnsupportedRevision`.
    """
    unknown = sorted(set(current) - set(known))
    if unknown:
        raise UnsupportedRevision(
            f"the database is at revision {', '.join(map(repr, unknown))}, which this version "
            "of Hegemony does not have: it was created by a newer version, or before 1.0.0 "
            "(a release candidate included). Databases created before 1.0.0 are not "
            "supported: start from an empty database"
        )


def _current_revisions(connection: Connection) -> list[str]:
    """The revisions ``alembic_version`` holds; none for a database that never had one."""
    if not inspect(connection).has_table("alembic_version"):
        return []
    return list(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())


async def _upgrade(database_url: str) -> int:
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    try:
        # One lock for the whole run, the platform's migrations included, so
        # two migrate jobs never run any of them at once.
        async with migrate_lock(engine) as connection:
            current = await connection.run_sync(_current_revisions)
            # Ends the read: Alembic changes alembic_version on a connection of its own.
            await connection.commit()
            try:
                check_platform_revision(current, known_revisions())
            except UnsupportedRevision as exc:
                print(f"Platform: {exc}", file=sys.stderr)
                return 1
            # Alembic's env.py runs an event loop of its own: a thread for it.
            await asyncio.to_thread(upgrade_platform)
            upgraded, failed = await upgrade_extensions_locked(connection)
    finally:
        await engine.dispose()
    for item in upgraded:
        if item.before == item.after:
            print(f"Extension {item.extension_id}: tables at {item.after}")
        else:
            print(
                f"Extension {item.extension_id}: tables upgraded from "
                f"{item.before or '(none)'} to {item.after}"
            )
    for extension_id, reason in sorted(failed.items()):
        print(f"Extension {extension_id}: {reason}", file=sys.stderr)
    # Not a failure (it may not fit this platform at all), but the API will
    # refuse it too, and its tables, if it has any, were left alone.
    for refused in refused_extensions():
        print(
            f"Extension {refused.id}: refused, its tables were left alone: {refused.reason}",
            file=sys.stderr,
        )
    return 1 if failed else 0


async def _downgrade_extension(database_url: str, extension_id: str, revision: str) -> int:
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    try:
        item = await downgrade_extensions(engine, extension_id, revision)
    except DowngradeRefused as exc:
        print(f"Extension {extension_id}: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(
        f"Extension {item.extension_id}: tables taken back from "
        f"{item.before or '(none)'} to {item.after or '(none)'}"
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m apps.api.migrate",
        description="Apply the platform's migrations, then each installed extension's.",
    )
    commands = parser.add_subparsers(dest="command")
    downgrade = commands.add_parser(
        "downgrade", help="Take one extension's tables back to a revision."
    )
    downgrade.add_argument("extension", help="The extension's id, as Settings → Extensions shows")
    downgrade.add_argument("revision", help="The revision to go back to; base removes them all")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command; its exit status."""
    args = _parser().parse_args(argv)
    database_url = get_settings().database_url
    if args.command == "downgrade":
        return asyncio.run(_downgrade_extension(database_url, args.extension, args.revision))
    return asyncio.run(_upgrade(database_url))


if __name__ == "__main__":  # pragma: no cover - the command itself
    sys.exit(main())
