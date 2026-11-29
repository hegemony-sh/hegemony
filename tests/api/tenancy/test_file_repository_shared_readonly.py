# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared-org file repositories are readable but strictly read-only for tenants.

The shared read-through widens list/get queries to "own org OR shared org",
so a tenant sees the shared org's repositories (flagged ``shared``) and can
browse their folders and files. Every mutation — repository metadata,
default flag, deletion, folder changes, uploads, imports, file moves and
deletes — must 404 on shared-org rows via strict own-org filters.
"""

import io
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, UploadFile
from sqlalchemy import select

from apps.api.models import (
    FileRepository as FileRepositoryModel,
    Organization,
    StoredFile as StoredFileModel,
)
from apps.api.routers.repositories import (
    create_file_repository_folder,
    delete_file,
    delete_file_repository,
    delete_file_repository_folder,
    get_file_repository,
    import_file,
    list_file_repositories,
    list_file_repository_folders,
    move_file,
    rename_file_repository_folder,
    set_default_file_repository,
    update_file_repository,
    upload_file,
)
from apps.api.schemas import (
    FileImportRequest,
    FileMoveRequest,
    FileRepositoryFolderCreate,
    FileRepositoryFolderRenameRequest,
    FileRepositoryUpdate,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars, org_ctx

pytest_plugins = ["tests.conftest_db"]


@pytest_asyncio.fixture
async def shared_org(db_session):
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Standards", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


def _repo(org_id, *, name: str, prefix: str, is_default: bool = False) -> FileRepositoryModel:
    return FileRepositoryModel(
        id=uuid4(),
        org_id=org_id,
        name=name,
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix=prefix,
        is_default=is_default,
    )


@pytest_asyncio.fixture
async def repos(db_session, default_org, shared_org):
    """Own default repo + shared org's default repo + shared extra repo."""
    own = _repo(default_org.id, name="Internal object storage", prefix="files", is_default=True)
    shared_internal = _repo(
        shared_org.id, name="Internal object storage", prefix="files/orgs/shared", is_default=True
    )
    shared_extra = _repo(shared_org.id, name="Golden Artifacts", prefix="standards")
    db_session.add_all([own, shared_internal, shared_extra])
    await db_session.commit()
    return own, shared_internal, shared_extra


class TestSharedReadSurface:
    @pytest.mark.asyncio
    async def test_list_flags_shared_and_orders_own_first(
        self, db_session, default_org, shared_org, repos
    ):
        own, shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            result = await list_file_repositories(org=DEFAULT_ORG_CTX, db=db_session)

        # Own org leads (its default first); shared rows follow, each group
        # ordered default-first then by name.
        assert [item.id for item in result] == [own.id, shared_internal.id, shared_extra.id]
        assert [item.shared for item in result] == [False, True, True]
        # Both per-org defaults are reported truthfully; the org indicator
        # disambiguates them for the UI.
        assert result[0].is_default is True
        by_id = {item.id: item for item in result}
        assert by_id[shared_internal.id].is_default is True

    @pytest.mark.asyncio
    async def test_list_without_fallback_stays_single_org(self, db_session, default_org, repos):
        with org_context_vars(default_org.id):
            result = await list_file_repositories(org=DEFAULT_ORG_CTX, db=db_session)
        assert [item.name for item in result] == ["Internal object storage"]
        assert result[0].shared is False

    @pytest.mark.asyncio
    async def test_get_shared_repository_readable(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            result = await get_file_repository(
                file_repository_id=shared_extra.id, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert result.shared is True
        assert result.name == "Golden Artifacts"

    @pytest.mark.asyncio
    async def test_shared_repository_folders_listable(
        self, db_session, default_org, shared_org, repos
    ):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(shared_org.id):
            # Created by the shared org itself (its own row, ordinary write).
            await create_file_repository_folder(
                file_repository_id=shared_extra.id,
                request=FileRepositoryFolderCreate(path="approved"),
                org=org_ctx(shared_org),
                db=db_session,
            )
        with org_context_vars(default_org.id, shared_org.id):
            folders = await list_file_repository_folders(
                file_repository_id=shared_extra.id, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert [folder.path for folder in folders] == ["approved"]


class TestSharedRepositoryMutationsAre404:
    @pytest.mark.asyncio
    async def test_update_shared_repository(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await update_file_repository(
                    file_repository_id=shared_extra.id,
                    request=FileRepositoryUpdate(name="Hijacked"),
                    org=DEFAULT_ORG_CTX,
                    principal=None,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_set_default_on_shared_repository(
        self, db_session, default_org, shared_org, repos
    ):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await set_default_file_repository(
                    file_repository_id=shared_extra.id,
                    org=DEFAULT_ORG_CTX,
                    principal=None,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_shared_repository(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await delete_file_repository(
                    file_repository_id=shared_extra.id,
                    org=DEFAULT_ORG_CTX,
                    principal=None,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_folder_mutations_on_shared_repository(
        self, db_session, default_org, shared_org, repos
    ):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as create_exc:
                await create_file_repository_folder(
                    file_repository_id=shared_extra.id,
                    request=FileRepositoryFolderCreate(path="intruder"),
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
            with pytest.raises(HTTPException) as rename_exc:
                await rename_file_repository_folder(
                    file_repository_id=shared_extra.id,
                    request=FileRepositoryFolderRenameRequest(from_path="a", to_path="b"),
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
            with pytest.raises(HTTPException) as delete_exc:
                await delete_file_repository_folder(
                    file_repository_id=shared_extra.id,
                    org=DEFAULT_ORG_CTX,
                    path="approved",
                    db=db_session,
                )
        assert create_exc.value.status_code == 404
        assert rename_exc.value.status_code == 404
        assert delete_exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_upload_into_shared_repository(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await upload_file(
                    file_repository_id=shared_extra.id,
                    principal=None,
                    org=DEFAULT_ORG_CTX,
                    file=UploadFile(file=io.BytesIO(b"payload"), filename="evil.bin"),
                    file_type="file",
                    expected_sha256=None,
                    tags=None,
                    attributes=None,
                    folder_path=None,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_import_into_shared_repository(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await import_file(
                    file_repository_id=shared_extra.id,
                    request=FileImportRequest(url="https://example.com/f.bin"),
                    principal=None,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_move_and_delete_shared_file(self, db_session, default_org, shared_org, repos):
        _own, _shared_internal, shared_extra = repos
        shared_file = StoredFileModel(
            id=uuid4(),
            org_id=shared_org.id,
            file_repository_id=shared_extra.id,
            type="file",
            filename="golden.cfg",
            size_bytes=64,
            sha256="a" * 64,
            object_key="standards/file/aa/golden.cfg",
            source="upload",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add(shared_file)
        await db_session.commit()

        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as move_exc:
                await move_file(
                    file_id=shared_file.id,
                    request=FileMoveRequest(destination_folder_path="stolen"),
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
            with pytest.raises(HTTPException) as delete_exc:
                await delete_file(
                    file_id=shared_file.id,
                    principal=None,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert move_exc.value.status_code == 404
        assert delete_exc.value.status_code == 404


class TestOwnRepositoryWritesStillWork:
    @pytest.mark.asyncio
    async def test_upload_to_own_repository_succeeds_without_double_slash(
        self, db_session, default_org, shared_org, monkeypatch
    ):
        """Uploads to the caller's own repo work under the read-through, and
        a legacy trailing-slash prefix no longer yields ``//`` in object keys."""
        # is_default deliberately False: the upload path does not depend on
        # the flag, and a second own-org default would trip the partial
        # unique index if the `repos` fixture is ever added here.
        legacy = _repo(default_org.id, name="Legacy Prefix", prefix="standards/")
        db_session.add(legacy)
        await db_session.commit()

        captured: dict[str, str] = {}

        def _fake_put(*, bucket, key, **kwargs):
            captured["bucket"] = bucket
            captured["key"] = key

        async def _fake_resolve(db, repo):
            return None  # platform creds are not configured in the test env

        monkeypatch.setattr("apps.api.routers.repositories.put_object_stream", _fake_put)
        monkeypatch.setattr(
            "apps.api.routers.repositories.resolve_repository_connection", _fake_resolve
        )

        with org_context_vars(default_org.id, shared_org.id):
            stored = await upload_file(
                file_repository_id=legacy.id,
                principal=None,
                org=DEFAULT_ORG_CTX,
                file=UploadFile(file=io.BytesIO(b"content"), filename="asset.bin"),
                file_type="file",
                expected_sha256=None,
                tags=None,
                attributes=None,
                folder_path=None,
                db=db_session,
            )

        assert stored.filename == "asset.bin"
        assert captured["key"].startswith("standards/file/")
        assert "//" not in captured["key"]
        assert stored.object_key == captured["key"]


class TestObjectKeyTraversalIsRefused:
    """A client-chosen filename can never move an object out of its repository prefix.

    The bundled store resolves keys as POSIX paths and collapses ``..``, so
    ``<prefix>/file/<sha>/..`` would overwrite ``<prefix>/file/<sha>`` and a
    deeper chain would reach another tenant's ``orgs/<slug>`` subtree. Both
    entry points must refuse before anything touches the store.
    """

    @pytest.mark.parametrize(
        "filename", ["..", ".", "../../../orgs/victim/file/x", "a/b.bin", "a\\b.bin"]
    )
    @pytest.mark.asyncio
    async def test_upload_refuses_escaping_filenames(
        self, db_session, default_org, shared_org, monkeypatch, filename
    ):
        repo = _repo(default_org.id, name=f"Own {uuid4().hex[:6]}", prefix="files/orgs/acme")
        db_session.add(repo)
        await db_session.commit()

        put_calls: list[dict] = []
        monkeypatch.setattr(
            "apps.api.routers.repositories.put_object_stream",
            lambda **kwargs: put_calls.append(kwargs),
        )

        async def _fake_resolve(db, repo):
            return None

        monkeypatch.setattr(
            "apps.api.routers.repositories.resolve_repository_connection", _fake_resolve
        )

        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await upload_file(
                    file_repository_id=repo.id,
                    principal=None,
                    org=DEFAULT_ORG_CTX,
                    file=UploadFile(file=io.BytesIO(b"payload"), filename=filename),
                    file_type="file",
                    expected_sha256=None,
                    tags=None,
                    attributes=None,
                    folder_path=None,
                    db=db_session,
                )

        assert exc.value.status_code == 400
        assert put_calls == []
        stored = (
            (
                await db_session.execute(
                    select(StoredFileModel).where(StoredFileModel.file_repository_id == repo.id)
                )
            )
            .scalars()
            .all()
        )
        assert stored == []

    @pytest.mark.parametrize(
        ("url", "override"),
        [
            ("https://example.com/firmware/..", None),
            ("https://example.com/firmware/image.bin", ".."),
            ("https://example.com/firmware/image.bin", "../../etc/passwd"),
        ],
    )
    @pytest.mark.asyncio
    async def test_import_refuses_escaping_filenames_before_downloading(
        self, db_session, default_org, shared_org, monkeypatch, url, override
    ):
        repo = _repo(default_org.id, name=f"Own {uuid4().hex[:6]}", prefix="files/orgs/acme")
        db_session.add(repo)
        await db_session.commit()

        # The SSRF check would resolve the hostname; the filename is refused
        # before any request is made, so pin the resolver and forbid the client.
        monkeypatch.setattr(
            "apps.api.routers.repositories.validate_url_for_ssrf",
            lambda url, strict=True: ["93.184.216.34"],
        )

        def _no_network(*args, **kwargs):
            raise AssertionError("import must not open a connection for a refused filename")

        monkeypatch.setattr("apps.api.routers.repositories.httpx.AsyncClient", _no_network)

        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await import_file(
                    file_repository_id=repo.id,
                    request=FileImportRequest(url=url, filename=override),
                    principal=None,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert exc.value.status_code == 400


class TestSharedCredentialConfidentiality:
    """Shared rows never reveal the owning org's secret layout to tenants."""

    _CONFIG = {
        "access_key_id_ref": "{{ secret('vault://orgs/shared/secrets/objectstore/access') }}",
        "secret_access_key_ref": "{{ secret('vault://orgs/shared/secrets/objectstore/secret') }}",
        "region": "eu-central-1",
        "external_url": "https://files.example.com",
    }

    @pytest_asyncio.fixture
    async def shared_credentialed_repo(self, db_session, default_org, shared_org):
        repo = _repo(shared_org.id, name="Golden External", prefix="standards")
        repo.config = dict(self._CONFIG)
        db_session.add(repo)
        await db_session.commit()
        await db_session.refresh(repo)
        return repo

    @pytest.mark.asyncio
    async def test_shared_response_redacts_credential_refs(
        self, db_session, default_org, shared_org, shared_credentialed_repo
    ):
        """Tenants see connection facts and the *_set booleans, not the refs
        (refs reveal the owning org's secret paths)."""
        with org_context_vars(default_org.id, shared_org.id):
            item = await get_file_repository(
                file_repository_id=shared_credentialed_repo.id,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

        assert item.shared is True
        assert item.access_key_id_ref_set is True
        assert item.secret_access_key_ref_set is True
        assert "access_key_id_ref" not in item.config
        assert "secret_access_key_ref" not in item.config
        # Non-sensitive connection facts stay visible.
        assert item.config["region"] == "eu-central-1"
        assert item.config["external_url"] == "https://files.example.com"

    @pytest.mark.asyncio
    async def test_own_org_response_keeps_credential_refs(
        self, db_session, default_org, shared_org, shared_credentialed_repo
    ):
        """The owning org still sees its own refs (needed for editing)."""
        with org_context_vars(shared_org.id):
            item = await get_file_repository(
                file_repository_id=shared_credentialed_repo.id,
                org=org_ctx(shared_org),
                db=db_session,
            )

        assert item.shared is False
        assert item.config["access_key_id_ref"] == self._CONFIG["access_key_id_ref"]

    @pytest.mark.asyncio
    async def test_shared_test_connection_404(
        self, db_session, default_org, shared_org, shared_credentialed_repo
    ):
        """Tenants cannot probe the owning org's credentials."""
        from apps.api.routers.repositories import test_file_repository_connection

        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as exc:
                await test_file_repository_connection(
                    file_repository_id=shared_credentialed_repo.id,
                    org=DEFAULT_ORG_CTX,
                    db=db_session,
                )
        assert exc.value.status_code == 404
