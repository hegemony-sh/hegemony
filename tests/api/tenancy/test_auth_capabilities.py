# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``GET /auth/capabilities`` computes per-route access from the real RBAC.

The UI gates create/mutate controls on this instead of hardcoding role names,
so the decision here must match what the middleware would enforce: effective
org roles for org-scoped routes, realm roles for platform routes.
"""

import types
from typing import Any

import pytest

from apps.api.auth.principal import Principal
from apps.api.routers.auth import get_capabilities
from apps.api.tenancy import OrgContext


def _request_with_org(org_ctx):
    return types.SimpleNamespace(state=types.SimpleNamespace(org=org_ctx))


def _principal(**over):
    defaults: dict[str, Any] = dict(
        sub="kc-user",
        username="u",
        email=None,
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )
    defaults.update(over)
    return Principal(**defaults)


def _org_ctx(role, *, platform_admin=False):
    return OrgContext(
        org_id=__import__("uuid").uuid4(),
        org_slug="acme",
        org_name="Acme",
        role=role,
        is_platform_admin=platform_admin,
    )


def _can(items, method, path):
    for it in items:
        if it.method == method and it.path == path:
            return it.allowed
    raise AssertionError(f"route {method} {path} not in capabilities")


@pytest.mark.asyncio
async def test_org_roles_are_derived_from_actual_policy_not_assumptions():
    """Reads follow the route's real policy — e.g. creating a secret is admin,
    not operator, so an operator can read but not create it."""
    operator = await get_capabilities(_request_with_org(_org_ctx("operator")), _principal())
    op_items = operator.items
    assert _can(op_items, "GET", "/secrets") is True  # viewer-level read
    assert _can(op_items, "POST", "/secrets") is False  # POST /secrets is admin

    admin = await get_capabilities(_request_with_org(_org_ctx("admin")), _principal())
    assert _can(admin.items, "POST", "/secrets") is True


@pytest.mark.asyncio
async def test_org_viewer_cannot_write_but_can_read():
    principal = _principal()
    body = await get_capabilities(_request_with_org(_org_ctx("viewer")), principal)
    items = body.items
    assert _can(items, "GET", "/secrets") is True
    assert _can(items, "POST", "/secrets") is False


@pytest.mark.asyncio
async def test_org_admin_role_does_not_grant_platform_routes():
    """An org admin who is not a realm admin cannot reach platform routes."""
    principal = _principal(realm_roles=["operator"])  # not realm admin
    body = await get_capabilities(_request_with_org(_org_ctx("admin")), principal)
    items = body.items
    # /settings/* is platform-scoped → decided by realm roles, not org role.
    assert _can(items, "POST", "/settings/secrets-backends") is False


@pytest.mark.asyncio
async def test_items_say_which_kind_of_role_the_policy_names():
    """``scope`` tells the UI whether a refusal needs an org or a platform role.

    Both routes below carry the ``admin`` policy, but on the platform-scoped
    one the organization's admin role does not count, and the lock tooltip
    must not send an organization admin looking for a role they already hold.
    """
    principal = _principal(realm_roles=["operator"])
    body = await get_capabilities(_request_with_org(_org_ctx("admin")), principal)
    by_route = {(it.method, it.path): it for it in body.items}

    org_route = by_route[("POST", "/secrets")]
    platform_route = by_route[("POST", "/settings/secrets-backends")]
    assert org_route.policy == platform_route.policy == "admin"
    assert (org_route.scope, org_route.allowed) == ("org", True)
    assert (platform_route.scope, platform_route.allowed) == ("platform", False)


@pytest.mark.asyncio
async def test_platform_admin_can_reach_platform_routes():
    principal = _principal(realm_roles=["admin"])
    body = await get_capabilities(
        _request_with_org(_org_ctx("admin", platform_admin=True)), principal
    )
    items = body.items
    assert _can(items, "POST", "/settings/secrets-backends") is True
    assert _can(items, "POST", "/secrets") is True


# ── Separation of duties ─────────────────────────────────────────────────────
# operator (expands to operator/auditor/viewer) may run flows but must NOT
# approve; approver (expands to approver/viewer) may approve but must NOT
# operate. The two branches never intersect below admin — this is the control
# the whole approval gate depends on, so it gets a dedicated negative test.

_APPROVE_ROUTE = "/runs/{run_id}/approvals/{approval_id}/decision"
_OPERATE_ROUTE = "/runs"


@pytest.mark.asyncio
async def test_operator_can_operate_but_cannot_approve():
    body = await get_capabilities(_request_with_org(_org_ctx("operator")), _principal())
    items = body.items
    assert _can(items, "POST", _OPERATE_ROUTE) is True  # operator may start runs
    assert _can(items, "POST", _APPROVE_ROUTE) is False  # but not approve them
    assert _can(items, "POST", "/approvals/{approval_id}/decision") is False


@pytest.mark.asyncio
async def test_approver_can_approve_but_cannot_operate():
    body = await get_capabilities(_request_with_org(_org_ctx("approver")), _principal())
    items = body.items
    assert _can(items, "POST", _APPROVE_ROUTE) is True  # approver may approve
    assert _can(items, "POST", _OPERATE_ROUTE) is False  # but not start/operate runs
    assert _can(items, "POST", "/runs/{run_id}/cancel") is False


@pytest.mark.asyncio
async def test_admin_holds_both_duties():
    body = await get_capabilities(_request_with_org(_org_ctx("admin")), _principal())
    items = body.items
    assert _can(items, "POST", _OPERATE_ROUTE) is True
    assert _can(items, "POST", _APPROVE_ROUTE) is True


# ── Building vs running ──────────────────────────────────────────────────────
# editor (expands to editor/operator/auditor/viewer) builds flows and may run
# them; operator only runs them. Neither approves, and neither reaches the
# admin-only actions beside flow building (secret values, permanent deletes,
# forcing another holder's state lock).

_BUILD_ROUTES = [
    ("POST", "/flows"),
    ("PUT", "/flows/{flow_id}"),
    ("POST", "/flows/{flow_id}/commit"),
    ("POST", "/flows/{flow_id}/attachments"),
    ("POST", "/flows/{flow_id}/notifications/subscriptions"),
    ("PATCH", "/flows/{flow_id}/git"),
    ("POST", "/flows/{flow_id}/sync-from-git"),
    ("POST", "/flows/{flow_id}/push-to-git"),
    ("POST", "/git-repositories"),
    ("POST", "/git-repositories/{repo_id}/sync"),
    ("POST", "/schedules"),
    ("PATCH", "/schedules/{schedule_id}"),
    ("POST", "/webhooks"),
    ("PATCH", "/webhooks/{webhook_id}"),
    ("GET", "/secrets/discovered"),
    ("GET", "/tf-states/{name}/state"),
    ("POST", "/tf-states/{name}/state"),
    ("POST", "/tf-states/{name}/import"),
]
_RUN_ROUTES = [
    ("POST", "/runs"),
    ("POST", "/runs/{run_id}/cancel"),
    ("POST", "/runs/{run_id}/pause"),
    ("POST", "/runs/{run_id}/resume"),
    ("POST", "/schedules/{schedule_id}/run"),
    ("GET", "/webhooks/{webhook_id}/deliveries"),
]
_ADMIN_ROUTES = [
    ("POST", "/secrets"),
    ("POST", "/variables"),
    ("DELETE", "/flows/{flow_id}/permanent"),
    ("POST", "/tf-states/{name}/force-unlock"),
]


@pytest.mark.asyncio
async def test_operator_runs_flows_but_cannot_build_them():
    body = await get_capabilities(_request_with_org(_org_ctx("operator")), _principal())
    for method, path in _RUN_ROUTES:
        assert _can(body.items, method, path) is True, (method, path)
    for method, path in _BUILD_ROUTES:
        assert _can(body.items, method, path) is False, (method, path)


@pytest.mark.asyncio
async def test_editor_builds_and_runs_flows_but_cannot_approve():
    body = await get_capabilities(_request_with_org(_org_ctx("editor")), _principal())
    for method, path in _BUILD_ROUTES + _RUN_ROUTES:
        assert _can(body.items, method, path) is True, (method, path)
    assert _can(body.items, "POST", _APPROVE_ROUTE) is False
    assert _can(body.items, "POST", "/approvals/{approval_id}/decision") is False
    assert _can(body.items, "GET", "/audit-logs") is True  # auditor-level read


@pytest.mark.asyncio
async def test_editor_stays_below_admin():
    body = await get_capabilities(_request_with_org(_org_ctx("editor")), _principal())
    for method, path in _ADMIN_ROUTES:
        assert _can(body.items, method, path) is False, (method, path)

    admin = await get_capabilities(_request_with_org(_org_ctx("admin")), _principal())
    for method, path in _BUILD_ROUTES + _RUN_ROUTES + _ADMIN_ROUTES:
        assert _can(admin.items, method, path) is True, (method, path)


@pytest.mark.asyncio
async def test_an_editor_token_builds_and_an_operator_token_only_runs():
    """PAT scopes expand like the membership role of the same name."""
    ctx = _org_ctx(None)
    editor = await get_capabilities(
        _request_with_org(ctx), _principal(sub="pat:e", realm_roles=["editor"])
    )
    operator = await get_capabilities(
        _request_with_org(ctx), _principal(sub="pat:o", realm_roles=["operator"])
    )
    assert _can(editor.items, "PUT", "/flows/{flow_id}") is True
    assert _can(operator.items, "PUT", "/flows/{flow_id}") is False
    assert _can(operator.items, "POST", "/runs") is True
