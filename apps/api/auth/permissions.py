# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Centralized Route Permission Registry for RBAC.

Authorization is declared in two YAML files next to this module:

- ``actions.yaml`` — the ACTION registry. An action is a ``resource:verb`` key
  (``flow:view``, ``run:trigger``, ``secret:manage``) with a default policy and
  a human-readable description. Actions are the unit administrators allocate
  to roles.
- ``routes.yaml`` — the ROUTE map. Every API route belongs to exactly one
  action; a route's default policy is its action's policy.

At import time both files are loaded and flattened into ``ROUTE_PERMISSIONS``,
a list of :class:`RoutePermission` rules — the same shape the middleware has
always consumed — so enforcement, the capabilities endpoint, the docs generator
and configuration exchange are unaffected by the two-level declaration.

Runtime overrides come in two layers, both persisted in the database and cached
in-process (see :func:`refresh_permission_overrides_cache`):

1. **Action overrides** (``permission_action_overrides``): reallocate an action
   to a different policy — every route of that action follows.
2. **Route overrides** (``permission_overrides``): pin a single method+path to a
   policy, taking precedence over its action. The escape hatch.

Resolution order for a request: route override → action override → action
default. ``public``, ``service`` and ``custom`` policies are structural and
never overridable at either layer.

One override target is not a role at all: ``disabled`` turns the action or
route off, and the middleware then refuses every caller. It is override-only —
no registry default may be ``disabled`` — and the recovery path is protected:
``permission:manage`` is pinned so the editor itself accepts no override, and
the actions in :data:`UNDISABLEABLE_ACTIONS` (the identity and capability
lookups the console loads first) may be reallocated but never switched off. A
platform admin can therefore always reach the editor and assign a different
policy to switch the endpoint back on.

Key components:
- ActionPermission / ACTION_PERMISSIONS: the action registry
- RoutePermission / ROUTE_PERMISSIONS: the flattened route registry
- lookup_permission(): find the effective rule for a request

Design principles:
1. Fail closed: unmatched routes require authentication by default
2. Explicit > implicit: every route has an explicit entry (asserted by tests)
3. Most specific wins: longer path patterns take precedence
4. Easy to audit: two small YAML files, one action per capability
"""

import asyncio
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError

from ..models import PermissionActionOverride, PermissionOverride, PermissionStepUpOverride

logger = logging.getLogger(__name__)

# Policy types for route protection
PolicyType = Literal[
    "public",
    "authenticated",
    "roles",
    "service",
    "custom",
    "target_org_roles",
    "disabled",
]


@dataclass(frozen=True)
class RoutePermission:
    """Defines the permission requirements for a route or set of routes.

    Attributes:
        path_pattern: FastAPI-style path pattern (e.g., "/api/runs/{id}")
        policy: The type of protection applied to this route
        methods: HTTP methods this rule applies to (None = all methods)
        required_roles: Roles required when policy is "roles" (any role is sufficient)
        name: Optional human-readable name for debugging/logging
        priority: Higher priority rules are checked first (default 0)
        action: The ``resource:verb`` action this route belongs to (None for
            ad-hoc rules constructed outside the registry, e.g. in tests)
        step_up: The route needs step-up authentication: a caller who passes
            the policy must also have signed in recently (see
            ``RBACMiddleware._enforce_step_up``). A policy override keeps it; the
            action's step-up override may change it (:func:`resolve_step_up`).
    """

    path_pattern: str
    policy: PolicyType
    methods: frozenset[str] | None = None
    required_roles: frozenset[str] = field(default_factory=frozenset)
    name: str | None = None
    priority: int = 0
    action: str | None = None
    step_up: bool = False

    def __post_init__(self) -> None:
        """Validate the permission configuration."""
        if self.policy == "roles" and not self.required_roles:
            raise ValueError(
                f"RoutePermission '{self.name or self.path_pattern}' has policy='roles' "
                "but no required_roles specified"
            )


@dataclass(frozen=True)
class ActionPermission:
    """One allocatable capability: a ``resource:verb`` key with a default policy.

    Attributes:
        key: The full action key, e.g. ``flow:view``.
        resource: The noun before the colon (``flow``).
        verb: The capability after the colon (``view``).
        policy_name: Default policy name from ``actions.yaml`` (``viewer``,
            ``operator``, ``admin``, ``service``, ...).
        description: Operator-facing one-line description.
        step_up_all: Every route of the action needs step-up authentication
            (``step_up: true`` in ``actions.yaml``).
        step_up_routes: The ``(METHOD, path)`` pairs that need it when only
            some routes do (``step_up:`` followed by a list of route entries).
    """

    key: str
    resource: str
    verb: str
    policy_name: str
    description: str
    step_up_all: bool = False
    step_up_routes: frozenset[tuple[str, str]] = field(default_factory=frozenset)

    @property
    def policy(self) -> PolicyType:
        """The policy type this action's default policy maps to."""
        return _POLICY_MAP[self.policy_name][0]

    @property
    def required_roles(self) -> frozenset[str]:
        """The role set this action's default policy grants."""
        return _POLICY_MAP[self.policy_name][1]


# Role sets for common access levels (matching existing dependencies.py)
ADMIN_ROLES = frozenset({"admin"})
EDITOR_ROLES = frozenset({"admin", "editor"})
OPERATOR_ROLES = frozenset({"admin", "editor", "operator"})
APPROVER_ROLES = frozenset({"admin", "approver"})
AUDITOR_ROLES = frozenset({"admin", "editor", "operator", "auditor"})
VIEWER_ROLES = frozenset({"admin", "editor", "operator", "auditor", "viewer"})

# Map YAML policy names to (policy_type, required_roles)
_POLICY_MAP: dict[str, tuple[PolicyType, frozenset[str]]] = {
    "public": ("public", frozenset()),
    "authenticated": ("authenticated", frozenset()),
    "service": ("service", frozenset()),
    "custom": ("custom", frozenset()),
    "viewer": ("roles", VIEWER_ROLES),
    "auditor": ("roles", AUDITOR_ROLES),
    "operator": ("roles", OPERATOR_ROLES),
    "editor": ("roles", EDITOR_ROLES),
    "approver": ("roles", APPROVER_ROLES),
    "admin": ("roles", ADMIN_ROLES),
    # Target-org policies: authorization is evaluated against the organization
    # named by the route's {org_ref} path parameter (not the caller's active
    # org). Platform admins always pass; org_member requires any membership in
    # the target org, org_admin the admin membership role.
    "org_member": ("target_org_roles", frozenset()),
    "org_admin": ("target_org_roles", frozenset({"admin"})),
    # Kill switch: the middleware refuses every caller, including platform
    # admins. Only an override may set it (never a registry default), and only
    # a platform admin reallocating the action or route brings the endpoint
    # back — PINNED_ACTIONS and UNDISABLEABLE_ACTIONS keep that path open.
    "disabled": ("disabled", frozenset()),
}

#: Policy that denies every caller. Assignable only as an override.
DISABLED_POLICY_NAME = "disabled"

# Policies the admin editor and configuration exchange may persist as
# overrides. Public/service/custom routes remain deliberately immutable.
OVERRIDABLE_POLICY_NAMES = frozenset(
    {
        "authenticated",
        "viewer",
        "auditor",
        "operator",
        "editor",
        "approver",
        "admin",
        "org_member",
        "org_admin",
        "disabled",
    }
)
TARGET_ORG_POLICY_NAMES = frozenset({"org_member", "org_admin"})
# Structural policies: never overridable at either layer.
IMMUTABLE_POLICY_NAMES = frozenset({"public", "service", "custom"})

#: Actions no override may reallocate, at either layer. Handing the permission
#: matrix itself to a lower role would let that role widen every other action,
#: so ``permission:manage`` always keeps its default policy.
PINNED_ACTIONS = frozenset({"permission:manage"})

#: Actions that may be reallocated but never switched off. The console loads
#: the caller's identity and capabilities through ``auth:me`` before it can
#: render anything, so disabling it would leave no way to reach the editor and
#: undo the override. ``permission:manage`` needs no entry here: it is pinned
#: outright, so it accepts no override at all.
UNDISABLEABLE_ACTIONS = frozenset({"auth:me"})

# ``resource:verb`` — lowercase snake_case on both sides.
ACTION_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$")

_ACTIONS_YAML = Path(__file__).parent / "actions.yaml"
_ROUTES_YAML = Path(__file__).parent / "routes.yaml"


def _compile_path_pattern(pattern: str) -> re.Pattern[str]:
    """Convert a FastAPI-style path pattern to a regex.

    Converts {param} segments into regex groups that match path segments.
    Example: "/runs/{run_id}/events" -> "^/runs/[^/]+/events$"

    Args:
        pattern: FastAPI path pattern with {param} placeholders

    Returns:
        Compiled regex pattern anchored with ^ and $
    """
    # Escape regex special characters except { and }
    escaped = re.escape(pattern)
    # Replace escaped \{...\} with regex to match path segments
    regex_pattern = re.sub(r"\\{[^}]+\\}", r"[^/]+", escaped)
    return re.compile(f"^{regex_pattern}$")


@lru_cache(maxsize=256)
def _get_compiled_pattern(pattern: str) -> re.Pattern[str]:
    """Get or create a compiled regex for a path pattern (cached)."""
    return _compile_path_pattern(pattern)


def extract_path_param(pattern: str, path: str, name: str) -> str | None:
    """Extract the value a concrete ``path`` supplies for ``{name}`` in ``pattern``.

    Used by target-org policies to pull the ``org_ref`` segment out of a
    matched route. Returns None when the pattern has no such parameter or the
    segment counts do not line up.
    """
    pattern_segments = pattern.strip("/").split("/")
    path_segments = path.strip("/").split("/")
    if len(pattern_segments) != len(path_segments):
        return None
    placeholder = "{" + name + "}"
    for pattern_segment, path_segment in zip(pattern_segments, path_segments, strict=True):
        if pattern_segment == placeholder:
            return path_segment
    return None


def match_rule(method: str, path: str, rule: RoutePermission) -> bool:
    """Check if a request matches a permission rule.

    Args:
        method: HTTP method (GET, POST, etc.)
        path: Request path
        rule: Permission rule to check

    Returns:
        True if the request matches this rule
    """
    # Check method constraint
    if rule.methods is not None and method.upper() not in rule.methods:
        return False

    # Check path pattern
    compiled = _get_compiled_pattern(rule.path_pattern)
    return bool(compiled.match(path))


def _with_policy(rule: RoutePermission, policy_name: str) -> RoutePermission:
    """Return a copy of ``rule`` carrying ``policy_name`` instead of its default."""
    policy_type, required_roles = _POLICY_MAP[policy_name]
    return replace(rule, policy=policy_type, required_roles=required_roles)


def resolve_override_policy_name(method: str, rule: RoutePermission) -> str | None:
    """Return the override policy name in effect for ``rule``, if any.

    Precedence: route override (method + path) → action override → none.
    Structural policies (public/internal/custom) are never overridden, and an
    override naming an unknown policy is ignored. Reads the in-process
    snapshot only; returns None when no snapshot has been loaded yet.
    """
    snapshot = _overrides_snapshot
    if snapshot is None:
        return None
    if get_yaml_policy_name(rule) in IMMUTABLE_POLICY_NAMES or rule.action in PINNED_ACTIONS:
        return None
    policy_name = snapshot.overrides.get((method.upper(), rule.path_pattern))
    if policy_name is None and rule.action is not None:
        policy_name = snapshot.action_overrides.get(rule.action)
    if policy_name is None or policy_name not in _POLICY_MAP:
        return None
    if policy_name == DISABLED_POLICY_NAME and rule.action in UNDISABLEABLE_ACTIONS:
        return None
    return policy_name


#: Methods that only read. A step-up override that asks for a fresh sign-in
#: asks on every other method of the action.
_READ_METHODS = frozenset({"GET", "HEAD"})


def is_step_up_editable(action: ActionPermission) -> bool:
    """Whether an administrator may switch step-up authentication for ``action``.

    Step-up asks a person to sign in again, so an action whose policy signs
    nobody in (public, service, custom) cannot ask. A pinned action keeps
    what the registry declares: ``permission:manage`` guards this very
    switch, and turning its step-up off would let a session left open turn
    every other one off.
    """
    return action.policy_name not in IMMUTABLE_POLICY_NAMES and action.key not in PINNED_ACTIONS


def step_up_with_override(rule: RoutePermission, method: str, required: bool | None) -> bool:
    """Whether ``method`` on ``rule`` needs step-up under an action's override.

    ``None`` is no override: the registry's mark. ``False`` asks on no route.
    ``True`` asks on every route that changes something (any method but GET
    and HEAD), and keeps the routes the registry marks.
    """
    if required is None:
        return rule.step_up
    if not required:
        return False
    return rule.step_up or method.upper() not in _READ_METHODS


def resolve_step_up(method: str, rule: RoutePermission) -> bool:
    """Whether a request for ``method`` on ``rule`` needs step-up authentication.

    The registry's mark, unless the cached snapshot holds a step-up override
    for the rule's action (see :func:`step_up_with_override`). An override on
    an action that may not be switched is ignored.
    """
    snapshot = _overrides_snapshot
    if snapshot is None or rule.action is None:
        return rule.step_up
    required = snapshot.step_up_overrides.get(rule.action)
    if required is None:
        return rule.step_up
    action = ACTION_PERMISSIONS.get(rule.action)
    if action is None or not is_step_up_editable(action):
        return rule.step_up
    return step_up_with_override(rule, method, required)


def lookup_permission(method: str, path: str) -> RoutePermission | None:
    """Find the effective permission rule for a request.

    Rules are pre-sorted by priority (desc) and path length (desc), so the first
    match is the most specific. Route and action overrides from the cached
    snapshot are folded in (see :func:`resolve_override_policy_name`), and so
    is the action's step-up override (see :func:`resolve_step_up`).

    Args:
        method: HTTP method
        path: Request path

    Returns:
        Matching RoutePermission or None if no rule matches
    """
    # Normalize method
    method = method.upper()

    # Handle HEAD as GET
    if method == "HEAD":
        method = "GET"

    # ROUTE_PERMISSIONS is pre-sorted, so first match wins
    for rule in ROUTE_PERMISSIONS:
        if match_rule(method, path, rule):
            override = resolve_override_policy_name(method, rule)
            if override is not None:
                rule = _with_policy(rule, override)
            step_up = resolve_step_up(method, rule)
            if step_up != rule.step_up:
                rule = replace(rule, step_up=step_up)
            return rule

    return None


def _parse_route_entry(entry: str) -> tuple[frozenset[str], str]:
    """Parse a route entry like 'GET,POST /path/{id}' into (methods, path).

    Args:
        entry: Route entry string from YAML

    Returns:
        Tuple of (frozenset of methods, path pattern)
    """
    parts = entry.strip().split(maxsplit=1)
    if len(parts) != 2:
        raise ValueError(f"Invalid route entry: {entry}")

    methods_str, path = parts
    methods = frozenset(m.strip().upper() for m in methods_str.split(","))
    return methods, path


def _parse_step_up(
    key: str, policy_name: str, spec: Any
) -> tuple[bool, frozenset[tuple[str, str]]]:
    """Read an action's ``step_up`` field: ``true``, or a list of its route entries.

    Returns ``(every route, the (METHOD, path) pairs named)``. Step-up asks a
    person to sign in again, so an action whose policy establishes no person
    (public, service, custom) cannot ask for it.
    """
    if spec is None or spec is False:
        return False, frozenset()
    if policy_name in IMMUTABLE_POLICY_NAMES:
        raise ValueError(
            f"Action '{key}' in actions.yaml cannot ask for step_up: its policy "
            f"'{policy_name}' signs no person in"
        )
    if spec is True:
        return True, frozenset()
    if not isinstance(spec, list) or not spec or not all(isinstance(e, str) for e in spec):
        raise ValueError(
            f"step_up for action '{key}' in actions.yaml must be true or a list of route entries"
        )
    pairs: set[tuple[str, str]] = set()
    for entry in spec:
        methods, path = _parse_route_entry(entry)
        pairs.update((method, path) for method in methods)
    return False, frozenset(pairs)


def _build_action_registry(config: dict[str, Any]) -> dict[str, ActionPermission]:
    """Validate the ``actions.yaml`` mapping and build the action registry.

    Every key must be ``resource:verb``; every entry must name a known policy
    and carry a non-empty description. ``step_up`` is optional (see
    :func:`_parse_step_up`). Insertion order is preserved so the registry
    reads in the same grouped order as the file.
    """
    if not isinstance(config, dict):
        raise ValueError("actions.yaml must be a mapping of action keys to definitions")

    actions: dict[str, ActionPermission] = {}
    for key, spec in config.items():
        if not isinstance(key, str) or not ACTION_KEY_RE.match(key):
            raise ValueError(
                f"Invalid action key in actions.yaml: {key!r} (expected 'resource:verb')"
            )
        if not isinstance(spec, dict):
            raise ValueError(f"Action '{key}' in actions.yaml must be a mapping")
        policy_name = spec.get("policy")
        if policy_name not in _POLICY_MAP:
            raise ValueError(f"Unknown policy for action '{key}' in actions.yaml: {policy_name!r}")
        if policy_name == DISABLED_POLICY_NAME:
            raise ValueError(
                f"Action '{key}' in actions.yaml cannot default to "
                f"'{DISABLED_POLICY_NAME}': it is an override-only kill switch"
            )
        description = spec.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"Action '{key}' in actions.yaml needs a description")
        unknown = set(spec) - {"policy", "description", "step_up"}
        if unknown:
            raise ValueError(
                f"Unknown field(s) for action '{key}' in actions.yaml: {sorted(unknown)}"
            )
        step_up_all, step_up_routes = _parse_step_up(key, policy_name, spec.get("step_up"))
        resource, verb = key.split(":", 1)
        actions[key] = ActionPermission(
            key=key,
            resource=resource,
            verb=verb,
            policy_name=policy_name,
            description=description.strip(),
            step_up_all=step_up_all,
            step_up_routes=step_up_routes,
        )
    return actions


def _build_route_permissions(
    config: dict[str, Any], actions: dict[str, ActionPermission]
) -> list[RoutePermission]:
    """Flatten the ``routes.yaml`` mapping into route rules.

    Every route inherits its action's policy, and its step-up flag where the
    action asks for one. Unknown actions, duplicate routes, actions with no
    routes, and a ``step_up`` list naming a route the action does not have (or
    only some methods of one entry) are all configuration errors.
    """
    if not isinstance(config, dict):
        raise ValueError("routes.yaml must be a mapping of action keys to route lists")

    permissions: list[RoutePermission] = []
    seen_route_keys: set[tuple[tuple[str, ...], str]] = set()
    used_actions: set[str] = set()

    for action_key, routes in config.items():
        action = actions.get(action_key)
        if action is None:
            raise ValueError(f"routes.yaml references unknown action: {action_key!r}")
        if not isinstance(routes, list) or not routes:
            raise ValueError(f"Action '{action_key}' in routes.yaml must list at least one route")
        used_actions.add(action_key)
        step_up_matched: set[tuple[str, str]] = set()

        for entry in routes:
            methods, path = _parse_route_entry(entry)
            flagged = {m for m in methods if (m, path) in action.step_up_routes}
            if flagged and flagged != methods:
                raise ValueError(
                    f"step_up for action '{action_key}' names only some methods of the "
                    f"route entry '{entry}' in routes.yaml: split the entry"
                )
            step_up_matched.update((m, path) for m in flagged)

            route_key = (tuple(sorted(methods)), path)
            if route_key in seen_route_keys:
                methods_str = ",".join(route_key[0])
                raise ValueError(
                    "Duplicate route permission entry in routes.yaml: "
                    f"action='{action_key}' methods='{methods_str}' path='{path}'"
                )
            seen_route_keys.add(route_key)

            # Determine priority based on path specificity
            # Routes with more specific patterns (e.g., /sites/tree vs /sites/{id}) get higher priority
            priority = 1 if not path.endswith("}") and "/" in path[1:] else 0

            permissions.append(
                RoutePermission(
                    path_pattern=path,
                    policy=action.policy,
                    methods=methods,
                    required_roles=action.required_roles,
                    name=action_key,
                    priority=priority,
                    action=action_key,
                    step_up=action.step_up_all or bool(flagged),
                )
            )

        unmatched = action.step_up_routes - step_up_matched
        if unmatched:
            listed = ", ".join(f"{m} {p}" for m, p in sorted(unmatched))
            raise ValueError(
                f"step_up for action '{action_key}' names route(s) the action does not "
                f"have in routes.yaml: {listed}"
            )

    unused = set(actions) - used_actions
    if unused:
        raise ValueError(
            f"Actions declared in actions.yaml but mapped to no route in routes.yaml: {sorted(unused)}"
        )

    return permissions


def _sort_permissions(permissions: list[RoutePermission]) -> list[RoutePermission]:
    """Sort permissions by priority and path length for most specific match first.

    Pre-sorting at load time avoids sorting on every request.
    """
    return sorted(
        permissions,
        key=lambda r: (r.priority, len(r.path_pattern)),
        reverse=True,
    )


def _segments_overlap(a: str, b: str) -> bool:
    """Whether one path segment can match both pattern segments."""
    if "{" not in a and "{" not in b:
        return a == b
    if "{" in a and "{" in b:
        return True
    pattern, literal = (a, b) if "{" in a else (b, a)
    return bool(_compile_path_pattern(pattern).match(literal))


def _patterns_overlap(a: str, b: str) -> bool:
    """Whether some concrete path matches both FastAPI-style path patterns."""
    a_segments = a.strip("/").split("/")
    b_segments = b.strip("/").split("/")
    if len(a_segments) != len(b_segments):
        return False
    return all(_segments_overlap(x, y) for x, y in zip(a_segments, b_segments, strict=True))


# Path converters whose values never contain "/": the permission matcher
# reads every placeholder as one segment, so a converter that spans segments
# (``path``) would let a request reach a route no rule describes.
_SEGMENT_CONVERTERS = frozenset({"str", "int", "float", "uuid"})
_CONVERTER_RE = re.compile(r"{[^}:]+:([^}]+)}")


def unsupported_converter(path: str) -> str | None:
    """The first path converter in ``path`` that can match across segments, or None."""
    for converter in _CONVERTER_RE.findall(path):
        if converter.strip() not in _SEGMENT_CONVERTERS:
            return converter.strip()
    return None


def may_be_org_scoped(path: str, extension_prefixes: Sequence[str] | None = None) -> bool:
    """Whether some concrete path matching the pattern classifies as org-scoped.

    :func:`~apps.api.auth.org_scope.classify_route` sees the concrete URL at
    request time, so a placeholder in the leading segments
    (``/{scope}/settings``) can resolve under an organization prefix
    (``/devices/settings``) even though the template itself classifies as
    platform-scoped. ``extension_prefixes`` replaces the running extensions'
    own organization prefixes (see :func:`classify_route`).
    """
    from .org_scope import ORG_EXCEPTIONS, ORG_PREFIXES, classify_route, extension_org_prefixes

    if extension_prefixes is None:
        extension_prefixes = extension_org_prefixes()
    if classify_route(path, extension_prefixes) != "platform":
        return True
    segments = path.strip("/").split("/")
    for prefix in (*ORG_PREFIXES, *ORG_EXCEPTIONS, *extension_prefixes):
        prefix_segments = prefix.strip("/").split("/")
        if len(segments) >= len(prefix_segments) and all(
            _segments_overlap(a, b) for a, b in zip(prefix_segments, segments, strict=False)
        ):
            return True
    return False


def _route_entries(routes_config: dict[str, Any]) -> list[tuple[frozenset[str], str]]:
    """Every ``(methods, path)`` a ``routes.yaml``-shaped mapping declares."""
    return [
        _parse_route_entry(entry)
        for entries in routes_config.values()
        for entry in (entries or [])
        if isinstance(entry, str)
    ]


#: Path namespaces the platform keeps for itself: an extension's organization
#: prefix may not lie in one or contain one, even where no route is declared
#: yet. (Platform-scoped there: worker and webhook callbacks, the switch,
#: sign-in, the platform admin's surfaces.)
PLATFORM_NAMESPACES: tuple[str, ...] = (
    "/api",
    "/api-tokens",
    "/audit-logs",
    "/auth",
    "/bff",
    "/extensions",
    "/hooks",
    "/internal",
    "/orgs",
    "/permissions",
    "/platform",
    "/settings",
)


def _within(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` or lies under it, segment by segment."""
    return path == prefix or path.startswith(prefix + "/")


def _org_prefix_problem(
    prefix: str, taken_routes: list[tuple[frozenset[str], str]], taken_prefixes: Sequence[str]
) -> str | None:
    """Why an extension may not own the organization prefix ``prefix``, or None.

    Under its prefix every route is organization-scoped, where an
    organization admin satisfies an ``admin`` action. So the prefix must not
    meet the platform's own namespaces, the organization prefixes already
    taken, or any route already declared, which would change scope under it.
    """
    from .org_scope import ORG_EXCEPTIONS, ORG_PREFIXES

    for other in (*PLATFORM_NAMESPACES, *ORG_PREFIXES, *ORG_EXCEPTIONS, *taken_prefixes):
        if _within(prefix, other) or _within(other, prefix):
            return f"its organization prefix {prefix} overlaps {other}"
    prefix_segments = prefix.strip("/").split("/")
    for _methods, path in taken_routes:
        segments = path.strip("/").split("/")
        if len(segments) >= len(prefix_segments) and all(
            _segments_overlap(a, b) for a, b in zip(prefix_segments, segments, strict=False)
        ):
            return f"its organization prefix {prefix} covers the declared route {path}"
    return None


def _extension_route_problem(
    own_routes: dict[str, list[str]],
    taken_routes: list[tuple[frozenset[str], str]],
    *,
    own_actions: Mapping[str, Any] | None = None,
    own_prefixes: Sequence[str] = (),
    taken_prefixes: Sequence[str] = (),
) -> str | None:
    """Why an extension's declared routes cannot join the registry, or None.

    The extension's organization prefixes must fit (:func:`_org_prefix_problem`).
    A route under one of them is organization-scoped, so its action must
    name a role-based policy: a public, service or custom route cannot
    resolve an organization. Every other route must be platform-scoped for
    every path it can match, its own prefixes and the earlier extensions'
    (``taken_prefixes``) included. No route may use a path converter that
    spans segments, and its pattern must not overlap, for the same method, a
    route already declared or one of the extension's own routes under
    another of its actions. An overlapping, more specific rule would win the
    permission lookup while another handler, mounted first, still serves
    the request. Overlaps within one action share its policy and are allowed.
    """
    for prefix in own_prefixes:
        problem = _org_prefix_problem(prefix, taken_routes, taken_prefixes)
        if problem is not None:
            return problem
    known_prefixes = (*taken_prefixes, *own_prefixes)
    # (methods, path, action); None marks a route declared before this extension.
    checked: list[tuple[frozenset[str], str, str | None]] = [
        (methods, path, None) for methods, path in taken_routes
    ]
    for action_key, entries in own_routes.items():
        for entry in entries:
            methods, path = _parse_route_entry(entry)
            converter = unsupported_converter(path)
            if converter is not None:
                return (
                    f"its route {entry} uses the path converter :{converter}, which the "
                    "permission check cannot follow"
                )
            if any(_within(path, prefix) for prefix in own_prefixes):
                action = (own_actions or {}).get(action_key)
                policy = action.get("policy") if isinstance(action, Mapping) else None
                if policy in IMMUTABLE_POLICY_NAMES:
                    return (
                        f"its route {entry} is under its organization prefix but its action "
                        f"{action_key} is {policy}, which cannot resolve an organization"
                    )
            elif may_be_org_scoped(path, known_prefixes):
                return f"its route {entry} can resolve under an organization-scoped prefix"
            for taken_methods, taken_path, taken_action in checked:
                if taken_action == action_key:
                    continue
                if methods & taken_methods and _patterns_overlap(path, taken_path):
                    return f"its route {entry} overlaps the declared route {taken_path}"
            checked.append((methods, path, action_key))
    return None


def _merge_extension_permissions(
    actions_config: dict[str, Any], routes_config: dict[str, Any], extensions: list[Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Add each extension's actions and routes to the platform's, refusing misfits.

    An extension brings its own actions (``actions.yaml`` shape) and the
    routes that use them (``routes.yaml`` shape). It is refused, with the
    reason, and the others still merge, when an action key is already taken,
    a route names an action the extension did not declare, a route is not
    platform-scoped or overlaps one already declared (see
    :func:`_extension_route_problem`), or the merged registry would not build
    (an unknown policy, an action without routes). ``extensions`` are
    ``InstalledExtension`` values, taken in order; refused ones are reported
    through ``refuse_extension``.
    """
    from packages.core.extensions import refuse_extension

    merged_actions = dict(actions_config)
    merged_routes = dict(routes_config)
    # The organization prefixes of the extensions merged so far.
    merged_prefixes: list[str] = []
    for installed in extensions:
        extension = installed.extension
        problem: str | None = None
        own_actions: dict[str, Any] = {}
        own_routes: dict[str, list[str]] = {}
        own_prefixes: list[str] = []
        try:
            own_actions = dict(extension.actions)
            own_routes = {key: list(routes) for key, routes in extension.routes.items()}
            own_prefixes = list(extension.org_prefixes)
            taken = sorted(set(own_actions) & set(merged_actions))
            foreign = sorted(set(own_routes) - set(own_actions))
            if taken:
                problem = f"its action(s) {', '.join(taken)} are already declared"
            elif foreign:
                problem = f"its routes use action(s) it does not declare: {', '.join(foreign)}"
            else:
                problem = _extension_route_problem(
                    own_routes,
                    _route_entries(merged_routes),
                    own_actions=own_actions,
                    own_prefixes=own_prefixes,
                    taken_prefixes=merged_prefixes,
                )
            if problem is None:
                candidate_actions = {**merged_actions, **own_actions}
                candidate_routes = {**merged_routes, **own_routes}
                _build_route_permissions(
                    candidate_routes, _build_action_registry(candidate_actions)
                )
        except (TypeError, ValueError) as exc:
            problem = str(exc)
        if problem is not None:
            refuse_extension(extension.id, f"its permissions do not fit: {problem}")
            continue
        merged_actions.update(own_actions)
        merged_routes.update(own_routes)
        merged_prefixes.extend(own_prefixes)
    return merged_actions, merged_routes


def _load_registries() -> tuple[dict[str, ActionPermission], list[RoutePermission]]:
    """Build the action and route registries: the YAML files plus installed extensions."""
    from packages.core.extensions import installed_extensions

    with open(_ACTIONS_YAML) as f:
        actions_config = yaml.safe_load(f)
    with open(_ROUTES_YAML) as f:
        routes_config = yaml.safe_load(f)
    # The platform's own files must build on their own: a mistake there is
    # the platform's, never blamed on an extension.
    _build_route_permissions(routes_config, _build_action_registry(actions_config))
    actions_config, routes_config = _merge_extension_permissions(
        actions_config, routes_config, installed_extensions()
    )
    actions = _build_action_registry(actions_config)
    return actions, _build_route_permissions(routes_config, actions)


# Load both registries at module import time
ACTION_PERMISSIONS: dict[str, ActionPermission]
_ROUTE_RULES: list[RoutePermission]
ACTION_PERMISSIONS, _ROUTE_RULES = _load_registries()
ROUTE_PERMISSIONS: list[RoutePermission] = _sort_permissions(_ROUTE_RULES)
del _ROUTE_RULES


@dataclass(frozen=True)
class PermissionOverridesSnapshot:
    """Immutable snapshot of permission overrides loaded from DB.

    Attributes:
        loaded_at_monotonic: monotonic time when snapshot was built
        expires_at_monotonic: monotonic time when snapshot should be considered expired
        overrides: mapping of (METHOD, path) -> yaml_policy_name (route layer)
        orphaned_count: route rows that did not match a compatible editable route
        action_overrides: mapping of action key -> yaml_policy_name (action layer)
        orphaned_action_count: action rows that did not match a compatible action
        step_up_overrides: mapping of action key -> whether it asks for step-up
    """

    loaded_at_monotonic: float
    expires_at_monotonic: float
    overrides: dict[tuple[str, str], str]
    orphaned_count: int
    action_overrides: dict[str, str] = field(default_factory=dict)
    orphaned_action_count: int = 0
    step_up_overrides: dict[str, bool] = field(default_factory=dict)


# Module-level cache for overrides
_overrides_snapshot: PermissionOverridesSnapshot | None = None
_overrides_refresh_lock = asyncio.Lock()
OVERRIDE_CACHE_TTL_SECONDS = 30


def get_all_permissions() -> list[RoutePermission]:
    """Get all registered route permissions.

    Returns a copy of the permissions list for safe iteration.
    """
    return list(ROUTE_PERMISSIONS)


def get_all_actions() -> list[ActionPermission]:
    """Get all registered actions in declaration (grouped) order."""
    return list(ACTION_PERMISSIONS.values())


def get_action(key: str) -> ActionPermission | None:
    """Return the action registered under ``key``, or None."""
    return ACTION_PERMISSIONS.get(key)


def get_action_routes(key: str) -> list[RoutePermission]:
    """Return every route rule that belongs to action ``key`` (registry order)."""
    return [rule for rule in ROUTE_PERMISSIONS if rule.action == key]


def get_registered_permission(method: str, path: str) -> RoutePermission | None:
    """Return the exact registry rule for an override method/path key."""
    method = "GET" if method.upper() == "HEAD" else method.upper()
    for rule in ROUTE_PERMISSIONS:
        if rule.path_pattern == path and (rule.methods is None or method in rule.methods):
            return rule
    return None


def get_permission_summary() -> dict[str, list[str]]:
    """Get a summary of all permissions grouped by policy type.

    Returns:
        Dict mapping policy type to list of path patterns
    """
    summary: dict[str, list[str]] = {}
    for perm in ROUTE_PERMISSIONS:
        policy = perm.policy
        if policy not in summary:
            summary[policy] = []
        methods_str = ",".join(sorted(perm.methods or {"*"}))
        summary[policy].append(f"[{methods_str}] {perm.path_pattern}")
    return summary


def get_yaml_route_keys() -> set[tuple[str, str]]:
    """Return set of (METHOD, path_pattern) pairs present in the registry.

    If a rule has methods=None (applies to all), include a wildcard entry
    with method="*" so overrides for any method are considered non-orphan.
    """
    keys: set[tuple[str, str]] = set()
    for perm in ROUTE_PERMISSIONS:
        if perm.methods is None:
            keys.add(("*", perm.path_pattern))
        else:
            for m in perm.methods:
                keys.add((m.upper(), perm.path_pattern))
    return keys


def get_yaml_policy_name(rule: RoutePermission) -> str:
    """Reverse-map a RoutePermission back to its YAML policy name.

    See techspec mapping rules in the admin-authz-permissions-editor spec.
    """
    if rule.policy == "public":
        return "public"
    if rule.policy == "authenticated":
        return "authenticated"
    if rule.policy == "service":
        return "service"
    if rule.policy == "custom":
        return "custom"
    if rule.policy == "disabled":
        return DISABLED_POLICY_NAME
    if rule.policy == "target_org_roles":
        return "org_admin" if rule.required_roles else "org_member"
    if rule.policy == "roles":
        rr = rule.required_roles
        if rr == VIEWER_ROLES:
            return "viewer"
        if rr == AUDITOR_ROLES:
            return "auditor"
        if rr == OPERATOR_ROLES:
            return "operator"
        if rr == EDITOR_ROLES:
            return "editor"
        if rr == APPROVER_ROLES:
            return "approver"
        if rr == ADMIN_ROLES:
            return "admin"
    # Fallback to 'custom' when mapping is ambiguous
    return "custom"


def is_action_editable(action: ActionPermission) -> bool:
    """Whether ``action`` may be reallocated: an editable default policy and not pinned."""
    return action.policy_name in OVERRIDABLE_POLICY_NAMES and action.key not in PINNED_ACTIONS


def is_route_editable(rule: RoutePermission) -> bool:
    """Whether ``rule`` may be pinned to another policy.

    Its default policy must be editable and its action must not be pinned: a
    route override is the escape hatch below the action layer, so it must not
    reopen what the action layer refuses.
    """
    return (
        get_yaml_policy_name(rule) in OVERRIDABLE_POLICY_NAMES and rule.action not in PINNED_ACTIONS
    )


def is_permission_override_compatible(rule: RoutePermission, policy: str) -> bool:
    """Return whether the policy is a supported override for this rule.

    Target-org policies require an {org_ref} path parameter because the
    middleware authorizes against that concrete organization. Other editable
    policies may intentionally tighten or relax any editable route; a pinned
    action's routes accept none, and the routes of an undisableable action
    accept every policy except the kill switch.
    """
    if not is_route_editable(rule):
        return False
    if policy not in OVERRIDABLE_POLICY_NAMES:
        return False
    if policy == DISABLED_POLICY_NAME and rule.action in UNDISABLEABLE_ACTIONS:
        return False
    return policy not in TARGET_ORG_POLICY_NAMES or "{org_ref}" in rule.path_pattern


def is_action_override_compatible(action: ActionPermission, policy: str) -> bool:
    """Return whether ``policy`` is a supported override for every route of ``action``.

    Mirrors :func:`is_permission_override_compatible` at the action layer: the
    action's default policy must be editable, the target policy must be
    editable, an undisableable action refuses the kill switch, and a target-org
    policy is accepted only when every route of the action carries an
    ``{org_ref}`` parameter.
    """
    if not is_action_editable(action):
        return False
    if policy not in OVERRIDABLE_POLICY_NAMES:
        return False
    if policy == DISABLED_POLICY_NAME and action.key in UNDISABLEABLE_ACTIONS:
        return False
    if policy in TARGET_ORG_POLICY_NAMES:
        return all("{org_ref}" in rule.path_pattern for rule in get_action_routes(action.key))
    return True


def get_effective_action_policy_name(action: ActionPermission) -> str:
    """Return the policy name currently in effect for ``action`` (override or default).

    Applies the same guards as :func:`resolve_override_policy_name`, so a
    stored row that the resolver would ignore — one naming a pinned action, or
    disabling an undisableable one — never shows up as the effective policy.
    """
    snapshot = _overrides_snapshot
    if snapshot is None or action.key in PINNED_ACTIONS:
        return action.policy_name
    override = snapshot.action_overrides.get(action.key)
    if override is None or override not in _POLICY_MAP:
        return action.policy_name
    if override == DISABLED_POLICY_NAME and action.key in UNDISABLEABLE_ACTIONS:
        return action.policy_name
    return override


_MISSING_RELATION_RE = re.compile(r'relation "[^"]+" does not exist')


def is_missing_table_error(exc: ProgrammingError) -> bool:
    """True when ``exc`` is PostgreSQL's undefined_table error (SQLSTATE 42P01).

    Only that case means "migrations not applied yet"; any other
    ``ProgrammingError`` (a dropped column, a privilege problem, malformed
    SQL) must surface instead of silently serving the registry defaults.
    """
    origin = exc.orig
    for attribute in ("sqlstate", "pgcode"):
        if getattr(origin, attribute, None) == "42P01":
            return True
    return _MISSING_RELATION_RE.search(str(origin if origin is not None else exc)) is not None


async def _load_override_rows(session_factory, model):
    """Load every row of an override table, or None when the table is absent.

    Each table is read on its own session so a missing table (migrations not
    yet applied) does not poison the transaction used for the other. Only an
    undefined table reads as empty; other statement errors propagate.
    """
    async with session_factory() as session:
        try:
            result = await session.execute(select(model))
            return result.scalars().all()
        except ProgrammingError as e:
            if not is_missing_table_error(e):
                raise
            logger.warning("%s table not present yet: %s", model.__tablename__, e)
            return None


async def refresh_permission_overrides_cache(session_factory) -> bool:
    """Refresh in-memory cache of permission overrides from DB.

    session_factory is expected to be SQLAlchemy async_sessionmaker or callable
    returning an async session (like async_session_factory from db.py).

    Loads the route-level and the action-level override tables and the
    step-up overrides. Uses an
    asyncio.Lock to prevent concurrent refreshes from clobbering each other.

    Returns True if the cache was successfully refreshed, False otherwise.
    """
    global _overrides_snapshot

    async with _overrides_refresh_lock:
        loaded = time.monotonic()
        expires = loaded + OVERRIDE_CACHE_TTL_SECONDS

        try:
            route_rows = await _load_override_rows(session_factory, PermissionOverride)
            action_rows = await _load_override_rows(session_factory, PermissionActionOverride)
            step_up_rows = await _load_override_rows(session_factory, PermissionStepUpOverride)
        except Exception as e:
            # DB unavailable - do not clobber existing snapshot
            logger.warning("Failed to refresh permission overrides cache: %s", e)
            return False

        overrides: dict[tuple[str, str], str] = {}
        orphaned = 0
        for row in route_rows or ():
            key = (row.method.upper(), row.path)
            rule = get_registered_permission(*key)
            if rule is not None and is_permission_override_compatible(rule, row.policy):
                overrides[key] = row.policy
            else:
                orphaned += 1

        action_overrides: dict[str, str] = {}
        orphaned_actions = 0
        for row in action_rows or ():
            action = get_action(row.action)
            if action is not None and is_action_override_compatible(action, row.policy):
                action_overrides[row.action] = row.policy
            else:
                orphaned_actions += 1

        step_up_overrides: dict[str, bool] = {}
        for row in step_up_rows or ():
            action = get_action(row.action)
            if action is not None and is_step_up_editable(action):
                step_up_overrides[row.action] = bool(row.required)

        _overrides_snapshot = PermissionOverridesSnapshot(
            loaded_at_monotonic=loaded,
            expires_at_monotonic=expires,
            overrides=overrides,
            orphaned_count=orphaned,
            action_overrides=action_overrides,
            orphaned_action_count=orphaned_actions,
            step_up_overrides=step_up_overrides,
        )
        return True
