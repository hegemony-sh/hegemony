# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route contract tests for storage, inventory, and token routes.

Same shape as ``test_router_audit_contracts``: drive the route through the
real app and check the entry against the registry's promise.
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import (
    AuditLog,
    FileRepository,
    InventoryProviderConfig,
    PersonalAccessToken,
    RunArtifact,
    StoredFile,
)
from apps.api.services import api_tokens as pat_svc
from packages.core.enums import ArtifactKind
from tests.api.audit.test_router_audit_contracts import _assert_contract, _policy, _rows


@pytest.fixture
async def file_repository(db_session) -> FileRepository:
    row = FileRepository(
        id=uuid4(),
        name=f"repo-{uuid4().hex[:6]}",
        kind="s3",
        endpoint_url="http://objectstore:9000",
        bucket="hegemony",
        prefix="files",
        is_default=False,
    )
    db_session.add(row)
    await db_session.commit()
    return row


def _artifact(run_id, name: str = "capture.bin") -> RunArtifact:
    return RunArtifact(
        id=uuid4(),
        run_id=run_id,
        kind=ArtifactKind.CLI_OUTPUT,
        name=name,
        content_type="application/octet-stream",
        size_bytes=10,
        sha256="ab" * 32,
        content_object_key=f"artifacts/{uuid4().hex}",
        content_bucket="hegemony",
    )


class TestFileRepositoryFolders:
    @pytest.mark.asyncio
    async def test_create_rename_delete(self, api_client, db_session, default_org, file_repository):
        resource_type = "file_repository_folder"
        base = f"/file-repositories/{file_repository.id}/folders"

        create_policy = _policy("POST", "/file-repositories/{file_repository_id}/folders")
        response = await api_client.post(base, json={"path": "docs/guides"})
        assert response.status_code == 201, response.text
        folder_id = response.json()["id"]

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 1
        _assert_contract(rows[0], create_policy, resource_id=folder_id, org_id=default_org.id)
        assert rows[0].resource_name == "docs/guides"
        assert rows[0].details_json["after"]["path"] == "docs/guides"

        rename_policy = _policy("POST", "/file-repositories/{file_repository_id}/folders/rename")
        response = await api_client.post(
            f"{base}/rename", json={"from_path": "docs/guides", "to_path": "docs/howto"}
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 2
        _assert_contract(rows[1], rename_policy, resource_id=folder_id, org_id=default_org.id)
        assert rows[1].resource_name == "docs/howto"
        assert rows[1].details_json["changes"] == {
            "path": {"from": "docs/guides", "to": "docs/howto"}
        }
        assert rows[1].details_json["from_path"] == "docs/guides"
        assert rows[1].details_json["to_path"] == "docs/howto"
        assert rows[1].details_json["files_updated"] == 0

        delete_policy = _policy("DELETE", "/file-repositories/{file_repository_id}/folders")
        response = await api_client.delete(base, params={"path": "docs/howto"})
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 3
        _assert_contract(rows[2], delete_policy, resource_id=folder_id, org_id=default_org.id)
        assert rows[2].details_json["before"]["path"] == "docs/howto"

    @pytest.mark.asyncio
    async def test_conflict_leaves_no_entry(self, api_client, db_session, file_repository):
        base = f"/file-repositories/{file_repository.id}/folders"
        assert (await api_client.post(base, json={"path": "one"})).status_code == 201
        response = await api_client.post(base, json={"path": "one"})
        assert response.status_code == 409, response.text
        assert len(await _rows(db_session, "file_repository_folder")) == 1


class TestFileMove:
    @pytest.mark.asyncio
    async def test_move(self, api_client, db_session, default_org, file_repository):
        stored = StoredFile(
            id=uuid4(),
            file_repository_id=file_repository.id,
            type="file",
            filename="report.csv",
            content_type="text/csv",
            size_bytes=42,
            sha256="cd" * 32,
            object_key=f"files/{uuid4().hex}/report.csv",
            source="upload",
            folder_path="inbox",
        )
        db_session.add(stored)
        await db_session.commit()

        policy = _policy("POST", "/files/{file_id}/move")
        response = await api_client.post(
            f"/files/{stored.id}/move", json={"destination_folder_path": "archive/2026"}
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "stored_file")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(stored.id), org_id=default_org.id)
        assert rows[0].resource_name == "report.csv"
        assert rows[0].details_json["changes"] == {
            "folder_path": {"from": "inbox", "to": "archive/2026"}
        }

    @pytest.mark.asyncio
    async def test_unknown_file_leaves_no_entry(self, api_client, db_session):
        response = await api_client.post(
            f"/files/{uuid4()}/move", json={"destination_folder_path": "x"}
        )
        assert response.status_code == 404, response.text
        assert await _rows(db_session, "stored_file") == []


class TestEnsureDefaultRepository:
    @pytest.mark.asyncio
    async def test_first_call_records_the_repository_and_the_second_does_not(
        self, api_client, db_session, default_org
    ):
        policy = _policy("POST", "/file-repositories/ensure-default")
        response = await api_client.post("/file-repositories/ensure-default")
        assert response.status_code == 201, response.text
        repo_id = response.json()["id"]

        rows = await _rows(db_session, "file_repository")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=repo_id, org_id=default_org.id)
        assert rows[0].details_json["source"] == "ensure_default"
        assert rows[0].details_json["after"]["managed"] is True

        response = await api_client.post("/file-repositories/ensure-default")
        assert response.status_code == 200, response.text
        assert len(await _rows(db_session, "file_repository")) == 1


class TestBinaryArtifacts:
    @pytest.mark.asyncio
    async def test_purge_records_what_was_removed(
        self, api_client, db_session, default_org, sample_run, monkeypatch
    ):
        monkeypatch.setattr(
            "apps.api.services.s3_client.delete_object", lambda bucket, key, conn=None: True
        )
        artifact = _artifact(sample_run.id)
        db_session.add(artifact)
        await db_session.commit()
        object_key = artifact.content_object_key

        policy = _policy("DELETE", "/binary-artifacts/{artifact_id}")
        response = await api_client.delete(f"/binary-artifacts/{artifact.id}")
        assert response.status_code == 204, response.text

        rows = await _rows(db_session, "binary_artifact")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(artifact.id), org_id=default_org.id)
        assert rows[0].resource_name == "capture.bin"
        details = rows[0].details_json
        assert details["before"]["content_object_key"] == object_key
        assert details["after"]["content_object_key"] is None
        assert details["after"]["content_deleted_at"] is not None
        assert set(details["changes"]) >= {"content_object_key", "content_bucket"}
        assert "batch_id" not in details

    @pytest.mark.asyncio
    async def test_storage_failure_is_recorded_as_a_failed_purge(
        self, api_client, db_session, sample_run, monkeypatch
    ):
        def _boom(bucket, key, conn=None):
            raise RuntimeError("s3 down")

        monkeypatch.setattr("apps.api.services.s3_client.delete_object", _boom)
        artifact = _artifact(sample_run.id)
        db_session.add(artifact)
        await db_session.commit()
        artifact_id = str(artifact.id)

        response = await api_client.delete(f"/binary-artifacts/{artifact_id}")
        assert response.status_code == 502, response.text

        rows = await _rows(db_session, "binary_artifact")
        assert len(rows) == 1
        assert rows[0].outcome == "failure"
        assert rows[0].action == "purge"
        assert rows[0].resource_id == artifact_id
        assert rows[0].resource_name == "capture.bin"
        assert rows[0].details_json["before"]["content_object_key"] is not None
        # The registry promises snapshot: both, and the rollback put the row
        # back, so after is before — the entry says plainly nothing changed.
        assert rows[0].details_json["after"] == rows[0].details_json["before"]
        assert "retry later" in rows[0].details_json["error"]
        assert rows[0].actor_sub == "dev-user"

    @pytest.mark.asyncio
    async def test_bulk_purge_ties_entries_with_a_batch_id(
        self, api_client, db_session, sample_run, monkeypatch
    ):
        monkeypatch.setattr(
            "apps.api.services.s3_client.delete_object", lambda bucket, key, conn=None: True
        )
        first, second = _artifact(sample_run.id, "a.bin"), _artifact(sample_run.id, "b.bin")
        db_session.add_all([first, second])
        await db_session.commit()

        policy = _policy("POST", "/binary-artifacts/bulk-delete")
        response = await api_client.post(
            "/binary-artifacts/bulk-delete", json={"ids": [str(first.id), str(second.id)]}
        )
        assert response.status_code == 204, response.text

        rows = await _rows(db_session, "binary_artifact")
        assert len(rows) == 2
        assert {row.resource_id for row in rows} == {str(first.id), str(second.id)}
        assert all(row.action in policy.actions for row in rows)
        batch_ids = {row.details_json["batch_id"] for row in rows}
        assert len(batch_ids) == 1

    @pytest.mark.asyncio
    async def test_each_purge_is_committed_with_its_own_object_delete(
        self, api_client, db_session, sample_run, monkeypatch
    ):
        """The object goes before the row does, so the row must not wait on later artifacts.

        Committing once at the end meant a failure on the last artifact rolled
        back the rows of the ones before it, whose objects were already gone.
        The commit count is what shows it: one per artifact, not one per
        request. (The durability itself is invisible here — this harness joins
        the app's session to the test transaction, so a commit is a savepoint
        release.)
        """
        monkeypatch.setattr(
            "apps.api.services.s3_client.delete_object", lambda bucket, key, conn=None: True
        )
        artifacts = [_artifact(sample_run.id, f"{i}.bin") for i in range(3)]
        ids = [str(a.id) for a in artifacts]
        db_session.add_all(artifacts)
        await db_session.commit()

        commits = 0
        original = db_session.commit

        async def counting_commit(*args, **kwargs):
            nonlocal commits
            commits += 1
            return await original(*args, **kwargs)

        monkeypatch.setattr(db_session, "commit", counting_commit)
        response = await api_client.post("/binary-artifacts/bulk-delete", json={"ids": ids})
        assert response.status_code == 204, response.text

        assert commits == len(artifacts), (
            f"expected one commit per artifact, got {commits} for {len(artifacts)}"
        )
        rows = await _rows(db_session, "binary_artifact")
        assert {row.resource_id for row in rows} == set(ids)
        assert all(row.outcome == "success" for row in rows)


class TestInventoryProviderDelete:
    @pytest.mark.asyncio
    async def test_soft_delete_records_the_real_before_state(
        self, api_client, db_session, default_org
    ):
        row = InventoryProviderConfig(
            id="netbox:primary",
            provider_type="netbox",
            name="primary",
            enabled=True,
            config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
            config_version=3,
        )
        db_session.add(row)
        await db_session.commit()

        policy = _policy("DELETE", "/inventory/providers/{provider_id}")
        response = await api_client.delete("/inventory/providers/netbox:primary")
        assert response.status_code == 204, response.text

        rows = await _rows(db_session, "inventory_provider_config")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id="netbox:primary", org_id=default_org.id)
        assert rows[0].resource_name == "primary"
        details = rows[0].details_json
        assert details["before"]["name"] == "primary"
        assert details["before"]["enabled"] is True
        assert details["before"]["deleted_at"] is None
        assert details["after"]["enabled"] is False
        assert details["after"]["deleted_at"] is not None
        assert set(details["changes"]) >= {"enabled", "deleted_at", "deleted_by"}


class TestTokenBulkRevoke:
    @pytest.mark.asyncio
    async def test_bulk_revoke_names_the_user_and_the_tokens(self, api_client, db_session):
        ids = []
        for index in range(2):
            _plaintext, token_hash, display = pat_svc.generate_token()
            token = PersonalAccessToken(
                id=uuid4(),
                org_id=None,
                user_username="bob",
                name=f"token-{index}",
                token_hash=token_hash,
                display_prefix=display,
                scopes=["viewer"],
                issued_by_username="admin",
            )
            db_session.add(token)
            ids.append(str(token.id))
        await db_session.commit()

        response = await api_client.delete("/api-tokens/by-user/bob")
        assert response.status_code == 200, response.text
        assert response.json()["revoked"] == 2

        result = await db_session.execute(
            select(AuditLog).where(AuditLog.event_type == "api_token.bulk_revoked")
        )
        row = result.scalar_one()
        assert row.action == "revoke"
        assert row.resource_type == "personal_access_token"
        assert row.resource_id == "bob"
        assert row.resource_name == "bob"
        assert row.details_json["revoked_count"] == 2
        assert set(row.details_json["affected_ids"]) == set(ids)


class TestNotificationDestinationConfig:
    @pytest.mark.asyncio
    async def test_config_is_snapshotted_with_credentials_redacted(
        self, api_client, db_session, default_org
    ):
        policy = _policy("POST", "/notifications/destinations")
        response = await api_client.post(
            "/notifications/destinations",
            json={
                "name": "ops-mail",
                "type": "email",
                "enabled": True,
                "config_json": {
                    "to": ["ops@example.com"],
                    "smtp_host": "smtp.example.com",
                    "smtp_password": "hunter2",
                    "password": "also-secret",
                },
            },
        )
        assert response.status_code == 201, response.text
        destination_id = response.json()["id"]

        rows = await _rows(db_session, "notification_destination")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=destination_id, org_id=default_org.id)
        config = rows[0].details_json["after"]["config_json"]
        assert config["to"] == ["ops@example.com"]
        assert config["smtp_host"] == "smtp.example.com"
        assert config["smtp_password"] == "***REDACTED***"
        assert config["password"] == "***REDACTED***"
