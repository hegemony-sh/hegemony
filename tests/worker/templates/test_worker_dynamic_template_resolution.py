# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for worker-side dynamic secret resolution helpers."""

import pytest

from apps.worker import template_resolver


def test_resolve_template_ref_sync_supports_resolve_string(monkeypatch):
    class _Resolver:
        def resolve_string(self, value):
            return f"resolved:{value}"

    monkeypatch.setattr(template_resolver, "get_template_resolver_sync", lambda **_: _Resolver())

    value = template_resolver.resolve_template_ref_sync(
        "{{ secret('vault://orgs/default/secrets/db/password') }}",
        source="test.worker.ssh",
        step_id="step-1",
        device_id="device-1",
    )
    assert value == "resolved:{{ secret('vault://orgs/default/secrets/db/password') }}"


def test_resolve_template_ref_sync_supports_mixed_jinja_template(monkeypatch):
    class _Resolver:
        def resolve_string(self, value):
            return value.replace("{{ env('TOKEN') }}", "bot-token").replace(
                "{{ env('CHAT_ID') }}", "chat-id"
            )

    monkeypatch.setattr(template_resolver, "get_template_resolver_sync", lambda **_: _Resolver())

    value = template_resolver.resolve_template_ref_sync(
        "telegram://{{ env('TOKEN') }}@telegram?chats={{ env('CHAT_ID') }}",
        source="test.worker.ssh",
    )

    assert value == "telegram://bot-token@telegram?chats=chat-id"


def test_resolve_template_ref_sync_resolve_string_failure_returns_none(monkeypatch):
    class _Resolver:
        def resolve_string(self, _value):
            raise RuntimeError("boom")

    monkeypatch.setattr(template_resolver, "get_template_resolver_sync", lambda **_: _Resolver())

    value = template_resolver.resolve_template_ref_sync(
        "{{ secret('vault://orgs/default/secrets/db/password') }}",
        source="test.worker.ssh",
        step_id="step-2",
        device_id="device-2",
    )
    assert value is None


async def _fake_fetch_counter(counter):
    counter["calls"] += 1
    return {}


@pytest.mark.asyncio
async def test_worker_backend_cache_ttl_refresh(monkeypatch):
    counter = {"calls": 0}

    monkeypatch.setattr(
        template_resolver, "_fetch_backends_from_api", lambda: _fake_fetch_counter(counter)
    )
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

    template_resolver.clear_resolver_cache()

    await template_resolver._get_secret_backends()
    await template_resolver._get_secret_backends()

    assert counter["calls"] == 2


@pytest.mark.asyncio
async def test_worker_backend_cache_reuses_within_ttl(monkeypatch):
    counter = {"calls": 0}

    monkeypatch.setattr(
        template_resolver, "_fetch_backends_from_api", lambda: _fake_fetch_counter(counter)
    )
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

    template_resolver.clear_resolver_cache()

    await template_resolver._get_secret_backends()
    await template_resolver._get_secret_backends()

    assert counter["calls"] == 1


@pytest.mark.asyncio
async def test_worker_backend_cache_refresh_failure_returns_empty(monkeypatch):
    async def _boom():
        raise RuntimeError("backend fetch failed")

    monkeypatch.setattr(template_resolver, "_fetch_backends_from_api", _boom)
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

    template_resolver.clear_resolver_cache()

    backends = await template_resolver._get_secret_backends()
    assert backends == {}


@pytest.mark.asyncio
async def test_worker_backend_cache_keeps_last_known_good_on_refresh_failure(monkeypatch):
    """A transient API outage must not blank out secret resolution for running flows."""
    sentinel = object()
    calls = {"n": 0}

    async def _fetch():
        calls["n"] += 1
        return {"vault": sentinel} if calls["n"] == 1 else None

    monkeypatch.setattr(template_resolver, "_fetch_backends_from_api", _fetch)
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

    template_resolver.clear_resolver_cache()

    first = await template_resolver._get_secret_backends()
    assert first == {"vault": sentinel}

    second = await template_resolver._get_secret_backends()
    assert second == {"vault": sentinel}
    assert calls["n"] == 2  # the failed refresh happened but kept the old clients


def test_worker_sync_cache_keeps_last_known_good_resolver_on_refresh_failure(monkeypatch):
    calls = {"n": 0}

    def _fetch(*, secrets_dir):
        calls["n"] += 1
        return {} if calls["n"] == 1 else None

    monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fetch)
    monkeypatch.setattr(
        template_resolver, "_fetch_variables_from_api_sync", lambda _org_id=None: {}
    )
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

    template_resolver.clear_resolver_cache()

    first = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")
    second = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")

    assert calls["n"] == 2
    assert second is first  # the expired resolver was kept as last-known-good


def test_worker_sync_backend_cache_refresh_failure_returns_empty(monkeypatch):
    def _boom(*, secrets_dir):
        raise RuntimeError(f"sync fetch failed for {secrets_dir}")

    monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _boom)
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

    template_resolver.clear_resolver_cache()

    resolver = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")
    assert resolver is not None


def test_worker_sync_backend_cache_is_keyed_by_secrets_dir(monkeypatch):
    calls: list[str] = []

    def _fetch(*, secrets_dir):
        calls.append(secrets_dir)
        return {}

    monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fetch)
    monkeypatch.setattr(
        template_resolver, "_fetch_variables_from_api_sync", lambda _org_id=None: {}
    )
    monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

    template_resolver.clear_resolver_cache()

    template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets-a")
    template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets-b")

    assert calls == ["/run/secrets-a", "/run/secrets-b"]


def test_validate_template_ref_rejects_non_protected_jinja_expression():
    with pytest.raises(ValueError, match="Invalid secret reference"):
        template_resolver.validate_template_ref(
            "{{ 1 + 1 }}",
            field_name="auth_token_ref",
            required=True,
        )


def test_validate_template_ref_rejects_non_protected_block_spanning_lines():
    """A block that spans a line break is held to the same rule as one that does not."""
    with pytest.raises(ValueError, match="Invalid secret reference"):
        template_resolver.validate_template_ref(
            "{{ 1\n + 1 }}",
            field_name="auth_token_ref",
            required=True,
        )


def test_validate_template_ref_rejects_non_protected_mixed_jinja_expression():
    with pytest.raises(ValueError, match="Invalid secret reference"):
        template_resolver.validate_template_ref(
            "telegram://{{ env('TOKEN') }}@telegram?chats={{ 1 + 1 }}",
            field_name="url_secret",
            required=True,
        )


@pytest.mark.asyncio
async def test_resolve_template_ref_returns_none_on_resolver_exception(monkeypatch):
    class _Resolver:
        def resolve_string(self, _value):
            raise PermissionError("vault auth denied")

    async def _get_resolver():
        return _Resolver()

    monkeypatch.setattr(template_resolver, "get_template_resolver", _get_resolver)

    resolved = await template_resolver.resolve_template_ref(
        "{{ secret('vault://orgs/default/secrets/db/password') }}",
        source="test.worker",
        run_id="run-1",
        step_id="step-1",
        device_id="device-1",
    )

    assert resolved is None


@pytest.mark.asyncio
async def test_resolve_template_ref_supports_mixed_jinja_template(monkeypatch):
    class _Resolver:
        def resolve_string(self, value):
            return value.replace("{{ env('TOKEN') }}", "bot-token").replace(
                "{{ env('CHAT_ID') }}", "chat-id"
            )

    async def _get_resolver():
        return _Resolver()

    monkeypatch.setattr(template_resolver, "get_template_resolver", _get_resolver)

    resolved = await template_resolver.resolve_template_ref(
        "telegram://{{ env('TOKEN') }}@telegram?chats={{ env('CHAT_ID') }}",
        source="test.worker",
    )

    assert resolved == "telegram://bot-token@telegram?chats=chat-id"


def test_resolve_template_ref_sync_returns_none_on_resolver_exception(monkeypatch):
    class _Resolver:
        def resolve_string(self, _value):
            raise PermissionError("vault auth denied")

    monkeypatch.setattr(template_resolver, "get_template_resolver_sync", lambda **_: _Resolver())

    resolved = template_resolver.resolve_template_ref_sync(
        "{{ secret('vault://orgs/default/secrets/db/password') }}",
        source="test.worker.sync",
        run_id="run-2",
        step_id="step-2",
        device_id="device-2",
    )

    assert resolved is None


def test_build_backends_from_payload_resolves_tier0_refs(tmp_path):
    """Tier-1 backend configs may embed {{ secret('scheme://...') }} refs that resolve
    against tier-0 backends built in the first pass (e.g. a token stored in the
    internal Vault)."""
    from typing import Any

    from packages.core.secret_backends import registry as reg

    captured: dict[str, Any] = {}

    class _Tier0Client:
        def __init__(self, config: dict[str, Any]) -> None:
            pass

        def read(self, path: str):
            return {"token": "from-tier0"} if path == "op" else None

    class _Tier1Client:
        def __init__(self, config: dict[str, Any]) -> None:
            captured["config"] = config

        def read(self, path: str):  # pragma: no cover - not exercised here
            return None

    reg.ensure_backends_loaded()
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="worker_tier0_test",
        display_name="T0",
        description="d",
        factory=_Tier0Client,
        config_schema={"type": "object"},
    )
    facade.register_backend_type(
        backend_type="worker_tier1_test",
        display_name="T1",
        description="d",
        factory=_Tier1Client,
        config_schema={"type": "object"},
    )
    try:
        backends = template_resolver._build_backends_from_payload(
            {
                "boot": {"type": "worker_tier0_test", "config": {"address": "http://x"}},
                "op": {
                    "type": "worker_tier1_test",
                    "config": {"token": "{{ secret('boot://op/token') }}"},
                },
            },
            secrets_dir=str(tmp_path),
        )
        assert set(backends) == {"boot", "op"}
        assert captured["config"]["token"] == "from-tier0"
    finally:
        reg._BACKEND_TYPES.pop("worker_tier0_test", None)
        reg._BACKEND_TYPES.pop("worker_tier1_test", None)
        template_resolver.clear_resolver_cache()


def test_build_backends_reuses_client_while_config_unchanged(tmp_path):
    """TTL refreshes must not rebuild (and re-authenticate) unchanged backends."""
    from packages.core.secret_backends import registry as reg

    build_count = {"n": 0}

    class _Client:
        def __init__(self, config):
            build_count["n"] += 1

        def read(self, path):  # pragma: no cover - not exercised here
            return None

    reg.ensure_backends_loaded()
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="worker_reuse_test",
        display_name="Reuse",
        description="d",
        factory=_Client,
        config_schema={"type": "object"},
    )
    template_resolver.clear_resolver_cache()
    payload = {"op": {"type": "worker_reuse_test", "config": {"address": "http://x"}}}
    try:
        first = template_resolver._build_backends_from_payload(payload, secrets_dir="/run/secrets")
        second = template_resolver._build_backends_from_payload(payload, secrets_dir="/run/secrets")
        assert build_count["n"] == 1
        assert second["op"] is first["op"]

        # A config change must force a rebuild with the new material.
        changed = {"op": {"type": "worker_reuse_test", "config": {"address": "http://y"}}}
        third = template_resolver._build_backends_from_payload(changed, secrets_dir="/run/secrets")
        assert build_count["n"] == 2
        assert third["op"] is not first["op"]
    finally:
        reg._BACKEND_TYPES.pop("worker_reuse_test", None)
        template_resolver.clear_resolver_cache()


def test_build_backends_prunes_clients_for_removed_schemes(tmp_path):
    """Deleted/disabled backends must not keep live clients cached."""
    from packages.core.secret_backends import registry as reg

    class _Client:
        def __init__(self, config):
            pass

        def read(self, path):  # pragma: no cover - not exercised here
            return None

    reg.ensure_backends_loaded()
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="worker_prune_test",
        display_name="Prune",
        description="d",
        factory=_Client,
        config_schema={"type": "object"},
    )
    template_resolver.clear_resolver_cache()
    try:
        template_resolver._build_backends_from_payload(
            {"op": {"type": "worker_prune_test", "config": {}}}, secrets_dir="/run/secrets"
        )
        assert "op" in template_resolver._backend_clients

        template_resolver._build_backends_from_payload({}, secrets_dir="/run/secrets")
        assert "op" not in template_resolver._backend_clients
    finally:
        reg._BACKEND_TYPES.pop("worker_prune_test", None)
        template_resolver.clear_resolver_cache()
