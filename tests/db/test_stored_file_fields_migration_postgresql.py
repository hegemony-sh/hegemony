# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: revision 003 moves a stored file's metadata into columns, 005 drops it.

A file's ``metadata_json`` held its folder (key ``folder_path``) and anything
else a client sent. The upgrade copies the folder into ``folder_path`` and
the rest into ``attributes``, and adds an empty ``tags`` map; a folder value
the API could not have written stays in the attributes and the file goes to
the root. The downgrade writes the folder and the attributes back.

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
_BEFORE = "002_add_internal_idempotency_keys"
_REVISION = "003_add_stored_file_tags_attributes"

#: metadata_json before the upgrade -> (folder_path, attributes) after it.
_CASES: dict[str, tuple[object, str, dict[str, object]]] = {
    "plain.bin": ({}, "", {}),
    "foldered.bin": (
        {"folder_path": "iosxe/17.9", "platform": "iosxe"},
        "iosxe/17.9",
        {"platform": "iosxe"},
    ),
    "slashes.bin": ({"folder_path": "/fw/"}, "fw", {}),
    "not-text.bin": ({"folder_path": 7, "x": 1}, "", {"folder_path": 7, "x": 1}),
    "too-long.bin": ({"folder_path": "a" * 501}, "", {"folder_path": "a" * 501}),
}


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """An engine on a new, empty database of the server; dropped afterwards."""
    name = f"hegemony_stored_files_{os.getpid()}_{uuid.uuid4().hex[:8]}"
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


async def _insert_files(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        org_id = (
            await connection.execute(text("SELECT id FROM organizations ORDER BY slug LIMIT 1"))
        ).scalar_one()
        repository_id = uuid.uuid4()
        await connection.execute(
            text(
                "INSERT INTO file_repositories (id, name, kind, endpoint_url, bucket, prefix,"
                " is_default, created_at, org_id)"
                " VALUES (:id, 'Firmware', 's3', 'http://store:9000', 'b', 'files', false,"
                " now(), :org)"
            ),
            {"id": repository_id, "org": org_id},
        )
        for filename, (metadata, _, _) in _CASES.items():
            await connection.execute(
                text(
                    "INSERT INTO stored_files (id, file_repository_id, type, filename,"
                    " size_bytes, sha256, object_key, source, metadata_json, created_at, org_id)"
                    " VALUES (:id, :repo, 'file', :name, 1, :sha, :key, 'upload',"
                    " CAST(:metadata AS jsonb), now(), :org)"
                ),
                {
                    "id": uuid.uuid4(),
                    "repo": repository_id,
                    "name": filename,
                    "sha": "ab" * 32,
                    "key": f"files/{filename}",
                    "metadata": json.dumps(metadata),
                    "org": org_id,
                },
            )


@pytest.mark.asyncio
async def test_the_upgrade_moves_metadata_into_columns_and_the_downgrade_back(
    engine: AsyncEngine,
) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE)
    await _insert_files(engine)

    async with engine.connect() as connection:
        await connection.run_sync(_run, _REVISION)
        rows = {
            row.filename: row
            for row in (
                await connection.execute(
                    text("SELECT filename, folder_path, tags, attributes FROM stored_files")
                )
            ).all()
        }
        defaults = (
            await connection.execute(
                text(
                    "SELECT column_name, column_default FROM information_schema.columns"
                    " WHERE table_name = 'stored_files'"
                    " AND column_name IN ('folder_path', 'tags', 'attributes')"
                )
            )
        ).all()

    for filename, (_, folder, attributes) in _CASES.items():
        assert (rows[filename].folder_path, rows[filename].attributes) == (folder, attributes)
        assert rows[filename].tags == {}
    # Only the folder keeps a server default, as the model declares.
    assert {column: default for column, default in defaults} == {
        "folder_path": "''::character varying",
        "tags": None,
        "attributes": None,
    }

    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE stored_files SET tags = '{\"role\": \"fw\"}' WHERE filename = 'plain.bin'")
        )
    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE, downgrade=True)
        restored = {
            filename: metadata
            for filename, metadata in (
                await connection.execute(text("SELECT filename, metadata_json FROM stored_files"))
            ).all()
        }

    assert restored["plain.bin"] == {}
    assert restored["foldered.bin"] == {"folder_path": "iosxe/17.9", "platform": "iosxe"}
    assert restored["slashes.bin"] == {"folder_path": "fw"}
    # A folder value the API never wrote did not survive as a folder.
    assert restored["not-text.bin"] == {"x": 1}


_DROP_REVISION = "005_drop_stored_file_metadata_json"


@pytest.mark.asyncio
async def test_revision_005_drops_metadata_json_and_its_downgrade_restores_it(
    engine: AsyncEngine,
) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE)
    await _insert_files(engine)

    async with engine.connect() as connection:
        await connection.run_sync(_run, _DROP_REVISION)
        columns = (
            await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'stored_files' AND column_name = 'metadata_json'"
                )
            )
        ).all()
    assert columns == []

    async with engine.connect() as connection:
        await connection.run_sync(_run, _REVISION, downgrade=True)
        restored = {
            row.filename: row
            for row in (
                await connection.execute(
                    text(
                        "SELECT s.filename, s.metadata_json, c.column_default"
                        " FROM stored_files s, information_schema.columns c"
                        " WHERE c.table_name = 'stored_files'"
                        " AND c.column_name = 'metadata_json'"
                    )
                )
            ).all()
        }

    # The column comes back filled from the folder and the attributes, with no
    # server default, as the baseline declared it.
    assert restored["plain.bin"].metadata_json == {}
    assert restored["foldered.bin"].metadata_json == {
        "folder_path": "iosxe/17.9",
        "platform": "iosxe",
    }
    assert restored["slashes.bin"].metadata_json == {"folder_path": "fw"}
    assert {row.column_default for row in restored.values()} == {None}

    # Revision 003's own downgrade still finds the column it writes.
    async with engine.connect() as connection:
        await connection.run_sync(_run, _BEFORE, downgrade=True)
