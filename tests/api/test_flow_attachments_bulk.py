# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for bulk flow attachment creation endpoint.

Tests cover:
- Happy path: create multiple attachments
- Conflict handling: skip vs overwrite
- Invalid paths: path validation per item
- Partial failures: some items succeed, some fail
- Empty content: allowed in bulk items
- Folder delete and attachment download helpers
"""

import hashlib
import io
import zipfile
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowAttachment as FlowAttachmentModel
from apps.api.routers.flows import (
    bulk_create_flow_attachments,
    delete_flow_attachment_folder,
    download_flow_attachment,
    download_flow_attachments_archive,
    list_flow_attachments,
)
from apps.api.schemas import BulkAttachmentCreateRequest, BulkAttachmentItem
from tests.tenancy_helpers import DEFAULT_ORG_CTX


# Stub principal for tests
class _StubPrincipal:
    sub = "test-user-sub"
    username = "testuser"
    realm_roles: list[str] = []
    client_roles: list[str] = []
    groups: list[str] = []

    def has_role(self, role: str) -> bool:
        return role in self.realm_roles


_principal = _StubPrincipal()


@pytest.mark.asyncio
async def test_bulk_create_happy_path(db_session: AsyncSession, sample_flow) -> None:
    """Bulk create multiple attachments — all should succeed."""
    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="script.py", content="print('hello')"),
            BulkAttachmentItem(filename="config/settings.yaml", content="key: value"),
        ],
        on_conflict="skip",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 2
    assert response.overwritten == 0
    assert response.skipped == 0
    assert response.errors == 0
    assert len(response.results) == 2
    assert all(r.status == "created" for r in response.results)
    assert all(r.attachment_id is not None for r in response.results)

    # Verify persisted in DB
    result = await db_session.execute(
        select(FlowAttachmentModel).where(FlowAttachmentModel.flow_id == sample_flow.id)
    )
    attachments = result.scalars().all()
    assert len(attachments) == 2
    filenames = {a.filename for a in attachments}
    assert filenames == {"script.py", "config/settings.yaml"}


@pytest.mark.asyncio
async def test_bulk_create_conflict_skip(db_session: AsyncSession, sample_flow) -> None:
    """When on_conflict=skip, existing files are skipped."""
    # Pre-create an attachment
    existing = FlowAttachmentModel(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="existing.py",
        content="old content",
        content_hash=hashlib.sha256(b"old content").hexdigest(),
        size_bytes=len(b"old content"),
        created_by="test",
    )
    db_session.add(existing)
    await db_session.commit()

    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="existing.py", content="new content"),
            BulkAttachmentItem(filename="brand-new.py", content="fresh"),
        ],
        on_conflict="skip",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 1
    assert response.skipped == 1
    assert response.overwritten == 0

    # Verify existing content unchanged
    await db_session.refresh(existing)
    assert existing.content == "old content"


@pytest.mark.asyncio
async def test_bulk_create_conflict_overwrite(db_session: AsyncSession, sample_flow) -> None:
    """When on_conflict=overwrite, existing files are updated."""
    existing = FlowAttachmentModel(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="overwrite-me.py",
        content="old",
        content_hash=hashlib.sha256(b"old").hexdigest(),
        size_bytes=3,
        created_by="test",
    )
    db_session.add(existing)
    await db_session.commit()

    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="overwrite-me.py", content="updated content"),
        ],
        on_conflict="overwrite",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.overwritten == 1
    assert response.created == 0
    assert response.results[0].status == "overwritten"

    # Verify content was updated
    await db_session.refresh(existing)
    assert existing.content == "updated content"


@pytest.mark.asyncio
async def test_bulk_create_duplicate_filenames_in_same_request_respect_skip(
    db_session: AsyncSession, sample_flow
) -> None:
    """Repeated filenames in one request should honor skip semantics after the first create."""
    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="dupe.txt", content="first"),
            BulkAttachmentItem(filename="dupe.txt", content="second"),
        ],
        on_conflict="skip",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 1
    assert response.overwritten == 0
    assert response.skipped == 1
    assert response.errors == 0
    assert [result.status for result in response.results] == ["created", "skipped_conflict"]

    saved = await db_session.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.flow_id == sample_flow.id,
            FlowAttachmentModel.filename == "dupe.txt",
        )
    )
    attachment = saved.scalar_one()
    assert attachment.content == "first"


@pytest.mark.asyncio
async def test_bulk_create_duplicate_filenames_in_same_request_respect_overwrite(
    db_session: AsyncSession, sample_flow
) -> None:
    """Repeated filenames in one request should honor overwrite semantics after the first create."""
    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="dupe.txt", content="first"),
            BulkAttachmentItem(filename="dupe.txt", content="second"),
        ],
        on_conflict="overwrite",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 1
    assert response.overwritten == 1
    assert response.skipped == 0
    assert response.errors == 0
    assert [result.status for result in response.results] == ["created", "overwritten"]
    assert response.results[0].attachment_id == response.results[1].attachment_id

    saved = await db_session.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.flow_id == sample_flow.id,
            FlowAttachmentModel.filename == "dupe.txt",
        )
    )
    attachment = saved.scalar_one()
    assert attachment.content == "second"


@pytest.mark.asyncio
async def test_bulk_create_invalid_path(db_session: AsyncSession, sample_flow) -> None:
    """Items with invalid paths are rejected per item, others succeed."""
    # Use model_construct to bypass Pydantic field validation so we can test
    # the API-level per-item path validation in bulk_create_flow_attachments.
    request = BulkAttachmentCreateRequest.model_construct(
        items=[
            BulkAttachmentItem.model_construct(filename="../escape.py", content="hack"),
            BulkAttachmentItem.model_construct(filename="valid.py", content="good"),
            BulkAttachmentItem.model_construct(filename="path\\backslash.py", content="bad"),
        ],
        on_conflict="skip",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 1
    assert response.errors == 2
    assert response.results[0].status == "error"
    assert "Invalid filename" in (response.results[0].error or "")
    assert response.results[1].status == "created"
    assert response.results[2].status == "error"


@pytest.mark.asyncio
async def test_bulk_create_empty_content(db_session: AsyncSession, sample_flow) -> None:
    """Bulk items with empty content should be allowed."""
    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="empty-file.txt", content=""),
        ],
        on_conflict="skip",
    )

    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.created == 1
    assert response.results[0].status == "created"

    # Verify content is empty string
    result = await db_session.execute(
        select(FlowAttachmentModel).where(
            FlowAttachmentModel.flow_id == sample_flow.id,
            FlowAttachmentModel.filename == "empty-file.txt",
        )
    )
    att = result.scalar_one()
    assert att.content == ""


@pytest.mark.asyncio
async def test_bulk_create_flow_not_found(db_session: AsyncSession) -> None:
    """Bulk create against non-existent flow returns 404."""
    from fastapi import HTTPException

    request = BulkAttachmentCreateRequest(
        items=[BulkAttachmentItem(filename="test.py", content="x")],
        on_conflict="skip",
    )

    with pytest.raises(HTTPException) as exc_info:
        await bulk_create_flow_attachments(
            flow_id=uuid4(),
            request=request,
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc_info.value.status_code == 404


async def _collect_streaming_body(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


@pytest.mark.asyncio
async def test_delete_folder_removes_all_nested_attachments(
    db_session: AsyncSession, sample_flow
) -> None:
    """Deleting a folder should remove every attachment beneath that prefix only."""
    db_session.add_all(
        [
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="scripts/a.py",
                content="print('a')\n",
                content_hash=hashlib.sha256(b"print('a')\n").hexdigest(),
                size_bytes=len(b"print('a')\n"),
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="scripts/nested/b.py",
                content="print('b')\n",
                content_hash=hashlib.sha256(b"print('b')\n").hexdigest(),
                size_bytes=len(b"print('b')\n"),
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="notes.txt",
                content="keep me",
                content_hash=hashlib.sha256(b"keep me").hexdigest(),
                size_bytes=len(b"keep me"),
                created_by="test",
            ),
        ]
    )
    await db_session.commit()

    response = await delete_flow_attachment_folder(
        flow_id=sample_flow.id,
        folder_path="scripts",
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.folder_path == "scripts"
    assert response.deleted_count == 2

    result = await db_session.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == sample_flow.id)
        .order_by(FlowAttachmentModel.filename.asc())
    )
    remaining = result.scalars().all()
    assert [attachment.filename for attachment in remaining] == ["notes.txt"]


@pytest.mark.asyncio
async def test_delete_folder_returns_404_when_folder_missing(
    db_session: AsyncSession, sample_flow
) -> None:
    """Deleting an unknown folder should fail clearly."""
    with pytest.raises(HTTPException) as exc_info:
        await delete_flow_attachment_folder(
            flow_id=sample_flow.id,
            folder_path="missing/folder",
            principal=_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Folder not found"


@pytest.mark.parametrize(
    ("folder_path", "deleted_filename", "kept_filename"),
    [
        ("team_1", "team_1/a.txt", "teamX1/b.txt"),
        ("team%1", "team%1/a.txt", "teamX1/b.txt"),
    ],
)
@pytest.mark.asyncio
async def test_delete_folder_treats_sql_wildcards_literally(
    db_session: AsyncSession,
    sample_flow,
    folder_path: str,
    deleted_filename: str,
    kept_filename: str,
) -> None:
    """Folder deletes should use a literal prefix even when the folder name contains SQL wildcards."""
    db_session.add_all(
        [
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename=deleted_filename,
                content="remove me",
                content_hash=hashlib.sha256(b"remove me").hexdigest(),
                size_bytes=len(b"remove me"),
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename=kept_filename,
                content="keep me",
                content_hash=hashlib.sha256(b"keep me").hexdigest(),
                size_bytes=len(b"keep me"),
                created_by="test",
            ),
        ]
    )
    await db_session.commit()

    response = await delete_flow_attachment_folder(
        flow_id=sample_flow.id,
        folder_path=folder_path,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.folder_path == folder_path
    assert response.deleted_count == 1

    result = await db_session.execute(
        select(FlowAttachmentModel)
        .where(FlowAttachmentModel.flow_id == sample_flow.id)
        .order_by(FlowAttachmentModel.filename.asc())
    )
    remaining = result.scalars().all()
    assert [attachment.filename for attachment in remaining] == [kept_filename]


@pytest.mark.asyncio
async def test_list_flow_attachments_returns_filename_sorted_order(
    db_session: AsyncSession, sample_flow
) -> None:
    """Attachment metadata listing should be deterministic and filename-sorted."""
    db_session.add_all(
        [
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="z-last.txt",
                content="z",
                content_hash=hashlib.sha256(b"z").hexdigest(),
                size_bytes=1,
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="a-first.txt",
                content="a",
                content_hash=hashlib.sha256(b"a").hexdigest(),
                size_bytes=1,
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="m-middle.txt",
                content="m",
                content_hash=hashlib.sha256(b"m").hexdigest(),
                size_bytes=1,
                created_by="test",
            ),
        ]
    )
    await db_session.commit()

    attachments = await list_flow_attachments(
        flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session
    )

    assert [attachment.filename for attachment in attachments] == [
        "a-first.txt",
        "m-middle.txt",
        "z-last.txt",
    ]


@pytest.mark.asyncio
async def test_download_helpers_return_single_file_and_zip_archive(
    db_session: AsyncSession, sample_flow
) -> None:
    """Attachment download helpers should return single-file bytes and a valid zip archive."""
    first = FlowAttachmentModel(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="scripts/a.py",
        content="print('a')\n",
        content_hash=hashlib.sha256(b"print('a')\n").hexdigest(),
        size_bytes=len(b"print('a')\n"),
        created_by="test",
    )
    second = FlowAttachmentModel(
        id=uuid4(),
        flow_id=sample_flow.id,
        filename="config/app.yaml",
        content="enabled: true\n",
        content_hash=hashlib.sha256(b"enabled: true\n").hexdigest(),
        size_bytes=len(b"enabled: true\n"),
        created_by="test",
    )
    db_session.add_all([first, second])
    await db_session.commit()

    single_response = await download_flow_attachment(
        flow_id=sample_flow.id,
        attachment_id=first.id,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    single_body = await _collect_streaming_body(single_response)

    assert single_response.headers["Content-Disposition"] == (
        "attachment; filename=\"a.py\"; filename*=UTF-8''a.py"
    )
    assert single_body == b"print('a')\n"

    archive_response = await download_flow_attachments_archive(
        flow_id=sample_flow.id, org=DEFAULT_ORG_CTX, db=db_session
    )
    archive_body = await _collect_streaming_body(archive_response)

    assert sample_flow.name == "Test Flow"
    assert archive_response.headers["Content-Disposition"] == (
        'attachment; filename="Test-Flow-attachments.zip"; '
        "filename*=UTF-8''Test-Flow-attachments.zip"
    )
    with zipfile.ZipFile(io.BytesIO(archive_body)) as archive:
        assert sorted(archive.namelist()) == ["config/app.yaml", "scripts/a.py"]
        assert archive.read("scripts/a.py") == b"print('a')\n"
        assert archive.read("config/app.yaml") == b"enabled: true\n"


@pytest.mark.asyncio
async def test_download_archive_sanitizes_legacy_attachment_paths(
    db_session: AsyncSession, sample_flow
) -> None:
    """Archive downloads should repair unsafe legacy entry paths before writing ZIP entries."""
    db_session.add_all(
        [
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="../etc/passwd",
                content="secret\n",
                content_hash=hashlib.sha256(b"secret\n").hexdigest(),
                size_bytes=len(b"secret\n"),
                created_by="test",
            ),
            FlowAttachmentModel(
                id=uuid4(),
                flow_id=sample_flow.id,
                filename="\\absolute\\router.txt",
                content="router config\n",
                content_hash=hashlib.sha256(b"router config\n").hexdigest(),
                size_bytes=len(b"router config\n"),
                created_by="test",
            ),
        ]
    )
    await db_session.commit()

    archive_response = await download_flow_attachments_archive(
        flow_id=sample_flow.id,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    archive_body = await _collect_streaming_body(archive_response)

    with zipfile.ZipFile(io.BytesIO(archive_body)) as archive:
        names = sorted(archive.namelist())
        assert names == ["absolute/router.txt", "etc/passwd"]
        assert all(not name.startswith("/") for name in names)
        assert all(".." not in name.split("/") for name in names)
        assert all("\\" not in name for name in names)


@pytest.mark.asyncio
async def test_a_repeated_filename_audits_each_write_separately(
    db_session: AsyncSession, sample_flow
) -> None:
    """Nothing stops one request naming a file twice, and the two writes differ.

    Snapshots read back after the batch would show the last write's content for
    both entries, so the first would claim a hash it never produced.
    """
    from apps.api.models import AuditLog

    request = BulkAttachmentCreateRequest(
        items=[
            BulkAttachmentItem(filename="notes.txt", content="first"),
            BulkAttachmentItem(filename="notes.txt", content="second"),
        ],
        on_conflict="overwrite",
    )
    response = await bulk_create_flow_attachments(
        flow_id=sample_flow.id,
        request=request,
        principal=_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert response.created == 1
    assert response.overwritten == 1

    rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_type == "flow_attachment")
                .order_by(AuditLog.ts, AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    # The batch also records a bulk_create summary against the flow; the
    # per-item entries are the ones that carry snapshots.
    item_rows = [row for row in rows if row.action != "bulk_create"]
    assert len(item_rows) == 2
    created, overwritten = item_rows
    assert created.action == "create"
    assert overwritten.action == "update"

    first_hash = hashlib.sha256(b"first").hexdigest()
    second_hash = hashlib.sha256(b"second").hexdigest()
    assert created.details_json["after"]["content_hash"] == first_hash
    assert overwritten.details_json["before"]["content_hash"] == first_hash
    assert overwritten.details_json["after"]["content_hash"] == second_hash
