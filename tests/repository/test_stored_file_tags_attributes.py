# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A stored file's tags and attributes: set on upload, edited field by field, filtered.

The folder has a column of its own, ``tags`` is a key=value map as on
devices, and ``attributes`` holds any other JSON fact. ``PATCH /files/{file_id}`` changes
only the keys it names, and ``GET /files?tags[k]=v`` filters by tag.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, UploadFile
from pydantic import ValidationError
from sqlalchemy import select
from starlette.requests import Request

from apps.api.auth.principal import Principal
from apps.api.models import (
    AuditLog,
    FileRepository as FileRepositoryModel,
    Organization,
    StoredFile as StoredFileModel,
)
from apps.api.routers.repositories import import_file, list_files, update_file, upload_file
from apps.api.schemas import FileImportRequest, StoredFile, StoredFileUpdate
from apps.api.stored_file_fields import MAX_FILE_TAGS
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

pytest_plugins = ["tests.conftest_db"]


@pytest.fixture
def principal() -> Principal:
    return Principal(sub="noc-engineer", username="noc", realm_roles=["operator"])


@pytest_asyncio.fixture
async def repo(db_session, default_org) -> FileRepositoryModel:
    repository = FileRepositoryModel(
        id=uuid4(),
        org_id=default_org.id,
        name="Firmware",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
    )
    db_session.add(repository)
    await db_session.commit()
    return repository


async def _file(
    db_session,
    repository: FileRepositoryModel,
    filename: str,
    *,
    tags: dict[str, str] | None = None,
    attributes: dict | None = None,
    org_id=None,
) -> StoredFileModel:
    stored = StoredFileModel(
        id=uuid4(),
        org_id=org_id or repository.org_id,
        file_repository_id=repository.id,
        type="file",
        filename=filename,
        size_bytes=10,
        sha256=uuid4().hex + uuid4().hex,
        object_key=f"files/file/{uuid4().hex}/{filename}",
        source="upload",
        tags=tags or {},
        attributes=attributes or {},
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db_session.add(stored)
    await db_session.commit()
    await db_session.refresh(stored)
    return stored


_LIST_DEFAULTS = {
    "file_type": None,
    "file_repository_id": None,
    "search": None,
    "folder_path": None,
    "limit": 200,
    "offset": 0,
}


def _list_request(query_string: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/files",
            "query_string": query_string.encode(),
            "headers": [],
        }
    )


async def _upload(db_session, repository, monkeypatch, **fields) -> StoredFile:
    monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", lambda **_: None)

    async def _no_connection(db, repo):
        return None

    monkeypatch.setattr(
        "apps.api.routers.repositories.resolve_repository_connection", _no_connection
    )
    defaults = {
        "file_type": "file",
        "expected_sha256": None,
        "tags": None,
        "attributes": None,
        "folder_path": None,
    }
    with org_context_vars(repository.org_id):
        return await upload_file(
            file_repository_id=repository.id,
            principal=None,
            org=DEFAULT_ORG_CTX,
            file=UploadFile(file=io.BytesIO(uuid4().bytes), filename="image.bin"),
            db=db_session,
            **{**defaults, **fields},
        )


# ── Upload ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_upload_stores_its_folder_tags_and_attributes(db_session, repo, monkeypatch):
    stored = await _upload(
        db_session,
        repo,
        monkeypatch,
        folder_path="iosxe/17.9",
        tags='{"role": "firmware", "retries": 3}',
        attributes='{"platform": "iosxe", "min_ram_gb": 8}',
    )

    assert stored.folder_path == "iosxe/17.9"
    # A scalar tag value is stored as text, as on devices and steps.
    assert stored.tags == {"role": "firmware", "retries": "3"}
    assert stored.attributes == {"platform": "iosxe", "min_ram_gb": 8}
    # The answer carries the three fields and no longer the old combined one.
    assert "metadata_json" not in stored.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "status", "message"),
    [
        ({"tags": "[1, 2]"}, 422, "tags must be a JSON object"),
        ({"tags": '{"bad key": "x"}'}, 422, "Tag key 'bad key'"),
        ({"tags": '{"role": {"nested": 1}}'}, 422, "scalar value"),
        ({"attributes": "not json"}, 422, "attributes must be a JSON object"),
    ],
)
async def test_an_upload_with_invalid_tags_or_attributes_is_refused(
    db_session, repo, monkeypatch, fields, status, message
):
    with pytest.raises(HTTPException) as exc:
        await _upload(db_session, repo, monkeypatch, **fields)

    assert exc.value.status_code == status
    assert message in str(exc.value.detail)
    assert (await db_session.execute(select(StoredFileModel))).scalars().all() == []


# ── PATCH /files/{file_id} ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_edit_changes_only_the_keys_it_names(db_session, repo, principal):
    stored = await _file(
        db_session,
        repo,
        "cat9k.bin",
        tags={"role": "firmware", "stage": "test", "vendor": "cisco"},
        attributes={"platform": "iosxe", "notes": "old", "eol": None},
    )

    with org_context_vars(repo.org_id):
        updated = await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(
                tags={"stage": "golden", "owner": "noc"},
                remove_tags=["vendor", "missing"],
                attributes={"min_ram_gb": 8, "eol": "2030-01-01"},
                remove_attributes=["notes"],
            ),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert updated.tags == {"role": "firmware", "stage": "golden", "owner": "noc"}
    assert updated.attributes == {"platform": "iosxe", "eol": "2030-01-01", "min_ram_gb": 8}
    assert updated.updated_at is not None

    audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_type == "stored_file", AuditLog.action == "update"
            )
        )
    ).scalar_one()
    assert audit.resource_id == str(stored.id)
    assert audit.actor_sub == "noc-engineer"
    assert audit.event_type == "entity.updated"
    before, after = audit.details_json["before"], audit.details_json["after"]
    assert before["tags"] == {"role": "firmware", "stage": "test", "vendor": "cisco"}
    assert after["tags"] == updated.tags
    assert after["attributes"] == updated.attributes


@pytest.mark.asyncio
async def test_changing_only_a_values_json_type_is_an_edit(db_session, repo, principal):
    """1 and true are equal in Python but not in JSON; the edit must land."""
    stored = await _file(db_session, repo, "a.bin", attributes={"enabled": 1, "nested": [0]})

    with org_context_vars(repo.org_id):
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(attributes={"enabled": True, "nested": [False]}),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    db_session.expunge_all()
    fresh = (
        await db_session.execute(select(StoredFileModel).where(StoredFileModel.id == stored.id))
    ).scalar_one()
    assert fresh.attributes["enabled"] is True
    assert fresh.attributes["nested"][0] is False


@pytest.mark.asyncio
async def test_an_edit_that_changes_nothing_writes_no_audit_entry(db_session, repo, principal):
    stored = await _file(db_session, repo, "a.bin", tags={"role": "firmware"})

    with org_context_vars(repo.org_id):
        updated = await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(tags={"role": "firmware"}, remove_attributes=["absent"]),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert updated.tags == {"role": "firmware"}
    assert (await db_session.execute(select(AuditLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_an_edit_may_not_take_the_file_over_the_tag_limit(db_session, repo, principal):
    full = {f"k{i}": "v" for i in range(MAX_FILE_TAGS)}
    stored = await _file(db_session, repo, "a.bin", tags=full)

    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(tags={"one_more": "v"}),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 422
    assert f"at most {MAX_FILE_TAGS} tags" in str(exc.value.detail)
    await db_session.refresh(stored)
    assert stored.tags == full


# ── Rename ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_rename_changes_the_name_and_is_audited(db_session, repo, principal):
    stored = await _file(db_session, repo, "cat9k.bin", tags={"role": "firmware"})
    object_key = stored.object_key

    with org_context_vars(repo.org_id):
        updated = await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(filename="cat9k-17.09.bin"),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert updated.filename == "cat9k-17.09.bin"
    assert updated.tags == {"role": "firmware"}
    await db_session.refresh(stored)
    assert stored.object_key == object_key
    audit = (await db_session.execute(select(AuditLog))).scalar_one()
    assert audit.details_json["before"]["filename"] == "cat9k.bin"
    assert audit.details_json["after"]["filename"] == "cat9k-17.09.bin"


@pytest.mark.asyncio
async def test_a_rename_to_a_name_taken_in_the_folder_is_refused(db_session, repo, principal):
    stored = await _file(db_session, repo, "a.bin")
    await _file(db_session, repo, "b.bin")

    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(filename="b.bin"),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 409
    assert "already exists" in str(exc.value.detail)
    await db_session.refresh(stored)
    assert stored.filename == "a.bin"


@pytest.mark.asyncio
async def test_a_rename_locks_the_repository_before_it_checks_the_name(
    db_session, repo, principal, monkeypatch
):
    """Two renames to one free name must not both pass the name check."""
    from apps.api.routers import repositories

    stored = await _file(db_session, repo, "a.bin")
    calls: list[str] = []
    lock, conflict = repositories._lock_file_repository, repositories._find_folder_conflict

    async def _lock(*args, **kwargs):
        calls.append("lock")
        return await lock(*args, **kwargs)

    async def _conflict(*args, **kwargs):
        calls.append("check name")
        return await conflict(*args, **kwargs)

    monkeypatch.setattr(repositories, "_lock_file_repository", _lock)
    monkeypatch.setattr(repositories, "_find_folder_conflict", _conflict)
    with org_context_vars(repo.org_id):
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(filename="b.bin"),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert calls[:2] == ["lock", "check name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["..", "sub/dir.bin", "back\\slash.bin"])
async def test_a_rename_to_more_than_one_path_segment_is_refused(db_session, repo, principal, name):
    stored = await _file(db_session, repo, "a.bin")

    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(filename=name),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    await db_session.refresh(stored)
    assert stored.filename == "a.bin"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({}, "Send at least one of"),
        ({"tags": {"role": "a"}, "remove_tags": ["role"]}, "Tag 'role' is both set and removed"),
        ({"attributes": {"x": 1}, "remove_attributes": ["x"]}, "Attribute 'x' is both"),
        ({"tags": {"-bad": "x"}}, "must start with a letter or digit"),
        ({"tags": {"role": "line\nbreak"}}, "control characters"),
        ({"folder_path": "elsewhere"}, "Extra inputs are not permitted"),
        ({"filename": ""}, "at least 1 character"),
    ],
)
def test_an_invalid_edit_is_refused_before_it_reaches_the_file(body, message) -> None:
    with pytest.raises(ValidationError) as exc:
        StoredFileUpdate.model_validate(body)
    assert message in str(exc.value)


@pytest.mark.asyncio
async def test_another_organizations_file_is_not_found(db_session, repo, principal):
    other = Organization(id=uuid4(), slug="other", name="Other", is_active=True)
    db_session.add(other)
    await db_session.commit()
    stored = await _file(db_session, repo, "theirs.bin", org_id=other.id)

    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await update_file(
            file_id=stored.id,
            request=StoredFileUpdate(tags={"role": "mine"}),
            principal=principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 404
    await db_session.refresh(stored)
    assert stored.tags == {}


# ── GET /files?tags[k]=v ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_file_list_filters_by_every_named_tag(db_session, repo):
    golden = await _file(db_session, repo, "a.bin", tags={"role": "firmware", "stage": "golden"})
    await _file(db_session, repo, "b.bin", tags={"role": "firmware", "stage": "test"})
    await _file(db_session, repo, "c.bin", tags={"role": "config"})

    with org_context_vars(repo.org_id):
        both = await list_files(
            request=_list_request("tags[role]=firmware&tags[stage]=golden"),
            tags=None,
            db=db_session,
            **_LIST_DEFAULTS,
        )
        firmware = await list_files(
            request=_list_request("tags[role]=firmware"), tags=None, db=db_session, **_LIST_DEFAULTS
        )

    assert [item.id for item in both] == [golden.id]
    assert both[0].tags == {"role": "firmware", "stage": "golden"}
    assert {item.filename for item in firmware} == {"a.bin", "b.bin"}


@pytest.mark.asyncio
async def test_a_tag_filter_matches_the_value_exactly(db_session, repo):
    """File tags may be empty or padded; the filter neither drops nor trims."""
    empty = await _file(db_session, repo, "empty.bin", tags={"role": ""})
    padded = await _file(db_session, repo, "padded.bin", tags={"role": " golden "})
    await _file(db_session, repo, "plain.bin", tags={"role": "golden"})
    await _file(db_session, repo, "untagged.bin")

    with org_context_vars(repo.org_id):
        by_empty = await list_files(
            request=_list_request("tags[role]="), tags=None, db=db_session, **_LIST_DEFAULTS
        )
        by_padded = await list_files(
            request=_list_request("tags[role]=%20golden%20"),
            tags=None,
            db=db_session,
            **_LIST_DEFAULTS,
        )

    assert [item.id for item in by_empty] == [empty.id]
    assert [item.id for item in by_padded] == [padded.id]


@pytest.mark.asyncio
async def test_a_malformed_tag_filter_is_refused(db_session, repo):
    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await list_files(request=_list_request(), tags="[1]", db=db_session, **_LIST_DEFAULTS)

    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_an_import_refuses_bad_fields_before_it_downloads(db_session, repo, monkeypatch):
    """A folder the API refuses is refused up front, so no object is stored
    without a catalog row. (Tags and attributes are checked by the request
    model itself, before the route runs.)"""
    fetched: list[str] = []
    monkeypatch.setattr(
        "apps.api.routers.repositories.validate_url_for_ssrf",
        lambda url, **_: fetched.append(url) or [],
    )
    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await import_file(
            file_repository_id=repo.id,
            request=FileImportRequest(url="https://example.com/a.bin", folder_path="../etc"),
            principal=None,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert "path traversal" in str(exc.value.detail)
    assert fetched == []


# ── A name the folder has ─────────────────────────────────────────────────────


async def _upload_named(db_session, repository, monkeypatch, name, content, folder=None):
    monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", lambda **_: None)

    async def _no_connection(db, repo):
        return None

    monkeypatch.setattr(
        "apps.api.routers.repositories.resolve_repository_connection", _no_connection
    )
    with org_context_vars(repository.org_id):
        return await upload_file(
            file_repository_id=repository.id,
            principal=None,
            org=DEFAULT_ORG_CTX,
            file=UploadFile(file=io.BytesIO(content), filename=name),
            db=db_session,
            file_type="file",
            expected_sha256=None,
            tags=None,
            attributes=None,
            folder_path=folder,
        )


@pytest.mark.asyncio
async def test_an_upload_under_a_name_the_folder_has_is_refused(db_session, repo, monkeypatch):
    """Two files under one path make a file reference to it ambiguous."""
    first = await _upload_named(db_session, repo, monkeypatch, "cat9k.bin", b"one", "iosxe")

    with pytest.raises(HTTPException) as exc:
        await _upload_named(db_session, repo, monkeypatch, "cat9k.bin", b"two", "iosxe")

    assert exc.value.status_code == 409
    assert str(exc.value.detail) == "A file named cat9k.bin already exists in folder iosxe"
    rows = (await db_session.execute(select(StoredFileModel))).scalars().all()
    assert [row.id for row in rows] == [first.id]


@pytest.mark.asyncio
async def test_the_same_name_in_another_folder_and_the_same_file_again_are_accepted(
    db_session, repo, monkeypatch
):
    first = await _upload_named(db_session, repo, monkeypatch, "cat9k.bin", b"one", "iosxe")

    other = await _upload_named(db_session, repo, monkeypatch, "cat9k.bin", b"two", "archive")
    # The same content again is not a conflict: the existing file comes back.
    again = await _upload_named(db_session, repo, monkeypatch, "cat9k.bin", b"one", "iosxe")

    assert other.id != first.id
    assert other.folder_path == "archive"
    assert again.id == first.id


@pytest.mark.asyncio
async def test_an_import_under_a_name_the_folder_has_is_refused(db_session, repo, monkeypatch):
    import contextlib

    existing = await _file(db_session, repo, "image.bin")
    stored: list[str] = []

    class _Response:
        is_redirect = False
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self, _size):
            yield b"other content"

    @contextlib.asynccontextmanager
    async def _stream(client, url, addresses):
        yield _Response()

    async def _put(**kwargs):
        stored.append(kwargs["key"])

    monkeypatch.setattr(
        "apps.api.routers.repositories.validate_url_for_ssrf", lambda url, **_: ["93.184.216.34"]
    )
    monkeypatch.setattr("apps.api.routers.repositories._stream_from_validated_address", _stream)
    monkeypatch.setattr("apps.api.routers.repositories._put_object_or_400", _put)
    with org_context_vars(repo.org_id), pytest.raises(HTTPException) as exc:
        await import_file(
            file_repository_id=repo.id,
            request=FileImportRequest(url="https://example.com/image.bin"),
            principal=None,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert exc.value.status_code == 409
    assert "already exists in the repository root" in str(exc.value.detail)
    assert stored == []
    rows = (await db_session.execute(select(StoredFileModel))).scalars().all()
    assert [row.id for row in rows] == [existing.id]


def test_the_contract_documents_both_422_shapes() -> None:
    """A bad query or body answers FastAPI's error list; a malformed tags filter
    or an edit past a limit answers a text detail. Both shapes are documented."""
    from apps.api.main import app

    paths = app.openapi()["paths"]
    for operation in (paths["/files"]["get"], paths["/files/{file_id}"]["patch"]):
        schema = operation["responses"]["422"]["content"]["application/json"]["schema"]
        assert {ref["$ref"].rsplit("/", 1)[-1] for ref in schema["anyOf"]} == {
            "HTTPValidationError",
            "ErrorDetail",
        }


@pytest.mark.asyncio
async def test_a_restored_file_comes_back_under_the_name_uploaded(db_session, repo, monkeypatch):
    """A file renamed and deleted keeps its old object key; uploading it again
    restores that row, which must not bring back the newer name if taken."""
    first = await _upload_named(db_session, repo, monkeypatch, "a.bin", b"one")
    row = await db_session.get(StoredFileModel, first.id)
    row.filename = "b.bin"
    row.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await db_session.commit()
    other = await _upload_named(db_session, repo, monkeypatch, "b.bin", b"two")

    restored = await _upload_named(db_session, repo, monkeypatch, "a.bin", b"one")

    assert restored.id == first.id
    assert restored.filename == "a.bin"
    live = (
        (
            await db_session.execute(
                select(StoredFileModel.filename).where(StoredFileModel.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    assert sorted(live) == ["a.bin", "b.bin"]
    assert other.filename == "b.bin"


@pytest.mark.asyncio
async def test_a_restore_reads_the_row_again_and_audits_its_old_name(db_session, repo, monkeypatch):
    """The deleted row is loaded before the lock. If another request renames it
    meanwhile, the restore must still save the name it checked, and the audit
    entry must show the name the row had before."""
    from sqlalchemy import update

    from apps.api.routers import repositories as repositories_router

    first = await _upload_named(db_session, repo, monkeypatch, "a.bin", b"one")
    row = await db_session.get(StoredFileModel, first.id)
    row.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await db_session.commit()

    real_claim = repositories_router._claim_new_file

    async def _claim_after_a_rename(db, *args, **kw):
        # Another request renames the row; the copy this one loaded stays a.bin.
        await db.execute(
            update(StoredFileModel)
            .where(StoredFileModel.id == first.id)
            .values(filename="b.bin")
            .execution_options(synchronize_session=False)
        )
        return await real_claim(db, *args, **kw)

    audits: list[dict] = []
    real_audit = repositories_router.emit_audit_log

    async def _record_audit(**kw):
        audits.append(kw)
        return await real_audit(**kw)

    monkeypatch.setattr(repositories_router, "_claim_new_file", _claim_after_a_rename)
    monkeypatch.setattr(repositories_router, "emit_audit_log", _record_audit)

    restored = await _upload_named(db_session, repo, monkeypatch, "a.bin", b"one")

    db_session.expire_all()
    saved = await db_session.get(StoredFileModel, first.id)
    assert restored.id == first.id
    assert saved.filename == "a.bin" and saved.deleted_at is None
    [restore] = [a for a in audits if a["event_type"] == "entity.restored"]
    assert restore["before_state"]["filename"] == "b.bin"
    assert restore["after_state"]["filename"] == "a.bin"


@pytest.mark.asyncio
async def test_a_name_taken_while_the_bytes_were_sent_is_refused(db_session, repo, monkeypatch):
    """The checks before the object store write run unlocked; the one just
    before the save sees a file another upload saved meanwhile."""
    from apps.api.routers import repositories as repositories_router

    real_claim = repositories_router._claim_new_file

    async def _claim_after_a_rival(db, file_repository_id, sha256, filename, folder_path, **kw):
        db.add(
            StoredFileModel(
                id=uuid4(),
                file_repository_id=file_repository_id,
                type="file",
                filename=filename,
                size_bytes=5,
                sha256="f" * 64,
                object_key=f"rival/{filename}",
                source="upload",
                folder_path=folder_path or None,
                tags={},
                attributes={},
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        await db.flush()
        return await real_claim(db, file_repository_id, sha256, filename, folder_path, **kw)

    monkeypatch.setattr(repositories_router, "_claim_new_file", _claim_after_a_rival)
    removed: list[str] = []
    monkeypatch.setattr(
        repositories_router,
        "delete_object",
        lambda bucket, key, conn=None: removed.append(key) or True,
    )

    with pytest.raises(HTTPException) as exc:
        await _upload_named(db_session, repo, monkeypatch, "race.bin", b"mine")
    assert exc.value.status_code == 409
    # The bytes this upload wrote are kept: another upload of the same bytes
    # and name into another folder may share the key and still save its row.
    assert removed == []


@pytest.mark.asyncio
async def test_a_refused_upload_keeps_the_object_another_upload_shares(
    db_session, repo, monkeypatch
):
    """The same bytes and name into two folders share one object key. Upload A
    writes the object and pauses before saving its row; upload B writes the same
    key and is refused. A's object must still be in the store when A saves."""
    from apps.api.routers import repositories as repositories_router

    store: dict[str, bytes] = {}
    order: list[str] = []
    real_claim = repositories_router._claim_new_file

    async def _no_connection(db, repository):
        return None

    def _put(*, bucket, key, body, **_):
        order.append(f"put {key}")
        store[key] = body.read()

    def _delete(bucket, key, *, conn=None):
        order.append(f"delete {key}")
        return store.pop(key, None) is not None

    monkeypatch.setattr(repositories_router, "resolve_repository_connection", _no_connection)
    monkeypatch.setattr(repositories_router, "put_object_stream", _put)
    monkeypatch.setattr(repositories_router, "delete_object", _delete)

    def _send(name, folder):
        return upload_file(
            file_repository_id=repo.id,
            principal=None,
            org=DEFAULT_ORG_CTX,
            file=UploadFile(file=io.BytesIO(b"same"), filename=name),
            db=db_session,
            file_type="file",
            expected_sha256=None,
            tags=None,
            attributes=None,
            folder_path=folder,
        )

    refused: list[HTTPException] = []
    seen_by_a: list[bytes | None] = []

    async def _claim(db, file_repository_id, sha256, filename, folder_path, **kw):
        if folder_path == "archive":
            # A has written its object. Before it claims, B runs to the end.
            order.append("A paused")
            try:
                await _send("shared.bin", "iosxe")
            except HTTPException as exc:
                refused.append(exc)
            order.append("A resumed")
            seen_by_a.append(store.get(kw["written"][1]))
        if folder_path == "iosxe":
            # While B's bytes were sent, a file of other bytes took its name.
            db.add(
                StoredFileModel(
                    id=uuid4(),
                    file_repository_id=file_repository_id,
                    type="file",
                    filename=filename,
                    size_bytes=5,
                    sha256="f" * 64,
                    object_key="rival/shared.bin",
                    source="upload",
                    folder_path=folder_path,
                    tags={},
                    attributes={},
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await db.flush()
        return await real_claim(db, file_repository_id, sha256, filename, folder_path, **kw)

    monkeypatch.setattr(repositories_router, "_claim_new_file", _claim)

    with org_context_vars(repo.org_id):
        saved = await _send("shared.bin", "archive")

    key = saved.object_key
    assert order == [f"put {key}", "A paused", f"put {key}", "A resumed"]
    assert [exc.status_code for exc in refused] == [409]
    assert seen_by_a == [b"same"]
    assert store == {key: b"same"}
    row = await db_session.get(StoredFileModel, saved.id)
    assert row is not None and row.folder_path == "archive" and row.object_key == key
