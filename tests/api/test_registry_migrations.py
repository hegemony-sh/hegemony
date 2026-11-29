# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry extension's own tables: its migrations create them.

The first revision creates ``registry_image_transfers``, the table of image
imports (the platform's 1.0.0 baseline creates no table for the extension to
take over). The second creates ``registry_retention_policies``, the image
cleanup's rules. The PostgreSQL side (the table's indexes and constraints)
is in ``tests/db/test_extension_migrations_postgresql.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from apps.api.extension_migrations import (
    Migrated,
    downgrade_extension,
    head_revision,
    upgrade_extension,
)
from hegemony_registry import EXTENSION_ID
from packages.core.extensions import get_extension


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'platform.db'}")
    yield engine
    await engine.dispose()


async def _tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        return set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))


def _registry():
    installed = get_extension(EXTENSION_ID)
    assert installed is not None
    return installed


HEAD = "0002_retention_policies"


def test_the_registry_declares_one_head() -> None:
    assert head_revision(_registry()) == HEAD


@pytest.mark.asyncio
async def test_a_new_database_gets_the_registry_table(engine):
    async with engine.connect() as connection:
        upgraded = await connection.run_sync(upgrade_extension, _registry())
    assert upgraded == Migrated(EXTENSION_ID, None, HEAD)
    assert {
        "registry_image_transfers",
        "registry_retention_policies",
        "alembic_version_registry",
    } <= await _tables(engine)
    assert "image_transfers" not in await _tables(engine)


@pytest.mark.asyncio
async def test_a_database_at_the_first_revision_gets_the_retention_table(engine):
    async with engine.connect() as connection:
        await connection.run_sync(upgrade_extension, _registry(), "0001_image_transfers")
    assert "registry_retention_policies" not in await _tables(engine)

    async with engine.connect() as connection:
        upgraded = await connection.run_sync(upgrade_extension, _registry())

    assert upgraded == Migrated(EXTENSION_ID, "0001_image_transfers", HEAD)
    assert "registry_retention_policies" in await _tables(engine)
    async with engine.connect() as connection:
        rows = (await connection.execute(text("SELECT * FROM registry_retention_policies"))).all()
    # No rules saved: the cleanup applies its defaults until a platform admin saves some.
    assert rows == []


@pytest.mark.asyncio
async def test_the_downgrade_to_base_drops_the_registrys_tables(engine):
    async with engine.connect() as connection:
        await connection.run_sync(upgrade_extension, _registry())
    async with engine.connect() as connection:
        taken_back = await connection.run_sync(downgrade_extension, _registry(), "base")
    assert taken_back == Migrated(EXTENSION_ID, HEAD, None)
    tables = await _tables(engine)
    assert "registry_image_transfers" not in tables
    assert "registry_retention_policies" not in tables
    # Nothing is handed back to the platform under the table's old name.
    assert "image_transfers" not in tables
