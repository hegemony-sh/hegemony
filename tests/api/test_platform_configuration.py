# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GET /settings/platform-configuration: every setting, secrets never revealed."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic import AnyUrl, BaseModel, Field

from apps.api.auth.permissions import lookup_permission
from apps.api.models import PersonalAccessToken
from apps.api.schemas import PlatformConfigurationResponse, PlatformSettingRead
from apps.api.services import api_tokens as pat_svc
from apps.api.services.platform_configuration import build_platform_configuration
from packages.core import get_settings
from packages.core.settings import Settings

_PEPPER = "pepper-value-that-must-never-leave-the-api"
_DB_PASSWORD = "db-password-that-must-never-leave-the-api"


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "database_url": f"postgresql+asyncpg://hegemony:{_DB_PASSWORD}@db:5432/hegemony",
        "temporal_host": "temporal:7233",
        "auth_disabled": True,
    }
    base.update(values)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def _by_key(response: PlatformConfigurationResponse) -> dict[str, PlatformSettingRead]:
    return {setting.key: setting for group in response.groups for setting in group.settings}


def test_lists_every_platform_setting_once() -> None:
    response = build_platform_configuration(_settings(), environ={})

    keys = [setting.key for group in response.groups for setting in group.settings]
    platform_keys = [key for key in keys if key in Settings.model_fields]
    assert sorted(platform_keys) == sorted(Settings.model_fields)
    assert len(platform_keys) == len(set(platform_keys))


def test_secrets_are_masked_and_say_only_whether_they_are_set() -> None:
    response = build_platform_configuration(
        _settings(pat_pepper=_PEPPER), environ={"HEGEMONY_PAT_PEPPER": _PEPPER}
    )
    settings = _by_key(response)

    pepper = settings["pat_pepper"]
    assert pepper.secret and pepper.value is None and pepper.default is None
    assert pepper.is_set
    assert pepper.source == "environment"
    assert not pepper.editable
    previous = settings["pat_pepper_previous"]
    assert previous.value is None and not previous.is_set and previous.source == "default"
    assert _PEPPER not in response.model_dump_json()


def test_passwords_inside_urls_are_masked() -> None:
    response = build_platform_configuration(_settings(), environ={})

    database_url = _by_key(response)["database_url"]
    assert database_url.value == "postgresql+asyncpg://hegemony:***@db:5432/hegemony"
    assert _DB_PASSWORD not in response.model_dump_json()


def test_source_names_the_variable_read_including_a_second_name(monkeypatch) -> None:
    monkeypatch.delenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", raising=False)
    monkeypatch.setenv("OTEL_PYTHON_EXCLUDED_URLS", "/metrics")
    response = build_platform_configuration(
        _settings(log_level="DEBUG"),
        environ={"OTEL_PYTHON_EXCLUDED_URLS": "/metrics"},
    )
    settings = _by_key(response)

    excluded = settings["otel_excluded_urls"]
    assert excluded.value == "/metrics"
    assert excluded.source == "environment"
    assert excluded.source_env_var == "OTEL_PYTHON_EXCLUDED_URLS"
    assert excluded.env_var == "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS"
    assert excluded.env_var_aliases == ["OTEL_PYTHON_EXCLUDED_URLS"]
    # Given to the model but not in the environment: read from the .env file.
    assert settings["log_level"].source == "env_file"
    assert settings["ui_base_url"].source == "default"


def test_editable_and_env_only_settings_are_marked() -> None:
    settings = _by_key(build_platform_configuration(_settings(), environ={}))

    retention = settings["maintenance_run_event_retention_days"]
    assert retention.editable and retention.env_only_reason is None
    database_url = settings["database_url"]
    assert not database_url.editable
    assert database_url.env_only_reason
    assert settings["trust_proxy_headers"].security_sensitive


class _ExtensionSettings(BaseModel):
    url: str = "http://registry"
    signing_key: str = ""
    marked: str = Field("", json_schema_extra={"secret": True})


def test_extension_settings_are_listed_env_only_with_secrets_masked(monkeypatch) -> None:
    from types import SimpleNamespace

    import packages.core.extensions as extensions

    own = _ExtensionSettings(signing_key="sign-me", marked="hidden-too")
    installed = SimpleNamespace(id="demo", extension=SimpleNamespace(name="Demo"), settings=own)
    monkeypatch.setattr(extensions, "installed_extensions", lambda: [installed])

    response = build_platform_configuration(_settings(), environ={})

    group = next(group for group in response.groups if group.id == "extension:demo")
    settings = {setting.key: setting for setting in group.settings}
    assert settings["url"].value == "http://registry" and not settings["url"].secret
    assert settings["signing_key"].secret and settings["signing_key"].is_set
    assert settings["marked"].secret
    assert all(not setting.editable for setting in group.settings)
    dumped = response.model_dump_json()
    assert "sign-me" not in dumped and "hidden-too" not in dumped


def test_route_is_admin_only() -> None:
    rule = lookup_permission("GET", "/settings/platform-configuration")

    assert rule is not None, "GET /settings/platform-configuration must be in routes.yaml"
    assert rule.policy == "roles"
    assert rule.required_roles == frozenset({"admin"})


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Org-Id": "default"}


@pytest.mark.asyncio
async def test_only_a_platform_admin_reads_it(
    api_client, db_session, default_org, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    monkeypatch.setattr(get_settings(), "pat_pepper", _PEPPER)
    org_admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    platform_admin = await _pat(db_session, scopes=["admin"], org_id=None)
    path = "/settings/platform-configuration"

    assert (await api_client.get(path)).status_code == 401
    assert (await api_client.get(path, headers=_as(org_admin))).status_code == 403
    response = await api_client.get(path, headers=_as(platform_admin))

    assert response.status_code == 200
    body = response.json()
    assert _PEPPER not in json.dumps(body)
    pepper = next(
        setting
        for group in body["groups"]
        for setting in group["settings"]
        if setting["key"] == "pat_pepper"
    )
    assert pepper["value"] is None and pepper["is_set"] is True


def test_extension_settings_that_are_not_a_pydantic_model_do_not_break_the_page(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    import packages.core.extensions as extensions

    class PlainSettings:
        def __init__(self) -> None:
            self.token = "plain-secret"

    installed = SimpleNamespace(
        id="plain", extension=SimpleNamespace(name="Plain"), settings=PlainSettings()
    )
    monkeypatch.setattr(extensions, "installed_extensions", lambda: [installed])

    response = build_platform_configuration(_settings(), environ={})

    group = next(group for group in response.groups if group.id == "extension:plain")
    assert group.settings == []
    assert group.note
    assert "plain-secret" not in response.model_dump_json()
    # The platform's own settings are still all there.
    assert "log_level" in _by_key(response)


class _TypedExtensionSettings(BaseModel):
    endpoint: AnyUrl = AnyUrl("https://svc:typed-url-password@svc.example/api")
    mirrors: list[str] = ["https://m:list-url-password@mirror.example/"]
    upstreams: dict[str, str] = {"main": "https://u:dict-url-password@up.example/"}


def test_non_text_values_are_masked_as_the_text_they_are_shown_as(monkeypatch) -> None:
    from types import SimpleNamespace

    import packages.core.extensions as extensions

    installed = SimpleNamespace(
        id="typed", extension=SimpleNamespace(name="Typed"), settings=_TypedExtensionSettings()
    )
    monkeypatch.setattr(extensions, "installed_extensions", lambda: [installed])

    dumped = build_platform_configuration(_settings(), environ={}).model_dump_json()

    assert "typed-url-password" not in dumped
    assert "list-url-password" not in dumped
    assert "dict-url-password" not in dumped
    assert "svc:***@svc.example" in dumped


def test_differs_from_default_compares_values_not_where_they_came_from(monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_LOG_LEVEL", "INFO")
    settings = _by_key(
        build_platform_configuration(
            _settings(log_level="INFO", pat_pepper=_PEPPER),
            environ={"HEGEMONY_LOG_LEVEL": "INFO"},
        )
    )

    # Set in the environment, but to the default value.
    assert settings["log_level"].source == "environment"
    assert not settings["log_level"].differs_from_default
    # A secret still says whether it differs, without its value.
    assert settings["pat_pepper"].differs_from_default
    assert settings["pat_pepper"].value is None


class _FactoryExtensionSettings(BaseModel):
    mirrors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=lambda: ["a"])
    nothing: str | None = None


def test_factory_defaults_are_compared_with_what_the_factory_makes(monkeypatch) -> None:
    from types import SimpleNamespace

    import packages.core.extensions as extensions

    installed = SimpleNamespace(
        id="factory",
        extension=SimpleNamespace(name="Factory"),
        settings=_FactoryExtensionSettings(tags=["b"]),
    )
    monkeypatch.setattr(extensions, "installed_extensions", lambda: [installed])

    response = build_platform_configuration(_settings(), environ={})
    group = next(group for group in response.groups if group.id == "extension:factory")
    settings = {setting.key: setting for setting in group.settings}

    # Untouched empty-list factory: not changed, and its default is shown.
    assert not settings["mirrors"].differs_from_default
    assert settings["mirrors"].default == "[]"
    assert settings["tags"].differs_from_default
    # A real None default is still a default.
    assert not settings["nothing"].differs_from_default


# ---------------------------------------------------------------------------
# Stored values: PUT / DELETE, the internal read, export
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_settings():
    from packages.core.settings_overrides import reset_applied_for_tests

    settings = get_settings()
    saved = {name: getattr(settings, name) for name in Settings.model_fields}
    reset_applied_for_tests()
    yield settings
    for name, value in saved.items():
        setattr(settings, name, value)
    reset_applied_for_tests()


def _find(body: dict, key: str) -> dict:
    return next(
        setting
        for group in body["groups"]
        for setting in group["settings"]
        if setting["key"] == key
    )


@pytest.mark.asyncio
async def test_a_stored_value_applies_at_once_and_is_audited(
    api_client, db_session, restore_settings
) -> None:
    from sqlalchemy import select

    from apps.api.models import AuditLog, PlatformSettingOverride

    environment_value = restore_settings.maintenance_run_event_retention_days
    path = "/settings/platform-configuration/maintenance_run_event_retention_days"

    response = await api_client.put(path, json={"value": "7"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["value"] == 7
    assert body["source"] == "database"
    assert body["environment_value"] == environment_value
    assert restore_settings.maintenance_run_event_retention_days == 7
    row = (await db_session.execute(select(PlatformSettingOverride))).scalar_one()
    assert (row.key, row.value) == ("maintenance_run_event_retention_days", 7)
    entry = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.resource_type == "platform_setting")
        )
    ).scalar_one()
    assert entry.action == "create"
    assert entry.resource_id == "maintenance_run_event_retention_days"

    listed = (await api_client.get("/settings/platform-configuration")).json()
    assert _find(listed, "maintenance_run_event_retention_days")["source"] == "database"

    reset = await api_client.delete(path)

    assert reset.status_code == 200, reset.text
    assert reset.json()["source"] != "database"
    assert restore_settings.maintenance_run_event_retention_days == environment_value
    assert (await db_session.execute(select(PlatformSettingOverride))).first() is None
    actions = (
        (
            await db_session.execute(
                select(AuditLog.action).where(AuditLog.resource_type == "platform_setting")
            )
        )
        .scalars()
        .all()
    )
    assert sorted(actions) == ["create", "delete"]


@pytest.mark.asyncio
async def test_a_setting_answers_to_its_1_0_name(api_client, db_session, restore_settings) -> None:
    """A script written for 1.0 keeps working; the value is stored under today's name."""
    from sqlalchemy import select

    from apps.api.models import PlatformSettingOverride

    path = "/settings/platform-configuration/bff_ticket_redis_socket_timeout_seconds"
    stored = await api_client.put(path, json={"value": 4})

    assert stored.status_code == 200, stored.text
    assert stored.json()["key"] == "bff_ticket_valkey_socket_timeout_seconds"
    assert (await db_session.execute(select(PlatformSettingOverride.key))).scalars().all() == [
        "bff_ticket_valkey_socket_timeout_seconds"
    ]
    assert (await api_client.delete(path)).status_code == 200
    assert (await db_session.execute(select(PlatformSettingOverride.key))).first() is None


@pytest.mark.asyncio
async def test_an_invalid_value_is_refused_with_the_reason(api_client, restore_settings) -> None:
    response = await api_client.put(
        "/settings/platform-configuration/worker_heartbeat_interval_seconds", json={"value": 0}
    )

    assert response.status_code == 422
    assert "worker_heartbeat_interval_seconds" in response.json()["problems"]
    assert restore_settings.worker_heartbeat_interval_seconds >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["database_url", "pat_pepper", "worker_id"])
async def test_environment_only_and_secret_settings_cannot_be_stored(
    api_client, restore_settings, key
) -> None:
    response = await api_client.put(f"/settings/platform-configuration/{key}", json={"value": "x"})

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_an_unknown_setting_is_not_found(api_client) -> None:
    response = await api_client.put("/settings/platform-configuration/nope", json={"value": 1})

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_workers_read_the_stored_values(api_client, restore_settings) -> None:
    await api_client.put(
        "/settings/platform-configuration/audit_denial_throttle_seconds", json={"value": 42}
    )

    response = await api_client.get("/internal/platform-configuration/overrides")

    assert response.status_code == 200
    assert response.json()["overrides"] == {"audit_denial_throttle_seconds": 42}
    assert response.json()["fingerprint"]


@pytest.mark.asyncio
async def test_refresh_applies_values_another_replica_stored(db_session, restore_settings) -> None:
    from contextlib import asynccontextmanager

    from apps.api.models import PlatformSettingOverride
    from apps.api.services.platform_configuration import refresh_overrides

    db_session.add(PlatformSettingOverride(key="audit_denial_throttle_seconds", value=9))
    await db_session.commit()

    @asynccontextmanager
    async def factory():
        yield db_session

    assert "audit_denial_throttle_seconds" in await refresh_overrides(factory)
    assert restore_settings.audit_denial_throttle_seconds == 9
    # Nothing new stored: nothing to apply.
    assert await refresh_overrides(factory) == []


@pytest.mark.asyncio
async def test_a_refresh_that_read_older_values_cannot_undo_a_newer_one(
    db_session, restore_settings
) -> None:
    import asyncio
    from contextlib import asynccontextmanager

    from apps.api.models import PlatformSettingOverride
    from apps.api.services.platform_configuration import refresh_overrides

    row = PlatformSettingOverride(key="audit_denial_throttle_seconds", value=9)
    db_session.add(row)
    await db_session.commit()
    read_done = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def slow_factory():
        yield db_session
        read_done.set()
        await release.wait()  # read the old value, not applied yet

    @asynccontextmanager
    async def factory():
        yield db_session

    stale = asyncio.create_task(refresh_overrides(slow_factory))
    await read_done.wait()
    row.value = 42
    await db_session.commit()
    fresh = asyncio.create_task(refresh_overrides(factory))
    await asyncio.sleep(0.05)
    assert not fresh.done()  # waits for the refresh in progress

    release.set()
    await asyncio.gather(stale, fresh)

    assert restore_settings.audit_denial_throttle_seconds == 42


@pytest.mark.asyncio
async def test_an_import_commits_before_it_applies_platform_settings(monkeypatch) -> None:
    from types import SimpleNamespace
    from typing import cast

    from sqlalchemy.ext.asyncio import AsyncSession

    from apps.api.routers import config_exchange
    from apps.api.services import platform_configuration

    calls: list[str] = []

    class _Session:
        async def commit(self) -> None:
            calls.append("commit")

    async def _refresh(_factory, **_kwargs) -> list[str]:
        calls.append("refresh")
        return []

    monkeypatch.setattr(platform_configuration, "refresh_overrides", _refresh)
    result = SimpleNamespace(platform_settings=SimpleNamespace(created=1, updated=0))

    await config_exchange._apply_platform_settings_if_changed(
        cast(AsyncSession, _Session()), result
    )

    assert calls == ["commit", "refresh"]


@pytest.mark.asyncio
async def test_export_lists_every_setting_without_secrets(api_client, restore_settings) -> None:
    restore_settings.pat_pepper = _PEPPER

    response = await api_client.get("/settings/platform-configuration/export")

    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    body = response.json()
    assert body["format"] == "hegemony.platform-configuration"
    keys = {entry["key"] for entry in body["settings"]}
    assert set(Settings.model_fields) <= keys
    pepper = next(entry for entry in body["settings"] if entry["key"] == "pat_pepper")
    assert pepper["value"] is None and pepper["is_set"] and not pepper["importable"]
    assert _PEPPER not in response.text


def test_manage_route_is_admin_only_with_a_fresh_sign_in() -> None:
    rule = lookup_permission("PUT", "/settings/platform-configuration/{key}")

    assert rule is not None
    assert rule.required_roles == frozenset({"admin"})
    assert rule.step_up


@pytest.mark.asyncio
async def test_a_restart_only_setting_is_stored_but_waits_for_a_restart(
    api_client, restore_settings
) -> None:
    running = restore_settings.container_sweep_interval_seconds

    response = await api_client.put(
        "/settings/platform-configuration/container_sweep_interval_seconds",
        json={"value": running + 5},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restart_required"] and body["pending_restart"]
    assert body["value"] == running
    assert body["stored_value"] == running + 5
    assert restore_settings.container_sweep_interval_seconds == running


@pytest.mark.asyncio
async def test_a_reset_restart_only_setting_still_waits_for_a_restart(
    api_client, db_session, restore_settings
) -> None:
    from apps.api.models import PlatformSettingOverride
    from apps.api.services.platform_configuration import refresh_overrides

    running = restore_settings.container_sweep_interval_seconds
    db_session.add(
        PlatformSettingOverride(key="container_sweep_interval_seconds", value=running + 7)
    )
    await db_session.commit()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def factory():
        yield db_session

    await refresh_overrides(factory, at_startup=True)  # the process started with it
    assert restore_settings.container_sweep_interval_seconds == running + 7

    response = await api_client.delete(
        "/settings/platform-configuration/container_sweep_interval_seconds"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pending_restart"] is True
    assert body["value"] == running + 7  # still running until a restart
    assert body["environment_value"] == running  # what the restart brings back


@pytest.mark.asyncio
async def test_cors_follows_the_setting_even_from_a_wildcard(api_client, restore_settings) -> None:
    preflight = {
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": "GET",
    }
    restore_settings.cors_origins = "*"
    allowed = await api_client.options("/settings/platform-configuration", headers=preflight)
    assert allowed.headers.get("access-control-allow-origin") == "https://evil.example"

    restore_settings.cors_origins = "https://ui.example"
    refused = await api_client.options("/settings/platform-configuration", headers=preflight)
    assert refused.headers.get("access-control-allow-origin") is None
    ok = await api_client.options(
        "/settings/platform-configuration",
        headers={**preflight, "Origin": "https://ui.example"},
    )
    assert ok.headers.get("access-control-allow-origin") == "https://ui.example"


@pytest.mark.asyncio
async def test_a_password_in_a_url_never_reaches_the_audit_log(
    api_client, db_session, restore_settings
) -> None:
    from sqlalchemy import select

    from apps.api.models import AuditLog

    response = await api_client.put(
        "/settings/platform-configuration/api_external_url",
        json={"value": "http://user:audit-secret@devices.example:8000"},
    )
    assert response.status_code == 200, response.text
    await api_client.delete("/settings/platform-configuration/api_external_url")

    entries = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.resource_type == "platform_setting")
            )
        )
        .scalars()
        .all()
    )
    assert len(entries) == 2
    assert all("audit-secret" not in str(entry.details_json) for entry in entries)
    assert "user:***@devices.example" in str(entries[0].details_json)


@pytest.mark.asyncio
async def test_saving_a_url_as_the_page_shows_it_keeps_its_password(
    api_client, db_session, restore_settings
) -> None:
    from sqlalchemy import select

    from apps.api.models import PlatformSettingOverride

    url = "/settings/platform-configuration/api_external_url"
    stored = "http://user:kept-secret@devices.example:8000"
    assert (await api_client.put(url, json={"value": stored})).status_code == 200

    shown = "http://user:***@devices.example:8000"
    unchanged = await api_client.put(url, json={"value": shown})
    assert unchanged.status_code == 200, unchanged.text
    row = await db_session.scalar(
        select(PlatformSettingOverride).where(PlatformSettingOverride.key == "api_external_url")
    )
    await db_session.refresh(row)
    assert row.value == stored

    edited = await api_client.put(url, json={"value": "http://user:***@other.example:8000"})
    assert edited.status_code == 422, edited.text
    assert "masked password" in edited.text
    await db_session.refresh(row)
    assert row.value == stored

    await api_client.delete(url)
