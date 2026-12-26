# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Two uploads of different files under one name, saved at the same time.

An upload checks the name before it sends the bytes, without a lock, so two
uploads can both pass. Just before the row is saved, ``_claim_new_file``
checks again under the repository's row lock: the second upload waits there
until the first commits, then finds the name taken and gets 409.

SQLite, the suite's database, has no row locks, so this runs only on
PostgreSQL, when ``HEGEMONY_TEST_DATABASE_URL`` names a migrated database
(CI's PostgreSQL job).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import FileRepository, StoredFile
from apps.api.routers.repositories import _claim_new_file
from apps.api.tenancy import DEFAULT_ORG_ID
from tests.tenancy_helpers import org_context_vars

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else.
_APPLICATION_NAME = f"hegemony-test-upload-claim-race-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0


@dataclass
class _Database:
    sessions: async_sessionmaker[AsyncSession]
    repository: FileRepository


@pytest_asyncio.fixture
async def database() -> AsyncIterator[_Database]:
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run")
    engine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    repository = FileRepository(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name=f"Upload race {uuid4().hex[:8]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
    )
    async with sessions() as db:
        db.add(repository)
        await db.commit()
    try:
        yield _Database(sessions, repository)
    finally:
        async with sessions() as db:
            await db.execute(
                delete(StoredFile).where(StoredFile.file_repository_id == repository.id)
            )
            await db.execute(delete(FileRepository).where(FileRepository.id == repository.id))
            await db.commit()
        await engine.dispose()


async def _blocked_on_lock(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL lock."""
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
            if waiting:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


def _row(repository: FileRepository, sha256: str) -> StoredFile:
    return StoredFile(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        file_repository_id=repository.id,
        type="file",
        filename="cat9k.bin",
        size_bytes=3,
        sha256=sha256,
        object_key=f"files/file/{sha256[:2]}/{sha256}/cat9k.bin",
        source="upload",
        folder_path="iosxe",
        tags={},
        attributes={},
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )


@pytest.mark.asyncio
async def test_the_second_upload_under_a_name_waits_for_the_first_and_is_refused(database):
    repository = database.repository
    first_sha, second_sha = "a" * 64, "b" * 64

    with org_context_vars(DEFAULT_ORG_ID):
        async with database.sessions() as first, database.sessions() as second:
            # The first upload passes its claim and adds its row, not yet committed.
            assert (
                await _claim_new_file(first, repository.id, first_sha, "cat9k.bin", "iosxe") is None
            )
            first.add(_row(repository, first_sha))
            await first.flush()

            # The second, with other bytes under the same name, waits on the lock.
            claim = asyncio.create_task(
                _claim_new_file(second, repository.id, second_sha, "cat9k.bin", "iosxe")
            )
            await _blocked_on_lock(database.sessions)
            assert not claim.done()

            await first.commit()
            with pytest.raises(HTTPException) as refused:
                await claim
            await second.rollback()

        assert refused.value.status_code == 409
        assert refused.value.detail == "A file named cat9k.bin already exists in folder iosxe"
        async with database.sessions() as db:
            live = (
                await db.scalars(
                    select(StoredFile.sha256).where(
                        StoredFile.file_repository_id == repository.id,
                        StoredFile.deleted_at.is_(None),
                    )
                )
            ).all()
        assert live == [first_sha]
