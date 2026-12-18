# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Resumable uploads (tus 1.0.0) into a file repository.

The object store is an in-memory fake that keeps multipart uploads, parts and
objects, so the tests see what a finished, refused or cancelled upload leaves
behind. The smallest part is lowered to a few bytes to keep chunks small.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

import apps.api.routers.file_uploads as uploads_mod
import apps.api.routers.repositories as repositories_mod
from apps.api.models import (
    AuditLog,
    FileRepository as FileRepositoryModel,
    FileUpload,
    StoredFile as StoredFileModel,
)
from apps.api.tenancy import DEFAULT_ORG_ID

TUS = {"Tus-Resumable": "1.0.0"}
CHUNK = {**TUS, "Content-Type": "application/offset+octet-stream"}
MIN_PART = 4


class FakeStore:
    """Objects and multipart uploads, kept in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.multipart: dict[str, dict[int, bytes]] = {}
        self.started: dict[str, tuple[str, datetime]] = {}
        self.aborted: list[str] = []
        self.fail_part = False
        self.fail_read = False
        self.refuse_abort = False
        self.refuse_delete = False

    def create_multipart_upload(self, bucket, key, content_type=None, *, conn):
        upload_id = f"mp-{len(self.started) + 1}"
        self.multipart[upload_id] = {}
        self.started[upload_id] = (key, datetime.now(UTC))
        return upload_id

    def list_multipart_uploads(self, bucket, prefix, *, conn, after=None, page_size=1000):
        held = [
            {"Key": key, "UploadId": upload_id, "Initiated": initiated}
            for upload_id, (key, initiated) in self.started.items()
            if upload_id in self.multipart and key.startswith(prefix)
        ]
        start = int(after[1]) if after else 0
        end = start + page_size
        return held[start:end], (("", str(end)) if end < len(held) else None)

    def upload_part(self, bucket, key, upload_id, part_number, body, *, conn):
        if self.fail_part:
            from botocore.exceptions import EndpointConnectionError

            raise EndpointConnectionError(endpoint_url="http://store.test")
        self.multipart[upload_id][part_number] = body.read()
        return f'"etag-{part_number}"'

    def complete_multipart_upload(self, bucket, key, upload_id, parts, *, conn):
        if upload_id not in self.multipart:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload")
        held = self.multipart.pop(upload_id)
        assert [p["PartNumber"] for p in parts] == sorted(held)
        self.objects[key] = b"".join(held[n] for n in sorted(held))

    def abort_multipart_upload(self, bucket, key, upload_id, *, conn):
        if self.refuse_abort:
            return False
        self.aborted.append(upload_id)
        self.multipart.pop(upload_id, None)
        return True

    def copy_object(self, bucket, source_key, key, *, conn):
        self.objects[key] = self.objects[source_key]

    def delete_object(self, bucket, key, *, conn):
        if self.refuse_delete:
            return False
        return self.objects.pop(key, None) is not None

    def stream_object(self, bucket, key, chunk_size=1024 * 1024, *, conn):
        # Like s3_client.stream_object, which reports every failure as ValueError.
        if self.fail_read:
            from botocore.exceptions import EndpointConnectionError

            cause = EndpointConnectionError(endpoint_url="http://store.test")
            raise ValueError(f"Failed to stream object: {cause}") from cause
        if key not in self.objects:
            raise ValueError(f"Object not found: s3://{bucket}/{key}")
        data = self.objects[key]
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]


def install_fake_store(monkeypatch: pytest.MonkeyPatch, fake: FakeStore) -> None:
    """Route the upload router's store calls to *fake*."""
    for name in (
        "create_multipart_upload",
        "upload_part",
        "complete_multipart_upload",
        "abort_multipart_upload",
        "copy_object",
        "delete_object",
        "stream_object",
    ):
        monkeypatch.setattr(uploads_mod, name, getattr(fake, name))

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(uploads_mod, "_resolve_connection_or_503", _conn)
    monkeypatch.setattr(repositories_mod, "_resolve_connection_or_503", _conn)
    # The expiry job's sweep of untracked multipart uploads.
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    monkeypatch.setattr(job_mod, "list_multipart_uploads", fake.list_multipart_uploads)
    monkeypatch.setattr(job_mod, "abort_multipart_upload", fake.abort_multipart_upload)
    monkeypatch.setattr(uploads_mod, "MULTIPART_MIN_PART_BYTES", MIN_PART)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    install_fake_store(monkeypatch, fake)
    return fake


@pytest_asyncio.fixture
async def repo(db_session) -> FileRepositoryModel:
    row = FileRepositoryModel(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name="Images",
        kind="s3",
        endpoint_url="http://store.test:9000",
        bucket="hegemony",
        prefix="files",
        config={},
        is_default=False,
    )
    db_session.add(row)
    await db_session.commit()
    return row


def _metadata(**fields: str) -> str:
    return ",".join(
        f"{key} {base64.b64encode(value.encode()).decode()}" for key, value in fields.items()
    )


async def _create(client, repo, length: int, **fields: str):
    fields.setdefault("filename", "image.bin")
    return await client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={**TUS, "Upload-Length": str(length), "Upload-Metadata": _metadata(**fields)},
    )


async def _patch(client, repo, upload_id, offset: int, body: bytes, **extra: str | bytes):
    return await client.patch(
        f"/file-repositories/{repo.id}/uploads/{upload_id}",
        headers={**CHUNK, "Upload-Offset": str(offset), **extra},
        content=body,
    )


@pytest.mark.asyncio
async def test_upload_in_chunks_stores_the_file(api_client, db_session, repo, store):
    data = b"0123456789abcdef-tail"
    created = await _create(api_client, repo, len(data), folder_path="ios", tags='{"a":"b"}')
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    assert created.headers["Location"] == f"uploads/{upload_id}"
    assert created.headers["Tus-Resumable"] == "1.0.0"

    first = await _patch(api_client, repo, upload_id, 0, data[:8])
    assert first.status_code == 204, first.text
    assert first.headers["Upload-Offset"] == "8"

    head = await api_client.head(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert head.status_code == 200
    assert head.headers["Upload-Offset"] == "8"

    last = await _patch(api_client, repo, upload_id, 8, data[8:])
    assert last.status_code == 204, last.text
    assert last.headers["Upload-Offset"] == str(len(data))
    file_id = last.headers["Hegemony-Stored-File-Id"]

    stored = await db_session.get(StoredFileModel, UUID(file_id))
    assert stored is not None
    assert stored.sha256 == hashlib.sha256(data).hexdigest()
    assert stored.size_bytes == len(data)
    assert stored.folder_path == "ios"
    assert stored.tags == {"a": "b"}
    assert store.objects == {stored.object_key: data}

    # A client whose last answer was lost finds the file from the upload.
    status = await api_client.get(f"/file-repositories/{repo.id}/uploads/{upload_id}")
    assert status.status_code == 200
    assert status.json()["stored_file"]["id"] == file_id
    assert status.json()["completed_at"] is not None

    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_id == str(file_id)))
    ).scalar_one()
    assert audit.details_json["via"] == "resumable_upload"


@pytest.mark.asyncio
async def test_tus_header_is_required(api_client, repo, store):
    resp = await api_client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={"Upload-Length": "10", "Upload-Metadata": _metadata(filename="a.bin")},
    )
    assert resp.status_code == 412
    assert resp.headers["Tus-Version"] == "1.0.0"


@pytest.mark.asyncio
async def test_empty_file_is_sent_in_one_request_instead(api_client, repo, store):
    resp = await _create(api_client, repo, 0)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_wrong_offset_is_a_conflict(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 12)).json()["id"]
    resp = await _patch(api_client, repo, upload_id, 4, b"abcd")
    assert resp.status_code == 409
    assert resp.headers["Upload-Offset"] == "0"


@pytest.mark.asyncio
async def test_small_chunk_before_the_end_is_refused(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 12)).json()["id"]
    resp = await _patch(api_client, repo, upload_id, 0, b"abc")
    assert resp.status_code == 400
    assert resp.headers["Upload-Offset"] == "0"
    assert store.multipart["mp-1"] == {}


@pytest.mark.asyncio
async def test_chunk_past_the_length_is_refused(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 6)).json()["id"]
    resp = await _patch(api_client, repo, upload_id, 0, b"abcdefgh")
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_store_outage_keeps_the_offset(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    store.fail_part = True
    resp = await _patch(api_client, repo, upload_id, 0, b"abcd")
    assert resp.status_code == 503
    store.fail_part = False
    head = await api_client.head(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert head.headers["Upload-Offset"] == "0"
    # The client sends the chunk again and goes on.
    assert (await _patch(api_client, repo, upload_id, 0, b"abcd")).status_code == 204
    assert (await _patch(api_client, repo, upload_id, 4, b"efgh")).status_code == 204


@pytest.mark.asyncio
async def test_partial_chunk_is_not_kept(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 8)).json()["id"]

    async def _short():
        yield b"ab"

    resp = await api_client.patch(
        f"/file-repositories/{repo.id}/uploads/{upload_id}",
        headers={**CHUNK, "Upload-Offset": "0", "Content-Length": "4"},
        content=_short(),
    )
    assert resp.status_code == 400
    assert resp.headers["Upload-Offset"] == "0"
    assert store.multipart["mp-1"] == {}


@pytest.mark.asyncio
async def test_name_of_another_size_is_refused_at_creation(api_client, db_session, repo, store):
    db_session.add(
        StoredFileModel(
            id=uuid4(),
            file_repository_id=repo.id,
            filename="image.bin",
            type="file",
            object_key="files/x/image.bin",
            sha256="0" * 64,
            md5="0" * 32,
            size_bytes=3,
            folder_path="",
        )
    )
    await db_session.commit()
    resp = await _create(api_client, repo, 8)
    assert resp.status_code == 409
    assert store.multipart == {}


@pytest.mark.asyncio
async def test_name_taken_at_finish_discards_the_upload(api_client, db_session, repo, store):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    # Another file takes the name, with the same size, while the upload runs.
    db_session.add(
        StoredFileModel(
            id=uuid4(),
            file_repository_id=repo.id,
            filename="image.bin",
            type="file",
            object_key="files/x/image.bin",
            sha256="0" * 64,
            md5="0" * 32,
            size_bytes=4,
            folder_path="",
        )
    )
    await db_session.commit()
    resp = await _patch(api_client, repo, upload_id, 0, b"abcd")
    assert resp.status_code == 409, resp.text
    assert store.objects == {}
    db_session.expire_all()
    assert await db_session.get(FileUpload, UUID(upload_id)) is None


@pytest.mark.asyncio
async def test_same_content_returns_the_file_already_held(api_client, db_session, repo, store):
    data = b"same-bytes"
    first = await _create(api_client, repo, len(data), filename="a.bin")
    done = await _patch(api_client, repo, first.json()["id"], 0, data)
    second = await _create(api_client, repo, len(data), filename="b.bin")
    again = await _patch(api_client, repo, second.json()["id"], 0, data)
    assert again.status_code == 204, again.text
    assert again.headers["Hegemony-Stored-File-Id"] == done.headers["Hegemony-Stored-File-Id"]
    files = (await db_session.execute(select(StoredFileModel))).scalars().all()
    assert len(files) == 1
    assert len(store.objects) == 1


@pytest.mark.asyncio
async def test_delete_aborts_the_parts(api_client, db_session, repo, store):
    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    await _patch(api_client, repo, upload_id, 0, b"abcd")
    resp = await api_client.delete(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert resp.status_code == 204
    assert store.aborted == ["mp-1"]
    assert store.multipart == {}
    head = await api_client.head(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert head.status_code == 404


@pytest.mark.asyncio
async def test_expired_upload_is_gone(api_client, db_session, repo, store):
    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    upload = await db_session.get(FileUpload, UUID(upload_id))
    upload.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    await db_session.commit()
    resp = await _patch(api_client, repo, upload_id, 0, b"abcd")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_upload_of_another_repository_is_not_found(api_client, db_session, repo, store):
    other = FileRepositoryModel(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name="Other",
        kind="s3",
        endpoint_url="http://store.test:9000",
        bucket="hegemony",
        prefix="other",
        config={},
    )
    db_session.add(other)
    await db_session.commit()
    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    resp = await api_client.get(f"/file-repositories/{other.id}/uploads/{upload_id}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_expiry_job_discards_abandoned_uploads(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    stale = (await _create(api_client, repo, 8, filename="stale.bin")).json()["id"]
    await _patch(api_client, repo, stale, 0, b"abcd")
    fresh = (await _create(api_client, repo, 8, filename="fresh.bin")).json()["id"]
    row = await db_session.get(FileUpload, UUID(stale))
    row.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    await db_session.commit()

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    await job_mod.run(db_session, datetime.now(UTC))
    db_session.expire_all()
    assert await db_session.get(FileUpload, UUID(stale)) is None
    assert await db_session.get(FileUpload, UUID(fresh)) is not None
    assert "mp-1" in store.aborted
    assert "mp-2" not in store.aborted


@pytest.mark.asyncio
async def test_upload_left_unstored_is_finished_by_an_empty_chunk(
    api_client, db_session, repo, store
):
    data = b"abcdefgh"
    upload_id = (await _create(api_client, repo, len(data))).json()["id"]
    # Every byte arrives, but the store is gone when the API reads it back.
    store.fail_read = True
    last = await _patch(api_client, repo, upload_id, 0, data)
    assert last.status_code == 503
    status = await api_client.get(f"/file-repositories/{repo.id}/uploads/{upload_id}")
    assert status.json()["received"] == len(data)
    assert status.json()["stored_file"] is None

    # The parts were joined already; an empty chunk at the end stores the file.
    store.fail_read = False
    again = await _patch(api_client, repo, upload_id, len(data), b"")
    assert again.status_code == 204, again.text
    file_id = again.headers["Hegemony-Stored-File-Id"]
    stored = await db_session.get(StoredFileModel, UUID(file_id))
    assert stored is not None
    assert store.objects == {stored.object_key: data}


@pytest.mark.asyncio
async def test_empty_chunk_on_a_finished_upload_changes_nothing(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    done = await _patch(api_client, repo, upload_id, 0, b"abcd")
    again = await _patch(api_client, repo, upload_id, 4, b"")
    assert again.status_code == 204
    assert again.headers["Hegemony-Stored-File-Id"] == done.headers["Hegemony-Stored-File-Id"]


@pytest.mark.asyncio
async def test_refused_abort_keeps_the_upload(api_client, db_session, repo, store, monkeypatch):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    store.refuse_abort = True
    resp = await api_client.delete(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert resp.status_code == 503
    db_session.expire_all()
    row = await db_session.get(FileUpload, UUID(upload_id))
    assert row is not None

    # The expiry job keeps it too, for its next pass.
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["kept"] == 1
    db_session.expire_all()
    assert await db_session.get(FileUpload, UUID(upload_id)) is not None


@pytest.mark.asyncio
async def test_tags_and_attributes_may_come_in_the_body(api_client, db_session, repo, store):
    attributes = {"notes": "x" * 9000}
    resp = await api_client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={
            **TUS,
            "Upload-Length": "4",
            "Upload-Metadata": _metadata(filename="big.bin", tags='{"role":"old"}'),
            "Content-Type": "application/json",
        },
        json={"tags": {"role": "golden"}, "attributes": attributes},
    )
    assert resp.status_code == 201, resp.text
    done = await _patch(api_client, repo, resp.json()["id"], 0, b"abcd")
    stored = await db_session.get(StoredFileModel, UUID(done.headers["Hegemony-Stored-File-Id"]))
    assert stored.tags == {"role": "golden"}
    assert stored.attributes == attributes


@pytest.mark.asyncio
async def test_creation_body_holds_only_tags_and_attributes(api_client, repo, store):
    resp = await api_client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={
            **TUS,
            "Upload-Length": "4",
            "Upload-Metadata": _metadata(filename="a.bin"),
            "Content-Type": "application/json",
        },
        json={"filename": "other.bin"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["\u00b2", "-1", "1" * 30, ""])
async def test_offset_and_length_must_be_plain_decimals(api_client, repo, store, value):
    resp = await api_client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={
            **TUS,
            # Bytes: httpx refuses non-ASCII header strings, a raw client need not.
            "Upload-Length": value.encode("utf-8"),
            "Upload-Metadata": _metadata(filename="a.bin"),
        },
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_non_ascii_metadata_is_a_bad_request(api_client, repo, store):
    resp = await api_client.post(
        f"/file-repositories/{repo.id}/uploads",
        headers={
            **TUS,
            "Upload-Length": "4",
            "Upload-Metadata": "filename \u00e9t\u00e9".encode(),
        },
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_upload_whose_bytes_all_arrived_cannot_be_cancelled(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    store.fail_read = True
    assert (await _patch(api_client, repo, upload_id, 0, b"abcd")).status_code == 503
    resp = await api_client.delete(f"/file-repositories/{repo.id}/uploads/{upload_id}", headers=TUS)
    assert resp.status_code == 409
    store.fail_read = False
    assert (await _patch(api_client, repo, upload_id, 4, b"")).status_code == 204


@pytest.mark.asyncio
async def test_joined_data_gone_from_the_store_discards_the_upload(api_client, repo, store):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    store.fail_read = True
    await _patch(api_client, repo, upload_id, 0, b"abcd")
    store.fail_read = False
    store.objects.clear()
    resp = await _patch(api_client, repo, upload_id, 4, b"")
    assert resp.status_code == 410
    status = await api_client.get(f"/file-repositories/{repo.id}/uploads/{upload_id}")
    assert status.status_code == 404


@pytest.mark.asyncio
async def test_staging_object_left_by_a_finish_is_removed_by_the_expiry_job(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    store.refuse_delete = True
    done = await _patch(api_client, repo, upload_id, 0, b"abcd")
    assert done.status_code == 204
    staging = f"files/.uploads/{upload_id}"
    assert staging in store.objects

    row = await db_session.get(FileUpload, UUID(upload_id))
    row.completed_at = datetime.now(UTC) - timedelta(days=30)
    await db_session.commit()

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    # Refused once: the row stays for the next pass.
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["kept"] == 1
    store.refuse_delete = False
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["kept"] == 0
    assert staging not in store.objects
    db_session.expire_all()
    assert await db_session.get(FileUpload, UUID(upload_id)) is None


@pytest.mark.asyncio
async def test_expiry_job_moves_a_failing_upload_to_the_back(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    row = await db_session.get(FileUpload, UUID(upload_id))
    long_ago = datetime.now(UTC) - timedelta(days=3)
    row.expires_at = long_ago
    await db_session.commit()
    store.refuse_abort = True

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    now = datetime.now(UTC)
    await job_mod.run(db_session, now)
    await db_session.commit()
    db_session.expire_all()
    row = await db_session.get(FileUpload, UUID(upload_id))
    assert row is not None
    assert row.expires_at.replace(tzinfo=UTC) == now


@pytest.mark.asyncio
async def test_locked_read_sees_progress_another_request_committed(
    api_client, db_session, repo, store
):
    from sqlalchemy import update

    upload_id = UUID((await _create(api_client, repo, 8)).json()["id"])
    loaded = await uploads_mod._upload_or_404(db_session, repo.id, upload_id)
    assert loaded.received == 0
    # Another request moves the upload on behind this session's back.
    await db_session.execute(
        update(FileUpload)
        .where(FileUpload.id == upload_id)
        .values(received=4)
        .execution_options(synchronize_session=False)
    )
    assert loaded.received == 0
    locked = await uploads_mod._upload_or_404(db_session, repo.id, upload_id, lock=True)
    assert locked.received == 4


@pytest.mark.asyncio
async def test_failed_creation_commit_aborts_the_multipart_upload(
    api_client, db_session, repo, store, monkeypatch
):
    real_commit = db_session.commit

    async def _commit():
        if any(isinstance(obj, FileUpload) for obj in db_session.new):
            raise RuntimeError("database went away")
        await real_commit()

    monkeypatch.setattr(db_session, "commit", _commit)
    with pytest.raises(RuntimeError):
        await _create(api_client, repo, 8)
    assert store.aborted == ["mp-1"]


@pytest.mark.asyncio
async def test_creation_commit_that_landed_keeps_the_multipart_upload(
    api_client, db_session, repo, store, monkeypatch
):
    real_commit = db_session.commit

    async def _commit():
        lost = any(isinstance(obj, FileUpload) for obj in db_session.new)
        await real_commit()
        if lost:
            raise RuntimeError("the answer to the commit was lost")

    monkeypatch.setattr(db_session, "commit", _commit)
    with pytest.raises(RuntimeError):
        await _create(api_client, repo, 8)
    assert store.aborted == []
    rows = (await db_session.execute(select(FileUpload))).scalars().all()
    assert [row.multipart_upload_id for row in rows] == ["mp-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["Upload-Offset", "Content-Length"])
async def test_chunk_headers_must_be_plain_decimals(api_client, repo, store, header):
    upload_id = (await _create(api_client, repo, 8)).json()["id"]
    resp = await _patch(api_client, repo, upload_id, 0, b"abcd", **{header: "\u00b2".encode()})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_finish_stopped_before_its_record_is_retried(
    api_client, db_session, repo, store, monkeypatch
):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    real_commit = db_session.commit
    real_store = uploads_mod._store_received_file
    armed: list[bool] = []

    async def _store(*args, **kwargs):
        stored = await real_store(*args, **kwargs)
        armed.append(True)  # the next commit records the finish: it fails
        return stored

    async def _commit():
        if armed:
            armed.clear()
            raise RuntimeError("database went away")
        await real_commit()

    monkeypatch.setattr(uploads_mod, "_store_received_file", _store)
    monkeypatch.setattr(db_session, "commit", _commit)
    with pytest.raises(RuntimeError):
        await _patch(api_client, repo, upload_id, 0, b"abcd")
    await db_session.rollback()
    await db_session.refresh(repo)  # the rollback expired it
    monkeypatch.setattr(db_session, "commit", real_commit)
    monkeypatch.setattr(uploads_mod, "_store_received_file", real_store)
    assert f"files/.uploads/{upload_id}" in store.objects

    retried = await _patch(api_client, repo, upload_id, 4, b"")
    assert retried.status_code == 204
    stored = (await db_session.execute(select(StoredFileModel))).scalars().all()
    assert retried.headers["Hegemony-Stored-File-Id"] == str(stored[0].id)
    assert f"files/.uploads/{upload_id}" not in store.objects


@pytest.mark.asyncio
async def test_delete_of_a_finished_upload_keeps_it_while_staging_stays(
    api_client, db_session, repo, store
):
    upload_id = (await _create(api_client, repo, 4)).json()["id"]
    store.refuse_delete = True
    assert (await _patch(api_client, repo, upload_id, 0, b"abcd")).status_code == 204
    url = f"/file-repositories/{repo.id}/uploads/{upload_id}"
    assert (await api_client.delete(url, headers=TUS)).status_code == 503
    db_session.expire_all()
    assert await db_session.get(FileUpload, UUID(upload_id)) is not None
    store.refuse_delete = False
    assert (await api_client.delete(url, headers=TUS)).status_code == 204
    assert f"files/.uploads/{upload_id}" not in store.objects


@pytest.mark.asyncio
async def test_expiry_job_aborts_a_multipart_upload_no_row_names(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    real_commit = db_session.commit

    async def _commit():
        if any(isinstance(obj, FileUpload) for obj in db_session.new):
            raise RuntimeError("database went away")
        await real_commit()

    # The row is never saved and the abort is refused: nothing tracks it.
    store.refuse_abort = True
    monkeypatch.setattr(db_session, "commit", _commit)
    with pytest.raises(RuntimeError):
        await _create(api_client, repo, 8)
    monkeypatch.setattr(db_session, "commit", real_commit)
    await db_session.refresh(repo)
    store.refuse_abort = False
    tracked = (await _create(api_client, repo, 8)).json()["id"]
    assert set(store.multipart) == {"mp-1", "mp-2"}

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    # Not yet past the expiry: both stay.
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["untracked_aborted"] == 0
    # Past it: only the one no row names goes; the tracked one is the
    # expiry's own work (its row is still live at this point).
    row = await db_session.get(FileUpload, UUID(tracked))
    row.expires_at = datetime.now(UTC) + timedelta(days=30)
    await db_session.commit()
    result = await job_mod.run(db_session, datetime.now(UTC) + timedelta(days=2))
    assert result.notes["untracked_aborted"] == 1
    assert set(store.multipart) == {"mp-2"}


def _age_all_multipart(store: FakeStore, days: int = 3) -> None:
    """Back-date every multipart upload in *store* by *days*."""
    for upload_id, (key, initiated) in list(store.started.items()):
        store.started[upload_id] = (key, initiated - timedelta(days=days))


async def _orphan(api_client, db_session, repo, store, monkeypatch) -> None:
    """Start an upload whose row is never saved and whose abort is refused."""
    real_commit = db_session.commit

    async def _commit():
        if any(isinstance(obj, FileUpload) for obj in db_session.new):
            raise RuntimeError("database went away")
        await real_commit()

    store.refuse_abort = True
    monkeypatch.setattr(db_session, "commit", _commit)
    with pytest.raises(RuntimeError):
        await _create(api_client, repo, 8)
    monkeypatch.setattr(db_session, "commit", real_commit)
    await db_session.refresh(repo)
    store.refuse_abort = False


@pytest.mark.asyncio
async def test_sweep_keeps_an_upload_of_a_repository_sharing_the_prefix(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    twin = FileRepositoryModel(
        id=uuid4(),
        org_id=DEFAULT_ORG_ID,
        name="Images twin",
        kind="s3",
        endpoint_url=repo.endpoint_url,
        bucket=repo.bucket,
        prefix=repo.prefix,
        config={},
        is_default=False,
    )
    db_session.add(twin)
    await db_session.commit()
    upload_id = (await _create(api_client, twin, 8)).json()["id"]
    row = await db_session.get(FileUpload, UUID(upload_id))
    row.expires_at = datetime.now(UTC) + timedelta(days=30)  # still live
    await db_session.commit()
    _age_all_multipart(store)

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["untracked_aborted"] == 0
    assert set(store.multipart) == {row.multipart_upload_id}


@pytest.mark.asyncio
async def test_sweep_goes_past_tracked_uploads_to_an_untracked_one(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    for _ in range(2):
        tracked = (await _create(api_client, repo, 8)).json()["id"]
        row = await db_session.get(FileUpload, UUID(tracked))
        row.expires_at = datetime.now(UTC) + timedelta(days=30)
        await db_session.commit()
    await _orphan(api_client, db_session, repo, store, monkeypatch)
    _age_all_multipart(store)

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    monkeypatch.setattr(job_mod, "BATCH_SIZE", 1)
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["untracked_aborted"] == 1
    assert set(store.multipart) == {"mp-1", "mp-2"}


def test_multipart_listing_pages_follow_the_markers(monkeypatch):
    import apps.api.services.s3_client as s3_mod

    now = datetime.now(UTC)
    pages = {
        "": {
            "Uploads": [{"Key": "files/.uploads/a", "UploadId": "u1", "Initiated": now}],
            "IsTruncated": True,
            "NextKeyMarker": "files/.uploads/a",
            "NextUploadIdMarker": "u1",
        },
        "u1": {
            "Uploads": [{"Key": "files/.uploads/b", "UploadId": "u2", "Initiated": now}],
            "IsTruncated": False,
        },
    }
    calls: list[dict] = []

    class _Client:
        def list_multipart_uploads(self, **kwargs):
            calls.append(kwargs)
            return pages[kwargs.get("UploadIdMarker", "")]

    monkeypatch.setattr(s3_mod, "get_s3_client", lambda conn=None: _Client())
    first, after = s3_mod.list_multipart_uploads("hegemony", "files/.uploads/")
    assert [item["UploadId"] for item in first] == ["u1"]
    assert after == ("files/.uploads/a", "u1")
    second, after = s3_mod.list_multipart_uploads("hegemony", "files/.uploads/", after=after)
    assert [item["UploadId"] for item in second] == ["u2"]
    assert after is None
    assert calls[1]["KeyMarker"] == "files/.uploads/a"


@pytest.mark.asyncio
async def test_sweep_reads_past_many_pages_of_tracked_uploads(
    api_client, db_session, repo, store, monkeypatch
):
    import apps.api.services.maintenance.jobs.file_upload_expiry as job_mod

    for _ in range(3):
        tracked = (await _create(api_client, repo, 8)).json()["id"]
        row = await db_session.get(FileUpload, UUID(tracked))
        row.expires_at = datetime.now(UTC) + timedelta(days=30)
        await db_session.commit()
    await _orphan(api_client, db_session, repo, store, monkeypatch)
    _age_all_multipart(store)

    async def _conn(db, file_repository):
        return object()

    monkeypatch.setattr(job_mod, "resolve_repository_connection", _conn)
    # One upload a page: the orphan is on the fourth page.
    monkeypatch.setattr(job_mod, "PAGE_SIZE", 1)
    result = await job_mod.run(db_session, datetime.now(UTC))
    assert result.notes["untracked_aborted"] == 1
    assert set(store.multipart) == {"mp-1", "mp-2", "mp-3"}
