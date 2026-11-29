# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A permanent file delete whose object store fails still records a valid outcome.

The catalog row is removed whether or not the object goes with it — a broken
credential must never block deletion. The entry for that case used to carry
``partial_failure``, which is not in the vocabulary: with ``outcome`` a closed
set behind a CHECK constraint, emitting it raises and takes the whole request
down. These pin the outcome to the vocabulary and the detail that says the row
went.
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import (
    AuditLog,
    FileRepository as FileRepositoryModel,
    StoredFile as StoredFileModel,
)
from apps.api.routers.repositories import delete_file
from apps.api.tenancy import DEFAULT_ORG_ID
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

pytestmark = pytest.mark.asyncio


async def _seed_file(db_session) -> StoredFileModel:
    repo = FileRepositoryModel(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name=f"Repo {uuid4().hex[:6]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
        is_default=False,
    )
    stored = StoredFileModel(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        file_repository_id=repo.id,
        type="file",
        filename="image.bin",
        size_bytes=4,
        sha256="a" * 64,
        object_key=f"files/file/aa/{uuid4().hex}/image.bin",
        source="upload",
    )
    db_session.add_all([repo, stored])
    await db_session.commit()
    return stored


async def _entry(db_session, file_id) -> AuditLog:
    result = await db_session.execute(
        select(AuditLog).where(
            AuditLog.resource_type == "stored_file", AuditLog.resource_id == str(file_id)
        )
    )
    rows = list(result.scalars().all())
    assert len(rows) == 1, f"expected one entry, got {len(rows)}"
    return rows[0]


def _no_connection(monkeypatch):
    async def fake_resolve(db, repo):
        return None

    monkeypatch.setattr("apps.api.routers.repositories.resolve_repository_connection", fake_resolve)


async def test_a_successful_delete_records_success(db_session, monkeypatch):
    _no_connection(monkeypatch)
    monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: True)
    with org_context_vars(DEFAULT_ORG_ID):
        stored = await _seed_file(db_session)
        result = await delete_file(
            file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
        )
    assert result["status"] == "deleted"

    entry = await _entry(db_session, stored.id)
    assert entry.outcome == "success"
    assert "s3_error" not in (entry.details_json or {})


async def test_an_object_store_failure_is_recorded_not_raised(db_session, monkeypatch):
    """The request must survive: the row is gone, and the entry says the object is not."""
    _no_connection(monkeypatch)

    def boom(**kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("apps.api.routers.repositories.delete_object", boom)
    with org_context_vars(DEFAULT_ORG_ID):
        stored = await _seed_file(db_session)
        result = await delete_file(
            file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
        )
    assert result["status"] == "deleted"

    entry = await _entry(db_session, stored.id)
    assert entry.outcome == "failure", "the side effect failed; the vocabulary has a word for it"
    details = entry.details_json
    assert "connection refused" in details["s3_error"]
    assert details["catalog_row_deleted"] is True


async def test_a_refused_delete_is_recorded_the_same_way(db_session, monkeypatch):
    """delete_object returning False is the same story as raising."""
    _no_connection(monkeypatch)
    monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: False)
    with org_context_vars(DEFAULT_ORG_ID):
        stored = await _seed_file(db_session)
        await delete_file(file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    entry = await _entry(db_session, stored.id)
    assert entry.outcome == "failure"
    assert entry.details_json["s3_error"] == "delete_object returned False"
