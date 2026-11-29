# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""RBAC registry assertions for inventory provider routes."""

from apps.api.auth.permissions import ADMIN_ROLES, OPERATOR_ROLES, lookup_permission


def _assert_roles(method: str, path: str, expected_roles: frozenset[str]) -> None:
    rule = lookup_permission(method, path)
    assert rule is not None, f"Missing RBAC rule for {method} {path}"
    assert rule.policy == "roles"
    assert rule.required_roles == expected_roles


def test_inventory_operator_routes_are_operator_gated() -> None:
    _assert_roles("GET", "/inventory/provider-types", OPERATOR_ROLES)
    _assert_roles("GET", "/inventory/object-types", OPERATOR_ROLES)
    _assert_roles("GET", "/inventory/objects/ip_prefix", OPERATOR_ROLES)
    _assert_roles("GET", "/inventory/objects/ip_prefix/some-id", OPERATOR_ROLES)
    _assert_roles("GET", "/inventory/plugins", OPERATOR_ROLES)


def test_device_overlay_route_is_operator_gated() -> None:
    """A NOC engineer may annotate a provider device without device:manage (admin)."""
    _assert_roles("PATCH", "/devices/00000000-0000-4000-8000-000000000001/overlay", OPERATOR_ROLES)


def test_inventory_admin_routes_are_admin_gated() -> None:
    _assert_roles("GET", "/inventory/provider-inventory", ADMIN_ROLES)
    _assert_roles("GET", "/inventory/providers", ADMIN_ROLES)
    _assert_roles("GET", "/inventory/providers/netbox:primary", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers", ADMIN_ROLES)
    _assert_roles("PATCH", "/inventory/providers/netbox:primary", ADMIN_ROLES)
    _assert_roles("DELETE", "/inventory/providers/netbox:primary", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers/netbox:primary/restore", ADMIN_ROLES)
    _assert_roles("DELETE", "/inventory/providers/netbox:primary/permanent", ADMIN_ROLES)
    _assert_roles("DELETE", "/inventory/providers/netbox:demo-netbox/permanent", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers/netbox:primary/purge-inventory", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers/netbox:demo-netbox/purge-inventory", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers/netbox:primary/test-connection", ADMIN_ROLES)
    _assert_roles("POST", "/inventory/providers/netbox:primary/sync", ADMIN_ROLES)
    _assert_roles("GET", "/inventory/providers/netbox:primary/sync-history", ADMIN_ROLES)
