# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The file catalog in Configuration Exchange: export, claim checks, folders, drift.

An export with ``include_file_catalog`` lists each repository's stored files
and folders. An import claims a listed object only when its key lies under the
repository's prefix (and, for a caller who is not a platform admin, in the
organization's own part of the platform bucket) and the object store holds it
at the listed size. Nothing in the catalog is ever removed by an import.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import FileRepository, FileRepositoryFolder, Organization, StoredFile
from apps.api.schemas_config_exchange import ImportRequest
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters import file_repository as adapter_module
from apps.api.services.sync.serialization.adapters.file_repository import FileRepositoryAdapter
from apps.api.services.sync.serialization.layouts.single_yaml import (
    export_single_yaml,
    import_single_yaml,
)
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_SLUG
from packages.core import get_settings
from tests.tenancy_helpers import org_context_vars

SHA = "ab" * 32


def _entry(key: str, *, size: int = 512, **extra) -> dict:
    return {
        "filename": key.rsplit("/", 1)[-1],
        "object_key": key,
        "sha256": SHA,
        "size_bytes": size,
        **extra,
    }


@pytest.fixture
def store(monkeypatch) -> dict[str, int]:
    """Objects the fake object store holds, by key, with their sizes."""
    objects: dict[str, int] = {}

    async def _stat(_db, _repo, keys):
        return {key: objects.get(key) for key in keys}

    monkeypatch.setattr(adapter_module, "_object_sizes", _stat)
    return objects


async def _ensure_org(db, org_id, slug: str) -> None:
    if await db.get(Organization, org_id) is None:
        db.add(Organization(id=org_id, slug=slug, name=slug.title(), is_active=True))
        await db.flush()


async def _files(db, repo_name: str) -> list[StoredFile]:
    repo_id = await db.scalar(select(FileRepository.id).where(FileRepository.name == repo_name))
    return list(
        (
            await db.execute(
                select(StoredFile)
                .where(StoredFile.file_repository_id == repo_id)
                .order_by(StoredFile.object_key)
            )
        )
        .scalars()
        .all()
    )


async def _apply(db, payload: dict, *, platform_admin: bool = True) -> list[str]:
    warnings: list[str] = []
    await FileRepositoryAdapter().apply_upsert(
        db,
        natural_key=payload["name"],
        payload=payload,
        platform_admin=platform_admin,
        reference_warnings=warnings,
    )
    await db.commit()
    return warnings


def _platform_payload(name: str, prefix: str, files: list[dict], **extra) -> dict:
    return {
        "name": name,
        "bucket": get_settings().s3_bucket,
        "prefix": prefix,
        "files": files,
        **extra,
    }


@pytest.mark.asyncio
async def test_keys_outside_the_prefix_are_not_claimed(db_session, store) -> None:
    store.update({"art/file/ab/a.bin": 512, "other/a.bin": 512, "art/../x/a.bin": 512})
    payload = _platform_payload(
        "Artifacts",
        "art",
        [_entry("art/file/ab/a.bin"), _entry("other/a.bin"), _entry("art/../x/a.bin")],
    )
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(db_session, payload)

    assert [row.object_key for row in await _files(db_session, "Artifacts")] == [
        "art/file/ab/a.bin"
    ]
    assert len(warnings) == 2
    assert "outside the repository's key prefix" in warnings[0]
    assert "not a relative object path" in warnings[1]


@pytest.mark.asyncio
async def test_missing_or_resized_objects_are_not_claimed(db_session, store) -> None:
    store.update({"art/present.bin": 512, "art/resized.bin": 99})
    payload = _platform_payload(
        "Artifacts",
        "art",
        [_entry("art/present.bin"), _entry("art/missing.bin"), _entry("art/resized.bin")],
    )
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(db_session, payload)

    assert [row.object_key for row in await _files(db_session, "Artifacts")] == ["art/present.bin"]
    assert any("art/missing.bin" in w and "not in the bucket" in w for w in warnings)
    assert any("art/resized.bin" in w and "99 bytes" in w for w in warnings)


@pytest.mark.asyncio
async def test_an_unreachable_store_claims_nothing_but_applies_the_repository(
    db_session, monkeypatch
) -> None:
    async def _down(_db, _repo, _keys):
        raise ConnectionError("store down")

    monkeypatch.setattr(adapter_module, "_object_sizes", _down)
    payload = _platform_payload("Artifacts", "art", [_entry("art/a.bin")])
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(db_session, payload)

    assert await _files(db_session, "Artifacts") == []
    assert await db_session.scalar(
        select(FileRepository.id).where(FileRepository.name == "Artifacts")
    )
    assert len(warnings) == 1
    assert "could not be checked (ConnectionError)" in warnings[0]


@pytest.mark.asyncio
async def test_a_tenant_import_cannot_claim_another_organizations_objects(
    db_session, store
) -> None:
    """Without platform-admin rights, a platform-bucket repository's catalog
    stays in the organization's own namespace, even in a repository a
    platform admin placed wider."""
    tenant_id = uuid4()
    await _ensure_org(db_session, tenant_id, "acme")
    base = get_settings().s3_prefix.strip("/")
    own = f"{base}/orgs/acme/file/ab/own.bin"
    foreign = f"{base}/orgs/globex/file/ab/secret.bin"
    store.update({own: 512, foreign: 512})
    with org_context_vars(tenant_id):
        await _apply(db_session, _platform_payload("Wide", base, []), platform_admin=True)
        payload = _platform_payload("Wide", base, [_entry(own), _entry(foreign)])
        warnings = await _apply(db_session, payload, platform_admin=False)
        keys = [row.object_key for row in await _files(db_session, "Wide")]

    assert keys == [own]
    assert len(warnings) == 1
    assert "outside this organization's part of the platform bucket" in warnings[0]


@pytest.mark.asyncio
async def test_the_default_organization_cannot_claim_tenant_namespaces(db_session, store) -> None:
    await _ensure_org(db_session, DEFAULT_ORG_ID, DEFAULT_ORG_SLUG)
    base = get_settings().s3_prefix.strip("/")
    own = f"{base}/file/ab/own.bin"
    tenant = f"{base}/orgs/acme/file/ab/x.bin"
    store.update({own: 512, tenant: 512})
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(
            db_session,
            _platform_payload("Default Files", base, [_entry(own), _entry(tenant)]),
            platform_admin=False,
        )
        keys = [row.object_key for row in await _files(db_session, "Default Files")]

    assert keys == [own]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_a_tenant_import_cannot_claim_from_another_bucket_with_platform_credentials(
    db_session, store
) -> None:
    tenant_id = uuid4()
    await _ensure_org(db_session, tenant_id, "acme")
    store["x/a.bin"] = 512
    payload = {
        "name": "Elsewhere",
        "bucket": "someone-elses",
        "prefix": "x",
        "files": [_entry("x/a.bin")],
    }
    with org_context_vars(tenant_id):
        with pytest.raises(PlatformSyncError) as excinfo:
            await _apply(db_session, payload, platform_admin=False)
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "must use the platform bucket" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_a_tenant_import_places_a_repository_in_its_own_namespace(db_session, store) -> None:
    """The API's location rule holds for bundles too: a platform-credential
    repository's prefix is scoped into the organization's namespace."""
    tenant_id = uuid4()
    await _ensure_org(db_session, tenant_id, "acme")
    base = get_settings().s3_prefix.strip("/")
    with org_context_vars(tenant_id):
        await _apply(db_session, _platform_payload("Mine", "files", []), platform_admin=False)
        repo = await db_session.scalar(select(FileRepository).where(FileRepository.name == "Mine"))
        assert repo.prefix == f"{base}/orgs/acme/files"

        # Moving it to another organization's namespace is scoped back in.
        await _apply(
            db_session,
            _platform_payload("Mine", f"{base}/orgs/globex", []),
            platform_admin=False,
        )
        await db_session.refresh(repo)
        assert repo.prefix == f"{base}/orgs/acme/{base}/orgs/globex"


@pytest.mark.asyncio
async def test_a_tenant_reimport_keeps_a_location_a_platform_admin_chose(db_session, store) -> None:
    tenant_id = uuid4()
    await _ensure_org(db_session, tenant_id, "acme")
    with org_context_vars(tenant_id):
        await _apply(db_session, _platform_payload("Shared", "golden", []), platform_admin=True)
        # The same location again is no move, so it is left as it is.
        await _apply(db_session, _platform_payload("Shared", "golden", []), platform_admin=False)
        repo = await db_session.scalar(
            select(FileRepository).where(FileRepository.name == "Shared")
        )
        assert repo.prefix == "golden"


@pytest.mark.asyncio
async def test_the_default_organization_cannot_place_a_repository_in_tenant_space(
    db_session, store
) -> None:
    await _ensure_org(db_session, DEFAULT_ORG_ID, DEFAULT_ORG_SLUG)
    base = get_settings().s3_prefix.strip("/")
    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(PlatformSyncError) as excinfo:
            await _apply(
                db_session,
                _platform_payload("Peek", f"{base}/orgs/acme", []),
                platform_admin=False,
            )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "other organizations' file namespaces" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_folders_are_added_and_never_removed(db_session, store) -> None:
    payload = _platform_payload("Artifacts", "art", [], folders=["golden", "/ios/17/", "golden"])
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, payload)
        await _apply(db_session, {**payload, "folders": ["extra"]})
        repo_id = await db_session.scalar(
            select(FileRepository.id).where(FileRepository.name == "Artifacts")
        )
        paths = (
            (
                await db_session.execute(
                    select(FileRepositoryFolder.path)
                    .where(FileRepositoryFolder.file_repository_id == repo_id)
                    .order_by(FileRepositoryFolder.path)
                )
            )
            .scalars()
            .all()
        )

    assert paths == ["extra", "golden", "ios/17"]


def test_a_folder_the_api_refuses_is_a_bundle_error() -> None:
    with pytest.raises(PlatformSyncError) as excinfo:
        FileRepositoryAdapter().check_payload({"name": "Artifacts", "folders": ["a/../b"]})
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "a/../b" in str(excinfo.value.detail)


async def _seed_repository(db) -> None:
    repo = FileRepository(
        id=uuid4(),
        name="Firmware",
        kind="s3",
        endpoint_url=get_settings().s3_endpoint_url,
        bucket=get_settings().s3_bucket,
        prefix="fw",
        config={},
        is_default=False,
        managed=False,
    )
    db.add(repo)
    db.add(FileRepositoryFolder(id=uuid4(), file_repository_id=repo.id, path="empty"))
    db.add(
        StoredFile(
            id=uuid4(),
            file_repository_id=repo.id,
            type="file",
            filename="ios.bin",
            content_type="application/octet-stream",
            size_bytes=2048,
            sha256=SHA,
            object_key="fw/file/ab/ios.bin",
            source="upload",
            folder_path="ios/17",
        )
    )
    await db.commit()


@pytest.mark.asyncio
async def test_export_lists_the_catalog_only_when_asked(db_session) -> None:
    with org_context_vars(DEFAULT_ORG_ID):
        await _seed_repository(db_session)
        plain = yaml.safe_load(await export_single_yaml(db_session))
        full = yaml.safe_load(await export_single_yaml(db_session, include_file_catalog=True))

    (plain_repo,) = [r for r in plain["file_repositories"] if r["name"] == "Firmware"]
    assert "files" not in plain_repo and "folders" not in plain_repo
    (full_repo,) = [r for r in full["file_repositories"] if r["name"] == "Firmware"]
    assert full_repo["folders"] == ["empty"]
    assert full_repo["files"] == [
        {
            "filename": "ios.bin",
            "object_key": "fw/file/ab/ios.bin",
            "sha256": SHA,
            "size_bytes": 2048,
            "type": "file",
            "folder_path": "ios/17",
            "content_type": "application/octet-stream",
            # Written even when empty, so an import can clear them.
            "tags": {},
            "attributes": {},
        }
    ]


@pytest.mark.asyncio
async def test_reimporting_an_export_with_its_catalog_changes_nothing(db_session, store) -> None:
    """The catalog compares only the entries a bundle lists, so an export
    imported back is all skipped, and so is a bundle naming one file of many."""
    with org_context_vars(DEFAULT_ORG_ID):
        await _seed_repository(db_session)
        exported = await export_single_yaml(db_session, include_file_catalog=True)
        result = await import_single_yaml(
            ImportRequest(yaml_content=exported, dry_run=True), db_session
        )
        assert result.success, result
        assert result.file_repositories.updated == 0
        assert result.file_repositories.skipped >= 1

        # A second live file the bundle does not name is no difference.
        repo_id = await db_session.scalar(
            select(FileRepository.id).where(FileRepository.name == "Firmware")
        )
        db_session.add(
            StoredFile(
                id=uuid4(),
                file_repository_id=repo_id,
                type="file",
                filename="other.bin",
                size_bytes=1,
                sha256=SHA,
                object_key="fw/file/ab/other.bin",
                source="upload",
            )
        )
        await db_session.commit()
        result = await import_single_yaml(
            ImportRequest(yaml_content=exported, dry_run=True), db_session
        )
        assert result.file_repositories.updated == 0

        # A listed file that is not cataloged here yet is a change.
        data = yaml.safe_load(exported)
        (repo,) = [r for r in data["file_repositories"] if r["name"] == "Firmware"]
        repo["files"].append(_entry("fw/file/ab/new.bin"))
        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.safe_dump(data), dry_run=True), db_session
        )
        assert result.file_repositories.updated == 1


@pytest.mark.asyncio
async def test_an_import_reports_files_it_did_not_claim(db_session, store) -> None:
    """A real import names each skipped catalog entry in its warnings, and a
    caller without platform-admin rights is held to the organization's part of
    the platform bucket."""
    await _ensure_org(db_session, DEFAULT_ORG_ID, DEFAULT_ORG_SLUG)
    base = get_settings().s3_prefix.strip("/")
    present = f"{base}/file/ab/present.bin"
    tenant = f"{base}/orgs/acme/file/ab/x.bin"
    store.update({present: 512, tenant: 512})
    bundle = yaml.safe_dump(
        {
            "schema_version": 3,
            "file_repositories": [
                _platform_payload(
                    "Claimed",
                    base,
                    [_entry(present), _entry(tenant), _entry(f"{base}/file/ab/missing.bin")],
                )
            ],
        }
    )
    with org_context_vars(DEFAULT_ORG_ID):
        result = await import_single_yaml(
            ImportRequest(yaml_content=bundle, dry_run=False), db_session, allow_host_access=False
        )
        await db_session.commit()
        keys = [row.object_key for row in await _files(db_session, "Claimed")]

    assert result.success, result
    assert keys == [present]
    assert any(tenant in w and "this organization's part" in w for w in result.warnings)
    assert any("missing.bin" in w and "not in the bucket" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_a_key_listed_twice_is_one_row_and_the_last_entry_wins(db_session, store) -> None:
    store["art/a.bin"] = 512
    payload = _platform_payload(
        "Artifacts",
        "art",
        [_entry("art/a.bin", content_type="text/plain"), _entry("art/a.bin")],
    )
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(db_session, payload)
        rows = await _files(db_session, "Artifacts")

    assert warnings == []
    assert [(row.object_key, row.content_type) for row in rows] == [("art/a.bin", None)]


@pytest.mark.asyncio
async def test_checksums_and_custom_metadata_round_trip(db_session, store) -> None:
    """Flow input rules test a file's MD5, SHA-512 and custom metadata, so the
    catalog carries them; an entry that leaves them out keeps what the row has."""
    md5, sha512 = "cd" * 16, "ef" * 64
    store["art/a.bin"] = 512
    entry = _entry(
        "art/a.bin", md5=md5, sha512=sha512, attributes={"stage": "golden"}, folder_path="ios"
    )
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", [entry]))
        (row,) = await _files(db_session, "Artifacts")
        assert (row.md5, row.sha512) == (md5, sha512)
        assert (row.folder_path, row.tags, row.attributes) == ("ios", {}, {"stage": "golden"})

        exported = yaml.safe_load(await export_single_yaml(db_session, include_file_catalog=True))
        (repo,) = [r for r in exported["file_repositories"] if r["name"] == "Artifacts"]
        (listed,) = repo["files"]
        assert (listed["md5"], listed["sha512"], listed["attributes"]) == (
            md5,
            sha512,
            {"stage": "golden"},
        )
        assert "metadata" not in listed

        # An older bundle without these fields changes nothing.
        bare = _entry("art/a.bin", folder_path="ios")
        await _apply(db_session, _platform_payload("Artifacts", "art", [bare]))
        await db_session.refresh(row)
        assert (row.md5, row.sha512) == (md5, sha512)
        assert (row.folder_path, row.attributes) == ("ios", {"stage": "golden"})
        bundle = {
            "schema_version": 3,
            "file_repositories": [{**repo, "files": [bare], "folders": None}],
        }
        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=True), db_session
        )
        assert result.file_repositories.updated == 0, result.file_repositories.diffs


def test_an_org_bound_admin_token_is_not_a_platform_admin_for_the_catalog() -> None:
    """The ``admin`` scope of an organization-bound token is not platform admin."""
    from types import SimpleNamespace

    from apps.api.auth.principal import Principal
    from apps.api.routers.config_exchange import _caller_is_platform_admin

    token = Principal(sub="pat:abc", username="robot", realm_roles=["admin"])
    person = Principal(sub="user-1", username="root", realm_roles=["admin"])
    assert token.has_role("admin")
    assert not _caller_is_platform_admin(SimpleNamespace(principal=token))  # type: ignore[arg-type]
    assert _caller_is_platform_admin(SimpleNamespace(principal=person))  # type: ignore[arg-type]
    assert not _caller_is_platform_admin(SimpleNamespace(principal=None))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_location_change_checks_kept_files_again(db_session, store) -> None:
    store["art/a.bin"] = 512
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", [_entry("art/a.bin")]))
        # Same entry, new bucket: the object is not there, so the import says
        # so and hides the row instead of keeping a claim nothing backs.
        store.clear()
        moved = {**_platform_payload("Artifacts", "art", [_entry("art/a.bin")]), "bucket": "moved"}
        warnings = await _apply(db_session, moved)
        assert any("art/a.bin" in w and "hidden until it is" in w for w in warnings)
        (row,) = await _files(db_session, "Artifacts")
        assert row.deleted_at is not None

        # The same import again still reports it, and the row stays hidden.
        warnings = await _apply(db_session, moved)
        assert any("art/a.bin" in w and "not in the bucket" in w for w in warnings)
        await db_session.refresh(row)
        assert row.deleted_at is not None

        # Once the object is copied to the new bucket, the import restores it.
        store["art/a.bin"] = 512
        assert await _apply(db_session, moved) == []
        await db_session.refresh(row)
        assert row.deleted_at is None


@pytest.mark.asyncio
async def test_a_location_change_hides_a_file_of_another_size(db_session, store) -> None:
    store["art/a.bin"] = 512
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", [_entry("art/a.bin")]))
        store["art/a.bin"] = 99  # The new bucket holds another object under the key.
        moved = {**_platform_payload("Artifacts", "art", [_entry("art/a.bin")]), "bucket": "moved"}
        warnings = await _apply(db_session, moved)
        assert any("99 bytes" in w and "hidden until it is" in w for w in warnings)
        (row,) = await _files(db_session, "Artifacts")
        assert row.deleted_at is not None

        warnings = await _apply(db_session, moved)
        assert any("99 bytes" in w for w in warnings)
        await db_session.refresh(row)
        assert row.deleted_at is not None

        store["art/a.bin"] = 512
        assert await _apply(db_session, moved) == []
        await db_session.refresh(row)
        assert row.deleted_at is None


@pytest.mark.asyncio
async def test_a_move_the_store_cannot_check_is_checked_by_the_retry(
    db_session, store, monkeypatch
) -> None:
    """A move whose store check fails hides the listed rows, so an identical
    retry is a change that checks them again, not a no-op."""
    store["art/a.bin"] = 512
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", [_entry("art/a.bin")]))
        healthy = adapter_module._object_sizes

        async def _down(_db, _repo, _keys):
            raise ConnectionError("store down")

        monkeypatch.setattr(adapter_module, "_object_sizes", _down)
        moved = {**_platform_payload("Artifacts", "art", [_entry("art/a.bin")]), "bucket": "moved"}
        warnings = await _apply(db_session, moved)
        assert any("hidden until then" in w for w in warnings)
        (row,) = await _files(db_session, "Artifacts")
        assert row.deleted_at is not None

        # The store is back and holds the object: the same bundle restores it.
        monkeypatch.setattr(adapter_module, "_object_sizes", healthy)
        exported = yaml.safe_load(await export_single_yaml(db_session))
        (repo,) = [r for r in exported["file_repositories"] if r["name"] == "Artifacts"]
        bundle = {
            "schema_version": 3,
            "file_repositories": [{**repo, "files": [_entry("art/a.bin")]}],
        }
        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=False),
            db_session,
            allow_host_access=True,
        )
        await db_session.commit()
        assert result.file_repositories.updated == 1, result.warnings
        await db_session.refresh(row)
        assert row.deleted_at is None


def test_the_preview_plans_only_the_last_entry_for_a_key() -> None:
    from apps.api.services.sync.serialization.layouts.single_yaml import _planned_files

    planned = _planned_files(
        {
            "name": "Artifacts",
            "files": [
                _entry("art/a.bin", filename="old.bin"),
                _entry("art/a.bin", filename="new.bin"),
            ],
        }
    )
    assert list(planned) == [("Artifacts", "new.bin")]


@pytest.mark.asyncio
async def test_clearing_every_tag_travels_through_an_export(db_session, store) -> None:
    """An export writes empty tags and attributes, so an import can clear them;
    an entry without them still keeps what the row has."""
    store["art/a.bin"] = 512
    tagged = _entry("art/a.bin", tags={"stage": "golden"}, attributes={"x": 1})
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", [tagged]))
        (row,) = await _files(db_session, "Artifacts")
        assert (row.tags, row.attributes) == ({"stage": "golden"}, {"x": 1})

        row.tags, row.attributes = {}, {}
        await db_session.commit()
        exported = yaml.safe_load(await export_single_yaml(db_session, include_file_catalog=True))
        (repo,) = [r for r in exported["file_repositories"] if r["name"] == "Artifacts"]
        (listed,) = repo["files"]
        assert (listed["tags"], listed["attributes"]) == ({}, {})

        row.tags, row.attributes = {"stage": "golden"}, {"x": 1}
        await db_session.commit()
        await _apply(db_session, _platform_payload("Artifacts", "art", [listed]))
        await db_session.refresh(row)
        assert (row.tags, row.attributes) == ({}, {})

        await _apply(db_session, _platform_payload("Artifacts", "art", [_entry("art/a.bin")]))
        await db_session.refresh(row)
        assert (row.tags, row.attributes) == ({}, {})


@pytest.mark.asyncio
async def test_a_folder_path_attribute_is_an_attribute(db_session, store) -> None:
    """``folder_path`` inside ``attributes`` is an attribute, not the folder."""
    store["art/a.bin"] = 512
    entries = [_entry("art/a.bin", attributes={"folder_path": "legacy/value", "x": 1})]
    with org_context_vars(DEFAULT_ORG_ID):
        await _apply(db_session, _platform_payload("Artifacts", "art", entries))
        (row,) = await _files(db_session, "Artifacts")

    assert row.attributes == {"folder_path": "legacy/value", "x": 1}
    assert row.folder_path == ""


@pytest.mark.asyncio
async def test_invalid_tags_skip_the_entry_with_a_warning(db_session, store) -> None:
    store["art/a.bin"] = 512
    with org_context_vars(DEFAULT_ORG_ID):
        warnings = await _apply(
            db_session,
            _platform_payload("Artifacts", "art", [_entry("art/a.bin", tags={"bad key": "x"})]),
        )
        rows = await _files(db_session, "Artifacts")

    assert rows == []
    assert any("art/a.bin" in w and "Tag key 'bad key'" in w for w in warnings)
