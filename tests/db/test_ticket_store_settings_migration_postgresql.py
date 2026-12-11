# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: revision 006 stores the ticket store's timeouts under their Valkey names.

A platform admin may have stored a timeout under the old name. The upgrade
renames the row; when a row under the new name exists too, that one wins.
The downgrade renames them back. Other rows are left alone.

Builds an empty database of its own on the server ``HEGEMONY_TEST_DATABASE_URL``
names and drops it afterwards; the test skips without one.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tests.db.test_migration_baseline_postgresql import _run

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a PostgreSQL server to run",
)
_BEFORE = "005_drop_stored_file_metadata_json"
_REVISION = "006_rename_ticket_store_settings"
_OLD = "bff_ticket_redis"
_NEW = "bff_ticket_valkey"


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """An engine on a new, empty database of the server; dropped afterwards."""
    name = f"hegemony_ticket_settings_{os.getpid()}_{uuid.uuid4().hex[:8]}"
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


async def _stored(engine: AsyncEngine) -> dict[str, object]:
    async with engine.connect() as connection:
        rows = await connection.execute(text("SELECT key, value FROM platform_setting_overrides"))
        return {key: value for key, value in rows}


@pytest.mark.asyncio
async def test_the_upgrade_renames_the_stored_timeouts_and_the_downgrade_back(
    engine: AsyncEngine,
) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE)
    async with engine.begin() as connection:
        for key, value in (
            (f"{_OLD}_socket_connect_timeout_seconds", 3.0),
            # Stored under both names: the new one wins.
            (f"{_OLD}_socket_timeout_seconds", 7.0),
            (f"{_NEW}_socket_timeout_seconds", 8.0),
            ("log_level", "DEBUG"),
        ):
            await connection.execute(
                text(
                    "INSERT INTO platform_setting_overrides (key, value) "
                    "VALUES (:key, CAST(:value AS jsonb))"
                ),
                {"key": key, "value": json.dumps(value)},
            )

    async with engine.connect() as connection:
        await connection.run_sync(_run, _REVISION)
    assert await _stored(engine) == {
        f"{_NEW}_socket_connect_timeout_seconds": 3.0,
        f"{_NEW}_socket_timeout_seconds": 8.0,
        "log_level": "DEBUG",
    }

    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE, downgrade=True)
    assert await _stored(engine) == {
        f"{_OLD}_socket_connect_timeout_seconds": 3.0,
        f"{_OLD}_socket_timeout_seconds": 8.0,
        "log_level": "DEBUG",
    }
