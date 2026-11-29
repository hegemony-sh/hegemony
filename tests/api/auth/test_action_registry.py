# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the two-level RBAC registry (actions.yaml + routes.yaml).

Covers:
- the flattened route registry is policy-identical to the pre-refactor flat
  ``permissions.yaml`` (fixtures/route_policy_snapshot.yaml) — the refactor is
  a zero-behaviour-change regrouping;
- structural invariants of the action registry (key format, descriptions,
  every action has routes, every route has a known action);
- override precedence: route override > action override > action default;
- action-override compatibility rules;
- the ``disabled`` kill switch: override-only, never a registry default.
"""

from pathlib import Path

import pytest
import yaml

from apps.api.auth import permissions as permissions_module
from apps.api.auth.permissions import (
    ACTION_KEY_RE,
    ACTION_PERMISSIONS,
    DISABLED_POLICY_NAME,
    IMMUTABLE_POLICY_NAMES,
    UNDISABLEABLE_ACTIONS,
    ActionPermission,
    PermissionOverridesSnapshot,
    _build_action_registry,
    _build_route_permissions,
    get_action,
    get_action_routes,
    get_all_actions,
    get_all_permissions,
    get_effective_action_policy_name,
    get_yaml_policy_name,
    is_action_override_compatible,
    is_permission_override_compatible,
    lookup_permission,
)

SNAPSHOT = Path(__file__).parent / "fixtures" / "route_policy_snapshot.yaml"

# Routes added together with the action layer; they did not exist in the
# flat registry the snapshot was taken from.
ROUTES_ADDED_WITH_ACTION_LAYER = {
    # Asking a provider to describe its own instance. Under inventory_provider:manage
    # rather than the lighter :test, because unlike a connection test it changes what
    # the provider may go on to sync.
    ("POST", "/inventory/providers/{provider_id}/discover"),
    ("GET", "/settings/permissions/actions"),
    ("PUT", "/settings/permissions/actions/override"),
    ("DELETE", "/settings/permissions/actions/override"),
    # The per-action switch for step-up authentication, added later.
    ("PUT", "/settings/permissions/actions/step-up"),
    ("DELETE", "/settings/permissions/actions/step-up"),
}


def _expand(entry: str) -> list[tuple[str, str]]:
    methods, path = entry.split(maxsplit=1)
    return [(m.strip().upper(), path) for m in methods.split(",")]


def _snapshot_policies() -> dict[tuple[str, str], str]:
    config = yaml.safe_load(SNAPSHOT.read_text())
    policies: dict[tuple[str, str], str] = {}
    for policy_name, entries in config.items():
        for entry in entries:
            for key in _expand(entry):
                assert key not in policies, f"duplicate in snapshot: {key}"
                policies[key] = policy_name
    return policies


def _registry_policies() -> dict[tuple[str, str], str]:
    policies: dict[tuple[str, str], str] = {}
    for rule in get_all_permissions():
        assert rule.methods is not None, rule
        for method in rule.methods:
            policies[(method, rule.path_pattern)] = get_yaml_policy_name(rule)
    return policies


def _action(key: str) -> ActionPermission:
    action = get_action(key)
    assert action is not None, f"unknown action {key}"
    return action


def _policy_of(method: str, path: str) -> str:
    rule = lookup_permission(method, path)
    assert rule is not None, f"no rule for {method} {path}"
    return get_yaml_policy_name(rule)


def _snapshot(
    *,
    routes: dict[tuple[str, str], str] | None = None,
    actions: dict[str, str] | None = None,
) -> PermissionOverridesSnapshot:
    return PermissionOverridesSnapshot(
        loaded_at_monotonic=0.0,
        expires_at_monotonic=1e12,
        overrides=routes or {},
        orphaned_count=0,
        action_overrides=actions or {},
        orphaned_action_count=0,
    )


def _minimal_actions() -> dict[str, ActionPermission]:
    """A valid one-action registry for exercising ``routes.yaml`` validation."""
    return _build_action_registry(
        {"flow:view": {"policy": "viewer", "description": "Browse flows."}}
    )


# =============================================================================
# Equivalence with the flat registry
# =============================================================================


class TestEquivalenceWithFlatRegistry:
    def test_every_snapshot_route_keeps_its_policy(self):
        expected = _snapshot_policies()
        actual = _registry_policies()

        missing = sorted(set(expected) - set(actual))
        assert not missing, f"Routes dropped from the registry: {missing}"

        changed = sorted(
            (key, expected[key], actual[key]) for key in expected if expected[key] != actual[key]
        )
        assert not changed, f"Route policies changed by the action regrouping: {changed}"

    def test_only_known_routes_were_added(self):
        extra = set(_registry_policies()) - set(_snapshot_policies())
        assert extra == ROUTES_ADDED_WITH_ACTION_LAYER

    def test_added_routes_are_admin_only(self):
        actual = _registry_policies()
        for key in ROUTES_ADDED_WITH_ACTION_LAYER:
            assert actual[key] == "admin", key


# =============================================================================
# Registry invariants
# =============================================================================


class TestActionRegistryInvariants:
    def test_action_keys_are_resource_verb(self):
        for action in get_all_actions():
            assert ACTION_KEY_RE.match(action.key), action.key
            assert action.key == f"{action.resource}:{action.verb}"

    def test_every_action_has_a_description(self):
        for action in get_all_actions():
            assert action.description.strip(), action.key

    def test_every_action_has_routes_and_every_route_has_an_action(self):
        for action in get_all_actions():
            assert get_action_routes(action.key), f"{action.key} maps to no route"
        for rule in get_all_permissions():
            assert rule.action in ACTION_PERMISSIONS, rule

    def test_routes_inherit_their_action_policy(self):
        for rule in get_all_permissions():
            assert rule.action is not None, rule
            assert get_yaml_policy_name(rule) == _action(rule.action).policy_name, rule

    def test_unknown_action_in_routes_is_rejected(self):
        actions = _build_action_registry(
            {"flow:view": {"policy": "viewer", "description": "Browse flows."}}
        )
        with pytest.raises(ValueError, match="unknown action"):
            _build_route_permissions({"flow:edit": ["POST /flows"]}, actions)

    def test_action_without_routes_is_rejected(self):
        actions = _build_action_registry(
            {
                "flow:view": {"policy": "viewer", "description": "Browse flows."},
                "flow:manage": {"policy": "operator", "description": "Edit flows."},
            }
        )
        with pytest.raises(ValueError, match="mapped to no route"):
            _build_route_permissions({"flow:view": ["GET /flows"]}, actions)

    @pytest.mark.parametrize(
        "key",
        ["flow", "Flow:view", "flow:View", "flow:view:extra", "flow-x:view", ":view", "flow:"],
    )
    def test_malformed_action_keys_are_rejected(self, key):
        with pytest.raises(ValueError, match="Invalid action key"):
            _build_action_registry({key: {"policy": "viewer", "description": "x"}})

    def test_unknown_policy_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown policy"):
            _build_action_registry({"flow:view": {"policy": "root", "description": "x"}})

    def test_missing_description_is_rejected(self):
        with pytest.raises(ValueError, match="needs a description"):
            _build_action_registry({"flow:view": {"policy": "viewer", "description": " "}})

    def test_unknown_action_field_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown field"):
            _build_action_registry(
                {"flow:view": {"policy": "viewer", "description": "x", "roles": ["admin"]}}
            )


# =============================================================================
# Loader shape validation
# =============================================================================


class TestLoaderShapeValidation:
    """Malformed YAML shapes are rejected with a pointed ValueError."""

    @pytest.mark.parametrize(
        "config",
        [
            ["flow:view"],
            [{"flow:view": {"policy": "viewer", "description": "x"}}],
            "flow:view",
            None,
        ],
        ids=["list-of-keys", "list-of-mappings", "string", "empty-document"],
    )
    def test_actions_root_must_be_a_mapping(self, config):
        with pytest.raises(ValueError, match="actions.yaml must be a mapping of action keys"):
            _build_action_registry(config)

    @pytest.mark.parametrize(
        "spec",
        ["viewer", ["viewer"], None, 42],
        ids=["string", "list", "null", "int"],
    )
    def test_action_spec_must_be_a_mapping(self, spec):
        with pytest.raises(
            ValueError, match="Action 'flow:view' in actions.yaml must be a mapping"
        ):
            _build_action_registry({"flow:view": spec})

    @pytest.mark.parametrize(
        "config",
        [["GET /flows"], [{"flow:view": ["GET /flows"]}], "flow:view", None],
        ids=["list-of-entries", "list-of-mappings", "string", "empty-document"],
    )
    def test_routes_root_must_be_a_mapping(self, config):
        with pytest.raises(ValueError, match="routes.yaml must be a mapping of action keys"):
            _build_route_permissions(config, _minimal_actions())

    @pytest.mark.parametrize(
        "routes",
        [[], "GET /flows", None, {"GET": "/flows"}],
        ids=["empty-list", "string-instead-of-list", "null", "mapping"],
    )
    def test_action_routes_must_be_a_non_empty_list(self, routes):
        with pytest.raises(
            ValueError, match="Action 'flow:view' in routes.yaml must list at least one route"
        ):
            _build_route_permissions({"flow:view": routes}, _minimal_actions())

    @pytest.mark.parametrize(
        "entry",
        ["/flows", "GET", "  /flows  ", ""],
        ids=["path-only", "method-only", "padded-path-only", "blank"],
    )
    def test_route_entry_without_method_is_rejected(self, entry):
        with pytest.raises(ValueError, match="Invalid route entry"):
            _build_route_permissions({"flow:view": [entry]}, _minimal_actions())


# =============================================================================
# Override precedence
# =============================================================================


class TestOverridePrecedence:
    def test_no_snapshot_returns_defaults(self, monkeypatch):
        monkeypatch.setattr(permissions_module, "_overrides_snapshot", None)
        rule = lookup_permission("GET", "/flows")
        assert rule is not None
        assert get_yaml_policy_name(rule) == "viewer"
        assert rule.action == "flow:view"

    def test_action_override_applies_to_every_route_of_the_action(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module, "_overrides_snapshot", _snapshot(actions={"flow:view": "operator"})
        )
        for route in get_action_routes("flow:view"):
            assert route.methods is not None
            for method in route.methods:
                # Substitute a concrete segment for every path parameter.
                concrete = route.path_pattern
                while "{" in concrete:
                    start = concrete.index("{")
                    end = concrete.index("}", start)
                    concrete = concrete[:start] + "x" + concrete[end + 1 :]
                effective = lookup_permission(method, concrete)
                assert effective is not None
                assert effective.action == "flow:view"
                assert get_yaml_policy_name(effective) == "operator", (method, concrete)

    def test_action_override_leaves_other_actions_alone(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module, "_overrides_snapshot", _snapshot(actions={"flow:view": "operator"})
        )
        rule = lookup_permission("GET", "/runs")
        assert rule is not None
        assert get_yaml_policy_name(rule) == "viewer"

    def test_route_override_wins_over_action_override(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(routes={("GET", "/flows"): "admin"}, actions={"flow:view": "operator"}),
        )
        assert _policy_of("GET", "/flows") == "admin"
        # Sibling route of the same action follows the action override.
        assert _policy_of("GET", "/flows/abc") == "operator"

    @pytest.mark.parametrize(
        ("method", "path", "action"),
        [
            ("GET", "/health", "system:health"),  # public
            ("POST", "/internal/runs", "internal:run_callbacks"),  # internal
            ("GET", "/runs/abc/monitors/stream", "run:stream"),  # custom
        ],
    )
    def test_structural_policies_ignore_overrides(self, monkeypatch, method, path, action):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(routes={(method, path): "admin"}, actions={action: "admin"}),
        )
        rule = lookup_permission(method, path)
        assert rule is not None
        assert rule.action == action
        assert get_yaml_policy_name(rule) in IMMUTABLE_POLICY_NAMES

    def test_unknown_override_policy_is_ignored(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module, "_overrides_snapshot", _snapshot(actions={"flow:view": "root"})
        )
        assert _policy_of("GET", "/flows") == "viewer"

    def test_effective_action_policy_name(self, monkeypatch):
        action = _action("flow:view")
        monkeypatch.setattr(permissions_module, "_overrides_snapshot", None)
        assert get_effective_action_policy_name(action) == "viewer"
        monkeypatch.setattr(
            permissions_module, "_overrides_snapshot", _snapshot(actions={"flow:view": "admin"})
        )
        assert get_effective_action_policy_name(action) == "admin"


# =============================================================================
# Action-override compatibility
# =============================================================================


class TestActionOverrideCompatibility:
    def test_role_policies_are_interchangeable(self):
        assert is_action_override_compatible(_action("flow:view"), "admin")
        assert is_action_override_compatible(_action("flow:purge"), "viewer")

    @pytest.mark.parametrize("key", ["system:health", "internal:run_callbacks", "run:stream"])
    def test_structural_actions_are_not_editable(self, key):
        assert not is_action_override_compatible(_action(key), "admin")

    def test_target_org_policy_requires_org_ref_on_every_route(self):
        assert is_action_override_compatible(_action("org:view"), "org_admin")
        assert is_action_override_compatible(_action("org_member:manage"), "org_member")
        assert not is_action_override_compatible(_action("flow:view"), "org_member")

    def test_unknown_target_policy_is_rejected(self):
        assert not is_action_override_compatible(_action("flow:view"), "public")
        assert not is_action_override_compatible(_action("flow:view"), "service")

    def test_pinned_action_is_not_editable_at_either_layer(self):
        """permission:manage keeps admin: neither the action nor any of its
        routes accepts an override, in either direction."""
        action = _action("permission:manage")
        assert action.policy_name == "admin"
        for policy in ("viewer", "operator", "admin"):
            assert not is_action_override_compatible(action, policy)
        routes = get_action_routes("permission:manage")
        assert routes
        for rule in routes:
            assert not is_permission_override_compatible(rule, "viewer")
            assert not is_permission_override_compatible(rule, "admin")


# =============================================================================
# The "disabled" kill switch
# =============================================================================


class TestDisabledPolicy:
    """``disabled`` turns an action or route off; only an override may set it."""

    def test_no_action_defaults_to_disabled(self):
        assert all(a.policy_name != DISABLED_POLICY_NAME for a in get_all_actions())

    def test_registry_rejects_disabled_as_a_default(self):
        with pytest.raises(ValueError, match="override-only kill switch"):
            _build_action_registry(
                {"flow:view": {"policy": DISABLED_POLICY_NAME, "description": "d"}}
            )

    def test_action_override_disables_every_route_of_the_action(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(actions={"flow:view": DISABLED_POLICY_NAME}),
        )
        rule = lookup_permission("GET", "/flows")
        assert rule is not None
        assert rule.policy == "disabled"
        assert get_yaml_policy_name(rule) == DISABLED_POLICY_NAME
        assert rule.required_roles == frozenset()

    def test_route_override_disables_one_route_only(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(routes={("GET", "/flows"): DISABLED_POLICY_NAME}),
        )
        assert _policy_of("GET", "/flows") == DISABLED_POLICY_NAME
        assert _policy_of("GET", "/flows/abc") == "viewer"

    def test_a_disabled_route_is_re_enabled_by_assigning_another_policy(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(
                routes={("GET", "/flows"): "operator"},
                actions={"flow:view": DISABLED_POLICY_NAME},
            ),
        )
        # The route override outranks the disabled action.
        assert _policy_of("GET", "/flows") == "operator"

    def test_structural_policies_cannot_be_disabled(self, monkeypatch):
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(
                routes={("GET", "/health"): DISABLED_POLICY_NAME},
                actions={"system:health": DISABLED_POLICY_NAME},
            ),
        )
        assert _policy_of("GET", "/health") == "public"

    def test_the_permission_editor_cannot_be_disabled(self, monkeypatch):
        """The escape hatch: an admin can always reach the editor to undo this."""
        action = _action("permission:manage")
        assert not is_action_override_compatible(action, DISABLED_POLICY_NAME)
        routes = get_action_routes("permission:manage")
        assert routes
        for rule in routes:
            assert not is_permission_override_compatible(rule, DISABLED_POLICY_NAME)
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(actions={"permission:manage": DISABLED_POLICY_NAME}),
        )
        for rule in routes:
            effective = lookup_permission(next(iter(rule.methods or {"GET"})), rule.path_pattern)
            assert effective is not None
            assert get_yaml_policy_name(effective) == "admin"

    def test_disabled_is_assignable_on_ordinary_actions_and_routes(self):
        assert is_action_override_compatible(_action("flow:view"), DISABLED_POLICY_NAME)
        rule = lookup_permission("GET", "/flows")
        assert rule is not None
        assert is_permission_override_compatible(rule, DISABLED_POLICY_NAME)

    def test_disabled_needs_no_org_ref(self):
        """Unlike target-org policies, the kill switch fits any editable route."""
        assert is_action_override_compatible(_action("flow:view"), DISABLED_POLICY_NAME)
        assert not is_action_override_compatible(_action("flow:view"), "org_member")


class TestUndisableableActions:
    """The console's recovery path stays reachable however overrides are set."""

    def test_the_registry_knows_every_undisableable_action(self):
        for key in UNDISABLEABLE_ACTIONS:
            assert get_action(key) is not None, key

    @pytest.mark.parametrize("key", sorted(UNDISABLEABLE_ACTIONS))
    def test_undisableable_actions_refuse_the_kill_switch(self, key):
        action = _action(key)
        assert not is_action_override_compatible(action, DISABLED_POLICY_NAME)
        for rule in get_action_routes(key):
            assert not is_permission_override_compatible(rule, DISABLED_POLICY_NAME)

    @pytest.mark.parametrize("key", sorted(UNDISABLEABLE_ACTIONS))
    def test_undisableable_actions_are_still_reallocatable(self, key):
        """Only the kill switch is refused; tightening or relaxing still works."""
        action = _action(key)
        assert is_action_override_compatible(action, "admin")
        assert is_action_override_compatible(action, "viewer")

    @pytest.mark.parametrize("key", sorted(UNDISABLEABLE_ACTIONS))
    def test_a_stored_disabled_row_is_ignored(self, key, monkeypatch):
        """Defence in depth: a row that slipped past the guard never enforces."""
        rules = get_action_routes(key)
        assert rules
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(
                routes={
                    (method, rule.path_pattern): DISABLED_POLICY_NAME
                    for rule in rules
                    for method in (rule.methods or frozenset({"GET"}))
                },
                actions={key: DISABLED_POLICY_NAME},
            ),
        )
        for rule in rules:
            for method in rule.methods or frozenset({"GET"}):
                effective = lookup_permission(method, rule.path_pattern)
                assert effective is not None
                assert effective.policy != "disabled", (method, rule.path_pattern)

    def test_the_console_can_still_load_and_reach_the_editor(self, monkeypatch):
        """The whole point: identity, capabilities and the editor survive."""
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            _snapshot(
                actions={
                    "auth:me": DISABLED_POLICY_NAME,
                    "permission:manage": DISABLED_POLICY_NAME,
                },
            ),
        )
        assert _policy_of("GET", "/auth/me") == "authenticated"
        assert _policy_of("GET", "/auth/capabilities") == "authenticated"
        assert _policy_of("GET", "/settings/permissions") == "admin"
        assert _policy_of("PUT", "/settings/permissions/actions/override") == "admin"
