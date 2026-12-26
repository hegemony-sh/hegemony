# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for FileRepository and StoredFile functionality."""

import asyncio
import logging
import threading
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_SLUG
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

pytest_plugins = ["tests.conftest_db"]


class TestFileRepositorySchemas:
    """Test Pydantic schemas for FileRepository and StoredFile."""

    def test_file_repository_create_schema(self):
        """Test FileRepositoryCreate schema validation."""
        from apps.api.schemas import FileRepositoryCreate

        # Valid input
        data = FileRepositoryCreate(
            name="Test Repo",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="test-bucket",
            prefix="files",
            is_default=True,
        )
        assert data.name == "Test Repo"
        assert data.kind == "s3"
        assert data.bucket == "test-bucket"
        assert data.is_default is True

    def test_file_repository_create_defaults(self):
        """Test FileRepositoryCreate default values."""
        from apps.api.schemas import FileRepositoryCreate

        data = FileRepositoryCreate(
            name="Minimal Repo",
            endpoint_url="http://objectstore:9000",
            bucket="bucket",
        )
        assert data.kind == "s3"
        assert data.prefix == "files"
        assert data.is_default is False

    def test_file_import_request_schema(self):
        """Test FileImportRequest schema validation."""
        from apps.api.schemas import FileImportRequest

        data = FileImportRequest(
            url="https://example.com/firmware.bin",
            type="file",
            sha256="a" * 64,
            filename="custom.bin",
            tags={"role": "firmware"},
            attributes={"platform": "iosxe"},
        )
        assert data.url == "https://example.com/firmware.bin"
        assert data.sha256 == "a" * 64
        assert data.tags == {"role": "firmware"}
        assert data.attributes == {"platform": "iosxe"}


class TestDefaultFileRepositoryProvisioning:
    """Test env-driven default file repository provisioning."""

    @staticmethod
    def _patch_repository_settings(
        monkeypatch,
        *,
        endpoint_url: str = "http://objectstore:9000",
        bucket: str = "hegemony",
        prefix: str = "files",
    ) -> None:
        settings = MagicMock(
            s3_endpoint_url=endpoint_url,
            s3_bucket=bucket,
            s3_prefix=prefix,
            default_org_slug=DEFAULT_ORG_SLUG,
        )
        monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_creates_from_settings(
        self,
        db_session,
        monkeypatch,
        caplog,
    ):
        """ensure_default_file_repository creates the env-configured default row."""
        from sqlalchemy import select

        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(
            monkeypatch,
            endpoint_url="http://objectstore:9000",
            bucket="test-bucket",
            prefix="images",
        )
        caplog.set_level(logging.INFO, logger="apps.api.routers.repositories")

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.name == DEFAULT_FILE_REPOSITORY_NAME
        assert file_repository.kind == "s3"
        assert file_repository.endpoint_url == "http://objectstore:9000"
        assert file_repository.bucket == "test-bucket"
        assert file_repository.prefix == "images"
        assert file_repository.is_default is True
        assert file_repository.managed is True

        rows = (await db_session.execute(select(FileRepositoryModel))).scalars().all()
        assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_create_preserves_existing_default(
        self,
        db_session,
        monkeypatch,
    ):
        """When another repository is default, internal creation must not override it."""
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import ensure_default_file_repository

        self._patch_repository_settings(monkeypatch)

        external_default = FileRepositoryModel(
            id=uuid4(),
            name="External S3",
            kind="s3",
            endpoint_url="https://s3.example.com",
            bucket="prod-bucket",
            prefix="artifacts",
            is_default=True,
        )
        db_session.add(external_default)
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.is_default is False

        await db_session.refresh(external_default)
        assert external_default.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_endpoint_is_idempotent(
        self,
        db_session,
        monkeypatch,
    ):
        """POST /ensure-default returns 201 on create and 200 when already present."""
        import httpx
        from sqlalchemy import select

        from apps.api.db import get_db
        from apps.api.main import app
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import DEFAULT_FILE_REPOSITORY_NAME

        self._patch_repository_settings(monkeypatch)

        async def _get_test_db():
            yield db_session

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)
        app.dependency_overrides[get_db] = _get_test_db

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                created_response = await client.post("/file-repositories/ensure-default")
                existing_response = await client.post("/file-repositories/ensure-default")
        finally:
            app.dependency_overrides.pop(get_db, None)

        assert created_response.status_code == 201
        assert existing_response.status_code == 200
        assert created_response.json()["id"] == existing_response.json()["id"]

        rows = (await db_session.execute(select(FileRepositoryModel))).scalars().all()
        assert len(rows) == 1
        assert rows[0].name == DEFAULT_FILE_REPOSITORY_NAME

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_repairs_existing_default(
        self,
        db_session,
        monkeypatch,
    ):
        """ensure_default_file_repository updates stale config without clobbering external default."""
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(
            monkeypatch,
            endpoint_url="http://objectstore-new:9000",
            bucket="new-bucket",
            prefix="new-prefix",
        )

        stale_default = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="http://objectstore-old:9000",
            bucket="old-bucket",
            prefix="old-prefix",
            is_default=False,
            managed=True,
        )
        other_default = FileRepositoryModel(
            id=uuid4(),
            name="Other Default",
            kind="s3",
            endpoint_url="http://other-objectstore:9000",
            bucket="other-bucket",
            prefix="other-prefix",
            is_default=True,
        )
        db_session.add_all([stale_default, other_default])
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is False
        assert file_repository.id == stale_default.id
        assert file_repository.endpoint_url == "http://objectstore-new:9000"
        assert file_repository.bucket == "new-bucket"
        assert file_repository.prefix == "new-prefix"
        assert file_repository.is_default is False

        await db_session.refresh(other_default)
        assert other_default.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_repairs_after_update_integrity_error(
        self,
        db_session,
        monkeypatch,
    ):
        """ensure_default_file_repository repairs state after a concurrent update race."""
        from sqlalchemy.exc import IntegrityError

        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(
            monkeypatch,
            endpoint_url="http://objectstore-race:9000",
            bucket="race-bucket",
            prefix="race-prefix",
        )

        stale_default = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="http://objectstore-old:9000",
            bucket="old-bucket",
            prefix="old-prefix",
            is_default=False,
            managed=True,
        )
        other_default = FileRepositoryModel(
            id=uuid4(),
            name="Other Default",
            kind="s3",
            endpoint_url="http://other-objectstore:9000",
            bucket="other-bucket",
            prefix="other-prefix",
            is_default=True,
        )
        db_session.add_all([stale_default, other_default])
        await db_session.commit()

        original_commit = db_session.commit
        commit_attempts = 0

        async def commit_with_race():
            nonlocal commit_attempts
            commit_attempts += 1
            if commit_attempts == 1:
                raise IntegrityError(
                    "UPDATE file_repositories", {}, Exception("concurrent default update")
                )
            await original_commit()

        monkeypatch.setattr(db_session, "commit", commit_with_race)

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is False
        assert commit_attempts == 2
        assert file_repository.id == stale_default.id
        assert file_repository.endpoint_url == "http://objectstore-race:9000"
        assert file_repository.bucket == "race-bucket"
        assert file_repository.prefix == "race-prefix"
        assert file_repository.is_default is False

        await db_session.refresh(other_default)
        assert other_default.is_default is True

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_warns_when_endpoint_unreachable(
        self,
        db_session,
        monkeypatch,
        caplog,
    ):
        """Reachability warning is logged but startup is not blocked when the object store is down (create path)."""
        import httpx

        from apps.api.routers.repositories import ensure_default_file_repository

        self._patch_repository_settings(monkeypatch, endpoint_url="http://objectstore-gone:9000")

        async def _mock_head(url: str, *args, **kwargs):
            raise httpx.ConnectError("Connection refused")

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.head = _mock_head

        monkeypatch.setattr(
            "apps.api.routers.repositories.httpx.AsyncClient", lambda **kw: mock_client
        )

        caplog.set_level(logging.WARNING, logger="apps.api.routers.repositories")

        # Must not raise even though the object store is unreachable
        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.endpoint_url == "http://objectstore-gone:9000"

        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("not reachable" in r.message for r in warning_records), (
            "Expected a reachability warning log on create path"
        )

    @pytest.mark.asyncio
    async def test_ensure_default_file_repository_warns_on_unreachable_endpoint_reconcile(
        self,
        db_session,
        monkeypatch,
        caplog,
    ):
        """Reachability warning is also emitted on the reconcile path (row already exists)."""
        import httpx

        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch, endpoint_url="http://objectstore-gone:9000")

        # Pre-seed an existing row so we hit the reconcile (no-update) path
        existing = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="http://objectstore-gone:9000",
            bucket="hegemony",
            prefix="files",
            is_default=True,
            managed=True,
        )
        db_session.add(existing)
        await db_session.commit()

        async def _mock_head(url: str, *args, **kwargs):
            raise httpx.ConnectError("Connection refused")

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.head = _mock_head

        monkeypatch.setattr(
            "apps.api.routers.repositories.httpx.AsyncClient", lambda **kw: mock_client
        )

        caplog.set_level(logging.WARNING, logger="apps.api.routers.repositories")

        # Must not raise
        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is False
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("not reachable" in r.message for r in warning_records), (
            "Expected a reachability warning on reconcile path"
        )

    @pytest.mark.asyncio
    async def test_reconcile_renames_a_managed_row_carrying_the_previous_default_name(
        self,
        db_session,
        monkeypatch,
    ):
        """A managed row still called "Internal MinIO" picks up the current default name."""
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        managed = FileRepositoryModel(
            id=uuid4(),
            name="Internal MinIO",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=True,
            managed=True,
        )
        db_session.add(managed)
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is False
        assert file_repository.id == managed.id
        assert file_repository.name == DEFAULT_FILE_REPOSITORY_NAME

    @pytest.mark.asyncio
    async def test_reconcile_keeps_the_old_name_when_the_default_name_is_taken(
        self,
        db_session,
        monkeypatch,
        caplog,
    ):
        """A user repository already holding the default name must not abort startup.

        Renaming the managed row would violate the per-org name uniqueness, so
        the reconcile keeps its previous name, leaves the user's row alone, and
        says so in a warning.
        """
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        managed = FileRepositoryModel(
            id=uuid4(),
            name="Internal MinIO",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=True,
            managed=True,
        )
        user_owned = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="https://s3.example.net",
            bucket="theirs",
            prefix="files",
            is_default=False,
            managed=False,
        )
        db_session.add_all([managed, user_owned])
        await db_session.commit()

        caplog.set_level(logging.WARNING, logger="apps.api.routers.repositories")

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is False
        assert file_repository.id == managed.id
        assert file_repository.name == "Internal MinIO"
        assert file_repository.managed is True

        await db_session.refresh(user_owned)
        assert user_owned.name == DEFAULT_FILE_REPOSITORY_NAME
        assert user_owned.managed is False
        assert user_owned.endpoint_url == "https://s3.example.net"

        assert any("already uses the default name" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_create_does_not_adopt_a_user_repository_holding_the_default_name(
        self,
        db_session,
        monkeypatch,
        caplog,
    ):
        """First-boot provisioning never hijacks a user repository that took the default name.

        The insert collides on the per-org name, but the user's row points at
        its own store, so it is not the internal identity: it keeps every field
        and the managed row is created under the fallback name instead.
        """
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            MANAGED_FILE_REPOSITORY_FALLBACK_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        user_owned = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="https://s3.example.net",
            bucket="theirs",
            prefix="files",
            is_default=True,
            managed=False,
        )
        db_session.add(user_owned)
        await db_session.commit()

        caplog.set_level(logging.WARNING, logger="apps.api.routers.repositories")

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.id != user_owned.id
        assert file_repository.name == MANAGED_FILE_REPOSITORY_FALLBACK_NAME
        assert file_repository.managed is True
        assert file_repository.endpoint_url == "http://objectstore:9000"
        assert file_repository.bucket == "hegemony"
        assert file_repository.is_default is False

        await db_session.refresh(user_owned)
        assert user_owned.name == DEFAULT_FILE_REPOSITORY_NAME
        assert user_owned.managed is False
        assert user_owned.endpoint_url == "https://s3.example.net"
        assert user_owned.bucket == "theirs"
        assert user_owned.is_default is True

        assert any("under a fallback name" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_create_leaves_an_unflagged_lookalike_with_internal_coordinates_alone(
        self,
        db_session,
        monkeypatch,
    ):
        """Only the ``managed`` flag identifies the platform's row.

        An unflagged row that reuses the default name and even points at the
        configured endpoint and bucket is still someone else's: it keeps its
        prefix and flag, and the managed row is created under the fallback name.
        """
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            MANAGED_FILE_REPOSITORY_FALLBACK_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        lookalike = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="theirs",
            is_default=True,
            managed=False,
        )
        db_session.add(lookalike)
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.id != lookalike.id
        assert file_repository.name == MANAGED_FILE_REPOSITORY_FALLBACK_NAME
        assert file_repository.managed is True

        await db_session.refresh(lookalike)
        assert lookalike.managed is False
        assert lookalike.prefix == "theirs"
        assert lookalike.name == DEFAULT_FILE_REPOSITORY_NAME

    @pytest.mark.asyncio
    async def test_create_picks_a_numbered_fallback_when_both_reserved_names_are_taken(
        self,
        db_session,
        monkeypatch,
    ):
        """Users can create either reserved name; provisioning must still not abort."""
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import (
            DEFAULT_FILE_REPOSITORY_NAME,
            MANAGED_FILE_REPOSITORY_FALLBACK_NAME,
            ensure_default_file_repository,
        )

        self._patch_repository_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        first = FileRepositoryModel(
            id=uuid4(),
            name=DEFAULT_FILE_REPOSITORY_NAME,
            kind="s3",
            endpoint_url="https://s3.example.net",
            bucket="theirs",
            prefix="files",
            is_default=True,
            managed=False,
        )
        second = FileRepositoryModel(
            id=uuid4(),
            name=MANAGED_FILE_REPOSITORY_FALLBACK_NAME,
            kind="s3",
            endpoint_url="https://s3.example.org",
            bucket="theirs-too",
            prefix="files",
            is_default=False,
            managed=False,
        )
        db_session.add_all([first, second])
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            file_repository, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert file_repository.name == f"{DEFAULT_FILE_REPOSITORY_NAME} (platform 2)"
        assert file_repository.managed is True
        assert file_repository.is_default is False

        for row in (first, second):
            await db_session.refresh(row)
            assert row.managed is False


class TestS3ClientUtilities:
    """Test S3 client helper functions."""

    def test_compute_sha256_stream(self):
        """Test SHA-256 computation from stream."""
        import io

        from apps.api.services.s3_client import compute_sha256_stream

        content = b"test content for hashing"
        stream = io.BytesIO(content)

        sha256, size = compute_sha256_stream(stream)

        assert len(sha256) == 64
        assert size == len(content)
        # Verify hash is hex
        int(sha256, 16)

    def test_compute_md5_stream(self):
        """Test MD5 computation from stream."""
        import io

        from apps.api.services.s3_client import compute_md5_stream

        content = b"test content"
        stream = io.BytesIO(content)

        md5 = compute_md5_stream(stream)

        assert len(md5) == 32
        # Known MD5 of "test content" (computed with:
        #   python -c 'import hashlib; print(hashlib.md5(b"test content").hexdigest())'
        assert md5 == "9473fdd0d880a43c21b7778d34872157"

    def test_get_s3_client_requires_credentials(self):
        """Test that get_s3_client fails without credentials."""
        from apps.api.services.s3_client import get_s3_client

        with patch("apps.api.services.s3_client.get_settings") as mock_settings:
            mock_settings.return_value = MagicMock(
                s3_access_key_id="",
                s3_secret_access_key="",
            )

            with pytest.raises(ValueError, match="S3 credentials not configured"):
                get_s3_client()


class TestFileRepositoryFolderPathUtilities:
    """Test folder-path normalization and metadata helper behavior."""

    def test_normalize_folder_path_valid(self):
        """Normalize valid folder paths and trim separators/whitespace."""
        from apps.api.routers.repositories import normalize_folder_path

        assert normalize_folder_path(" releases/iosxe/17.9 ") == "releases/iosxe/17.9"
        assert normalize_folder_path("") == ""

    @pytest.mark.parametrize(
        "bad_path",
        [
            "/absolute/path",
            "../traversal",
            r"windows\\path",
            "has\x00null",
        ],
    )
    def test_normalize_folder_path_rejects_invalid(self, bad_path):
        """Reject unsafe folder path values."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import normalize_folder_path

        with pytest.raises(HTTPException):
            normalize_folder_path(bad_path)

    def test_file_fields_default_to_the_root_with_no_tags_or_attributes(self):
        """An upload or import that names no folder, tags or attributes gets empty ones."""
        from apps.api.routers.repositories import _file_fields_or_422

        assert _file_fields_or_422(folder_path=None, tags=None, attributes=None) == ("", {}, {})

    def test_replace_folder_prefix(self):
        """Folder rename utility preserves subtree suffixes correctly."""
        from apps.api.routers.repositories import _replace_folder_prefix

        assert _replace_folder_prefix("releases/iosxe", "releases/iosxe", "archive/iosxe") == (
            "archive/iosxe"
        )
        assert (
            _replace_folder_prefix(
                "releases/iosxe/17.9",
                "releases/iosxe",
                "archive/iosxe",
            )
            == "archive/iosxe/17.9"
        )
        assert _replace_folder_prefix("releases/iosxe/17.9", "releases/iosxe", "") == "17.9"


class TestFileRepositoryApiFolderEndpoints:
    """API-level tests for file repository folder CRUD and file move endpoints."""

    @staticmethod
    async def _create_file_repository(db_session):
        from apps.api.models import FileRepository

        file_repository = FileRepository(
            id=uuid4(),
            name=f"repo-{uuid4().hex[:8]}",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=False,
        )
        db_session.add(file_repository)
        await db_session.commit()
        await db_session.refresh(file_repository)
        return file_repository

    @staticmethod
    async def _create_file(db_session, file_repository_id, filename: str, folder_path: str = ""):
        from apps.api.models import StoredFile

        stored_file = StoredFile(
            id=uuid4(),
            file_repository_id=file_repository_id,
            type="file",
            filename=filename,
            content_type="application/octet-stream",
            size_bytes=1024,
            sha256=uuid4().hex + uuid4().hex,
            md5=uuid4().hex,
            object_key=f"files/{uuid4().hex}/{filename}",
            source="upload",
            folder_path=folder_path,
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add(stored_file)
        await db_session.commit()
        await db_session.refresh(stored_file)
        return stored_file

    @pytest.mark.asyncio
    async def test_create_folder_success_and_conflict(self, db_session):
        """create_file_repository_folder creates a path and rejects duplicates with 409."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import create_file_repository_folder
        from apps.api.schemas import FileRepositoryFolderCreate

        file_repository = await self._create_file_repository(db_session)

        created = await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="releases/iosxe"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        assert created.path == "releases/iosxe"

        with pytest.raises(HTTPException) as exc:
            await create_file_repository_folder(
                file_repository_id=file_repository.id,
                request=FileRepositoryFolderCreate(path="releases/iosxe"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "already exists" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_folder_summary_lists_registered_and_implied_folders(self, db_session):
        """The summary joins created folders with the folders files imply, ancestors included."""
        from apps.api.routers.repositories import (
            create_file_repository_folder,
            list_file_repository_folder_summary,
        )
        from apps.api.schemas import FileRepositoryFolderCreate

        file_repository = await self._create_file_repository(db_session)
        other_repository = await self._create_file_repository(db_session)
        await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="empty/created"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        for name in ("a.bin", "b.bin"):
            await self._create_file(db_session, file_repository.id, name, "images/ios-xe")
        await self._create_file(db_session, file_repository.id, "root.txt", "")
        deleted = await self._create_file(db_session, file_repository.id, "gone.bin", "old")
        deleted.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        await db_session.commit()
        await self._create_file(db_session, other_repository.id, "x.bin", "elsewhere")

        summary = await list_file_repository_folder_summary(
            file_repository_id=file_repository.id, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert [(f.path, f.file_count, f.registered) for f in summary] == [
            ("empty", 0, False),
            ("empty/created", 0, True),
            ("images", 0, False),
            ("images/ios-xe", 2, False),
        ]

    @pytest.mark.asyncio
    async def test_folder_summary_unknown_repository_is_404(self, db_session):
        """The summary of a repository that does not exist answers 404."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import list_file_repository_folder_summary

        with pytest.raises(HTTPException) as exc:
            await list_file_repository_folder_summary(
                file_repository_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_folder_rejects_non_empty_folder(self, db_session, monkeypatch):
        """delete_file_repository_folder returns 409 when folder contains files."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import (
            create_file_repository_folder,
            delete_file_repository_folder,
        )
        from apps.api.schemas import FileRepositoryFolderCreate

        file_repository = await self._create_file_repository(db_session)
        await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="releases/iosxe"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="cat9k.bin",
            folder_path="releases/iosxe",
        )

        with pytest.raises(HTTPException) as exc:
            await delete_file_repository_folder(
                file_repository_id=file_repository.id,
                path="releases/iosxe",
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "not empty" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_rename_folder_rejects_destination_filename_conflict(
        self, db_session, monkeypatch
    ):
        """rename_file_repository_folder returns 409 when subtree move would collide by filename."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import (
            create_file_repository_folder,
            rename_file_repository_folder,
        )
        from apps.api.schemas import FileRepositoryFolderCreate, FileRepositoryFolderRenameRequest

        file_repository = await self._create_file_repository(db_session)
        await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="source"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="same.bin",
            folder_path="source",
        )
        await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="same.bin",
            folder_path="dest",
        )

        with pytest.raises(HTTPException) as exc:
            await rename_file_repository_folder(
                file_repository_id=file_repository.id,
                request=FileRepositoryFolderRenameRequest(from_path="source", to_path="dest"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "conflict" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_move_file_success_and_conflict(self, db_session, monkeypatch):
        """move_file updates folder metadata and rejects destination filename conflict."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import create_file_repository_folder, move_file
        from apps.api.schemas import FileMoveRequest, FileRepositoryFolderCreate

        file_repository = await self._create_file_repository(db_session)
        await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="dest"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        await create_file_repository_folder(
            file_repository_id=file_repository.id,
            request=FileRepositoryFolderCreate(path="other"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        movable = await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="movable.bin",
            folder_path="other",
        )

        moved = await move_file(
            file_id=movable.id,
            request=FileMoveRequest(destination_folder_path="dest"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
        assert moved.folder_path == "dest"

        await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="conflict.bin",
            folder_path="dest",
        )
        conflict_source = await self._create_file(
            db_session,
            file_repository_id=file_repository.id,
            filename="conflict.bin",
            folder_path="other",
        )

        with pytest.raises(HTTPException) as exc:
            await move_file(
                file_id=conflict_source.id,
                request=FileMoveRequest(destination_folder_path="dest"),
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "already exists" in str(exc.value.detail).lower()


class TestObjectKeyBuilding:
    """Unit tests for object-key joining."""

    def test_build_object_key_joins_without_double_slash(self):
        from apps.api.routers.repositories import _build_object_key

        key = _build_object_key("files", "file", "ab" * 32, "image.bin")
        assert key == f"files/file/ab/{'ab' * 32}/image.bin"

    def test_build_object_key_tolerates_legacy_trailing_slash_prefix(self):
        from apps.api.routers.repositories import _build_object_key

        key = _build_object_key("standards/", "file", "cd" * 32, "golden.cfg")
        assert key == f"standards/file/cd/{'cd' * 32}/golden.cfg"
        assert "//" not in key

    def test_build_object_key_empty_prefix_writes_at_bucket_root(self):
        from apps.api.routers.repositories import _build_object_key

        key = _build_object_key("", "file", "ef" * 32, "root.bin")
        assert key == f"file/ef/{'ef' * 32}/root.bin"
        assert not key.startswith("/")


class TestFileRepositorySchemaValidation:
    """Validator behavior on the create/update request schemas."""

    def test_create_rejects_unknown_kind(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match="s3"):
            FileRepositoryCreate(
                name="Repo", kind="gcs", endpoint_url="http://objectstore:9000", bucket="bucket-x"
            )

    def test_create_rejects_bad_endpoint_scheme(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match="http"):
            FileRepositoryCreate(
                name="Repo", endpoint_url="ftp://objectstore:9000", bucket="bucket-x"
            )

    def test_create_rejects_bad_bucket_name(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match="[Bb]ucket"):
            FileRepositoryCreate(
                name="Repo", endpoint_url="http://objectstore:9000", bucket="Bad_Bucket"
            )

    def test_create_normalizes_prefix(self):
        from apps.api.schemas import FileRepositoryCreate

        data = FileRepositoryCreate(
            name="Repo",
            endpoint_url="http://objectstore:9000",
            bucket="bucket-x",
            prefix="standards/",
        )
        assert data.prefix == "standards"

    def test_create_rejects_parent_traversal_prefix(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match=r"\.\."):
            FileRepositoryCreate(
                name="Repo",
                endpoint_url="http://objectstore:9000",
                bucket="bucket-x",
                prefix="a/../b",
            )

    def test_update_has_no_default_flag(self):
        """The default flag is switched only via the set-default endpoint."""
        from apps.api.schemas import FileRepositoryUpdate

        assert "is_default" not in FileRepositoryUpdate.model_fields

    def test_normalize_object_prefix_collapses_slashes(self):
        from apps.api.schemas import normalize_object_prefix

        assert normalize_object_prefix(" /a//b/ ") == "a/b"
        assert normalize_object_prefix("") == ""

    @pytest.mark.parametrize("prefix", [".", "./files", "a/./b", "files/..", "../x", "nul\x00"])
    def test_normalize_object_prefix_refuses_what_the_key_builder_refuses(self, prefix):
        """A repository the API accepts must always be able to take an upload."""
        from apps.api.schemas import FileRepositoryCreate, normalize_object_prefix

        with pytest.raises(ValueError):
            normalize_object_prefix(prefix)
        with pytest.raises(ValueError):
            FileRepositoryCreate(name="Broken", bucket="hegemony", prefix=prefix)

    def test_normalize_object_prefix_keeps_dotted_names(self):
        from apps.api.schemas import normalize_object_prefix

        assert normalize_object_prefix("v1.2/.hidden/a..b") == "v1.2/.hidden/a..b"


class TestFileRepositoryCrudEndpoints:
    """Direct handler tests for create / update / set-default / delete."""

    @staticmethod
    def _patch_settings(monkeypatch, *, endpoint_url: str = "http://objectstore:9000") -> None:
        settings = MagicMock(
            s3_endpoint_url=endpoint_url,
            s3_bucket="hegemony",
            s3_prefix="files",
            default_org_slug=DEFAULT_ORG_SLUG,
        )
        monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)

    @staticmethod
    async def _seed_repository(
        db_session,
        *,
        name: str,
        is_default: bool = False,
        managed: bool = False,
        prefix: str = "files",
    ):
        from apps.api.models import FileRepository as FileRepositoryModel

        repo = FileRepositoryModel(
            id=uuid4(),
            name=name,
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix=prefix,
            is_default=is_default,
            managed=managed,
        )
        db_session.add(repo)
        await db_session.commit()
        await db_session.refresh(repo)
        return repo

    @pytest.mark.asyncio
    async def test_create_first_repository_becomes_default(self, db_session, monkeypatch):
        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)

        created = await create_file_repository(
            request=FileRepositoryCreate(
                name="Extra Repo",
                endpoint_url="http://objectstore:9000",
                bucket="hegemony",
                prefix="extra/",
            ),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

        assert created.is_default is True
        assert created.managed is False
        assert created.shared is False
        assert created.prefix == "extra"

        from sqlalchemy import select

        from apps.api.models import FileRepository as FileRepositoryModel

        row = (
            await db_session.execute(
                select(FileRepositoryModel).where(FileRepositoryModel.id == created.id)
            )
        ).scalar_one()
        assert row.org_id == DEFAULT_ORG_ID

    @pytest.mark.asyncio
    async def test_create_with_default_flag_clears_previous_default(self, db_session, monkeypatch):
        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)
        previous = await self._seed_repository(db_session, name="Old Default", is_default=True)

        created = await create_file_repository(
            request=FileRepositoryCreate(
                name="New Default",
                endpoint_url="http://objectstore:9000",
                bucket="hegemony",
                is_default=True,
            ),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

        assert created.is_default is True
        await db_session.refresh(previous)
        assert previous.is_default is False

    @pytest.mark.asyncio
    async def test_create_without_default_flag_preserves_existing_default(
        self, db_session, monkeypatch
    ):
        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)
        previous = await self._seed_repository(db_session, name="Existing Default", is_default=True)

        created = await create_file_repository(
            request=FileRepositoryCreate(
                name="Secondary", endpoint_url="http://objectstore:9000", bucket="hegemony"
            ),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

        assert created.is_default is False
        await db_session.refresh(previous)
        assert previous.is_default is True

    @pytest.mark.asyncio
    async def test_create_duplicate_name_conflicts(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)
        await self._seed_repository(db_session, name="Taken", is_default=True)

        with pytest.raises(HTTPException) as exc:
            await create_file_repository(
                request=FileRepositoryCreate(
                    name="Taken", endpoint_url="http://objectstore:9000", bucket="hegemony"
                ),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "already exists" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_create_default_race_reports_a_retryable_conflict(self, db_session, monkeypatch):
        """A create that loses the one-default-per-org race is not a name clash.

        Both constraints surface as IntegrityError; reporting the default-index
        violation as a duplicate name would send the caller hunting for a
        repository that does not exist instead of retrying.
        """
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError

        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)

        async def raise_default_conflict():
            raise IntegrityError(
                "INSERT INTO file_repositories ...",
                {},
                Exception('UNIQUE constraint failed: index "uq_file_repositories_org_default"'),
            )

        monkeypatch.setattr(db_session, "commit", raise_default_conflict)

        with pytest.raises(HTTPException) as exc:
            await create_file_repository(
                request=FileRepositoryCreate(
                    name="Contender",
                    endpoint_url="http://objectstore:9000",
                    bucket="hegemony",
                    is_default=True,
                ),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "retry" in str(exc.value.detail).lower()
        assert "already exists" not in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_create_rejects_foreign_endpoint(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch, endpoint_url="http://objectstore:9000")

        with pytest.raises(HTTPException) as exc:
            await create_file_repository(
                request=FileRepositoryCreate(
                    name="Elsewhere",
                    endpoint_url="https://s3.eu-west-1.amazonaws.com",
                    bucket="somewhere-else",
                ),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 422
        assert "platform S3 endpoint" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_update_repository_fields_and_duplicate_name(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        repo = await self._seed_repository(db_session, name="Editable", is_default=True)
        await self._seed_repository(db_session, name="Occupied")

        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(name="Renamed", prefix="fresh//path/"),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        assert updated.name == "Renamed"
        assert updated.prefix == "fresh/path"

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(name="Occupied"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_update_managed_repository_conflicts(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        repo = await self._seed_repository(
            db_session, name="Internal object storage", is_default=True, managed=True
        )

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(bucket="other-bucket"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "managed" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_update_unknown_repository_404(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=uuid4(),
                request=FileRepositoryUpdate(name="Ghost"),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_set_default_flips_and_is_idempotent(self, db_session, monkeypatch):
        from apps.api.routers.repositories import set_default_file_repository

        self._patch_settings(monkeypatch)
        managed_default = await self._seed_repository(
            db_session, name="Internal object storage", is_default=True, managed=True
        )
        candidate = await self._seed_repository(db_session, name="Candidate")

        flipped = await set_default_file_repository(
            file_repository_id=candidate.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        assert flipped.is_default is True
        await db_session.refresh(managed_default)
        assert managed_default.is_default is False

        again = await set_default_file_repository(
            file_repository_id=candidate.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        assert again.is_default is True

        # Managed rows may become the default again.
        back = await set_default_file_repository(
            file_repository_id=managed_default.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        assert back.is_default is True
        await db_session.refresh(candidate)
        assert candidate.is_default is False

    @pytest.mark.asyncio
    async def test_delete_repository_paths(self, db_session, monkeypatch):
        from fastapi import HTTPException
        from sqlalchemy import select

        from apps.api.models import (
            FileRepository as FileRepositoryModel,
            FileRepositoryFolder as FileRepositoryFolderModel,
        )
        from apps.api.routers.repositories import (
            create_file_repository_folder,
            delete_file_repository,
        )
        from apps.api.schemas import FileRepositoryFolderCreate

        self._patch_settings(monkeypatch)
        managed = await self._seed_repository(
            db_session, name="Internal object storage", is_default=True, managed=True
        )
        deletable = await self._seed_repository(db_session, name="Deletable")
        await create_file_repository_folder(
            file_repository_id=deletable.id,
            request=FileRepositoryFolderCreate(path="scratch"),
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        # Managed repository is refused.
        with pytest.raises(HTTPException) as exc:
            await delete_file_repository(
                file_repository_id=managed.id,
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "managed" in str(exc.value.detail).lower()

        # The current default is refused.
        default_repo = await self._seed_repository(db_session, name="Org Default")
        from apps.api.routers.repositories import set_default_file_repository

        await set_default_file_repository(
            file_repository_id=default_repo.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        with pytest.raises(HTTPException) as exc:
            await delete_file_repository(
                file_repository_id=default_repo.id,
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "default" in str(exc.value.detail).lower()

        # Non-default, unmanaged, folder-only repository deletes cleanly.
        await delete_file_repository(
            file_repository_id=deletable.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        remaining = (await db_session.execute(select(FileRepositoryModel))).scalars().all()
        assert {row.name for row in remaining} == {"Internal object storage", "Org Default"}
        folders = (
            (
                await db_session.execute(
                    select(FileRepositoryFolderModel).where(
                        FileRepositoryFolderModel.file_repository_id == deletable.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert folders == []

    @pytest.mark.asyncio
    async def test_delete_repository_with_active_files_conflicts(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.models import StoredFile as StoredFileModel
        from apps.api.routers.repositories import delete_file_repository

        self._patch_settings(monkeypatch)
        await self._seed_repository(db_session, name="Internal object storage", is_default=True)
        repo = await self._seed_repository(db_session, name="Holding Files")
        stored = StoredFileModel(
            id=uuid4(),
            file_repository_id=repo.id,
            type="file",
            filename="keep.bin",
            size_bytes=10,
            sha256="a" * 64,
            object_key="files/aa/keep.bin",
            source="upload",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add(stored)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_file_repository(
                file_repository_id=repo.id,
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "file(s)" in str(exc.value.detail)

        # Soft-deleted files no longer block deletion.
        stored.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        await db_session.commit()
        await delete_file_repository(
            file_repository_id=repo.id,
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        from sqlalchemy import select

        from apps.api.models import FileRepository as FileRepositoryModel

        remaining = (
            await db_session.execute(
                select(FileRepositoryModel).where(FileRepositoryModel.id == repo.id)
            )
        ).scalar_one_or_none()
        assert remaining is None

    @pytest.mark.asyncio
    async def test_set_default_concurrent_race_conflicts(self, db_session, monkeypatch):
        """The loser of a concurrent default flip gets a retryable 409."""
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError

        from apps.api.routers.repositories import set_default_file_repository

        self._patch_settings(monkeypatch)
        await self._seed_repository(db_session, name="Current Default", is_default=True)
        candidate = await self._seed_repository(db_session, name="Racer")

        async def failing_commit():
            raise IntegrityError("INSERT", {}, Exception("uq_file_repositories_org_default"))

        monkeypatch.setattr(db_session, "commit", failing_commit)

        with pytest.raises(HTTPException) as exc:
            await set_default_file_repository(
                file_repository_id=candidate.id,
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409
        assert "retry" in str(exc.value.detail).lower()


class TestFileRepositoryConnectionModes:
    """Endpoint policy, config persistence, and merged-PATCH revalidation."""

    _REFS = {
        "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_ACCESS') }}",
        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_SECRET') }}",
    }

    @staticmethod
    def _patch_settings(monkeypatch, *, endpoint_url: str = "http://objectstore:9000") -> None:
        settings = MagicMock(
            s3_endpoint_url=endpoint_url,
            s3_bucket="hegemony",
            s3_prefix="files",
            default_org_slug=DEFAULT_ORG_SLUG,
        )
        monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)

    @staticmethod
    def _patch_public_dns(monkeypatch) -> None:
        import socket

        monkeypatch.setattr(
            "socket.getaddrinfo",
            lambda *args, **kwargs: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ],
        )

    async def _create(self, db_session, **overrides):
        from typing import Any

        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        payload: dict[str, Any] = {
            "name": "External Artifacts",
            "endpoint_url": "https://s3.example.net",
            "bucket": "artifacts",
            "config": dict(self._REFS),
        }
        payload.update(overrides)
        return await create_file_repository(
            request=FileRepositoryCreate(**payload),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )

    @pytest.mark.asyncio
    async def test_per_repo_mode_accepts_foreign_endpoint(self, db_session, monkeypatch):
        self._patch_settings(monkeypatch)
        self._patch_public_dns(monkeypatch)

        created = await self._create(db_session)

        assert created.endpoint_url == "https://s3.example.net"
        assert created.access_key_id_ref_set is True
        assert created.secret_access_key_ref_set is True
        assert created.config["access_key_id_ref"] == self._REFS["access_key_id_ref"]
        assert created.last_connected_at is None

    @pytest.mark.asyncio
    async def test_per_repo_mode_private_endpoint_rejected_without_opt_in(
        self, db_session, monkeypatch
    ):
        import socket

        from fastapi import HTTPException

        self._patch_settings(monkeypatch)
        monkeypatch.setattr(
            "socket.getaddrinfo",
            lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
        )

        with pytest.raises(HTTPException) as exc:
            await self._create(db_session, endpoint_url="http://internal-objectstore:9000")
        assert exc.value.status_code == 400
        assert "private/internal" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_per_repo_mode_private_endpoint_allowed_with_opt_in(
        self, db_session, monkeypatch
    ):
        self._patch_settings(monkeypatch)

        created = await self._create(
            db_session,
            endpoint_url="http://10.0.0.5:9000",
            config={**self._REFS, "allow_insecure_url": True},
        )
        assert created.endpoint_url == "http://10.0.0.5:9000"
        assert created.config["allow_insecure_url"] is True

    @pytest.mark.asyncio
    async def test_platform_mode_foreign_endpoint_still_rejected(self, db_session, monkeypatch):
        """Without credential refs the platform-endpoint rule is unchanged."""
        from fastapi import HTTPException

        self._patch_settings(monkeypatch)

        with pytest.raises(HTTPException) as exc:
            await self._create(db_session, config={})
        assert exc.value.status_code == 422
        assert "platform S3 endpoint" in str(exc.value.detail)

    def test_plaintext_credentials_rejected_at_schema(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match="must be a secret reference"):
            FileRepositoryCreate(
                name="Leaky",
                endpoint_url="https://s3.example.net",
                bucket="artifacts",
                config={
                    "access_key_id_ref": "AKIAIOSFODNN7EXAMPLE",
                    "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/X') }}",
                },
            )

    def test_one_of_two_refs_rejected_at_schema(self):
        from pydantic import ValidationError

        from apps.api.schemas import FileRepositoryCreate

        with pytest.raises(ValidationError, match="set together"):
            FileRepositoryCreate(
                name="Half",
                endpoint_url="https://s3.example.net",
                bucket="artifacts",
                config={"access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/X') }}"},
            )

    @pytest.mark.asyncio
    async def test_patch_revalidates_merged_state(self, db_session, monkeypatch):
        """Dropping the opt-in or the refs re-imposes the stricter endpoint rules."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        repo = await self._create(
            db_session,
            endpoint_url="http://10.0.0.5:9000",
            config={**self._REFS, "allow_insecure_url": True},
        )

        # Turning the opt-in off must re-check the (private) stored endpoint.
        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(config=dict(self._REFS)),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 400
        assert "private/internal" in str(exc.value.detail)

        # Dropping the refs re-imposes the platform-endpoint rule.
        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(config={}),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 422
        assert "platform S3 endpoint" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_patch_invalid_config_rejected(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        self._patch_public_dns(monkeypatch)
        repo = await self._create(db_session)

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(config={"access_key_id_ref": "plaintext-key"}),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_patch_null_config_clears_to_platform_mode(self, db_session, monkeypatch):
        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        self._patch_public_dns(monkeypatch)
        repo = await self._create(db_session)

        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(endpoint_url="http://objectstore:9000", config=None),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        assert updated.config == {}
        assert updated.access_key_id_ref_set is False

    @pytest.mark.asyncio
    async def test_managed_patch_rejects_config(self, db_session, monkeypatch):
        from fastapi import HTTPException

        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        managed = FileRepositoryModel(
            id=uuid4(),
            name="Internal object storage",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=True,
            managed=True,
        )
        db_session.add(managed)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=managed.id,
                request=FileRepositoryUpdate(config=dict(self._REFS)),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 409


class TestS3ConnectionThreading:
    """S3Connection plumbing through the client helpers."""

    @staticmethod
    def _conn(**overrides):
        from typing import Any

        from apps.api.services.s3_client import S3Connection

        values: dict[str, Any] = {
            "endpoint_url": "https://s3.example.net",
            "region": "eu-central-1",
            "access_key_id": "CUSTOMAK",
            "secret_access_key": "CUSTOMSK",
            "external_url": None,
            "is_platform": False,
        }
        values.update(overrides)
        return S3Connection(**values)

    def test_get_s3_client_uses_connection_params(self):
        from apps.api.services.s3_client import get_s3_client

        with patch("apps.api.services.s3_client.boto3.client") as mock_client:
            get_s3_client(self._conn())

        kwargs = mock_client.call_args.kwargs
        assert kwargs["endpoint_url"] == "https://s3.example.net"
        assert kwargs["aws_access_key_id"] == "CUSTOMAK"
        assert kwargs["aws_secret_access_key"] == "CUSTOMSK"
        assert kwargs["region_name"] == "eu-central-1"

    def test_get_s3_client_defaults_to_platform_connection(self):
        from apps.api.services.s3_client import get_s3_client

        with (
            patch("apps.api.services.s3_client.get_settings") as mock_settings,
            patch("apps.api.services.s3_client.boto3.client") as mock_client,
        ):
            mock_settings.return_value = MagicMock(
                s3_endpoint_url="http://objectstore:9000",
                s3_region="us-east-1",
                s3_access_key_id="PLATAK",
                s3_secret_access_key="PLATSK",
                s3_external_url="",
            )
            get_s3_client()

        kwargs = mock_client.call_args.kwargs
        assert kwargs["endpoint_url"] == "http://objectstore:9000"
        assert kwargs["aws_access_key_id"] == "PLATAK"

    def test_connection_repr_redacts_credentials(self):
        conn = self._conn()
        assert "CUSTOMAK" not in repr(conn)
        assert "CUSTOMSK" not in repr(conn)
        assert "redacted" in repr(conn)

    @pytest.mark.parametrize(
        ("conn_kwargs", "expect_signing_endpoint"),
        [
            (
                {"is_platform": True, "external_url": "https://files.example.com"},
                "https://files.example.com",
            ),
            ({"is_platform": True, "external_url": None}, "http://backend:9000"),
            (
                {"is_platform": False, "external_url": "https://files.example.com"},
                "https://files.example.com",
            ),
            ({"is_platform": False, "external_url": None}, "http://backend:9000"),
        ],
    )
    def test_presign_signing_endpoint_matrix(self, conn_kwargs, expect_signing_endpoint):
        """external_url decides the signing endpoint regardless of mode; its
        absence signs with the connection's own (routers gate the platform case).

        Asserts the endpoint the client is built with rather than the returned
        string. SigV4 signs the Host header, so a presigned URL is only valid
        for the host it was signed against -- this used to substitute the
        external host into an already-signed URL, which the store rejects with
        SignatureDoesNotMatch. See tests/repository/test_presigned_url_signing.py
        for the end-to-end signature assertions.
        """
        from apps.api.services.s3_client import generate_presigned_get_url

        conn = self._conn(endpoint_url="http://backend:9000", **conn_kwargs)

        with (
            patch("apps.api.services.s3_client.get_settings") as mock_settings,
            patch("apps.api.services.s3_client.boto3.client") as mock_client,
        ):
            mock_settings.return_value = MagicMock(s3_presign_expiry_seconds=3600)
            generate_presigned_get_url("bucket", "key", use_external_url=True, conn=conn)

        assert mock_client.call_args.kwargs["endpoint_url"] == expect_signing_endpoint


class TestResolveRepositoryConnection:
    """Connection resolution: platform mode, per-repo refs, owning-org scope."""

    @staticmethod
    async def _seed_repo(db_session, *, org_id=None, config=None):
        from apps.api.models import FileRepository as FileRepositoryModel

        repo = FileRepositoryModel(
            id=uuid4(),
            name=f"Repo {uuid4().hex[:6]}",
            kind="s3",
            endpoint_url="https://s3.example.net",
            bucket="artifacts",
            prefix="files",
            config=config or {},
            is_default=False,
        )
        if org_id is not None:
            repo.org_id = org_id
        db_session.add(repo)
        await db_session.commit()
        await db_session.refresh(repo)
        return repo

    @pytest.mark.asyncio
    async def test_platform_mode_returns_platform_connection(self, db_session, monkeypatch):
        from apps.api.services.storage.connections import resolve_repository_connection

        settings = MagicMock(
            s3_endpoint_url="http://objectstore:9000",
            s3_region="us-east-1",
            s3_access_key_id="PLATAK",
            s3_secret_access_key="PLATSK",
            s3_external_url="",
        )
        monkeypatch.setattr("apps.api.services.s3_client.get_settings", lambda: settings)

        with org_context_vars(DEFAULT_ORG_ID):
            repo = await self._seed_repo(db_session, config={})
            conn = await resolve_repository_connection(db_session, repo)

        assert conn.is_platform is True
        assert conn.endpoint_url == "http://objectstore:9000"
        assert conn.access_key_id == "PLATAK"

    @pytest.mark.asyncio
    async def test_per_repo_env_refs_are_refused(self, db_session, monkeypatch):
        """Org-written credential refs cannot read the API's own environment."""
        from apps.api.services.storage.connections import (
            StorageConnectionError,
            resolve_repository_connection,
        )

        monkeypatch.setenv("EXT_S3_ACCESS", "RESOLVEDAK")
        monkeypatch.setenv("EXT_S3_SECRET", "RESOLVEDSK")

        with org_context_vars(DEFAULT_ORG_ID):
            repo = await self._seed_repo(
                db_session,
                config={
                    "access_key_id_ref": "{{ env('EXT_S3_ACCESS') }}",
                    "secret_access_key_ref": "{{ env('EXT_S3_SECRET') }}",
                },
            )
            with pytest.raises(StorageConnectionError) as exc:
                await resolve_repository_connection(db_session, repo)

        assert "RESOLVEDAK" not in str(exc.value)
        assert "RESOLVEDSK" not in str(exc.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answers", [True, False])
    async def test_credentials_are_read_off_the_event_loop(self, db_session, monkeypatch, answers):
        """A slow secret backend holds up neither other requests nor, for ever, this one."""
        from apps.api.services.storage import connections, s3

        released = threading.Event()

        def read(_ref: str) -> str:
            assert released.wait(5), "the event loop was blocked"
            return "VALUE"

        async def resolver(_db, _repo, **_):
            return MagicMock(resolve_string=read)

        monkeypatch.setattr(connections, "build_owning_org_resolver", resolver)
        with org_context_vars(DEFAULT_ORG_ID):
            repo = await self._seed_repo(
                db_session, config={"access_key_id_ref": "a", "secret_access_key_ref": "b"}
            )
            if answers:
                # Runs only while the read leaves the event loop free.
                asyncio.get_running_loop().call_later(0.05, released.set)
                conn = await connections.resolve_repository_connection(db_session, repo)
                assert (conn.access_key_id, conn.secret_access_key) == ("VALUE", "VALUE")
                return
            monkeypatch.setattr(s3, "CREDENTIAL_READ_TIMEOUT_SECONDS", 0.05)
            try:
                with pytest.raises(connections.StorageConnectionError, match="timed out") as exc:
                    await connections.resolve_repository_connection(db_session, repo)
            finally:
                released.set()
            assert exc.value.error_kind == "network"

    @pytest.mark.asyncio
    async def test_building_the_credential_backend_has_a_deadline(self, db_session, monkeypatch):
        """The backend's own credentials can come from another one that does not answer."""
        from apps.api.models import SecretBackend
        from apps.api.services import secret_clients
        from apps.api.services.storage import connections, s3

        released = threading.Event()
        monkeypatch.setattr(
            secret_clients, "_clients_from_rows", lambda *_: released.wait(5) and {}
        )
        monkeypatch.setattr(s3, "CREDENTIAL_READ_TIMEOUT_SECONDS", 0.05)
        ref = "{{ secret('vault://s3/key') }}"
        with org_context_vars(DEFAULT_ORG_ID):
            db_session.add(SecretBackend(tag="v", scheme="vault", name="v", type="vault"))
            repo = await self._seed_repo(
                db_session, config={"access_key_id_ref": ref, "secret_access_key_ref": ref}
            )
            try:
                with pytest.raises(connections.StorageConnectionError, match="timed out"):
                    await connections.resolve_repository_connection(db_session, repo)
            finally:
                released.set()

    @pytest.mark.asyncio
    async def test_resolution_error_is_tenant_safe(self, db_session, monkeypatch):
        """A failing ref yields the repo name + exception class, never the ref."""
        from apps.api.services.storage.connections import (
            StorageConnectionError,
            resolve_repository_connection,
        )

        monkeypatch.delenv("EXT_S3_MISSING", raising=False)

        with org_context_vars(DEFAULT_ORG_ID):
            repo = await self._seed_repo(
                db_session,
                config={
                    "access_key_id_ref": "{{ env('EXT_S3_MISSING') }}",
                    "secret_access_key_ref": "{{ env('EXT_S3_MISSING') }}",
                },
            )
            with pytest.raises(StorageConnectionError) as exc:
                await resolve_repository_connection(db_session, repo)

        message = str(exc.value)
        assert repo.name in message
        assert "ValueError" in message
        assert "EXT_S3_MISSING" not in message
        assert "env(" not in message

    @pytest.mark.asyncio
    async def test_secret_refs_confined_to_owning_org_namespace(self, db_session, monkeypatch):
        """secret() refs resolve in the OWNING org's namespace: its own path
        works, another org's path fails closed before any backend I/O."""
        from apps.api.models import Organization
        from apps.api.services.storage.connections import (
            StorageConnectionError,
            build_owning_org_resolver,
            resolve_repository_connection,
        )

        owning = Organization(
            id=uuid4(), name="Shared Co", slug="sharedco", is_active=True, is_shared=True
        )
        db_session.add(owning)
        await db_session.commit()

        class FakeBackend:
            def read(self, path):
                return {"access": "SHAREDAK", "secret": "SHAREDSK"}

        async def fake_backends(db, refs, **_):
            return {"vault": FakeBackend()}

        monkeypatch.setattr(
            "apps.api.services.storage.connections.get_backend_clients", fake_backends
        )
        settings = MagicMock(s3_region="us-east-1")
        monkeypatch.setattr("apps.api.services.storage.s3.get_settings", lambda: settings)

        with org_context_vars(owning.id):
            own_path_repo = await self._seed_repo(
                db_session,
                org_id=owning.id,
                config={
                    "access_key_id_ref": (
                        "{{ secret('vault://orgs/sharedco/secrets/objectstore/access') }}"
                    ),
                    "secret_access_key_ref": (
                        "{{ secret('vault://orgs/sharedco/secrets/objectstore/secret') }}"
                    ),
                },
            )
            conn = await resolve_repository_connection(db_session, own_path_repo)
            assert conn.access_key_id == "SHAREDAK"

            foreign_path_repo = await self._seed_repo(
                db_session,
                org_id=owning.id,
                config={
                    "access_key_id_ref": (
                        "{{ secret('vault://orgs/tenant-a/secrets/objectstore/access') }}"
                    ),
                    "secret_access_key_ref": (
                        "{{ secret('vault://orgs/tenant-a/secrets/objectstore/secret') }}"
                    ),
                },
            )
            with pytest.raises(StorageConnectionError):
                await resolve_repository_connection(db_session, foreign_path_repo)

            # The resolver's scope comes from the repository row, not the
            # request context: even resolved from a tenant context, the
            # owning org's slug governs.
            resolver = await build_owning_org_resolver(db_session, own_path_repo)
            assert (
                resolver.resolve_string(
                    "{{ secret('vault://orgs/sharedco/secrets/objectstore/access') }}"
                )
                == "SHAREDAK"
            )


class TestFileRepositoryTestConnectionEndpoint:
    """Always-200 envelope, error mapping, and the last_connected_at stamp."""

    @staticmethod
    async def _seed(db_session, **kwargs):
        from apps.api.models import FileRepository as FileRepositoryModel

        repo = FileRepositoryModel(
            id=uuid4(),
            name=kwargs.get("name", "Probe Target"),
            kind=kwargs.get("kind", "s3"),
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            config=kwargs.get("config", {}),
            is_default=False,
        )
        db_session.add(repo)
        await db_session.commit()
        await db_session.refresh(repo)
        return repo

    @pytest.mark.asyncio
    async def test_resolution_failure_returns_ok_false(self, db_session, monkeypatch):
        from apps.api.routers.repositories import test_file_repository_connection
        from apps.api.services.storage.connections import StorageConnectionError

        repo = await self._seed(db_session)

        async def failing_resolve(db, repository):
            raise StorageConnectionError(
                f"File repository '{repository.name}' connection failed (ValueError)"
            )

        monkeypatch.setattr(
            "apps.api.services.connection_checks.resolve_repository_connection", failing_resolve
        )

        result = await test_file_repository_connection(
            file_repository_id=repo.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.ok is False
        assert result.error_kind == "auth"
        assert result.bucket == "hegemony"
        assert "ValueError" in (result.message or "")

    @pytest.mark.asyncio
    async def test_success_stamps_last_connected_at(self, db_session, monkeypatch):
        from apps.api.routers.repositories import test_file_repository_connection
        from apps.api.services.storage.registry import StorageConnectionTestOutcome

        repo = await self._seed(db_session)
        assert repo.last_connected_at is None

        async def fake_resolve(db, repository):
            return object()

        async def fake_test(repository, conn):
            return StorageConnectionTestOutcome(ok=True, message="ok")

        stub_info = MagicMock(test_connection=fake_test)
        monkeypatch.setattr(
            "apps.api.services.connection_checks.resolve_repository_connection", fake_resolve
        )
        monkeypatch.setattr(
            "apps.api.services.connection_checks.get_storage_kind", lambda kind: stub_info
        )

        result = await test_file_repository_connection(
            file_repository_id=repo.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.ok is True
        await db_session.refresh(repo)
        assert repo.last_connected_at is not None

    @pytest.mark.asyncio
    async def test_missing_repository_404(self, db_session):
        from fastapi import HTTPException

        from apps.api.routers.repositories import test_file_repository_connection

        with pytest.raises(HTTPException) as exc:
            await test_file_repository_connection(
                file_repository_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_off_taxonomy_error_kind_degrades_to_unknown(self, db_session, monkeypatch):
        from apps.api.routers.repositories import test_file_repository_connection
        from apps.api.services.storage.registry import StorageConnectionTestOutcome

        repo = await self._seed(db_session)

        async def fake_resolve(db, repository):
            return object()

        async def fake_test(repository, conn):
            return StorageConnectionTestOutcome(
                ok=False, message="weird", error_kind="plugin-specific"
            )

        stub_info = MagicMock(test_connection=fake_test)
        monkeypatch.setattr(
            "apps.api.services.connection_checks.resolve_repository_connection", fake_resolve
        )
        monkeypatch.setattr(
            "apps.api.services.connection_checks.get_storage_kind", lambda kind: stub_info
        )

        result = await test_file_repository_connection(
            file_repository_id=repo.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.error_kind == "unknown"

    @pytest.mark.asyncio
    async def test_raising_kind_returns_unknown_envelope(self, db_session, monkeypatch):
        """A kind whose test_connection raises (contract violation) must not 500.

        The envelope carries the exception class name only — raising library
        exceptions may embed endpoint or credential material in their text.
        """
        from apps.api.routers.repositories import test_file_repository_connection

        repo = await self._seed(db_session)

        async def fake_resolve(db, repository):
            return object()

        async def raising_test(repository, conn):
            raise RuntimeError("secret-laden boto3 detail http://10.0.0.5:9000")

        stub_info = MagicMock(test_connection=raising_test)
        monkeypatch.setattr(
            "apps.api.services.connection_checks.resolve_repository_connection", fake_resolve
        )
        monkeypatch.setattr(
            "apps.api.services.connection_checks.get_storage_kind", lambda kind: stub_info
        )

        result = await test_file_repository_connection(
            file_repository_id=repo.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.ok is False
        assert result.error_kind == "unknown"
        assert result.bucket == "hegemony"
        assert result.message == "Connection test failed (RuntimeError)"
        assert "boto3" not in (result.message or "")
        await db_session.refresh(repo)
        assert repo.last_connected_at is None
        assert repo.last_test_ok is False
        assert repo.last_test_error == "Connection test failed (RuntimeError)"


class TestFileUsageGuard:
    """file_ids references in flow definitions block file deletion."""

    FILE_ID = None  # set per test via _seed_file

    @staticmethod
    async def _seed_file(db_session, *, org_id=DEFAULT_ORG_ID):
        from apps.api.models import (
            FileRepository as FileRepositoryModel,
            StoredFile as StoredFileModel,
        )

        repo = FileRepositoryModel(
            id=uuid4(),
            org_id=org_id,
            name=f"Repo {uuid4().hex[:6]}",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=False,
        )
        stored = StoredFileModel(
            id=uuid4(),
            org_id=org_id,
            file_repository_id=repo.id,
            type="file",
            filename="image.bin",
            size_bytes=4,
            sha256="a" * 64,
            object_key=f"files/file/aa/{uuid4().hex}/image.bin",
            source="upload",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add_all([repo, stored])
        await db_session.commit()
        return stored

    @staticmethod
    def _definition_with_file(file_id) -> dict:
        return {
            "steps": [
                {
                    "id": "stage",
                    "handler": "acme.image.stage",
                    "config": {"file_ids": [str(file_id)], "dest_fs": "flash:"},
                }
            ]
        }

    @staticmethod
    async def _seed_flow(
        db_session,
        *,
        org_id=DEFAULT_ORG_ID,
        name="Upgrade Flow",
        draft=None,
        committed=None,
        historical=None,
    ):
        from apps.api.models import FlowDefinition, FlowDefinitionVersion

        flow = FlowDefinition(
            id=uuid4(),
            org_id=org_id,
            name=name,
            definition_json=draft if draft is not None else {"steps": []},
            committed_version=2 if committed is not None else None,
        )
        db_session.add(flow)
        if committed is not None:
            db_session.add(
                FlowDefinitionVersion(
                    id=uuid4(), flow_id=flow.id, version=2, definition_json=committed
                )
            )
        if historical is not None:
            db_session.add(
                FlowDefinitionVersion(
                    id=uuid4(), flow_id=flow.id, version=1, definition_json=historical
                )
            )
        await db_session.commit()
        return flow

    @pytest.mark.asyncio
    async def test_draft_reference_blocks_delete_with_flow_name(self, db_session):
        from fastapi import HTTPException

        from apps.api.routers.repositories import delete_file

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)
            await self._seed_flow(
                db_session, name="Staging Flow", draft=self._definition_with_file(stored.id)
            )

            with pytest.raises(HTTPException) as exc:
                await delete_file(
                    file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
                )
        assert exc.value.status_code == 409
        assert "Staging Flow" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_like_hit_without_file_ids_reference_does_not_block(
        self, db_session, monkeypatch
    ):
        """The UUID appearing in prose (not a file_ids list) must not block."""
        from apps.api.routers.repositories import delete_file

        async def fake_resolve(db, repo):
            return None

        monkeypatch.setattr(
            "apps.api.routers.repositories.resolve_repository_connection", fake_resolve
        )
        monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: True)

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)
            await self._seed_flow(
                db_session,
                name="Chatty Flow",
                draft={"steps": [], "description": f"mentions {stored.id} in prose"},
            )

            result = await delete_file(
                file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert result["status"] == "deleted"

    @pytest.mark.asyncio
    async def test_committed_version_reference_blocks(self, db_session):
        from fastapi import HTTPException

        from apps.api.routers.repositories import delete_file

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)
            await self._seed_flow(
                db_session,
                name="Committed Flow",
                draft={"steps": []},
                committed=self._definition_with_file(stored.id),
            )

            with pytest.raises(HTTPException) as exc:
                await delete_file(
                    file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
                )
        assert exc.value.status_code == 409
        assert "Committed Flow" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_historical_version_reference_does_not_block(self, db_session, monkeypatch):
        from apps.api.routers.repositories import delete_file

        async def fake_resolve(db, repo):
            return None

        monkeypatch.setattr(
            "apps.api.routers.repositories.resolve_repository_connection", fake_resolve
        )
        monkeypatch.setattr("apps.api.routers.repositories.delete_object", lambda **kwargs: True)

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)
            await self._seed_flow(
                db_session,
                name="Historic Flow",
                draft={"steps": []},
                committed={"steps": []},
                historical=self._definition_with_file(stored.id),
            )

            result = await delete_file(
                file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert result["status"] == "deleted"

    @pytest.mark.asyncio
    async def test_foreign_org_reference_reported_as_count_only(self, db_session):
        from fastapi import HTTPException

        from apps.api.models import Organization
        from apps.api.routers.repositories import delete_file

        other_org = Organization(id=uuid4(), name="Tenant B", slug="tenant-b", is_active=True)
        db_session.add(other_org)
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)

        # Seed the foreign flow under ITS org context (auto-stamped org_id).
        with org_context_vars(other_org.id):
            await self._seed_flow(
                db_session,
                org_id=other_org.id,
                name="Secret Foreign Flow",
                draft=self._definition_with_file(stored.id),
            )

        with org_context_vars(DEFAULT_ORG_ID):
            with pytest.raises(HTTPException) as exc:
                await delete_file(
                    file_id=stored.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session
                )
        assert exc.value.status_code == 409
        detail = str(exc.value.detail)
        assert "1 flow(s) in other organizations" in detail
        assert "Secret Foreign Flow" not in detail

    @pytest.mark.asyncio
    async def test_usage_endpoint_reports_names_and_foreign_count(self, db_session):
        from apps.api.models import Organization
        from apps.api.routers.repositories import get_file_usage

        other_org = Organization(id=uuid4(), name="Tenant C", slug="tenant-c", is_active=True)
        db_session.add(other_org)
        await db_session.commit()

        with org_context_vars(DEFAULT_ORG_ID):
            stored = await self._seed_file(db_session)
            await self._seed_flow(
                db_session, name="Own Flow", draft=self._definition_with_file(stored.id)
            )
        with org_context_vars(other_org.id):
            await self._seed_flow(
                db_session,
                org_id=other_org.id,
                name="Foreign Flow",
                draft=self._definition_with_file(stored.id),
            )

        with org_context_vars(DEFAULT_ORG_ID):
            usage = await get_file_usage(file_id=stored.id, org=DEFAULT_ORG_CTX, db=db_session)
        assert usage.flows == ["Own Flow"]
        assert usage.foreign_flow_count == 1


class TestBootProbeAndManagedConfigReconcile:
    """Boot reconcile wipes injected config; the reachability probe stamps
    last_connected_at."""

    @staticmethod
    def _patch_settings(monkeypatch) -> None:
        settings = MagicMock(
            s3_endpoint_url="http://objectstore:9000",
            s3_bucket="hegemony",
            s3_prefix="files",
            default_org_slug=DEFAULT_ORG_SLUG,
        )
        monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)

    @pytest.mark.asyncio
    async def test_reconcile_wipes_injected_config(self, db_session, monkeypatch):
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import ensure_default_file_repository

        self._patch_settings(monkeypatch)

        with org_context_vars(DEFAULT_ORG_ID):
            managed = FileRepositoryModel(
                id=uuid4(),
                name="Internal object storage",
                kind="s3",
                endpoint_url="http://objectstore:9000",
                bucket="hegemony",
                prefix="files",
                config={
                    "access_key_id_ref": "{{ env('INJECTED') }}",
                    "secret_access_key_ref": "{{ env('INJECTED') }}",
                },
                is_default=True,
                managed=True,
            )
            db_session.add(managed)
            await db_session.commit()

            repo, created = await ensure_default_file_repository(db_session)

        assert created is False
        assert repo.id == managed.id
        assert repo.config == {}

    @pytest.mark.asyncio
    async def test_probe_success_stamps_last_connected_at(self, db_session, monkeypatch):
        from apps.api.routers.repositories import ensure_default_file_repository

        self._patch_settings(monkeypatch)

        async def _probe_ok(endpoint_url: str) -> bool:
            return True

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_ok)

        with org_context_vars(DEFAULT_ORG_ID):
            repo, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert repo.last_connected_at is not None

    @pytest.mark.asyncio
    async def test_probe_failure_leaves_stamp_unset(self, db_session, monkeypatch):
        from apps.api.routers.repositories import ensure_default_file_repository

        self._patch_settings(monkeypatch)

        async def _probe_down(endpoint_url: str) -> bool:
            return False

        monkeypatch.setattr("apps.api.routers.repositories._probe_s3_endpoint", _probe_down)

        with org_context_vars(DEFAULT_ORG_ID):
            repo, created = await ensure_default_file_repository(db_session)

        assert created is True
        assert repo.last_connected_at is None


class TestConfigNormalizationPersistence:
    """Write paths persist the NORMALIZED config, so pydantic coercions reach
    policy checks — a raw truthy string like "false" must never pass as the
    SSRF opt-in (review finding on the connections PR)."""

    _REFS = {
        "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_ACCESS') }}",
        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_SECRET') }}",
    }

    @staticmethod
    def _patch_settings(monkeypatch) -> None:
        settings = MagicMock(
            s3_endpoint_url="http://objectstore:9000",
            s3_bucket="hegemony",
            s3_prefix="files",
            default_org_slug=DEFAULT_ORG_SLUG,
        )
        monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)

    def test_create_schema_normalizes_config(self):
        from apps.api.schemas import FileRepositoryCreate

        created = FileRepositoryCreate(
            name="Coerced",
            endpoint_url="https://s3.example.net",
            bucket="artifacts",
            config={**self._REFS, "allow_insecure_url": "false", "external_url": None},
        )
        # "false" coerced to False and dropped as a default; None dropped.
        assert "allow_insecure_url" not in created.config
        assert "external_url" not in created.config
        assert created.config["access_key_id_ref"] == self._REFS["access_key_id_ref"]

    @pytest.mark.asyncio
    async def test_create_string_false_does_not_disable_ssrf_guard(self, db_session, monkeypatch):
        import socket

        from fastapi import HTTPException

        from apps.api.routers.repositories import create_file_repository
        from apps.api.schemas import FileRepositoryCreate

        self._patch_settings(monkeypatch)
        monkeypatch.setattr(
            "socket.getaddrinfo",
            lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
        )

        with pytest.raises(HTTPException) as exc:
            await create_file_repository(
                request=FileRepositoryCreate(
                    name="Sneaky",
                    endpoint_url="http://internal-objectstore:9000",
                    bucket="artifacts",
                    config={**self._REFS, "allow_insecure_url": "false"},
                ),
                org=DEFAULT_ORG_CTX,
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 400
        assert "private/internal" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_patch_persists_normalized_config(self, db_session, monkeypatch):
        from apps.api.models import FileRepository as FileRepositoryModel
        from apps.api.routers.repositories import update_file_repository
        from apps.api.schemas import FileRepositoryUpdate

        self._patch_settings(monkeypatch)
        repo = FileRepositoryModel(
            id=uuid4(),
            name="Normalize Me",
            kind="s3",
            endpoint_url="http://objectstore:9000",
            bucket="hegemony",
            prefix="files",
            is_default=True,
        )
        db_session.add(repo)
        await db_session.commit()

        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(
                config={"external_url": "https://files.example.com/", "allow_insecure_url": "false"}
            ),
            org=DEFAULT_ORG_CTX,
            principal=None,
            db=db_session,
        )
        # Trailing slash trimmed by the validator; coerced False dropped.
        assert updated.config == {"external_url": "https://files.example.com"}
        await db_session.refresh(repo)
        assert repo.config == {"external_url": "https://files.example.com"}


class TestSharedRedactionFailsClosed:
    """A shared row whose kind is no longer registered must redact the whole
    config — without the kind's sensitive-field declaration nothing can be
    proven safe to show tenants."""

    def test_unknown_kind_shared_row_redacts_everything(self, monkeypatch):
        from types import SimpleNamespace

        from apps.api.routers.repositories import _file_repository_response

        row = SimpleNamespace(
            id=uuid4(),
            name="Plugin Store",
            kind="azure-blob",
            endpoint_url="https://blob.example.net",
            bucket="artifacts",
            prefix="files",
            config={
                "connection_string_ref": "{{ secret('vault://orgs/shared/secrets/blob/conn') }}",
                "region": "westeurope",
            },
            is_default=False,
            managed=False,
            access_key_id_ref_set=False,
            secret_access_key_ref_set=False,
            last_connected_at=None,
            created_at=datetime.now(UTC),
            updated_at=None,
        )
        monkeypatch.setattr("apps.api.routers.repositories.is_shared_org_row", lambda record: True)

        from typing import Any, cast

        response = _file_repository_response(cast(Any, row))
        assert response.shared is True
        assert response.config == {}


class TestSharedNamespaceAdmissionForRepositoryRefs:
    """Per-repo credential refs reach the shared org's secret namespace only for
    the shared org's own repositories, or under the legacy ``always`` scope -
    otherwise a tenant could run the shared org's keys against any bucket."""

    SHARED_REF = "{{ secret('vault://orgs/sharedco/secrets/objectstore/access') }}"

    @staticmethod
    async def _seed_orgs(db_session):
        from apps.api.models import Organization

        shared = Organization(
            id=uuid4(), name="Shared Co", slug="sharedco", is_active=True, is_shared=True
        )
        tenant = Organization(id=uuid4(), name="Tenant A", slug="tenant-a", is_active=True)
        db_session.add_all([shared, tenant])
        await db_session.commit()
        return shared, tenant

    @staticmethod
    async def _seed_repo(db_session, org_id):
        from apps.api.models import FileRepository as FileRepositoryModel

        repo = FileRepositoryModel(
            id=uuid4(),
            org_id=org_id,
            name=f"Repo {uuid4().hex[:6]}",
            kind="s3",
            endpoint_url="https://s3.example.net",
            bucket="artifacts",
            prefix="files",
            config={
                "access_key_id_ref": TestSharedNamespaceAdmissionForRepositoryRefs.SHARED_REF,
                "secret_access_key_ref": (
                    "{{ secret('vault://orgs/sharedco/secrets/objectstore/secret') }}"
                ),
            },
            is_default=False,
        )
        db_session.add(repo)
        await db_session.commit()
        await db_session.refresh(repo)
        return repo

    @staticmethod
    def _install_fakes(monkeypatch, scope: str) -> None:
        class FakeBackend:
            def read(self, path):
                return {"access": "SHAREDAK", "secret": "SHAREDSK"}

        async def fake_backends(db, refs, **_):
            return {"vault": FakeBackend()}

        monkeypatch.setattr(
            "apps.api.services.storage.connections.get_backend_clients", fake_backends
        )
        monkeypatch.setattr(
            "apps.api.services.storage.connections.get_settings",
            lambda: MagicMock(shared_org_secret_scope=scope),
        )

    @pytest.mark.asyncio
    async def test_tenant_refs_into_shared_namespace_are_denied_by_default(
        self, db_session, monkeypatch
    ):
        from apps.api.services.storage.connections import build_owning_org_resolver

        shared, tenant = await self._seed_orgs(db_session)
        self._install_fakes(monkeypatch, "shared_resources")
        with org_context_vars(tenant.id):
            repo = await self._seed_repo(db_session, tenant.id)
            resolver = await build_owning_org_resolver(db_session, repo)
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_string(self.SHARED_REF)

    @pytest.mark.asyncio
    async def test_tenant_refs_outside_orgs_are_denied(self, db_session, monkeypatch):
        """Paths outside ``orgs/`` belong to the default organization.

        The shared organization's fallback does not open them either.
        """
        from apps.api.services.storage.connections import build_owning_org_resolver

        shared, tenant = await self._seed_orgs(db_session)
        self._install_fakes(monkeypatch, "always")
        unscoped = "{{ secret('vault://legacy/objectstore/access') }}"
        for org in (tenant, shared):
            with org_context_vars(org.id):
                repo = await self._seed_repo(db_session, org.id)
                resolver = await build_owning_org_resolver(db_session, repo)
            with pytest.raises(ValueError, match="only the default organization"):
                resolver.resolve_string(unscoped)

    @pytest.mark.asyncio
    async def test_default_org_repository_resolves_refs_outside_orgs(self, db_session, monkeypatch):
        from apps.api.models import Organization
        from apps.api.services.storage.connections import build_owning_org_resolver
        from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG

        if await db_session.get(Organization, DEFAULT_ORG_ID) is None:
            db_session.add(
                Organization(
                    id=DEFAULT_ORG_ID, name=DEFAULT_ORG_NAME, slug=DEFAULT_ORG_SLUG, is_active=True
                )
            )
            await db_session.commit()
        self._install_fakes(monkeypatch, "shared_resources")
        with org_context_vars(DEFAULT_ORG_ID):
            repo = await self._seed_repo(db_session, DEFAULT_ORG_ID)
            resolver = await build_owning_org_resolver(db_session, repo)
        assert resolver.resolve_string("{{ secret('vault://legacy/objectstore/access') }}") == (
            "SHAREDAK"
        )

    @pytest.mark.asyncio
    async def test_shared_org_repository_resolves_its_own_namespace(self, db_session, monkeypatch):
        from apps.api.services.storage.connections import build_owning_org_resolver

        shared, _tenant = await self._seed_orgs(db_session)
        self._install_fakes(monkeypatch, "shared_resources")
        with org_context_vars(shared.id):
            repo = await self._seed_repo(db_session, shared.id)
            resolver = await build_owning_org_resolver(db_session, repo)
        assert resolver.resolve_string(self.SHARED_REF) == "SHAREDAK"

    @pytest.mark.asyncio
    async def test_legacy_always_scope_admits_tenant_refs(self, db_session, monkeypatch):
        from apps.api.services.storage.connections import build_owning_org_resolver

        _shared, tenant = await self._seed_orgs(db_session)
        self._install_fakes(monkeypatch, "always")
        with org_context_vars(tenant.id):
            repo = await self._seed_repo(db_session, tenant.id)
            resolver = await build_owning_org_resolver(db_session, repo)
        assert resolver.resolve_string(self.SHARED_REF) == "SHAREDAK"


class TestFileImportSsrf:
    """The SSRF guard on file import, and the connection pin built on it.

    `validate_url_for_ssrf` resolves the hostname, but the HTTP client resolves
    it again when it opens the connection. A name whose DNS answer flips between
    the two passes the check and still lands on an internal address, so the
    import path pins the connection to an address the check accepted.
    """

    @staticmethod
    def _patch_dns(monkeypatch, *addresses: str) -> None:
        import socket

        monkeypatch.setattr(
            "socket.getaddrinfo",
            lambda *a, **kw: [
                (
                    socket.AF_INET6 if ":" in addr else socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (addr, 0),
                )
                for addr in addresses
            ],
        )

    def test_returns_the_addresses_it_validated(self, monkeypatch):
        from apps.api.routers.repositories import validate_url_for_ssrf

        self._patch_dns(monkeypatch, "93.184.216.34", "2606:2800:220:1::1")

        assert validate_url_for_ssrf("https://example.net/f.bin") == [
            "93.184.216.34",
            "2606:2800:220:1::1",
        ]

    @pytest.mark.parametrize(
        "address",
        [
            "100.64.1.1",  # RFC 6598 carrier-grade NAT
            "239.255.255.250",  # multicast
            "ff02::1",  # IPv6 link-local multicast
            "fec0::1",  # IPv6 site-local
        ],
    )
    def test_strict_rejects_ranges_the_default_allows(self, monkeypatch, address):
        """Import tightens the classifier; the endpoint checks keep today's rules.

        A cluster can legitimately sit behind carrier-grade NAT -- EKS hands out
        100.64/10 for pod secondary CIDRs -- so applying these globally would
        make an existing file repository fail to create, update or bundle-apply.
        """
        from fastapi import HTTPException

        from apps.api.routers.repositories import validate_url_for_ssrf

        self._patch_dns(monkeypatch, address)

        with pytest.raises(HTTPException) as exc:
            validate_url_for_ssrf("https://rebind.example/f.bin", strict=True)
        assert exc.value.status_code == 400

        # Same address, default (non-strict) call: still accepted.
        assert validate_url_for_ssrf("https://rebind.example/f.bin") == [address]

    @pytest.mark.parametrize(
        "address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "0.0.0.0", "::"]
    )
    def test_both_modes_reject_the_core_private_ranges(self, monkeypatch, address):
        from fastapi import HTTPException

        from apps.api.routers.repositories import validate_url_for_ssrf

        self._patch_dns(monkeypatch, address)

        for strict in (False, True):
            with pytest.raises(HTTPException) as exc:
                validate_url_for_ssrf("https://internal.example/f.bin", strict=strict)
            assert "private/internal" in str(exc.value.detail)

    def test_strict_rejects_embedded_credentials(self, monkeypatch):
        """Credentials in the URL would be replayed to every redirect target."""
        from fastapi import HTTPException

        from apps.api.routers.repositories import validate_url_for_ssrf

        self._patch_dns(monkeypatch, "93.184.216.34")

        with pytest.raises(HTTPException) as exc:
            validate_url_for_ssrf("https://user:pass@example.net/f.bin", strict=True)
        assert exc.value.status_code == 400
        assert "credentials" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_connection_is_pinned_to_the_validated_address(self):
        """The regression test for DNS rebinding.

        The request must go to the literal the check accepted, while the Host
        header still carries the original name so virtual hosting keeps working.
        """
        import httpx

        from apps.api.routers.repositories import _stream_from_validated_address

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"payload")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with _stream_from_validated_address(
                client, "https://example.net:8443/f.bin", ["93.184.216.34"]
            ) as response:
                assert response.status_code == 200

        assert len(seen) == 1
        assert seen[0].url.host == "93.184.216.34"
        assert seen[0].url.port == 8443
        assert seen[0].headers["Host"] == "example.net:8443"

    @pytest.mark.asyncio
    async def test_ipv6_literal_is_bracketed_in_the_pinned_url(self):
        import httpx

        from apps.api.routers.repositories import _stream_from_validated_address

        seen: list[httpx.Request] = []

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: (seen.append(r), httpx.Response(200, content=b""))[1]
            )
        ) as client:
            async with _stream_from_validated_address(
                client, "https://example.net/f.bin", ["2606:2800:220:1::1"]
            ):
                pass

        assert seen[0].url.host == "2606:2800:220:1::1"

    @pytest.mark.asyncio
    async def test_falls_through_to_the_next_validated_address(self):
        """A dual-stack name resolves AAAA-first, so pinning to only the first
        address would strand any host without global IPv6 egress."""
        import httpx

        from apps.api.routers.repositories import _stream_from_validated_address

        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url.host))
            if ":" in str(request.url.host):
                raise httpx.ConnectError("no route to host")
            return httpx.Response(200, content=b"payload")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with _stream_from_validated_address(
                client, "https://example.net/f.bin", ["2606:2800:220:1::1", "93.184.216.34"]
            ) as response:
                assert response.status_code == 200

        assert seen == ["2606:2800:220:1::1", "93.184.216.34"]

    @pytest.mark.asyncio
    async def test_raises_when_no_validated_address_connects(self):
        import httpx

        from apps.api.routers.repositories import _stream_from_validated_address

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(httpx.TransportError):
                async with _stream_from_validated_address(
                    client, "https://example.net/f.bin", ["93.184.216.34", "198.51.100.7"]
                ):
                    pass

    @pytest.mark.asyncio
    async def test_malformed_content_length_does_not_error(self):
        """A duplicated or junk header is not a usable size, and must not 500.

        httpx joins repeated headers ("123, 123"), which `int()` rejects. The
        streaming guard counts the bytes that actually arrive either way.
        """
        import httpx

        from apps.api.routers.repositories import _stream_from_validated_address

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, headers={"content-length": "123, 123"}, content=b"x")
            )
        ) as client:
            async with _stream_from_validated_address(
                client, "https://example.net/f.bin", ["93.184.216.34"]
            ) as response:
                declared = None
                try:
                    declared = int(response.headers.get("content-length"))
                except (TypeError, ValueError):
                    declared = None
                assert declared is None

    @pytest.mark.parametrize(
        ("location", "expected"),
        [
            ("/other.bin", "https://example.net/other.bin"),
            ("//elsewhere.test/f.bin", "https://elsewhere.test/f.bin"),
            ("next/f.bin", "https://example.net/dir/next/f.bin"),
            ("https://other.test/f.bin", "https://other.test/f.bin"),
        ],
    )
    def test_redirect_locations_resolve_against_the_current_url(self, location, expected):
        """urljoin resolves the forms the old startswith("/") case got wrong.

        A scheme-relative `//host/p` became a *path* on the current host, and a
        path-relative `next/f` was left unresolved and then rejected outright.
        Each result is still re-validated at the loop head before it is fetched.
        """
        from urllib.parse import urljoin

        assert urljoin("https://example.net/dir/f.bin", location) == expected

    def test_ssl_context_survives_trust_env_disabled(self, monkeypatch):
        """Disabling proxy discovery must not drop the operator's CA bundle."""
        import ssl

        from apps.api.routers.repositories import _import_ssl_context

        assert isinstance(_import_ssl_context(), ssl.SSLContext)
