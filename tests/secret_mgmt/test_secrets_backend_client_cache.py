# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for secrets backend client cache invalidation behavior."""

from uuid import uuid4

from apps.api.models import SecretBackend
from apps.api.services import secret_clients


class _FakeResolver:
    def __init__(self, *args, **kwargs):
        pass

    def resolve_value(self, value):
        return value


class _FakeVaultClient:
    init_count = 0

    def __init__(self, _config):
        type(self).init_count += 1


class _CapturingVaultClient:
    last_config = None

    def __init__(self, config):
        type(self).last_config = config


def _make_backend(config: dict) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag="vault_test",
        scheme="vault",
        name="Vault Test",
        type="vault_kv2",
        is_default=False,
        enabled=True,
        config=config,
    )


def test_backend_client_cache_reused_and_invalidated_on_config_change(monkeypatch):
    import hegemony_secret_vault

    import packages.core.templates as core_templates

    monkeypatch.setattr(core_templates, "TemplateResolver", _FakeResolver)
    monkeypatch.setattr(hegemony_secret_vault, "VaultSecretsBackend", _FakeVaultClient)

    _FakeVaultClient.init_count = 0
    secret_clients.clear_backend_client_cache()

    backend = _make_backend(
        {
            "address": "http://vault:8200",
            "kv_mount": "hegemony",
            "token": "dev-token",
        }
    )

    client1 = secret_clients.get_backend_client(backend)
    client2 = secret_clients.get_backend_client(backend)

    assert client1 is client2
    assert _FakeVaultClient.init_count == 1

    backend.config = {
        "address": "http://vault:8200",
        "kv_mount": "hegemony",
        "token": "new-dev-token",
    }

    client3 = secret_clients.get_backend_client(backend)

    assert client3 is not client1
    assert _FakeVaultClient.init_count == 2


def test_clear_backend_client_cache_specific_id(monkeypatch):
    import hegemony_secret_vault

    import packages.core.templates as core_templates

    monkeypatch.setattr(core_templates, "TemplateResolver", _FakeResolver)
    monkeypatch.setattr(hegemony_secret_vault, "VaultSecretsBackend", _FakeVaultClient)

    _FakeVaultClient.init_count = 0
    secret_clients.clear_backend_client_cache()

    backend = _make_backend(
        {
            "address": "http://vault:8200",
            "kv_mount": "hegemony",
            "token": "dev-token",
        }
    )

    client1 = secret_clients.get_backend_client(backend)
    secret_clients.clear_backend_client_cache(backend.id)
    client2 = secret_clients.get_backend_client(backend)

    assert client2 is not client1
    assert _FakeVaultClient.init_count == 2


def test_backend_client_resolves_file_refs_from_configured_secrets_dir(monkeypatch, tmp_path):
    import hegemony_secret_vault

    from packages.core.settings import reset_settings

    (tmp_path / "hegemony_vault_api_role_id").write_text("api-role-id\n")
    (tmp_path / "hegemony_vault_api_secret_id").write_text("api-secret-id\n")

    monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
    reset_settings()
    secret_clients.clear_backend_client_cache()
    _CapturingVaultClient.last_config = None

    monkeypatch.setattr(hegemony_secret_vault, "VaultSecretsBackend", _CapturingVaultClient)

    try:
        backend = _make_backend(
            {
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "api_role_id": "{{ file('hegemony_vault_api_role_id') }}",
                "api_secret_id": "{{ file('hegemony_vault_api_secret_id') }}",
            }
        )

        client = secret_clients.get_backend_client(backend)

        assert client is not None
        assert _CapturingVaultClient.last_config is not None
        assert _CapturingVaultClient.last_config.role_id == "api-role-id"
        assert _CapturingVaultClient.last_config.secret_id == "api-secret-id"
    finally:
        secret_clients.clear_backend_client_cache()
        reset_settings()


def test_backend_client_returns_none_when_configured_file_ref_missing(monkeypatch, tmp_path):
    import hegemony_secret_vault

    from packages.core.settings import reset_settings

    monkeypatch.setenv("HEGEMONY_SECRETS_DIR", str(tmp_path))
    reset_settings()
    secret_clients.clear_backend_client_cache()
    _CapturingVaultClient.last_config = None

    monkeypatch.setattr(hegemony_secret_vault, "VaultSecretsBackend", _CapturingVaultClient)

    try:
        backend = _make_backend(
            {
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "api_role_id": "{{ file('missing_api_role_id') }}",
                "api_secret_id": "{{ file('missing_api_secret_id') }}",
            }
        )

        client = secret_clients.get_backend_client(backend)

        assert client is None
        assert _CapturingVaultClient.last_config is None
    finally:
        secret_clients.clear_backend_client_cache()
        reset_settings()
