# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route contract tests for platform sync profiles, repo-wide Git sync, IdP mappings, restores.

Same shape as ``test_router_audit_contracts``: drive the route through the
real app and check the entry against the registry's promise.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from apps.api.models import GitRepository, OrgIdpMapping, Site, Variable
from apps.api.routers import git_repositories as git_repositories_router
from tests.api.audit.test_router_audit_contracts import _assert_contract, _policy, _rows


@pytest.fixture
async def git_repo(db_session) -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name=f"repo-{uuid4().hex[:6]}",
        url="git@example.invalid:org/platform.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.commit()
    return repo


class TestPlatformSyncProfiles:
    @pytest.mark.asyncio
    async def test_create_update_delete(self, api_client, db_session, default_org, git_repo):
        resource_type = "platform_sync_profile"

        create_policy = _policy("POST", "/platform-sync/profiles")
        response = await api_client.post(
            "/platform-sync/profiles",
            json={
                "name": "platform-backup",
                "description": "Backup profile",
                "git_repo_id": str(git_repo.id),
                "branch": "main",
                "base_path": "platform/state",
                "enabled": True,
                "schedule_enabled": False,
            },
        )
        assert response.status_code == 201, response.text
        profile_id = response.json()["id"]

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 1
        _assert_contract(rows[0], create_policy, resource_id=profile_id, org_id=default_org.id)
        assert rows[0].resource_name == "platform-backup"
        assert rows[0].details_json["after"]["base_path"] == "platform/state"
        assert rows[0].details_json["after"]["git_repo_id"] == str(git_repo.id)

        update_policy = _policy("PATCH", "/platform-sync/profiles/{profile_id}")
        response = await api_client.patch(
            f"/platform-sync/profiles/{profile_id}", json={"description": "Updated profile"}
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 2
        _assert_contract(rows[1], update_policy, resource_id=profile_id, org_id=default_org.id)
        assert rows[1].details_json["changes"] == {
            "description": {"from": "Backup profile", "to": "Updated profile"}
        }

        delete_policy = _policy("DELETE", "/platform-sync/profiles/{profile_id}")
        response = await api_client.delete(f"/platform-sync/profiles/{profile_id}")
        assert response.status_code == 204, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 3
        _assert_contract(rows[2], delete_policy, resource_id=profile_id, org_id=default_org.id)
        assert rows[2].details_json["before"]["deleted_at"] is None
        assert rows[2].details_json["after"]["deleted_at"] is not None
        assert rows[2].details_json["after"]["deleted_by"] == "dev-user"

    @pytest.mark.asyncio
    async def test_rejected_create_leaves_no_entry(self, api_client, db_session):
        response = await api_client.post(
            "/platform-sync/profiles",
            json={
                "name": "orphan",
                "git_repo_id": str(uuid4()),
                "branch": "main",
                "base_path": "platform/state",
            },
        )
        assert response.status_code == 404, response.text
        assert await _rows(db_session, "platform_sync_profile") == []


class TestRepositorySync:
    @pytest.mark.asyncio
    async def test_repo_wide_sync_records_a_summary(
        self, api_client, db_session, default_org, git_repo, monkeypatch
    ):
        async def fake_sync_repo_from_git(db, *, repo_id, **kwargs):
            return {
                "ok": True,
                "git_repo_id": repo_id,
                "results": [],
                "summary": {"total": 2, "succeeded": 1, "failed": 0, "conflicts": 0, "skipped": 1},
            }

        monkeypatch.setattr(git_repositories_router, "sync_repo_from_git", fake_sync_repo_from_git)

        policy = _policy("POST", "/git-repositories/{repo_id}/sync")
        response = await api_client.post(
            f"/git-repositories/{git_repo.id}/sync", json={"conflict_policy": "reject_dirty"}
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "git_repository")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(git_repo.id), org_id=default_org.id)
        assert rows[0].event_type == "entity.git_pulled"
        assert rows[0].resource_name == git_repo.name
        assert rows[0].details_json["summary"]["succeeded"] == 1
        assert rows[0].details_json["trigger_source"] == "manual"
        assert rows[0].details_json["conflict_policy"] == "reject_dirty"

    @pytest.mark.asyncio
    async def test_conflicts_alone_are_a_conflict_not_a_failure(
        self, api_client, db_session, git_repo, monkeypatch
    ):
        """A draft that refused an overwrite is a conflict; the per-flow entries say so too."""

        async def fake_sync_repo_from_git(db, *, repo_id, **kwargs):
            return {
                "ok": False,
                "git_repo_id": repo_id,
                "results": [],
                "summary": {"total": 2, "succeeded": 1, "failed": 0, "conflicts": 1, "skipped": 0},
            }

        monkeypatch.setattr(git_repositories_router, "sync_repo_from_git", fake_sync_repo_from_git)
        response = await api_client.post(f"/git-repositories/{git_repo.id}/sync", json={})
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "git_repository")
        assert rows[0].outcome == "conflict"

    @pytest.mark.asyncio
    async def test_a_real_failure_is_still_a_failure(
        self, api_client, db_session, git_repo, monkeypatch
    ):
        async def fake_sync_repo_from_git(db, *, repo_id, **kwargs):
            return {
                "ok": False,
                "git_repo_id": repo_id,
                "results": [],
                "summary": {"total": 2, "succeeded": 0, "failed": 1, "conflicts": 1, "skipped": 0},
            }

        monkeypatch.setattr(git_repositories_router, "sync_repo_from_git", fake_sync_repo_from_git)
        await api_client.post(f"/git-repositories/{git_repo.id}/sync", json={})

        rows = await _rows(db_session, "git_repository")
        assert rows[0].outcome == "failure", "a failure outranks a conflict"

    @pytest.mark.asyncio
    async def test_unknown_repository_leaves_no_entry(self, api_client, db_session):
        response = await api_client.post(f"/git-repositories/{uuid4()}/sync", json={})
        assert response.status_code == 404, response.text
        assert await _rows(db_session, "git_repository") == []


class TestIdpMappingUpdate:
    @pytest.mark.asyncio
    async def test_update_records_the_previous_role(self, api_client, db_session, default_org):
        mapping = OrgIdpMapping(
            id=uuid4(),
            org_id=default_org.id,
            claim="groups",
            value="/team/ops",
            role="viewer",
            is_active=True,
        )
        db_session.add(mapping)
        await db_session.commit()

        response = await api_client.patch(
            f"/orgs/{default_org.slug}/idp-mappings/{mapping.id}", json={"role": "operator"}
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "org_idp_mapping")
        assert len(rows) == 1
        row = rows[0]
        assert row.event_type == "org.idp_mapping_updated"
        assert row.org_id == default_org.id
        assert row.resource_name == "groups=/team/ops"
        assert row.details_json["before"] == {"role": "viewer", "is_active": True}
        assert row.details_json["after"] == {"role": "operator", "is_active": True}
        assert row.details_json["changes"] == {"role": {"from": "viewer", "to": "operator"}}


class TestRestores:
    @pytest.mark.asyncio
    async def test_site_restore_records_the_restored_state(
        self, api_client, db_session, default_org
    ):
        site = Site(
            id=uuid4(),
            name="Edge DC",
            deleted_at=datetime.now(UTC),
            deleted_by="someone",
        )
        db_session.add(site)
        await db_session.commit()

        policy = _policy("POST", "/sites/{site_id}/restore")
        assert policy.snapshot == "after"
        response = await api_client.post(f"/sites/{site.id}/restore")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "site")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(site.id), org_id=default_org.id)
        assert rows[0].resource_name == "Edge DC"
        assert rows[0].details_json["after"]["name"] == "Edge DC"

    @pytest.mark.asyncio
    async def test_variable_restore_records_the_restored_state(
        self, api_client, db_session, default_org
    ):
        variable = Variable(
            id=uuid4(), name="REGION", value="eu-west", deleted_at=datetime.now(UTC)
        )
        db_session.add(variable)
        await db_session.commit()

        policy = _policy("POST", "/variables/{variable_id}/restore")
        assert policy.snapshot == "after"
        response = await api_client.post(f"/variables/{variable.id}/restore")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "variable")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(variable.id), org_id=default_org.id)
        assert rows[0].resource_name == "REGION"
        assert rows[0].details_json["after"]["name"] == "REGION"

    @pytest.mark.asyncio
    async def test_run_restore_records_the_restored_state(
        self, api_client, db_session, default_org, sample_run
    ):
        sample_run.deleted_at = datetime.now(UTC)
        await db_session.commit()

        policy = _policy("POST", "/runs/{run_id}/restore")
        assert policy.snapshot == "after"
        response = await api_client.post(f"/runs/{sample_run.id}/restore")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "run")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(sample_run.id), org_id=default_org.id)
        assert rows[0].details_json["after"]["id"] == str(sample_run.id)
