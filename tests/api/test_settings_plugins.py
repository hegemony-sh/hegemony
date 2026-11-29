# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the unified installed-plugins settings endpoint.

Mirrors ``tests/api/test_settings_secret_backend_types.py`` (direct router-function
calls) and ``tests/api/test_inventory_permissions.py`` (RBAC registry assertions).
"""

import pytest

from apps.api.auth.permissions import OPERATOR_ROLES, lookup_permission
from apps.api.routers import settings as settings_router


@pytest.mark.asyncio
async def test_get_installed_plugins_returns_all_groups() -> None:
    response = await settings_router.get_installed_plugins()

    by_group = {group.group: group for group in response.groups}
    assert set(by_group) == {
        "hegemony.inventory_plugins",
        "hegemony.notification_providers",
        "hegemony.secret_backends",
        "hegemony.step_handlers",
        "hegemony.probes",
        "hegemony.device_transports",
    }
    for group in response.groups:
        assert group.label

    secrets = by_group["hegemony.secret_backends"]
    secret_types = {t.type_name: t for t in secrets.types}
    assert "vault" in secret_types
    assert "vault_kv2" in secret_types
    distributions = {plugin.distribution for plugin in secrets.plugins}
    assert "hegemony-secret-vault" in distributions
    for plugin in secrets.plugins:
        assert plugin.name
        assert plugin.version

    step_handlers = by_group["hegemony.step_handlers"]
    handler_types = {t.type_name: t for t in step_handlers.types}
    assert "container.run" in handler_types
    assert "netcli.execute" in handler_types
    # Hidden handlers stay listed but flagged, matching the editor's omission.
    assert handler_types["general.noop"].hidden is True
    assert "image" in handler_types["container.run"].config_fields
    assert handler_types["netcli.execute"].capabilities == ["ACTION"]  # supported kinds
    handler_distributions = {plugin.distribution for plugin in step_handlers.plugins}
    assert "hegemony-steps-container" in handler_distributions

    probes = by_group["hegemony.probes"]
    probe_ids = {t.type_name for t in probes.types}
    assert {"icmp_ping", "tcp_connect", "dns_resolve", "http_health"} <= probe_ids
    assert "hegemony-probe-net" in {plugin.distribution for plugin in probes.plugins}

    transports = by_group["hegemony.device_transports"]
    assert "netmiko" in {t.type_name for t in transports.types}
    assert "hegemony-transport-netmiko" in {plugin.distribution for plugin in transports.plugins}

    # Everything installed in the test venv was loaded by this process — across ALL
    # groups, including inventory, whose registry loads via the shared loader.
    for group in response.groups:
        for plugin in group.plugins:
            assert plugin.loaded is True, f"{group.group}:{plugin.name} not recorded as loaded"
            assert plugin.loaded_version == plugin.version
            assert plugin.restart_required is False


@pytest.mark.asyncio
async def test_installed_plugins_flags_unloaded_plugin_as_restart_required(monkeypatch) -> None:
    """A wheel installed after startup is on disk but not in the process registries."""
    from packages.core import plugin_loader
    from packages.core.plugin_loader import LoadedPluginInfo

    real_list = plugin_loader.list_entry_point_plugins

    def _with_phantom(group: str) -> list[LoadedPluginInfo]:
        plugins = real_list(group)
        if group == "hegemony.secret_backends":
            plugins = [
                *plugins,
                LoadedPluginInfo(
                    name="freshly_installed", distribution="hegemony-secret-fresh", version="9.9.9"
                ),
            ]
        return plugins

    monkeypatch.setattr(plugin_loader, "list_entry_point_plugins", _with_phantom)

    response = await settings_router.get_installed_plugins()
    secrets = next(g for g in response.groups if g.group == "hegemony.secret_backends")
    phantom = next(p for p in secrets.plugins if p.name == "freshly_installed")
    assert phantom.loaded is False
    assert phantom.restart_required is True


@pytest.mark.asyncio
async def test_installed_plugins_types_carry_standardized_metadata() -> None:
    """Every group's types expose the shared shape (display name, config fields) plus
    the subsystem-specific extras (hidden, base_transport) where applicable."""
    response = await settings_router.get_installed_plugins()
    by_group = {group.group: group for group in response.groups}

    secret_types = {t.type_name: t for t in by_group["hegemony.secret_backends"].types}
    vault = secret_types["vault"]
    assert vault.display_name == "HashiCorp Vault (KV v2)"
    assert "address" in vault.config_fields
    assert vault.hidden is False
    assert secret_types["vault_kv2"].hidden is True

    notification_types = by_group["hegemony.notification_providers"].types
    assert notification_types, "Expected core notification transports to be registered"
    for type_info in notification_types:
        assert type_info.display_name
    assert any(t.base_transport for t in notification_types) or all(
        t.base_transport is None for t in notification_types
    )

    for group in response.groups:
        for type_info in group.types:
            assert type_info.type_name
            assert type_info.display_name


@pytest.mark.asyncio
async def test_installed_plugins_response_is_json_serializable() -> None:
    response = await settings_router.get_installed_plugins()
    response.model_dump_json()  # must not raise


def test_installed_plugins_route_is_operator_gated() -> None:
    rule = lookup_permission("GET", "/settings/plugins")
    assert rule is not None, "Missing RBAC rule for GET /settings/plugins"
    assert rule.policy == "roles"
    assert rule.required_roles == OPERATOR_ROLES
