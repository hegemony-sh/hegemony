# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tenant boundary of a file repository's location in platform-credential mode.

A repository without per-repo credential refs runs on the deployment's
``HEGEMONY_S3_*`` identity, so an org admin must not be able to point it at
another tenant's bucket or key prefix. Non-platform-admins are confined to
the platform bucket and to their org's key namespace (a prefix outside it is
scoped into it); platform admins and per-repo credential mode are
unrestricted.
"""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from apps.api.models import FileRepository as FileRepositoryModel, Organization
from apps.api.routers.repositories import (
    DEFAULT_FILE_REPOSITORY_KIND,
    create_file_repository,
    update_file_repository,
)
from apps.api.schemas import FileRepositoryCreate, FileRepositoryUpdate
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG, OrgContext

PLATFORM_ENDPOINT = "http://objectstore:9000"
PLATFORM_BUCKET = "hegemony"

_REFS = {
    "access_key_id_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_ACCESS') }}",
    "secret_access_key_ref": "{{ secret('vault://orgs/default/secrets/s3/EXT_S3_SECRET') }}",
    # Skip the SSRF resolution of the endpoint host in the test sandbox.
    "allow_insecure_url": True,
}


@pytest.fixture(autouse=True)
def _platform_settings(monkeypatch):
    settings = MagicMock(
        s3_endpoint_url=PLATFORM_ENDPOINT,
        s3_bucket=PLATFORM_BUCKET,
        s3_prefix="files",
        default_org_slug=DEFAULT_ORG_SLUG,
    )
    monkeypatch.setattr("apps.api.routers.repositories.get_settings", lambda: settings)
    return settings


@pytest_asyncio.fixture
async def acme(db_session):
    org = Organization(id=uuid4(), slug="acme", name="Acme", is_active=True)
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


def _ctx(org, *, platform_admin: bool = False) -> OrgContext:
    return OrgContext(
        org_id=org.id,
        org_slug=org.slug,
        org_name=org.name,
        role="admin",
        is_platform_admin=platform_admin,
    )


DEFAULT_ORG_ADMIN = OrgContext(
    org_id=DEFAULT_ORG_ID,
    org_slug=DEFAULT_ORG_SLUG,
    org_name=DEFAULT_ORG_NAME,
    role="admin",
    is_platform_admin=False,
)

DEFAULT_ORG_PLATFORM_ADMIN = OrgContext(
    org_id=DEFAULT_ORG_ID,
    org_slug=DEFAULT_ORG_SLUG,
    org_name=DEFAULT_ORG_NAME,
    role="admin",
    is_platform_admin=True,
)


async def _update(db, repo, org_ctx: OrgContext, **fields: Any):
    return await update_file_repository(
        file_repository_id=repo.id,
        request=FileRepositoryUpdate(**fields),
        org=org_ctx,
        principal=None,
        db=db,
    )


async def _create(db, org_ctx: OrgContext, **overrides: Any):
    payload: dict[str, Any] = {
        "name": "Images",
        "endpoint_url": PLATFORM_ENDPOINT,
        "bucket": PLATFORM_BUCKET,
        "prefix": "files",
    }
    payload.update(overrides)
    return await create_file_repository(
        request=FileRepositoryCreate(**payload), org=org_ctx, principal=None, db=db
    )


async def _seed(
    db,
    org,
    *,
    prefix: str,
    bucket: str = PLATFORM_BUCKET,
    config: dict[str, Any] | None = None,
) -> FileRepositoryModel:
    repo = FileRepositoryModel(
        id=uuid4(),
        org_id=org.id,
        name=f"Repo {uuid4().hex[:6]}",
        kind=DEFAULT_FILE_REPOSITORY_KIND,
        endpoint_url=PLATFORM_ENDPOINT,
        bucket=bucket,
        prefix=prefix,
        config=dict(config or {}),
        is_default=False,
        managed=False,
        created_at=datetime.now(UTC),
    )
    db.add(repo)
    await db.commit()
    await db.refresh(repo)
    return repo


# =============================================================================
# Create
# =============================================================================


class TestCreateLocationScope:
    @pytest.mark.asyncio
    async def test_org_admin_prefix_is_scoped_into_namespace(self, db_session, acme):
        created = await _create(db_session, _ctx(acme), prefix="files")
        assert created.bucket == PLATFORM_BUCKET
        assert created.prefix == "files/orgs/acme/files"

    @pytest.mark.asyncio
    async def test_prefix_already_in_namespace_is_kept(self, db_session, acme):
        created = await _create(db_session, _ctx(acme), prefix="files/orgs/acme/images")
        assert created.prefix == "files/orgs/acme/images"

    @pytest.mark.asyncio
    async def test_foreign_namespace_prefix_cannot_escape(self, db_session, acme):
        created = await _create(db_session, _ctx(acme), prefix="files/orgs/other/images")
        assert created.prefix == "files/orgs/acme/files/orgs/other/images"

    @pytest.mark.asyncio
    async def test_org_admin_rejects_other_bucket(self, db_session, acme):
        with pytest.raises(HTTPException) as exc:
            await _create(db_session, _ctx(acme), bucket="golden")
        assert exc.value.status_code == 422
        assert "platform bucket" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_platform_admin_is_unrestricted(self, db_session, acme):
        created = await _create(
            db_session, _ctx(acme, platform_admin=True), bucket="golden", prefix="images"
        )
        assert created.bucket == "golden"
        assert created.prefix == "images"

    @pytest.mark.asyncio
    async def test_per_repo_credentials_are_unrestricted(self, db_session, acme):
        created = await _create(
            db_session, _ctx(acme), bucket="artifacts", prefix="anything", config=dict(_REFS)
        )
        assert created.bucket == "artifacts"
        assert created.prefix == "anything"

    @pytest.mark.asyncio
    async def test_default_org_admin_stays_under_platform_prefix(self, db_session):
        created = await _create(db_session, DEFAULT_ORG_ADMIN, prefix="images")
        assert created.prefix == "files/images"
        with pytest.raises(HTTPException):
            await _create(db_session, DEFAULT_ORG_ADMIN, name="Other", bucket="golden")

    @pytest.mark.asyncio
    async def test_default_org_admin_cannot_enter_tenant_namespaces(self, db_session):
        """Every other org's namespace nests under the default org's bare prefix."""
        # Absolute forms, and the relative ``orgs/...`` that scoping would
        # otherwise land exactly inside the subtree.
        for prefix in (
            "files/orgs",
            "files/orgs/acme/files",
            "files//orgs/acme/",
            "orgs",
            "orgs/acme/files",
        ):
            with pytest.raises(HTTPException) as exc:
                await _create(db_session, DEFAULT_ORG_ADMIN, name=prefix, prefix=prefix)
            assert exc.value.status_code == 422
            assert "other organizations" in str(exc.value.detail)
        # A sibling prefix that merely shares the leading characters is fine.
        created = await _create(db_session, DEFAULT_ORG_ADMIN, prefix="files/orgsarchive")
        assert created.prefix == "files/orgsarchive"

    @pytest.mark.asyncio
    async def test_default_org_admin_with_empty_platform_prefix(
        self, db_session, _platform_settings
    ):
        _platform_settings.s3_prefix = ""
        with pytest.raises(HTTPException) as exc:
            await _create(db_session, DEFAULT_ORG_ADMIN, prefix="orgs/acme/files")
        assert exc.value.status_code == 422
        created = await _create(db_session, DEFAULT_ORG_ADMIN, name="Root", prefix="images")
        assert created.prefix == "images"

    @pytest.mark.asyncio
    async def test_platform_admin_may_enter_tenant_namespaces(self, db_session):
        created = await _create(
            db_session, DEFAULT_ORG_PLATFORM_ADMIN, prefix="files/orgs/acme/files"
        )
        assert created.prefix == "files/orgs/acme/files"


# =============================================================================
# Update
# =============================================================================


class TestUpdateLocationScope:
    @pytest.mark.asyncio
    async def test_org_admin_cannot_move_to_other_bucket(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="files/orgs/acme/files")
        with pytest.raises(HTTPException) as exc:
            await update_file_repository(
                file_repository_id=repo.id,
                request=FileRepositoryUpdate(bucket="golden"),
                org=_ctx(acme),
                principal=None,
                db=db_session,
            )
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_new_prefix_is_scoped(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="files/orgs/acme/files")
        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(prefix="scratch"),
            org=_ctx(acme),
            principal=None,
            db=db_session,
        )
        assert updated.prefix == "files/orgs/acme/scratch"

    @pytest.mark.asyncio
    async def test_unrelated_edit_leaves_legacy_prefix_alone(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="legacy")
        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(name="Renamed"),
            org=_ctx(acme),
            principal=None,
            db=db_session,
        )
        assert updated.name == "Renamed"
        assert updated.prefix == "legacy"

    @pytest.mark.asyncio
    async def test_platform_admin_can_move_bucket(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="files/orgs/acme/files")
        updated = await update_file_repository(
            file_repository_id=repo.id,
            request=FileRepositoryUpdate(bucket="golden"),
            org=_ctx(acme, platform_admin=True),
            principal=None,
            db=db_session,
        )
        assert updated.bucket == "golden"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prefix", ["files/orgs/acme/files", "orgs/acme/files"])
    async def test_default_org_admin_cannot_move_into_tenant_namespace(
        self, db_session, default_org, prefix
    ):
        repo = await _seed(db_session, default_org, prefix="files/images")
        with pytest.raises(HTTPException) as exc:
            await _update(db_session, repo, DEFAULT_ORG_ADMIN, prefix=prefix)
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fields",
        [{"config": {}}, {"endpoint_url": PLATFORM_ENDPOINT}],
        ids=["config", "endpoint"],
    )
    async def test_edit_that_leaves_the_location_alone_keeps_a_legacy_prefix(
        self, db_session, acme, fields
    ):
        """A stored prefix outside the namespace is never silently relocated:
        the objects it already holds must stay reachable."""
        repo = await _seed(db_session, acme, prefix="legacy")
        updated = await _update(db_session, repo, _ctx(acme), **fields)
        assert updated.prefix == "legacy"

    @pytest.mark.asyncio
    async def test_dropping_credential_refs_reimposes_platform_bucket(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="anything", bucket="artifacts", config=_REFS)
        with pytest.raises(HTTPException) as exc:
            await _update(db_session, repo, _ctx(acme), config={})
        assert exc.value.status_code == 422
        assert "platform bucket" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_dropping_credential_refs_rescopes_prefix(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="anything", config=_REFS)
        updated = await _update(db_session, repo, _ctx(acme), config={})
        assert updated.prefix == "files/orgs/acme/anything"

    @pytest.mark.asyncio
    async def test_org_admin_edits_of_a_platform_admin_provisioned_bucket(self, db_session, acme):
        """A repository a platform admin pointed outside the platform bucket can
        still be reconfigured by the org admin, but not relocated."""
        repo = await _seed(db_session, acme, prefix="images", bucket="golden")
        updated = await _update(db_session, repo, _ctx(acme), name="Golden images", config={})
        assert updated.bucket == "golden"
        assert updated.prefix == "images"
        with pytest.raises(HTTPException) as exc:
            await _update(db_session, repo, _ctx(acme), prefix="other")
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_moving_back_to_the_platform_bucket_scopes_the_prefix(self, db_session, acme):
        """A bucket edit is a location edit: the stored prefix is scoped too."""
        repo = await _seed(db_session, acme, prefix="images", bucket="golden")
        updated = await _update(db_session, repo, _ctx(acme), bucket=PLATFORM_BUCKET)
        assert updated.bucket == PLATFORM_BUCKET
        assert updated.prefix == "files/orgs/acme/images"

    @pytest.mark.asyncio
    async def test_null_prefix_means_the_bucket_root(self, db_session, acme):
        repo = await _seed(db_session, acme, prefix="files/orgs/acme/files")
        updated = await _update(db_session, repo, _ctx(acme), prefix=None)
        assert updated.prefix == "files/orgs/acme"
