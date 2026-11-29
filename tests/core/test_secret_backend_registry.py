# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the shared secret-backend registry."""

from typing import Any
from unittest.mock import patch

import pytest

from packages.core.secret_backends import registry as reg


def test_vault_plugin_types_are_registered():
    """The auto-installed hegemony-secret-vault plugin registers its types via entry points."""
    types = {info.backend_type for info in reg.list_backend_types()}
    assert {"vault", "vault_kv2"} <= types
    for info in reg.list_backend_types():
        if info.backend_type.startswith("vault"):
            assert info.config_schema  # surfaced to the UI later


def _backend_type_info(backend_type: str) -> reg.BackendTypeInfo:
    info = reg.get_backend_type(backend_type)
    assert info is not None, f"Expected backend type to be registered: {backend_type}"
    return info


def test_vault_kv2_is_hidden_legacy_alias():
    """vault_kv2 is registered hidden: resolvable for existing rows, absent from pickers."""
    assert _backend_type_info("vault_kv2").hidden is True
    assert _backend_type_info("vault").hidden is False


def test_hidden_flag_defaults_false_and_roundtrips():
    reg.ensure_backends_loaded()

    def _factory(config: dict[str, Any]) -> Any:
        return object()

    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="visible_test", display_name="V", description="d", factory=_factory
    )
    facade.register_backend_type(
        backend_type="hidden_test", display_name="H", description="d", factory=_factory, hidden=True
    )
    try:
        assert _backend_type_info("visible_test").hidden is False
        assert _backend_type_info("hidden_test").hidden is True
        # Hidden types stay listed and resolvable; only create-time pickers filter them.
        listed = {info.backend_type for info in reg.list_backend_types()}
        assert {"visible_test", "hidden_test"} <= listed
        assert reg.is_known_backend_type("hidden_test") is True
    finally:
        reg._BACKEND_TYPES.pop("visible_test", None)
        reg._BACKEND_TYPES.pop("hidden_test", None)


def test_is_known_backend_type():
    assert reg.is_known_backend_type("vault") is True
    assert reg.is_known_backend_type("nope") is False


def test_facade_exposes_api_version():
    assert isinstance(reg.SecretBackendRegistry.api_version, int)


def test_build_backend_unknown_type_raises():
    with pytest.raises(ValueError, match="Unknown secret backend type"):
        reg.build_backend("does-not-exist", {})


def test_build_backend_invokes_registered_factory():
    """A type registered through the plugin facade is built via its factory."""
    reg.ensure_backends_loaded()
    built: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, config: dict[str, Any]) -> None:
            built["config"] = config

        def read(self, path: str):  # pragma: no cover - not exercised here
            return None

    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="fake_test",
        display_name="Fake",
        description="test backend",
        factory=_FakeClient,
        config_schema={"type": "object"},
    )
    try:
        client = reg.build_backend("fake_test", {"k": "v"})
        assert isinstance(client, _FakeClient)
        assert built["config"] == {"k": "v"}
        info = reg.get_backend_type("fake_test")
        assert info is not None and info.display_name == "Fake"
    finally:
        reg._BACKEND_TYPES.pop("fake_test", None)


def test_deep_thaw_reverses_deep_freeze_for_nested_structures():
    """``deep_thaw`` must recurse into nested dicts/lists (a shallow ``dict()`` would not).

    Regression test: ``config_schema``/``default_config`` are frozen recursively via
    ``_deep_freeze`` (nested dicts become ``MappingProxyType``, nested lists become
    tuples). A shallow ``dict(frozen)`` only converts the top level, leaving nested
    ``mappingproxy``/``tuple`` values in place — which Pydantic/FastAPI cannot
    JSON-serialize (``PydanticSerializationError: Unable to serialize unknown type:
    <class 'mappingproxy'>``).
    """
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "enum": ["a", "b"]},
        },
        "required": ["path"],
    }
    frozen = reg._deep_freeze(schema)
    thawed = reg.deep_thaw(frozen)

    assert thawed == schema
    assert isinstance(thawed, dict)
    assert isinstance(thawed["properties"], dict)
    assert isinstance(thawed["properties"]["path"]["enum"], list)

    import json

    json.dumps(thawed)  # must not raise


def test_duplicate_registration_raises():
    reg.ensure_backends_loaded()

    def _factory(config: dict[str, Any]) -> Any:
        return object()

    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="dup_test", display_name="Dup", description="d", factory=_factory
    )
    try:
        with pytest.raises(ValueError, match="already registered"):
            facade.register_backend_type(
                backend_type="dup_test", display_name="Dup", description="d", factory=_factory
            )
    finally:
        reg._BACKEND_TYPES.pop("dup_test", None)


class _FakeEntryPoint:
    """Minimal stand-in for ``importlib.metadata.EntryPoint``, mirrors test_plugin_loader.py."""

    def __init__(self, name: str, register_fn) -> None:
        self.name = name
        self._register_fn = register_fn

    def load(self):
        return self._register_fn


def test_partial_plugin_registration_is_rolled_back():
    """A plugin that registers multiple types then fails must register none of them.

    Mirrors the real vault plugin, which registers ``vault``, ``vault_kv2``, and
    ``vault_kv2`` in one ``register()`` call: if a later registration raises (e.g. a
    duplicate-type collision), the first 2 must not remain half-registered in
    ``_BACKEND_TYPES``, and pre-existing entries must be unaffected.
    """
    reg.ensure_backends_loaded()

    def _factory(config: dict[str, Any]) -> Any:
        return object()

    def _flaky_register(registry: reg.SecretBackendRegistry) -> None:
        registry.register_backend_type(
            backend_type="flaky_a", display_name="A", description="d", factory=_factory
        )
        registry.register_backend_type(
            backend_type="flaky_b", display_name="B", description="d", factory=_factory
        )
        raise RuntimeError("boom on the 3rd registration")

    # A pre-existing type, registered before the flaky plugin loads, must survive untouched.
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type="pre_existing", display_name="Pre", description="d", factory=_factory
    )
    try:
        eps = [_FakeEntryPoint("flaky-plugin", _flaky_register)]
        with patch("importlib.metadata.entry_points", return_value=eps):
            from packages.core.plugin_loader import load_entry_point_plugins

            load_entry_point_plugins(
                reg.SECRET_BACKEND_ENTRY_POINT_GROUP,
                reg.SecretBackendRegistry(),
                kind="secret backend",
                registry_factory=lambda: reg.SecretBackendRegistry(commit_immediately=False),
                on_plugin_loaded=lambda plugin_registry: plugin_registry._commit(),
            )

        assert "flaky_a" not in reg._BACKEND_TYPES
        assert "flaky_b" not in reg._BACKEND_TYPES
        assert "pre_existing" in reg._BACKEND_TYPES
    finally:
        reg._BACKEND_TYPES.pop("flaky_a", None)
        reg._BACKEND_TYPES.pop("flaky_b", None)
        reg._BACKEND_TYPES.pop("pre_existing", None)


def _register_component_test_type(schema_properties: dict[str, Any]) -> None:
    def _factory(config: dict[str, Any]) -> Any:
        return object()

    reg.SecretBackendRegistry().register_backend_type(
        backend_type="component_test",
        display_name="C",
        description="d",
        factory=_factory,
        config_schema={"type": "object", "properties": schema_properties},
    )


def test_apply_component_overrides_remaps_only_matching_component():
    """x_component overrides land on their x_fallback_of base only in the named process."""
    reg.ensure_backends_loaded()
    _register_component_test_type(
        {
            "address": {"type": "string"},
            "role_id": {"type": "string"},
            "api_role_id": {"type": "string", "x_fallback_of": "role_id", "x_component": "api"},
            "worker_role_id": {
                "type": "string",
                "x_fallback_of": "role_id",
                "x_component": "worker",
            },
        }
    )
    try:
        config = {
            "address": "http://x",
            "role_id": "base",
            "api_role_id": "api-r",
            "worker_role_id": "work-r",
        }
        api_cfg = reg.apply_component_overrides("component_test", config, component="api")
        assert api_cfg == {"address": "http://x", "role_id": "api-r"}
        worker_cfg = reg.apply_component_overrides("component_test", config, component="worker")
        assert worker_cfg == {"address": "http://x", "role_id": "work-r"}
        # The input mapping is never mutated.
        assert config["api_role_id"] == "api-r"
        assert config["role_id"] == "base"
    finally:
        reg._BACKEND_TYPES.pop("component_test", None)


def test_apply_component_overrides_empty_override_keeps_base():
    """An empty override is stripped without clobbering the base credential."""
    reg.ensure_backends_loaded()
    _register_component_test_type(
        {
            "role_id": {"type": "string"},
            "api_role_id": {"type": "string", "x_fallback_of": "role_id", "x_component": "api"},
        }
    )
    try:
        config = {"role_id": "base", "api_role_id": ""}
        assert reg.apply_component_overrides("component_test", config, component="api") == {
            "role_id": "base"
        }
    finally:
        reg._BACKEND_TYPES.pop("component_test", None)


def test_apply_component_overrides_ignores_unmarked_fields():
    """A field merely *named* api_role_id is untouched without schema markers.

    Regression guard for the pre-plugin behaviour, where the host renamed
    api_role_id/api_secret_id for every backend type unconditionally.
    """
    reg.ensure_backends_loaded()
    _register_component_test_type({"api_role_id": {"type": "string"}})
    try:
        config = {"api_role_id": "means-something-else"}
        assert reg.apply_component_overrides("component_test", config, component="api") == config
    finally:
        reg._BACKEND_TYPES.pop("component_test", None)


def test_apply_component_overrides_unknown_type_passes_through():
    config = {"api_role_id": "r"}
    assert reg.apply_component_overrides("does-not-exist", config, component="api") == config


def test_apply_component_overrides_vault_plugin_schema():
    """The installed vault plugin declares the AppRole overrides via x_component."""
    config = {
        "address": "http://vault:8200",
        "api_role_id": "r-api",
        "api_secret_id": "s-api",
        "worker_role_id": "r-work",
        "worker_secret_id": "s-work",
    }
    api_cfg = reg.apply_component_overrides("vault", config, component="api")
    assert api_cfg["role_id"] == "r-api"
    assert api_cfg["secret_id"] == "s-api"
    worker_cfg = reg.apply_component_overrides("vault", config, component="worker")
    assert worker_cfg["role_id"] == "r-work"
    assert worker_cfg["secret_id"] == "s-work"
    for cfg in (api_cfg, worker_cfg):
        assert (
            not {
                "api_role_id",
                "api_secret_id",
                "worker_role_id",
                "worker_secret_id",
            }
            & cfg.keys()
        )
