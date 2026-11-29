# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Out-of-tree inventory plugin registration (entry-point decoupling).

Exercises the registry path that a separately-installed provider wheel uses: a
``register(registry)`` callable receives a :class:`PluginRegistry` facade and calls
``register_provider_type``. Proves a plugin-supplied provider type is discoverable,
validates its own config through the registry, and is creatable through the router now
that the closed provider_type CHECK / Literal are gone.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth import Principal
from apps.api.models import InventoryProviderConfig
from apps.api.routers import inventory as inventory_router
from apps.api.schemas import InventoryProviderConfigCreate
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.config_models import (
    ProviderConfigError,
    validate_provider_config,
)
from apps.api.services.inventory.registry import (
    PluginRegistry,
    get_provider_type_info,
    is_known_provider_type,
    list_provider_types,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX

_DEMO_TYPE = "demoplugin"


class _DemoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str
    verify_tls: bool = True
    field_map: dict[str, str] = Field(default_factory=lambda: {"role": "role.value"})


def _register_demo() -> None:
    """Mimic what an entry-point plugin's ``register(registry)`` callable does."""
    PluginRegistry().register_provider_type(
        provider_type=_DEMO_TYPE,
        display_name="Demo plugin",
        description="A third-party inventory provider registered via the facade",
        capabilities=["read", "query"],
        supported_resources=["device"],
        factory=lambda **_kwargs: object(),
        config_model=_DemoConfig,
    )


@pytest.fixture
def demo_provider_type() -> Iterator[None]:
    _register_demo()
    try:
        yield
    finally:
        registry_mod._PROVIDER_TYPES.pop(_DEMO_TYPE, None)


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.mark.usefixtures("demo_provider_type")
def test_plugin_provider_type_is_discoverable() -> None:
    assert is_known_provider_type(_DEMO_TYPE)

    info = get_provider_type_info(_DEMO_TYPE)
    assert info is not None
    assert info.config_model is _DemoConfig
    # config_schema is derived from the model when not passed explicitly.
    assert info.config_schema == _DemoConfig.model_json_schema()
    assert info.default_config == {
        "verify_tls": True,
        "field_map": {"role": "role.value"},
    }

    types = {item.provider_type for item in list_provider_types()}
    assert _DEMO_TYPE in types


@pytest.mark.usefixtures("demo_provider_type")
def test_plugin_provider_config_validates_through_registry() -> None:
    normalized, _redacted = validate_provider_config(_DEMO_TYPE, {"endpoint": "https://demo.local"})
    assert normalized["endpoint"] == "https://demo.local"

    with pytest.raises(ProviderConfigError):
        validate_provider_config(_DEMO_TYPE, {"endpoint": "x", "unexpected": 1})


def test_unknown_provider_type_is_unsupported() -> None:
    assert not is_known_provider_type("does-not-exist")
    with pytest.raises(ProviderConfigError):
        validate_provider_config("does-not-exist", {})


def test_local_provider_type_is_not_externally_configurable() -> None:
    with pytest.raises(ProviderConfigError):
        validate_provider_config("local", {})


@pytest.mark.asyncio
async def test_create_rejects_unknown_provider_type(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    request = InventoryProviderConfigCreate(
        provider_type="ghost",
        name="primary",
        config={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.create_provider_config(
            request, mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_create_rejects_local_provider_type(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    request = InventoryProviderConfigCreate(
        provider_type="local",
        name="primary",
        config={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.create_provider_config(
            request, mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400
    assert "built-in" in str(exc_info.value.detail)


@pytest.mark.asyncio
@pytest.mark.usefixtures("demo_provider_type")
async def test_create_persists_plugin_provider_type(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    request = InventoryProviderConfigCreate(
        provider_type=_DEMO_TYPE,
        name="primary",
        config={"endpoint": "https://demo.local"},
    )

    result = await inventory_router.create_provider_config(
        request, mock_principal, DEFAULT_ORG_CTX, db_session
    )
    assert result.provider_type == _DEMO_TYPE
    assert result.id == f"{_DEMO_TYPE}:primary"

    row = (
        await db_session.execute(
            select(InventoryProviderConfig).where(
                InventoryProviderConfig.id == f"{_DEMO_TYPE}:primary"
            )
        )
    ).scalar_one()
    assert row.provider_type == _DEMO_TYPE
    assert row.config == {
        "endpoint": "https://demo.local",
        "verify_tls": True,
        "field_map": {"role": "role.value"},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("demo_provider_type")
async def test_create_rejects_the_reserved_name_local(
    db_session: AsyncSession, mock_principal: Principal
) -> None:
    """``local`` names the built-in inventory that portable device references use."""
    request = InventoryProviderConfigCreate(
        provider_type=_DEMO_TYPE, name="local", config={"endpoint": "https://demo.local"}
    )
    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.create_provider_config(
            request, mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400
    assert "reserved" in str(exc_info.value.detail)


@pytest.mark.asyncio
@pytest.mark.usefixtures("demo_provider_type")
async def test_create_rejects_a_name_another_provider_type_has(
    db_session: AsyncSession, mock_principal: Principal
) -> None:
    """Provider names are unique in an org whatever the type."""
    db_session.add(
        InventoryProviderConfig(
            id="netbox:primary",
            provider_type="netbox",
            name="primary",
            enabled=True,
            config={},
            config_version=1,
        )
    )
    await db_session.commit()
    request = InventoryProviderConfigCreate(
        provider_type=_DEMO_TYPE, name="primary", config={"endpoint": "https://demo.local"}
    )
    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.create_provider_config(
            request, mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 409
    assert "netbox" in str(exc_info.value.detail)


class _FakeEntryPoint:
    """Minimal stand-in for ``importlib.metadata.EntryPoint``, mirrors test_plugin_loader.py."""

    def __init__(self, name: str, register_fn) -> None:
        self.name = name
        self._register_fn = register_fn

    def load(self):
        return self._register_fn


def test_partial_plugin_registration_is_rolled_back() -> None:
    """A plugin that registers multiple types then fails must register none of them.

    Mirrors the secret-backend registry's staged-commit behaviour: entry-point loading
    stages each plugin's provider/object types on a per-plugin facade and commits only
    after its ``register()`` returns, so a failure partway through leaves the shared
    registry untouched.
    """
    from unittest.mock import patch

    def _flaky_register(registry: PluginRegistry) -> None:
        registry.register_provider_type(
            provider_type="flaky_a",
            display_name="A",
            description="d",
            capabilities=["read"],
            supported_resources=["device"],
            factory=lambda **_kwargs: object(),
        )
        registry.register_provider_type(
            provider_type="flaky_b",
            display_name="B",
            description="d",
            capabilities=["read"],
            supported_resources=["device"],
            factory=lambda **_kwargs: object(),
        )
        raise RuntimeError("boom on the 3rd registration")

    # A pre-existing type, registered before the flaky plugin loads, must survive untouched.
    _register_demo()
    try:
        eps = [_FakeEntryPoint("flaky-plugin", _flaky_register)]
        with patch("importlib.metadata.entry_points", return_value=eps):
            registry_mod._load_entry_point_plugins()

        assert "flaky_a" not in registry_mod._PROVIDER_TYPES
        assert "flaky_b" not in registry_mod._PROVIDER_TYPES
        assert _DEMO_TYPE in registry_mod._PROVIDER_TYPES
    finally:
        registry_mod._PROVIDER_TYPES.pop("flaky_a", None)
        registry_mod._PROVIDER_TYPES.pop("flaky_b", None)
        registry_mod._PROVIDER_TYPES.pop(_DEMO_TYPE, None)


@pytest.mark.parametrize("override_kind", ["token", "git_reference", "discovering"])
def test_provider_override_preserves_lazy_plugin_registration(monkeypatch, override_kind):
    """A test override must not claim an installed plugin's name before first load."""
    from types import SimpleNamespace

    from packages.core import plugin_loader
    from tests.inventory_fakes import (
        registered_discovering_provider_type,
        registered_git_reference_provider_type,
        registered_token_provider_type,
    )

    def register_installed(registry):
        registry.register_provider_type(
            provider_type="netbox",
            display_name="Installed NetBox",
            description="Installed plugin before a test override",
            capabilities=["read"],
            supported_resources=["device"],
            factory=lambda **kwargs: object(),
            config_model=_DemoConfig,
        )

    # Start cold even when another test has already initialized the real registry.
    monkeypatch.setattr(registry_mod, "_PROVIDER_TYPES", {})
    monkeypatch.setattr(registry_mod, "_OBJECT_TYPES", {})
    monkeypatch.setattr(registry_mod, "_plugins_loaded", False)
    monkeypatch.setattr(plugin_loader, "_LOADED_ENTRY_POINTS", {})
    ep = SimpleNamespace(
        name="netbox", dist=SimpleNamespace(version="1.2.3"), load=lambda: register_installed
    )
    monkeypatch.setattr("importlib.metadata.entry_points", lambda **kwargs: [ep])
    if override_kind == "discovering":
        override = registered_discovering_provider_type("netbox", result=None)
    elif override_kind == "git_reference":
        override = registered_git_reference_provider_type("netbox")
    else:
        override = registered_token_provider_type("netbox")

    with override:
        temporary = get_provider_type_info("netbox")
        assert temporary is not None
        assert temporary.config_model is not _DemoConfig

    installed = get_provider_type_info("netbox")
    assert installed is not None
    assert installed.config_model is _DemoConfig
    assert plugin_loader.get_loaded_entry_points(
        registry_mod.INVENTORY_PLUGIN_ENTRY_POINT_GROUP
    ) == {"netbox": "1.2.3"}
