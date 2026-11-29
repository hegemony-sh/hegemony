# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""File-repository adapter invariants for Configuration Exchange imports.

Bundles bypass the HTTP API, so the adapter itself must uphold the same
invariants the endpoints enforce: at most one default repository per org
(structural via the partial unique index), managed rows keep their
env-owned connection settings, and prefixes are normalized on write.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import FileRepository
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.file_repository import FileRepositoryAdapter
from apps.api.tenancy import DEFAULT_ORG_ID
from tests.tenancy_helpers import org_context_vars

# The endpoint of the object store this deployment used to point at. Its only
# requirement is that it differ from the current ``settings.s3_endpoint_url``:
# the "re-points a stale row" tests below assert that a reconcile rewrites the
# endpoint, and a fixture sitting on the default would satisfy that assertion
# without any rewrite having happened.
LEGACY_ENDPOINT_URL = "http://minio:9000"


def _repo_row(**overrides) -> FileRepository:
    defaults = dict(
        id=uuid4(),
        name=f"repo-{uuid4().hex[:8]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
        is_default=False,
        managed=False,
    )
    defaults.update(overrides)
    return FileRepository(**defaults)


async def _get_by_name(db, name: str) -> FileRepository:
    return (
        await db.execute(select(FileRepository).where(FileRepository.name == name))
    ).scalar_one()


@pytest.fixture(autouse=True)
def _as_platform_admin(monkeypatch):
    """Apply bundles as a platform admin unless a test says otherwise.

    These tests cover the adapter's own invariants with repositories outside
    any organization's namespace, which only a platform admin may place;
    the tenant rules are covered in ``test_file_repository_catalog.py``.
    """
    original = FileRepositoryAdapter.apply_upsert

    async def apply_upsert(self, *args, **kwargs):
        kwargs.setdefault("platform_admin", True)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(FileRepositoryAdapter, "apply_upsert", apply_upsert)


@pytest.mark.asyncio
async def test_importing_default_clears_previous_default(db_session) -> None:
    """A bundle marking a new repo default must demote the org's current one.

    Also pins the flush ordering: the clears reach the database before the
    new default row is inserted, so the partial unique index (active on
    SQLite via ``sqlite_where``) never sees two defaults.
    """
    previous = _repo_row(name="Prior Default", is_default=True)
    db_session.add(previous)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Golden Artifacts",
            payload={
                "name": "Golden Artifacts",
                "endpoint_url": "http://objectstore:9000",
                "bucket": "meridian-golden",
                "prefix": "standards",
                "is_default": True,
            },
        )
        await db_session.commit()

    created = await _get_by_name(db_session, "Golden Artifacts")
    assert created.is_default is True
    await db_session.refresh(previous)
    assert previous.is_default is False


@pytest.mark.asyncio
async def test_updating_existing_row_to_default_clears_other(db_session) -> None:
    current = _repo_row(name="Current Default", is_default=True)
    candidate = _repo_row(name="Candidate")
    db_session.add_all([current, candidate])
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Candidate",
            payload={"name": "Candidate", "is_default": True},
        )
        await db_session.commit()

    await db_session.refresh(candidate)
    await db_session.refresh(current)
    assert candidate.is_default is True
    assert current.is_default is False


@pytest.mark.asyncio
async def test_managed_row_connection_settings_are_not_overwritten(db_session) -> None:
    managed = _repo_row(
        name="Internal object storage",
        prefix="files",
        bucket="hegemony",
        is_default=True,
        managed=True,
    )
    db_session.add(managed)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Internal object storage",
            payload={
                "name": "Internal object storage",
                "endpoint_url": "http://rogue:9000",
                "bucket": "rogue-bucket",
                "prefix": "rogue",
                "is_default": False,
            },
        )
        await db_session.commit()

    await db_session.refresh(managed)
    assert managed.endpoint_url == "http://objectstore:9000"
    assert managed.bucket == "hegemony"
    assert managed.prefix == "files"
    # The default flag is still honored from bundles.
    assert managed.is_default is False


@pytest.mark.asyncio
async def test_prefix_is_normalized_on_import(db_session) -> None:
    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Trailing Slash",
            payload={
                "name": "Trailing Slash",
                "endpoint_url": "http://objectstore:9000",
                "bucket": "hegemony",
                "prefix": "standards/",
            },
        )
        await db_session.commit()

    created = await _get_by_name(db_session, "Trailing Slash")
    assert created.prefix == "standards"


@pytest.mark.asyncio
async def test_invalid_prefix_is_bundle_invalid(db_session) -> None:
    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await adapter.apply_upsert(
                db_session,
                natural_key="Traversal",
                payload={
                    "name": "Traversal",
                    "endpoint_url": "http://objectstore:9000",
                    "bucket": "hegemony",
                    "prefix": "a/../b",
                },
            )
    assert excinfo.value.code == "BUNDLE_INVALID"


@pytest.mark.asyncio
async def test_config_round_trips_through_export(db_session) -> None:
    refs = {
        "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_AK') }}",
        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_SK') }}",
        "region": "eu-central-1",
    }
    row = _repo_row(name="External", config=dict(refs))
    db_session.add(row)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        items = await adapter.export_items(db_session)

    payload = next(item.payload for item in items if item.natural_key == "External")
    assert payload["config"] == refs


@pytest.mark.asyncio
async def test_import_with_credential_refs_accepts_foreign_endpoint(
    db_session, monkeypatch
) -> None:
    import socket

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="External Store",
            payload={
                "name": "External Store",
                "endpoint_url": "https://s3.example.net",
                "bucket": "artifacts",
                "prefix": "golden",
                "config": {
                    "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_AK') }}",
                    "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_SK') }}",
                },
            },
        )
        await db_session.commit()

    created = await _get_by_name(db_session, "External Store")
    assert created.endpoint_url == "https://s3.example.net"
    assert (
        created.config["access_key_id_ref"]
        == "{{ secret('vault://orgs/default/secrets/s3/EXT_AK') }}"
    )


@pytest.mark.asyncio
async def test_foreign_endpoint_without_refs_is_bundle_invalid(db_session) -> None:
    """The adapter now enforces the API's endpoint-mode rule — a bundle can no
    longer point a platform-credential repository somewhere else verbatim."""
    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await adapter.apply_upsert(
                db_session,
                natural_key="Rogue",
                payload={
                    "name": "Rogue",
                    "endpoint_url": "http://rogue:9000",
                    "bucket": "elsewhere",
                },
            )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "platform S3 endpoint" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_plaintext_credentials_are_bundle_invalid(db_session) -> None:
    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await adapter.apply_upsert(
                db_session,
                natural_key="Leaky",
                payload={
                    "name": "Leaky",
                    "endpoint_url": "http://objectstore:9000",
                    "bucket": "hegemony",
                    "config": {
                        "access_key_id_ref": "AKIAIOSFODNN7EXAMPLE",
                        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/SK') }}",
                    },
                },
            )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "must be a secret reference" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_per_repo_refs_require_endpoint(db_session) -> None:
    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await adapter.apply_upsert(
                db_session,
                natural_key="No Endpoint",
                payload={
                    "name": "No Endpoint",
                    "bucket": "artifacts",
                    "config": {
                        "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/AK') }}",
                        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/SK') }}",
                    },
                },
            )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "endpoint_url is required" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_platform_mode_bundle_defaults_to_platform_endpoint(db_session) -> None:
    """Platform-mode bundles may omit the endpoint and stay portable."""
    from packages.core import get_settings

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Portable",
            payload={"name": "Portable", "bucket": "hegemony"},
        )
        await db_session.commit()

    created = await _get_by_name(db_session, "Portable")
    assert created.endpoint_url == get_settings().s3_endpoint_url


@pytest.mark.asyncio
async def test_platform_mode_update_with_omitted_endpoint_repairs_a_stale_row(db_session) -> None:
    """Re-importing a portable bundle re-points a row left behind by a previous store."""
    from packages.core import get_settings

    # Deliberately the endpoint of the store this deployment used to point at, and
    # deliberately NOT settings.s3_endpoint_url: if the fixture starts on the default,
    # the assertion below holds without anything having been re-pointed.
    stale = _repo_row(name="Golden Artifacts", endpoint_url=LEGACY_ENDPOINT_URL, bucket="golden")
    assert stale.endpoint_url != get_settings().s3_endpoint_url
    db_session.add(stale)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Golden Artifacts",
            payload={"name": "Golden Artifacts", "bucket": "golden"},
        )
        await db_session.commit()

    await db_session.refresh(stale)
    assert stale.endpoint_url == get_settings().s3_endpoint_url
    assert stale.bucket == "golden"


@pytest.mark.asyncio
async def test_custom_credential_update_with_omitted_endpoint_keeps_its_own(
    db_session, monkeypatch
) -> None:
    """A repository with its own credentials is not dragged onto the platform endpoint."""
    import socket

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    own = _repo_row(
        name="Vendor Mirror",
        endpoint_url="https://s3.vendor.example.com",
        bucket="mirror",
        config={
            "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/VENDOR_AK') }}",
            "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/VENDOR_SK') }}",
        },
    )
    db_session.add(own)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Vendor Mirror",
            payload={"name": "Vendor Mirror", "bucket": "mirror-v2"},
        )
        await db_session.commit()

    await db_session.refresh(own)
    assert own.endpoint_url == "https://s3.vendor.example.com"
    assert own.bucket == "mirror-v2"


@pytest.mark.asyncio
async def test_platform_mode_update_with_explicit_foreign_endpoint_is_refused(db_session) -> None:
    """The omitted-endpoint default never weakens the endpoint-mode rule."""
    row = _repo_row(name="Strict")
    db_session.add(row)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError):
            await adapter.apply_upsert(
                db_session,
                natural_key="Strict",
                payload={"name": "Strict", "endpoint_url": "http://elsewhere:9000"},
            )


@pytest.mark.asyncio
async def test_managed_row_ignores_bundle_config(db_session, caplog) -> None:
    import logging

    managed = _repo_row(name="Internal object storage", is_default=True, managed=True)
    db_session.add(managed)
    await db_session.commit()

    adapter = FileRepositoryAdapter()
    caplog.set_level(
        logging.INFO, logger="apps.api.services.sync.serialization.adapters.file_repository"
    )
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Internal object storage",
            payload={
                "name": "Internal object storage",
                "config": {
                    "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/INJECTED_AK') }}",
                    "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/INJECTED_SK') }}",
                },
            },
        )
        await db_session.commit()

    await db_session.refresh(managed)
    assert managed.config == {}
    assert any("Ignoring managed file repository" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_import_persists_normalized_config(db_session, monkeypatch) -> None:
    """Bundles persist the coerced config: a string "false" opt-in must not
    survive as a truthy value (it would silently disable the SSRF guard)."""
    import socket

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
    )

    adapter = FileRepositoryAdapter()
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await adapter.apply_upsert(
                db_session,
                natural_key="Coerced Store",
                payload={
                    "name": "Coerced Store",
                    "endpoint_url": "http://internal-objectstore:9000",
                    "bucket": "artifacts",
                    "config": {
                        "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/AK') }}",
                        "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/SK') }}",
                        # Truthy string that pydantic coerces to False — the
                        # SSRF guard must still apply.
                        "allow_insecure_url": "false",
                    },
                },
            )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "private/internal" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_bundle_files_upsert_catalog_rows_idempotently(db_session, monkeypatch) -> None:
    """Metadata-only ``files`` entries seed StoredFile rows for objects placed
    in the bucket out of band; re-imports update in place (keyed on the
    object_key uniqueness) and restore soft-deleted rows."""
    from apps.api.models import StoredFile
    from apps.api.services.sync.serialization.adapters import file_repository as adapter_module

    # The object store answers with the size the bundle gives; the last
    # import below must not ask it at all.
    asked: list[list[str]] = []
    sizes = {"standards/file/ab/baseline-config.txt": 512}

    async def _stat(_db, _repo, keys):
        asked.append(list(keys))
        return {key: sizes.get(key) for key in keys}

    monkeypatch.setattr(adapter_module, "_object_sizes", _stat)
    adapter = FileRepositoryAdapter()
    entry = {
        "filename": "baseline-config.txt",
        "object_key": "standards/file/ab/baseline-config.txt",
        "sha256": "ab" * 32,
        "size_bytes": 512,
        "folder_path": "golden",
    }
    payload = {
        "name": "Golden Artifacts",
        "endpoint_url": "http://objectstore:9000",
        "bucket": "meridian-golden",
        "prefix": "standards",
        "files": [entry],
    }
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session, natural_key="Golden Artifacts", payload=payload, platform_admin=True
        )
        await db_session.commit()

    repo = await _get_by_name(db_session, "Golden Artifacts")
    stored = (
        await db_session.execute(select(StoredFile).where(StoredFile.file_repository_id == repo.id))
    ).scalar_one()
    assert stored.filename == "baseline-config.txt"
    assert stored.source == "bundle"
    assert (stored.folder_path, stored.tags, stored.attributes) == ("golden", {}, {})

    # Re-import with a changed size: same row updated, no duplicate; a
    # soft-deleted row is restored.
    from datetime import UTC, datetime

    stored.deleted_at = datetime.now(UTC)
    await db_session.commit()
    sizes["standards/file/ab/baseline-config.txt"] = 1024

    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Golden Artifacts",
            payload={**payload, "files": [{**entry, "size_bytes": 1024}]},
            platform_admin=True,
        )
        await db_session.commit()

    rows = (
        (
            await db_session.execute(
                select(StoredFile).where(StoredFile.file_repository_id == repo.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].size_bytes == 1024
    assert rows[0].deleted_at is None

    # files entries re-apply on every import; a row already matching the
    # bundle must not be rewritten, and the store is not asked about it.
    # (Refresh first so both stamps are SQLite round-trip naive datetimes.)
    await db_session.refresh(rows[0])
    stamp_before = rows[0].updated_at
    asked.clear()
    with org_context_vars(DEFAULT_ORG_ID):
        await adapter.apply_upsert(
            db_session,
            natural_key="Golden Artifacts",
            payload={**payload, "files": [{**entry, "size_bytes": 1024}]},
            platform_admin=True,
        )
        assert not any(isinstance(obj, StoredFile) for obj in db_session.dirty)
        await db_session.commit()

    await db_session.refresh(rows[0])
    assert rows[0].updated_at == stamp_before
    assert asked == []
