# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Resumable upload expiry against PostgreSQL's timestamptz columns.

PostgreSQL returns ``timestamptz`` values time-zone aware, where the suite's
SQLite returns them naive. Comparing an aware expiry with a naive "now" raised
TypeError, so every request after the first failed on PostgreSQL only. This
runs when ``HEGEMONY_TEST_DATABASE_URL`` names a migrated database (CI's
PostgreSQL job).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod
from apps.api.models import FileRepository, FileUpload
from apps.api.routers.file_uploads import _upload_or_404
from apps.api.tenancy import DEFAULT_ORG_ID

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], FileRepository]]:
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run")
    engine = create_async_engine(_PG_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    repository = FileRepository(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name=f"Upload expiry {uuid4().hex[:8]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
    )
    async with maker() as db:
        db.add(repository)
        await db.commit()
    try:
        yield maker, repository
    finally:
        async with maker() as db:
            await db.execute(delete(FileRepository).where(FileRepository.id == repository.id))
            await db.commit()
        await engine.dispose()


def _upload(repository: FileRepository, expires_at: datetime) -> FileUpload:
    upload_id = uuid4()
    return FileUpload(
        id=upload_id,
        file_repository_id=repository.id,
        filename="image.bin",
        file_type="file",
        folder_path="",
        tags={},
        attributes={},
        length=8,
        received=4,
        staging_key=f"files/.uploads/{upload_id}",
        multipart_upload_id="mp-1",
        parts=[],
        created_at=datetime.now(UTC),
        expires_at=expires_at,
    )


@pytest.mark.asyncio
async def test_live_and_expired_uploads_are_told_apart(sessions, monkeypatch) -> None:
    maker, repository = sessions
    now = datetime.now(UTC)
    live = _upload(repository, now + timedelta(hours=1))
    expired = _upload(repository, now - timedelta(minutes=1))
    async with maker() as db:
        db.add_all([live, expired])
        await db.commit()

    async with maker() as db:
        found = await _upload_or_404(db, repository.id, live.id)
        assert found.expires_at.tzinfo is not None
        with pytest.raises(HTTPException) as refused:
            await _upload_or_404(db, repository.id, expired.id)
        assert refused.value.status_code == 404

    discarded: list[object] = []

    async def _conn(db, file_repository):
        return object()

    async def _discard(file_repository, upload, conn):
        discarded.append(upload.id)

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    monkeypatch.setattr("apps.api.routers.file_uploads.discard_upload_parts", _discard)
    async with maker() as db:
        await job_mod.run(db, datetime.now(UTC))
        await db.commit()
    assert discarded == [expired.id]
    async with maker() as db:
        assert await db.get(FileUpload, live.id) is not None
        assert await db.get(FileUpload, expired.id) is None


@pytest.mark.asyncio
async def test_chunk_sent_in_a_later_request_is_accepted(sessions, monkeypatch) -> None:
    """Create, then PATCH over HTTP, each request in a session of its own."""
    from contextlib import asynccontextmanager

    import httpx

    import apps.api.auth.rbac_middleware as rbac_mod
    import apps.api.db as db_module
    from apps.api.db import get_db
    from apps.api.main import app
    from tests.api.test_file_uploads import FakeStore, install_fake_store

    maker, repository = sessions
    install_fake_store(monkeypatch, FakeStore())

    async def _get_db():
        async with maker() as db:
            yield db

    @asynccontextmanager
    async def _session_factory():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(rbac_mod, "async_session_factory", _session_factory)
    monkeypatch.setattr(db_module, "async_session_factory", _session_factory)
    base = f"/file-repositories/{repository.id}/uploads"
    tus = {"Tus-Resumable": "1.0.0"}
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post(
                base,
                headers={**tus, "Upload-Length": "8", "Upload-Metadata": "filename YS5iaW4="},
            )
            assert created.status_code == 201, created.text
            upload_id = created.json()["id"]
            sent = await client.patch(
                f"{base}/{upload_id}",
                headers={
                    **tus,
                    "Content-Type": "application/offset+octet-stream",
                    "Upload-Offset": "0",
                },
                content=b"abcd",
            )
            assert sent.status_code == 204, sent.text
            assert sent.headers["Upload-Offset"] == "4"
            head = await client.head(f"{base}/{upload_id}", headers=tus)
            assert head.headers["Upload-Offset"] == "4"
    finally:
        app.dependency_overrides.pop(get_db, None)
        async with maker() as db:
            await db.execute(
                delete(FileUpload).where(FileUpload.file_repository_id == repository.id)
            )
            await db.commit()
