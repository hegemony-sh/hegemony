# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Credential fields accept references only and never return a stored literal.

Covers git repository credentials, notification destination credentials and
secret backend credential fields, on the REST API and on bundle import and
export. Rows saved before the rule keep their value for run time but read,
export and audit snapshots redact it.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth import Principal
from apps.api.models import GitRepository, NotificationDestination, SecretBackend
from apps.api.routers import git_repositories
from apps.api.routers.notifications import _audit_snapshot
from apps.api.routers.settings import get_secrets_backend
from apps.api.services.secret_backend_validation import CREDENTIAL_REDACTION_MARKER
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.git_repository import GitRepositoryAdapter
from apps.api.services.sync.serialization.adapters.notification_destination import (
    NotificationDestinationAdapter,
)
from apps.api.services.sync.serialization.adapters.secret_backend import SecretBackendAdapter

SECRET_REF = "{{ secret('vault://orgs/default/secrets/git/token') }}"
LITERAL = "ghp_literalvalue0123456789"


async def _legacy_repo(db_session, **fields) -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name=f"legacy-{uuid4().hex[:6]}",
        url="https://git.example.com/org/configs.git",
        branch="main",
        **fields,
    )
    db_session.add(repo)
    await db_session.commit()
    return repo


class TestGitRepositoryCredentials:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_create_refuses_a_plaintext_token(self, api_client, db_session):
        response = await api_client.post(
            "/git-repositories",
            json={
                "name": "backups",
                "url": "https://git.example.com/org/backups.git",
                "auth_secret_ref": LITERAL,
            },
        )

        assert response.status_code == 422, response.text
        assert "must be a secret reference" in response.text
        assert await db_session.scalar(select(GitRepository)) is None

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_update_refuses_a_plaintext_ssh_key(self, api_client, db_session):
        repo = await _legacy_repo(db_session, auth_secret_ref=SECRET_REF)

        response = await api_client.patch(
            f"/git-repositories/{repo.id}",
            json={"auth_secret_ref": None, "ssh_key_secret_ref": "-----BEGIN OPENSSH KEY-----"},
        )

        assert response.status_code == 422, response.text

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_a_secret_reference_round_trips(self, api_client, monkeypatch):
        async def _resolvable(*_args, **_kwargs) -> None:
            return None

        monkeypatch.setattr(git_repositories, "validate_git_url", _resolvable)
        created = await api_client.post(
            "/git-repositories",
            json={
                "name": "infra",
                "url": "https://git.example.com/org/infra.git",
                "auth_secret_ref": SECRET_REF,
            },
        )

        assert created.status_code == 201, created.text
        assert created.json()["auth_secret_ref"] == SECRET_REF
        assert created.json()["auth_secret_ref_set"] is True

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_a_stored_plaintext_value_is_never_returned(self, api_client, db_session):
        repo = await _legacy_repo(db_session, ssh_key_secret_ref=LITERAL)

        listed = await api_client.get("/git-repositories")
        single = await api_client.get(f"/git-repositories/{repo.id}")

        for body in (listed.text, single.text):
            assert LITERAL not in body
        assert single.json()["ssh_key_secret_ref"] is None
        assert single.json()["ssh_key_secret_ref_set"] is True
        stored = await db_session.get(GitRepository, repo.id)
        assert stored is not None and stored.ssh_key_secret_ref == LITERAL

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_export_leaves_out_a_plaintext_value(self, db_session):
        repo = await _legacy_repo(db_session, auth_secret_ref=LITERAL)

        items = await GitRepositoryAdapter().export_items(db_session)

        payload = next(item.payload for item in items if item.natural_key == repo.name)
        assert payload["auth_secret_ref"] is None
        assert LITERAL not in str(payload)

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_import_refuses_a_plaintext_value_and_keeps_a_reference(self, db_session):
        adapter = GitRepositoryAdapter()
        payload = {"name": "infra", "url": "https://git.example.com/org/infra.git"}

        with pytest.raises(PlatformSyncError) as exc_info:
            await adapter.apply_upsert(db_session, "infra", {**payload, "auth_secret_ref": LITERAL})
        assert exc_info.value.code == "BUNDLE_INVALID"
        with pytest.raises(ValueError, match="must be a secret reference"):
            adapter.validate({**payload, "auth_secret_ref": LITERAL})

        await adapter.apply_upsert(db_session, "infra", {**payload, "auth_secret_ref": SECRET_REF})
        await db_session.flush()
        stored = await db_session.scalar(select(GitRepository).where(GitRepository.name == "infra"))
        assert stored is not None and stored.auth_secret_ref == SECRET_REF

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_reimporting_the_export_keeps_a_stored_plaintext_value(self, db_session):
        repo = await _legacy_repo(db_session, auth_secret_ref=LITERAL)
        adapter = GitRepositoryAdapter()
        exported = next(
            item.payload
            for item in await adapter.export_items(db_session)
            if item.natural_key == repo.name
        )

        await adapter.apply_upsert(db_session, repo.name, {**exported, "branch": "develop"})

        assert repo.auth_secret_ref == LITERAL
        assert repo.branch == "develop"


class TestGitRepositoryBundleGrammar:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_a_stored_vars_reference_does_not_break_the_export(self, db_session):
        from apps.api.services.sync.serialization.layouts.single_yaml import export_single_yaml

        legacy = await _legacy_repo(db_session, auth_secret_ref="{{ vars.GIT_TOKEN }}")
        await _legacy_repo(db_session, auth_secret_ref=SECRET_REF)

        exported = await export_single_yaml(db_session)

        assert legacy.name in exported
        assert "vars.GIT_TOKEN" not in exported
        assert "vault://orgs/default/secrets/git/token" in exported

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_reimporting_keeps_a_suppressed_vars_reference(self, db_session):
        repo = await _legacy_repo(db_session, auth_secret_ref="{{ vars.GIT_TOKEN }}")
        adapter = GitRepositoryAdapter()
        exported = next(
            item.payload
            for item in await adapter.export_items(db_session)
            if item.natural_key == repo.name
        )

        await adapter.apply_upsert(db_session, repo.name, exported)

        assert repo.auth_secret_ref == "{{ vars.GIT_TOKEN }}"

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_a_bundle_switching_auth_mode_replaces_a_suppressed_value(self, db_session):
        repo = await _legacy_repo(db_session, ssh_key_secret_ref=LITERAL)

        await GitRepositoryAdapter().apply_upsert(
            db_session,
            repo.name,
            {
                "name": repo.name,
                "url": repo.url,
                "auth_secret_ref": SECRET_REF,
                "ssh_key_secret_ref": None,
            },
        )

        assert repo.auth_secret_ref == SECRET_REF
        assert repo.ssh_key_secret_ref is None


def _webhook(**config) -> dict:
    return {
        "name": f"hook-{uuid4().hex[:6]}",
        "type": "outgoing_webhook",
        "config_json": {"url": "https://hooks.example.com/in", **config},
    }


async def _legacy_destination(db_session, config: dict) -> NotificationDestination:
    destination = NotificationDestination(
        id=uuid4(), name=f"legacy-{uuid4().hex[:6]}", type="outgoing_webhook", config_json=config
    )
    db_session.add(destination)
    await db_session.commit()
    return destination


class TestNotificationDestinationCredentials:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_create_refuses_a_plaintext_bearer_token(self, api_client, db_session):
        response = await api_client.post(
            "/notifications/destinations",
            json=_webhook(auth_type="bearer", auth_token_ref=LITERAL),
        )

        assert response.status_code == 400, response.text
        assert "'auth_token_ref'" in response.text
        assert LITERAL not in response.text
        assert await db_session.scalar(select(NotificationDestination)) is None

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_create_refuses_a_plaintext_authorization_header(self, api_client):
        response = await api_client.post(
            "/notifications/destinations",
            json=_webhook(headers={"Authorization": f"Bearer {LITERAL}", "X-Source": "hegemony"}),
        )

        assert response.status_code == 400, response.text
        assert "'headers.Authorization'" in response.text

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_references_are_accepted(self, api_client):
        response = await api_client.post(
            "/notifications/destinations",
            json=_webhook(
                auth_type="bearer",
                auth_token_ref=SECRET_REF,
                headers={"Authorization": f"Bearer {SECRET_REF}", "X-Source": "hegemony"},
                signing={
                    "algorithm": "hmac-sha256",
                    "secret_ref": "{{ vars.WEBHOOK_SIGNING }}",
                    "signature_header": "X-Signature",
                },
            ),
        )

        assert response.status_code == 201, response.text
        assert response.json()["config_json"]["auth_token_ref"] == SECRET_REF

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_a_stored_plaintext_value_is_redacted_everywhere(self, api_client, db_session):
        config = {
            "url": "https://hooks.example.com/in",
            "auth_type": "bearer",
            "auth_token_ref": LITERAL,
        }
        destination = await _legacy_destination(db_session, config)

        single = await api_client.get(f"/notifications/destinations/{destination.id}")
        listed = await api_client.get("/notifications/destinations")
        exported = await NotificationDestinationAdapter().export_items(db_session)
        snapshot = _audit_snapshot(destination)

        assert single.status_code == 200, single.text
        assert single.json()["config_json"]["auth_token_ref"] == CREDENTIAL_REDACTION_MARKER
        assert LITERAL not in listed.text
        assert LITERAL not in str([item.payload for item in exported])
        assert snapshot["config_json"]["auth_token_ref"] == CREDENTIAL_REDACTION_MARKER
        assert destination.config_json["auth_token_ref"] == LITERAL

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_import_refuses_a_plaintext_value(self, db_session):
        with pytest.raises(PlatformSyncError) as exc_info:
            await NotificationDestinationAdapter().apply_upsert(
                db_session,
                "chat",
                {"name": "chat", "type": "shoutrrr", "config_json": {"url_secret": "slack://x"}},
            )

        assert exc_info.value.code == "BUNDLE_INVALID"


_ADMIN = Principal(sub="admin", username="admin", realm_roles=["admin"])


async def _legacy_backend(db_session, token: str) -> SecretBackend:
    backend = SecretBackend(
        tag=f"vault_{uuid4().hex[:6]}",
        scheme=f"v{uuid4().hex[:6]}",
        name="External Vault",
        type="vault_kv2",
        config={"address": "{{ env('VAULT_ADDR', 'https://vault:8200') }}", "token": token},
    )
    db_session.add(backend)
    await db_session.commit()
    return backend


class TestSecretBackendCredentials:
    @pytest.mark.asyncio
    async def test_a_stored_env_fallback_value_is_redacted(self, db_session):
        backend = await _legacy_backend(db_session, "{{ env('VAULT_TOKEN', 'hunter2') }}")

        response = await get_secrets_backend(backend_id=backend.id, principal=_ADMIN, db=db_session)
        exported = await SecretBackendAdapter().export_items(db_session)

        assert response.config["token"] == CREDENTIAL_REDACTION_MARKER
        # A fallback in a field that is not a credential is kept.
        assert response.config["address"] == "{{ env('VAULT_ADDR', 'https://vault:8200') }}"
        assert "hunter2" not in str([item.payload for item in exported])
        assert backend.config["token"] == "{{ env('VAULT_TOKEN', 'hunter2') }}"

    @pytest.mark.asyncio
    async def test_a_reference_is_returned_as_stored(self, db_session):
        backend = await _legacy_backend(db_session, "{{ env('VAULT_TOKEN') }}")

        response = await get_secrets_backend(backend_id=backend.id, principal=_ADMIN, db=db_session)

        assert response.config["token"] == "{{ env('VAULT_TOKEN') }}"

    @pytest.mark.asyncio
    async def test_import_refuses_an_env_fallback_value(self, db_session):
        with pytest.raises(PlatformSyncError) as exc_info:
            await SecretBackendAdapter().apply_upsert(
                db_session,
                "vault_ext",
                {
                    "tag": "vault_ext",
                    "type": "vault_kv2",
                    "config": {"token": "{{ env('VAULT_TOKEN', 'hunter2') }}"},
                },
            )

        assert exc_info.value.code == "BUNDLE_INVALID"


class TestReferenceTemplateShape:
    """Only a bare reference counts; anything that could carry the value does not."""

    @pytest.mark.parametrize(
        "value",
        [
            "{{ secret('vault://orgs/acme/secrets/git/token') }}",
            '{{ secret("orgs/acme/smtp/password") }}',
            "{{ vars.SMTP_PASSWORD }}",
            "{{ vars['SMTP_PASSWORD'] }}",
        ],
    )
    def test_bare_references_are_accepted(self, value):
        from apps.api.services.secret_backend_validation import is_reference_template

        assert is_reference_template(value)

    @pytest.mark.parametrize(
        "value",
        [
            "{{ vars.TOKEN | default('ghp_live_token') }}",
            "{{ 'secret(ghp_live_token)' }}",
            "{{ 'hunter2 vars.X' }}",
            "{{ env('GIT_TOKEN') }}",
            "{{ secret('vault://a/b') ~ 'ghp_live_token' }}",
            "{{ vars.TOKEN or 'ghp_live_token' }}",
            "{% if true %}ghp_live_token{% endif %}",
            "ghp_live_token",
        ],
    )
    def test_values_that_can_carry_a_literal_are_refused(self, value):
        from apps.api.services.secret_backend_validation import is_reference_template

        assert not is_reference_template(value)
        assert not is_reference_template(value, allow_text=True)

    @pytest.mark.parametrize(
        "value",
        ["{{ vars.T }}" * 40000, "{{" * 40000, "{%" * 40000, "{{ vars.T }}{%" * 40000],
    )
    def test_many_blocks_are_checked_in_linear_time(self, value):
        import time

        from apps.api.services.secret_backend_validation import is_reference_template

        started = time.perf_counter()
        is_reference_template(value, allow_text=True)
        # A quadratic scan of these values takes many seconds.
        assert time.perf_counter() - started < 1.0

    def test_templated_url_keeps_its_surrounding_text(self):
        from apps.api.services.secret_backend_validation import is_reference_template

        url = "telegram://{{ secret('vault://bot/token') }}@telegram?chats={{ vars.CHAT }}"
        assert is_reference_template(url, allow_text=True)
        assert not is_reference_template(url)


class TestPreviewReportsCredentialErrors:
    """A preview refuses what the import refuses; exports of redacted rows still work."""

    @staticmethod
    async def _preview(db_session, bundle: dict):
        import yaml

        from apps.api.services.sync.serialization.layouts.single_yaml import (
            ImportRequest,
            import_single_yaml,
        )

        return await import_single_yaml(
            ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=True), db_session
        )

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_preview_refuses_a_plaintext_notification_credential(self, db_session):
        result = await self._preview(
            db_session,
            {
                "schema_version": 3,
                "notification_destinations": [
                    {"name": "chat", "type": "shoutrrr", "config_json": {"url_secret": "slack://x"}}
                ],
            },
        )

        assert len(result.notification_destinations.errors) == 1
        assert "url_secret" in result.notification_destinations.errors[0]
        assert result.notification_destinations.created == 0

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_preview_accepts_a_notification_reference(self, db_session):
        result = await self._preview(
            db_session,
            {
                "schema_version": 3,
                "notification_destinations": [
                    {
                        "name": "chat",
                        "type": "shoutrrr",
                        "config_json": {"url_secret": "{{ secret('vault://chat/url') }}"},
                    }
                ],
            },
        )

        assert result.notification_destinations.errors == []
        assert result.notification_destinations.created == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_preview_refuses_an_env_fallback_in_a_backend_credential(self, db_session):
        result = await self._preview(
            db_session,
            {
                "schema_version": 3,
                "secret_backends": [
                    {
                        "tag": "vault_ext",
                        "scheme": "vault_ext",
                        "name": "External",
                        "type": "vault_kv2",
                        "config": {"token": "{{ env('VAULT_TOKEN', 'hunter2') }}"},
                    }
                ],
            },
        )

        assert len(result.secret_backends.errors) == 1
        assert "fallback" in result.secret_backends.errors[0]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("default_org")
    async def test_export_with_redacted_rows_still_works(self, db_session):
        from apps.api.services.sync.serialization.layouts.single_yaml import export_single_yaml

        await _legacy_destination(
            db_session,
            {
                "url": "https://hooks.example.com/in",
                "auth_type": "bearer",
                "auth_token_ref": LITERAL,
            },
        )
        await _legacy_backend(db_session, "{{ env('VAULT_TOKEN', 'hunter2') }}")

        exported = await export_single_yaml(db_session)

        assert CREDENTIAL_REDACTION_MARKER in exported
        assert LITERAL not in exported and "hunter2" not in exported
