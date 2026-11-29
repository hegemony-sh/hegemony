# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for downloadable (binary) run artifacts.

Covers:
- Internal upload endpoint: happy path stores object + RunArtifact row;
  oversize payload rejected with 413.
- Download endpoint: streams stored object; artifact without object reference
  returns 404.
"""

import hashlib
import io
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run, RunArtifact
from apps.api.routers.binary_artifacts import delete_binary_artifact, list_binary_artifacts
from apps.api.routers.internal import upload_run_artifact_internal
from apps.api.routers.runs import download_all_run_artifacts, download_run_artifact
from apps.api.services import s3_client
from packages.core.enums import RunStatus
from packages.core.settings import get_settings
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# ============================================================
# Helpers
# ============================================================


def _make_run(db: AsyncSession, *, name: str = "test-run") -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name="test-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name=name,
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


def _make_upload(data: bytes, *, filename: str = "report.pdf") -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def _s3_settings(monkeypatch, *, max_size: int = 50 * 1024 * 1024) -> None:
    """Patch settings so the upload endpoint sees object storage configured."""
    settings = get_settings()
    monkeypatch.setattr(settings, "s3_access_key_id", "test-key", raising=False)
    monkeypatch.setattr(settings, "s3_secret_access_key", "test-secret", raising=False)
    monkeypatch.setattr(settings, "s3_bucket", "test-bucket", raising=False)
    monkeypatch.setattr(settings, "s3_prefix", "hegemony", raising=False)
    monkeypatch.setattr(settings, "run_artifact_max_file_size_bytes", max_size, raising=False)


# ============================================================
# Upload endpoint
# ============================================================


@pytest.mark.asyncio
async def test_upload_artifact_happy_path(db_session: AsyncSession, monkeypatch):
    run = _make_run(db_session)
    await db_session.commit()

    _s3_settings(monkeypatch)
    captured: dict = {}

    def _fake_put(*, bucket, key, body, content_type):
        captured["bucket"] = bucket
        captured["key"] = key
        captured["content_type"] = content_type
        captured["body"] = body.read()

    monkeypatch.setattr(s3_client, "put_object_stream", _fake_put)

    payload = b"%PDF-1.4 binary content"
    result = await upload_run_artifact_internal(
        run_id=run.id,
        file=_make_upload(payload),
        name="report.pdf",
        kind="downloadable_file",
        step_run_id=None,
        step_id=None,
        phase=None,
        target_role=None,
        device_id=None,
        content_type="application/pdf",
        db=db_session,
    )

    assert result["status"] == "ok"
    artifact_id = result["artifact_id"]

    # Object was streamed to storage.
    assert captured["bucket"] == "test-bucket"
    assert captured["key"].endswith("report.pdf")
    assert captured["content_type"] == "application/pdf"
    assert captured["body"] == payload

    # RunArtifact row records the object reference + metadata.
    stored = await db_session.get(RunArtifact, UUID(artifact_id))
    assert stored is not None
    assert stored.content_object_key == captured["key"]
    assert stored.content_bucket == "test-bucket"
    assert stored.content_type == "application/pdf"
    assert stored.size_bytes == len(payload)
    assert stored.sha256 is not None
    assert stored.idempotency_key is not None


@pytest.mark.asyncio
async def test_upload_artifact_sanitizes_name_and_dedupes_by_idempotency_key(
    db_session: AsyncSession, monkeypatch
):
    run = _make_run(db_session)
    await db_session.commit()

    _s3_settings(monkeypatch)
    uploaded_keys: list[str] = []

    def _fake_put(*, bucket, key, body, content_type):
        uploaded_keys.append(key)
        body.read()

    monkeypatch.setattr(s3_client, "put_object_stream", _fake_put)

    payload = b"binary payload"
    kwargs = dict(
        run_id=run.id,
        name=" ../nested/../bad:name.bin\r\n",
        kind="downloadable_file",
        step_run_id=None,
        step_id=None,
        phase=None,
        target_role=None,
        device_id=None,
        content_type="application/octet-stream",
        idempotency_key="artifact-upload-key",
        db=db_session,
    )

    first = await upload_run_artifact_internal(file=_make_upload(payload), **kwargs)
    second = await upload_run_artifact_internal(file=_make_upload(payload), **kwargs)

    assert first == second
    assert len(uploaded_keys) == 1

    stored = await db_session.get(RunArtifact, UUID(first["artifact_id"]))
    assert stored is not None
    assert stored.name == "nested/bad_name.bin"
    assert stored.content_object_key is not None
    assert stored.content_object_key.endswith("/nested/bad_name.bin")
    assert (
        stored.idempotency_key
        == hashlib.sha256(f"{run.id}|artifact-upload-key".encode()).hexdigest()
    )


@pytest.mark.asyncio
async def test_upload_artifact_scopes_caller_idempotency_key_to_run(
    db_session: AsyncSession, monkeypatch
):
    first_run = _make_run(db_session)
    second_run = _make_run(db_session)
    await db_session.commit()

    _s3_settings(monkeypatch)
    uploaded_keys: list[str] = []

    def _fake_put(*, bucket, key, body, content_type):
        uploaded_keys.append(key)
        body.read()

    monkeypatch.setattr(s3_client, "put_object_stream", _fake_put)

    common_kwargs = dict(
        name="shared.bin",
        kind="downloadable_file",
        step_run_id=None,
        step_id=None,
        phase=None,
        target_role=None,
        device_id=None,
        content_type="application/octet-stream",
        idempotency_key="artifact-upload-key",
        db=db_session,
    )

    first = await upload_run_artifact_internal(
        run_id=first_run.id, file=_make_upload(b"first"), **common_kwargs
    )
    second = await upload_run_artifact_internal(
        run_id=second_run.id, file=_make_upload(b"second"), **common_kwargs
    )

    assert first["artifact_id"] != second["artifact_id"]
    assert len(uploaded_keys) == 2

    first_artifact = await db_session.get(RunArtifact, UUID(first["artifact_id"]))
    second_artifact = await db_session.get(RunArtifact, UUID(second["artifact_id"]))
    assert first_artifact is not None
    assert second_artifact is not None
    assert first_artifact.run_id == first_run.id
    assert second_artifact.run_id == second_run.id
    assert (
        first_artifact.idempotency_key
        == hashlib.sha256(f"{first_run.id}|artifact-upload-key".encode()).hexdigest()
    )
    assert (
        second_artifact.idempotency_key
        == hashlib.sha256(f"{second_run.id}|artifact-upload-key".encode()).hexdigest()
    )


@pytest.mark.asyncio
async def test_upload_artifact_rejects_an_oversized_phase_before_storage(
    db_session: AsyncSession, monkeypatch
):
    """Phase is the step's free-text tag: any value fits, up to a tag value's length."""
    run = _make_run(db_session)
    await db_session.commit()

    _s3_settings(monkeypatch)
    called = False

    def _fake_put(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(s3_client, "put_object_stream", _fake_put)

    with pytest.raises(HTTPException) as exc:
        await upload_run_artifact_internal(
            run_id=run.id,
            file=_make_upload(b"payload"),
            name="report.bin",
            kind="downloadable_file",
            step_run_id=None,
            step_id=None,
            phase="p" * 81,
            target_role=None,
            device_id=None,
            content_type="application/octet-stream",
            db=db_session,
        )

    assert exc.value.status_code == 400
    assert called is False
    assert (await db_session.execute(select(RunArtifact))).scalars().all() == []


@pytest.mark.asyncio
async def test_upload_artifact_rejects_oversize(db_session: AsyncSession, monkeypatch):
    run = _make_run(db_session)
    await db_session.commit()

    _s3_settings(monkeypatch, max_size=8)
    monkeypatch.setattr(
        s3_client,
        "put_object_stream",
        lambda **_: pytest.fail("oversize upload must not reach object storage"),
    )

    with pytest.raises(HTTPException) as exc:
        await upload_run_artifact_internal(
            run_id=run.id,
            file=_make_upload(b"way too many bytes for the cap"),
            name="big.bin",
            kind="downloadable_file",
            step_run_id=None,
            step_id=None,
            phase=None,
            target_role=None,
            device_id=None,
            content_type=None,
            db=db_session,
        )

    assert exc.value.status_code == 413

    # No artifact row was persisted.
    rows = (await db_session.execute(select(RunArtifact))).scalars().all()
    assert rows == []


# ============================================================
# Download endpoint
# ============================================================


@pytest.mark.asyncio
async def test_download_artifact_streams_content(db_session: AsyncSession, monkeypatch):
    run = _make_run(db_session)
    artifact = RunArtifact(
        id=uuid4(),
        run_id=run.id,
        kind="downloadable_file",
        name="report.pdf",
        content_object_key="hegemony/run-artifacts/x/report.pdf",
        content_bucket="test-bucket",
        content_type="application/pdf",
        size_bytes=11,
    )
    db_session.add(artifact)
    await db_session.commit()

    monkeypatch.setattr(
        s3_client,
        "get_object_info",
        lambda *, bucket, key: {"content_length": 11, "content_type": "application/pdf"},
    )

    def _fake_stream(*, bucket, key):
        yield b"hello world"

    monkeypatch.setattr(s3_client, "stream_object", _fake_stream)

    response = await download_run_artifact(
        run_id=run.id, artifact_id=artifact.id, org=DEFAULT_ORG_CTX, db=db_session
    )

    assert response.media_type == "application/pdf"
    assert response.headers["Content-Length"] == "11"
    assert 'filename="report.pdf"' in response.headers["Content-Disposition"]


@pytest.mark.asyncio
async def test_download_non_downloadable_artifact_returns_404(
    db_session: AsyncSession, monkeypatch
):
    run = _make_run(db_session)
    artifact = RunArtifact(
        id=uuid4(),
        run_id=run.id,
        kind="step_result",
        name="text-only",
        content_text="just text",
    )
    db_session.add(artifact)
    await db_session.commit()

    monkeypatch.setattr(
        s3_client,
        "get_object_info",
        lambda **_: pytest.fail("must not query storage for text artifacts"),
    )

    with pytest.raises(HTTPException) as exc:
        await download_run_artifact(
            run_id=run.id, artifact_id=artifact.id, org=DEFAULT_ORG_CTX, db=db_session
        )

    assert exc.value.status_code == 404


# ============================================================
# Download-all (ZIP) endpoint
# ============================================================


async def _read_stream(response) -> bytes:
    chunks = []
    async for chunk in _aiter(response.body_iterator):
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
    return b"".join(chunks)


async def _aiter(iterator):
    """Yield from either a sync or async iterator."""
    if hasattr(iterator, "__anext__"):
        async for item in iterator:
            yield item
    else:
        for item in iterator:
            yield item


@pytest.mark.asyncio
async def test_download_all_bundles_text_and_binary(db_session: AsyncSession, monkeypatch):
    import io as _io
    import zipfile

    run = _make_run(db_session)
    db_session.add(
        RunArtifact(
            id=uuid4(),
            run_id=run.id,
            kind="step_result",
            name="report.txt",
            content_text="hello text",
        )
    )
    db_session.add(
        RunArtifact(
            id=uuid4(),
            run_id=run.id,
            kind="downloadable_file",
            name="data.bin",
            content_object_key="hegemony/run-artifacts/x/data.bin",
            content_bucket="test-bucket",
            content_type="application/octet-stream",
            size_bytes=4,
        )
    )
    await db_session.commit()

    def _fake_stream(*, bucket, key):
        yield b"\x00\x01\x02\x03"

    monkeypatch.setattr(s3_client, "stream_object", _fake_stream)

    response = await download_all_run_artifacts(run_id=run.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert response.media_type == "application/zip"
    assert ".zip" in response.headers["Content-Disposition"]

    data = await _read_stream(response)
    with zipfile.ZipFile(_io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert "report.txt" in names
        assert "data.bin" in names
        assert zf.read("report.txt") == b"hello text"
        assert zf.read("data.bin") == b"\x00\x01\x02\x03"


@pytest.mark.asyncio
async def test_download_all_includes_zero_length_text_artifact(
    db_session: AsyncSession, monkeypatch
):
    import io as _io
    import zipfile

    run = _make_run(db_session)
    db_session.add(
        RunArtifact(
            id=uuid4(),
            run_id=run.id,
            kind="step_result",
            name="empty",
            content_text="",
        )
    )
    await db_session.commit()

    response = await download_all_run_artifacts(run_id=run.id, org=DEFAULT_ORG_CTX, db=db_session)

    data = await _read_stream(response)
    with zipfile.ZipFile(_io.BytesIO(data)) as zf:
        assert "empty.txt" in zf.namelist()
        assert zf.read("empty.txt") == b""


@pytest.mark.asyncio
async def test_download_all_no_artifacts_returns_404(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await download_all_run_artifacts(run_id=run.id, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_binary_artifact_keeps_pointer_when_storage_delete_fails(
    db_session: AsyncSession, monkeypatch
):
    run = _make_run(db_session)
    artifact = RunArtifact(
        id=uuid4(),
        run_id=run.id,
        kind="downloadable_file",
        name="data.bin",
        content_object_key="hegemony/run-artifacts/x/data.bin",
        content_bucket="test-bucket",
        content_type="application/octet-stream",
        size_bytes=4,
    )
    db_session.add(artifact)
    await db_session.commit()

    def _fake_delete(*, bucket, key):
        return False

    monkeypatch.setattr(s3_client, "delete_object", _fake_delete)

    with pytest.raises(HTTPException) as exc:
        await delete_binary_artifact(artifact_id=artifact.id, db=db_session)

    assert exc.value.status_code == 502

    await db_session.refresh(artifact)
    assert artifact.content_object_key == "hegemony/run-artifacts/x/data.bin"
    assert artifact.content_bucket == "test-bucket"
    assert artifact.content_deleted_at is None


@pytest.mark.asyncio
async def test_list_binary_artifacts_filters_and_sorts_across_all_pages(
    db_session: AsyncSession,
):
    nightly = _make_run(db_session, name="nightly-run")
    daily = _make_run(db_session, name="daily-run")
    db_session.add_all(
        [
            RunArtifact(
                id=uuid4(),
                run_id=nightly.id,
                kind="downloadable_file",
                name="zeta-report.bin",
                content_object_key="hegemony/run-artifacts/zeta.bin",
                content_bucket="test-bucket",
                content_type="application/octet-stream",
                size_bytes=2048,
            ),
            RunArtifact(
                id=uuid4(),
                run_id=daily.id,
                kind="downloadable_file",
                name="alpha-report.bin",
                content_object_key="hegemony/run-artifacts/alpha.bin",
                content_bucket="test-bucket",
                content_type="application/octet-stream",
                size_bytes=1024,
            ),
        ]
    )
    await db_session.commit()

    response = await list_binary_artifacts(
        db=db_session,
        page=1,
        per_page=1,
        sort_by="name",
        sort_dir="asc",
        filter_name="report",
        filter_size=None,
        filter_run=None,
        filter_status=None,
        filter_created=None,
    )

    assert response.total == 2
    assert response.total_pages == 2
    assert [item.name for item in response.items] == ["alpha-report.bin"]


@pytest.mark.asyncio
async def test_list_binary_artifacts_filter_no_match_returns_empty_page(
    db_session: AsyncSession,
):
    run = _make_run(db_session)
    db_session.add(
        RunArtifact(
            id=uuid4(),
            run_id=run.id,
            kind="downloadable_file",
            name="data.bin",
            content_object_key="hegemony/run-artifacts/data.bin",
            content_bucket="test-bucket",
            content_type="application/octet-stream",
            size_bytes=4,
        )
    )
    await db_session.commit()

    response = await list_binary_artifacts(
        db=db_session,
        page=1,
        per_page=50,
        sort_by="created",
        sort_dir="desc",
        filter_name="missing",
        filter_size=None,
        filter_run=None,
        filter_status=None,
        filter_created=None,
    )

    assert response.total == 0
    assert response.items == []
