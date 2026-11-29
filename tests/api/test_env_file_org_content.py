# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Organization content refuses env()/file() at save time with a clear 422."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import Device, GitRepository, NotificationDestination, Variable

ENV_REF = "{{ env('HEGEMONY_INTERNAL_API_TOKEN') }}"
FILE_REF = "{{ file('hegemony_vault_worker_secret_id') }}"
SECRET_REF = "{{ secret('vault://orgs/default/secrets/ops/token') }}"
REFUSAL = "only available in platform configuration"


def _refused(response) -> None:
    assert response.status_code == 422, response.text
    assert REFUSAL in response.text


class TestVariables:
    @pytest.mark.asyncio
    async def test_create_refuses_env(self, api_client, db_session, default_org):
        response = await api_client.post("/variables", json={"name": "TOKEN", "value": ENV_REF})

        _refused(response)
        assert await db_session.scalar(select(Variable).where(Variable.name == "TOKEN")) is None

    @pytest.mark.asyncio
    async def test_update_refuses_file_nested_in_a_dict(self, api_client, default_org):
        created = await api_client.post("/variables", json={"name": "CFG", "value": "plain"})
        assert created.status_code == 201, created.text

        response = await api_client.patch(
            f"/variables/{created.json()['id']}", json={"value": {"key": FILE_REF}}
        )

        _refused(response)
        assert "'value.key'" in response.text

    @pytest.mark.asyncio
    async def test_secret_and_vars_refs_are_accepted(self, api_client, default_org):
        response = await api_client.post(
            "/variables", json={"name": "OK", "value": f"{SECRET_REF} {{{{ vars.OTHER }}}}"}
        )

        assert response.status_code == 201, response.text


class TestDevices:
    @pytest.mark.asyncio
    async def test_create_refuses_env_in_access_config(self, api_client, db_session, default_org):
        response = await api_client.post(
            "/devices",
            json={
                "name": "edge-1",
                "mgmt_host": "192.0.2.10",
                "access_config": {"ssh": {"username_ref": ENV_REF, "password_ref": SECRET_REF}},
            },
        )

        _refused(response)
        assert "'access_config.ssh.username_ref'" in response.text
        assert await db_session.scalar(select(Device).where(Device.name == "edge-1")) is None

    @pytest.mark.asyncio
    async def test_update_refuses_file(self, api_client, sample_device):
        response = await api_client.put(
            f"/devices/{sample_device.id}",
            json={"access_config": {"ssh": {"password_ref": FILE_REF}}},
        )

        _refused(response)


class TestNotificationDestinations:
    @staticmethod
    def _email(host_ref: str) -> dict:
        return {
            "name": f"noc-{uuid4().hex[:6]}",
            "type": "email",
            "config_json": {"to": ["noc@example.com"], "smtp_host_ref": host_ref},
        }

    @pytest.mark.asyncio
    async def test_create_refuses_env(self, api_client, db_session, default_org):
        response = await api_client.post("/notifications/destinations", json=self._email(ENV_REF))

        _refused(response)
        assert "'config_json.smtp_host_ref'" in response.text
        assert (await db_session.execute(select(NotificationDestination))).first() is None

    @pytest.mark.asyncio
    async def test_test_config_refuses_file(self, api_client, default_org):
        response = await api_client.post(
            "/notifications/destinations/test-config", json=self._email(FILE_REF)
        )

        _refused(response)

    @pytest.mark.asyncio
    async def test_update_refuses_env(self, api_client, default_org):
        created = await api_client.post(
            "/notifications/destinations", json=self._email("smtp.example.com")
        )
        assert created.status_code == 201, created.text

        response = await api_client.patch(
            f"/notifications/destinations/{created.json()['id']}",
            json={"config_json": {"to": ["noc@example.com"], "smtp_host_ref": ENV_REF}},
        )

        _refused(response)


class TestGitRepositories:
    @pytest.mark.asyncio
    async def test_create_refuses_file_auth_ref(self, api_client, db_session, default_org):
        response = await api_client.post(
            "/git-repositories",
            json={
                "name": "backups",
                "url": "https://git.example.com/org/backups.git",
                "auth_secret_ref": FILE_REF,
            },
        )

        _refused(response)
        assert "'auth_secret_ref'" in response.text
        repo = await db_session.scalar(select(GitRepository).where(GitRepository.name == "backups"))
        assert repo is None

    @pytest.mark.asyncio
    async def test_update_refuses_env_ssh_key_ref(self, api_client, db_session, default_org):
        repo = GitRepository(
            id=uuid4(),
            name="configs",
            url="git@example.invalid:org/configs.git",
            branch="main",
            auth_secret_ref=SECRET_REF,
        )
        db_session.add(repo)
        await db_session.commit()

        response = await api_client.patch(
            f"/git-repositories/{repo.id}",
            json={"auth_secret_ref": None, "ssh_key_secret_ref": ENV_REF},
        )

        _refused(response)


def _definition_with_step_env(ref: str) -> dict:
    return {
        "schema_version": 2,
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "call",
                    "type": "step",
                    "handler": "shell.execute",
                    "params": {"env": {"TOKEN": ref}},
                },
                {"id": "end", "type": "terminal"},
            ],
            "edges": [],
        },
    }


class TestFlows:
    @pytest.mark.asyncio
    async def test_save_draft_refuses_env(self, api_client, sample_flow):
        response = await api_client.post(
            f"/flows/{sample_flow.id}/draft",
            json={"definition_json": _definition_with_step_env(ENV_REF), "schema_version": 2},
        )

        _refused(response)
        assert "'definition.graph.nodes[1].params.env.TOKEN'" in response.text

    @pytest.mark.asyncio
    async def test_validate_reports_env_in_a_stored_flow(self, api_client, db_session, sample_flow):
        """A flow saved before the rule shows the problem in the editor's validation."""
        sample_flow.definition_json = _definition_with_step_env(FILE_REF)
        await db_session.commit()

        response = await api_client.post(f"/flows/{sample_flow.id}/validate")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["valid"] is False
        assert any(REFUSAL in error for error in body["errors"])

    @pytest.mark.asyncio
    async def test_duplicate_refuses_a_stored_env_ref(self, api_client, db_session, sample_flow):
        sample_flow.definition_json = _definition_with_step_env(ENV_REF)
        await db_session.commit()

        response = await api_client.post(f"/flows/{sample_flow.id}/duplicate")

        _refused(response)
