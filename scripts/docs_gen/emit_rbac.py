# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the RBAC permission reference from the action and route registries.

Reads the loaded registries (rather than parsing the YAML directly) so the
page reflects exactly what ``RBACMiddleware`` enforces: actions come from
:func:`apps.api.auth.permissions.get_all_actions` /
:func:`~apps.api.auth.permissions.get_action_routes`, routes and their policy
names from :func:`~apps.api.auth.permissions.get_all_permissions` /
:func:`~apps.api.auth.permissions.get_yaml_policy_name`. The page is organized
by action - one section per resource, one entry per ``resource:verb`` - which
is the unit administrators allocate under Settings → Permissions.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from scripts.docs_gen.common import code_span, escape_markup, finalize, page_header, table

if TYPE_CHECKING:
    from apps.api.auth.permissions import ActionPermission, RoutePermission

OUTPUT = "docs/reference/rbac.md"
SOURCES = [
    "apps/api/auth/actions.yaml",
    "apps/api/auth/routes.yaml",
    "apps/api/auth/permissions.py",
    # Extensions shipped with the platform bring their own actions and routes.
    "extensions/registry/src/hegemony_registry/permissions.py",
]

#: Presentation order of the policy legend, least to most privileged, then the
#: target-org and structural policies. Names the registry knows but this tuple
#: does not are appended alphabetically, so nothing is ever dropped.
_POLICY_ORDER = (
    "public",
    "authenticated",
    "viewer",
    "auditor",
    "operator",
    "editor",
    "approver",
    "admin",
    "org_member",
    "org_admin",
    "service",
    "custom",
    "disabled",
)


def _methods_label(methods: frozenset[str] | None) -> str:
    """Render the methods a rule applies to (``*`` means all methods)."""
    if not methods:
        return "*"
    return ", ".join(sorted(methods))


def _grant_wording(policy: str, roles: Iterable[str]) -> str:
    """Describe who a policy type grants, as a lowercase clause.

    Target-org policies authorize against the organization named by the
    route's ``{org_ref}`` path parameter, not the caller's realm roles, so
    "granted to roles" would misread as a global grant.
    """
    roles = sorted(roles)
    if policy == "target_org_roles":
        if roles:
            listed = ", ".join(code_span(r) for r in roles)
            requirement = f"the {listed} membership role in that organization"
        else:
            requirement = "any membership in that organization"
        return (
            "authorized against the organization named by the route's "
            f"{code_span('{org_ref}')} parameter: platform admins always pass; "
            f"otherwise the caller needs {requirement}"
        )
    if policy == "roles":
        return "granted to roles " + ", ".join(code_span(r) for r in roles)
    if policy == "public":
        return "no authentication required"
    if policy == "authenticated":
        return "any authenticated caller"
    if policy == "service":
        return (
            "the platform's own services, each with the access token of its own "
            f"Keycloak client ({code_span('hegemony-worker')}, "
            f"{code_span('hegemony-scheduler')}), on the routes "
            f"{code_span('apps/api/auth/internal_access.yaml')} lists for its kind: "
            f"the scheduler on {code_span('internal:scheduler')} and "
            f"{code_span('internal:platform_configuration')}, a worker on every other "
            f"internal route and on {code_span('internal:platform_configuration')} "
            "(not checked when auth is disabled)"
        )
    if policy == "custom":
        return "the endpoint authenticates the caller itself"
    if policy == "disabled":
        return (
            "nobody — the endpoint is switched off for every caller, platform "
            "admins included, until an administrator assigns another policy"
        )
    return f"policy type {code_span(policy)}"


def _rules_grant_wording(rules: Iterable[RoutePermission]) -> str:
    """Grant wording for the flattened rules of one action (or one policy)."""
    rules = list(rules)
    policies = {rule.policy for rule in rules}
    roles: set[str] = set()
    for rule in rules:
        roles.update(rule.required_roles or frozenset())
    if len(policies) != 1:
        # A consistent registry never mixes policy types under one name.
        return "mixed policies: " + ", ".join(code_span(p) for p in sorted(policies))
    return _grant_wording(policies.pop(), roles)


def _sentence(clause: str) -> str:
    """Capitalize a wording clause for use as a table cell."""
    return clause[:1].upper() + clause[1:]


def _policy_sort_key(name: str) -> tuple[int, str]:
    order = _POLICY_ORDER.index(name) if name in _POLICY_ORDER else len(_POLICY_ORDER)
    return order, name


def _action_section(action: ActionPermission, routes: list[RoutePermission]) -> str:
    """Render one action: heading, description, default policy and its routes."""
    from apps.api.auth.permissions import PINNED_ACTIONS, UNDISABLEABLE_ACTIONS

    if action.key in PINNED_ACTIONS:
        note = " Pinned: no override may reallocate this action or pin one of its routes."
    elif action.key in UNDISABLEABLE_ACTIONS:
        note = (
            " Reallocatable but never disableable: the console loads it before it can render "
            "anything, so switching it off would leave no way back to the permission editor."
        )
    else:
        note = ""
    # Step-up authentication: say which routes need a fresh sign-in, in a
    # column of their own only where some do and some do not.
    flagged = [rule for rule in routes if rule.step_up]
    if flagged and len(flagged) == len(routes):
        note += " Every route needs a fresh sign-in (step-up authentication)."
        flagged = []
    elif flagged:
        note += " The routes marked below need a fresh sign-in (step-up authentication)."
    if flagged:
        headers: tuple[str, ...] = ("Methods", "Path", "Fresh sign-in")
        rows: list[tuple[str, ...]] = [
            (
                _methods_label(rule.methods),
                code_span(rule.path_pattern),
                "yes" if rule.step_up else "",
            )
            for rule in routes
        ]
    else:
        headers = ("Methods", "Path")
        rows = [(_methods_label(rule.methods), code_span(rule.path_pattern)) for rule in routes]
    return (
        f"### {code_span(action.key)}\n"
        "\n"
        f"{escape_markup(action.description)}\n"
        "\n"
        f"Default policy: {code_span(action.policy_name)} — {_rules_grant_wording(routes)}."
        + note
        + "\n\n"
        + table(headers, rows)
    )


def render() -> str:
    """Render the RBAC reference page grouped by resource and action."""
    from apps.api.auth.permissions import (
        IMMUTABLE_POLICY_NAMES,
        OVERRIDABLE_POLICY_NAMES,
        OVERRIDE_CACHE_TTL_SECONDS,
        PINNED_ACTIONS,
        UNDISABLEABLE_ACTIONS,
        ActionPermission,
        get_action_routes,
        get_all_actions,
        get_all_permissions,
        get_yaml_policy_name,
    )

    actions = get_all_actions()
    rules = get_all_permissions()

    # Policy legend: every assignable policy name. Wording comes from the
    # flattened rules that carry the policy; a policy no action uses by
    # default (still selectable as an override) is described through the
    # same name -> policy-type/roles mapping the registry applies.
    rules_by_policy: dict[str, list[RoutePermission]] = {}
    for rule in rules:
        rules_by_policy.setdefault(get_yaml_policy_name(rule), []).append(rule)
    legend_rows: list[tuple[str, str, str]] = []
    for name in sorted(OVERRIDABLE_POLICY_NAMES | IMMUTABLE_POLICY_NAMES, key=_policy_sort_key):
        if name in rules_by_policy:
            wording = _rules_grant_wording(rules_by_policy[name])
        else:
            probe = ActionPermission(
                key=f"legend:{name}",
                resource="legend",
                verb=name,
                policy_name=name,
                description=name,
            )
            wording = _grant_wording(probe.policy, probe.required_roles)
        overridable = "yes" if name in OVERRIDABLE_POLICY_NAMES else "no (structural)"
        legend_rows.append((code_span(name), _sentence(wording), overridable))

    by_resource: dict[str, list[ActionPermission]] = {}
    for action in actions:
        by_resource.setdefault(action.resource, []).append(action)

    sections: list[str] = []
    for resource, resource_actions in by_resource.items():
        blocks = [f"## {code_span(resource)}\n"]
        blocks.extend(
            _action_section(action, get_action_routes(action.key)) for action in resource_actions
        )
        sections.append("\n".join(blocks))

    # The registry loader tags every rule with an action; this section appears
    # only if an untagged rule ever reaches the enforced table, so nothing
    # enforced is silently absent from this page.
    unassigned = [rule for rule in rules if rule.action is None]
    if unassigned:
        rows = [
            (
                _methods_label(rule.methods),
                code_span(rule.path_pattern),
                code_span(get_yaml_policy_name(rule)),
            )
            for rule in unassigned
        ]
        sections.append(
            "## Routes without an action\n\n" + table(("Methods", "Path", "Policy"), rows)
        )

    body = (
        "# Permissions (RBAC)\n"
        "\n"
        f"Every API route belongs to exactly one **action** - a {code_span('resource:verb')} "
        f"key such as {code_span('flow:view')} or {code_span('run:trigger')} - declared in "
        f"{code_span('apps/api/auth/actions.yaml')} with a default policy and a "
        f"description. {code_span('apps/api/auth/routes.yaml')} maps every route to its "
        f"action, and the loader in {code_span('apps/api/auth/permissions.py')} flattens "
        "the two files into the rule table that "
        f"{code_span('RBACMiddleware')} enforces on every request (most specific path "
        "wins). A route's default policy is its action's policy. This page lists the "
        f"{len(actions)} actions across {len(by_resource)} resources, in registry "
        f"order, with the {len(rules)} route rules they cover.\n"
        "\n"
        "Administrators change who may do what at runtime under "
        "**Settings → Permissions**, which has two tabs:\n"
        "\n"
        "- **Actions** allocates a whole action to a policy; every route of the "
        f"action follows (stored in {code_span('permission_action_overrides')}).\n"
        "- **Routes** pins a single method and path to a policy as an escape hatch; "
        "a route override wins over its action "
        f"(stored in {code_span('permission_overrides')}).\n"
        "\n"
        "The policy in effect for a request is resolved as route override → action "
        "override → action default. Structural policies cannot be overridden at "
        "either layer, the pinned "
        + ", ".join(code_span(key) for key in sorted(PINNED_ACTIONS))
        + " keeps its default policy so no override can hand the permission matrix "
        "to a lower role, and a target-org policy can only be assigned where every "
        f"affected route carries an {code_span('{org_ref}')} parameter. One "
        f"override target is not a role: {code_span('disabled')} switches the "
        "action or route off for every caller until an administrator assigns "
        "another policy. No action may declare it as its default, and "
        + ", ".join(code_span(key) for key in sorted(UNDISABLEABLE_ACTIONS))
        + " refuses it at both layers so the console can always load and reach "
        "this editor to undo it. Overrides "
        "are audited, applied immediately on the API instance that saved them and "
        f"within {OVERRIDE_CACHE_TTL_SECONDS} s on every other instance, and "
        "surfaced by the same endpoints that power that page "
        f"({code_span('GET /settings/permissions/actions')} and "
        f"{code_span('GET /settings/permissions')}). Both override layers "
        "round-trip through [configuration exchange](configuration-exchange.md) "
        f"as the {code_span('permission_action_overrides')} and "
        f"{code_span('permission_overrides')} bundle sections. The OpenAPI schema "
        "carries the effective security requirement per operation.\n"
        "\n"
        "Some routes also need **step-up authentication**: a caller the policy "
        "admits must have signed in within "
        f"{code_span('HEGEMONY_STEP_UP_MAX_AGE_SECONDS')}, and personal access "
        "tokens and service accounts are refused. They are marked under their "
        f"action below (the {code_span('step_up')} field in "
        f"{code_span('apps/api/auth/actions.yaml')}). The marks are the "
        "default: an administrator switches step-up authentication per action "
        "in the **Fresh sign-in** column of the Actions tab (stored in "
        f"{code_span('permission_step_up_overrides')}), except for the pinned "
        + ", ".join(code_span(key) for key in sorted(PINNED_ACTIONS))
        + ". The column shows on how many of an action's routes it asks; the "
        "action's route list marks which ones. See [Step-up authentication]"
        "(../architecture/auth.md#step-up-authentication).\n"
        "\n"
        "## Policies\n"
        "\n"
        + table(("Policy", "Who it grants", "Overridable"), legend_rows)
        + "\n"
        + "\n".join(sections)
    )
    return finalize(page_header(SOURCES) + "\n" + body)
