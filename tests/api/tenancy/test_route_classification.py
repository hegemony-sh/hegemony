# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route classification invariants for multi-tenancy enforcement.

Every registered route must classify cleanly as org- or platform-scoped,
and routes whose policy bypasses principal auth (public/internal/custom)
must never be subject to org resolution — worker callbacks and webhook
triggers cannot send X-Org-Id.
"""

from fastapi.routing import APIRoute

from apps.api.auth.org_scope import classify_route
from apps.api.auth.permissions import lookup_permission
from apps.api.main import app


def _api_routes() -> list[APIRoute]:
    return [r for r in app.routes if isinstance(r, APIRoute)]


def test_every_route_classifies():
    for route in _api_routes():
        scope = classify_route(route.path)
        assert scope in ("org", "platform"), f"{route.path}: bad scope {scope}"


def test_org_scoped_routes_are_only_principal_authenticated():
    """Org enforcement presumes a principal: no public/internal/custom route
    may classify as org-scoped (they derive the org from rows server-side)."""
    offenders = []
    for route in _api_routes():
        if classify_route(route.path) != "org":
            continue
        for method in route.methods or set():
            if method in ("HEAD", "OPTIONS"):
                continue
            rule = lookup_permission(method, route.path)
            if rule is None:
                continue
            if rule.policy in ("public", "service", "custom"):
                offenders.append(f"{method} {route.path} [{rule.policy}]")
    assert not offenders, (
        "Routes with principal-less policies must not be org-scoped "
        f"(they cannot resolve an org): {offenders}"
    )


def test_known_platform_surfaces_classify_platform():
    for path in (
        "/auth/me",
        "/orgs",
        "/orgs/{org_ref}/members",
        "/api-tokens",
        "/audit-logs/cleanup",
        "/settings/permissions",
        "/workers",
        "/internal/runs",
        "/hooks/{path_token}",
        "/binary-artifacts",
        "/inventory/providers",
        "/config-exchange/export",
        "/platform-sync/profiles",
        "/registry/token",
        "/platform/health",
        "/platform/access-review",
    ):
        assert classify_route(path) == "platform", path


def test_known_org_surfaces_classify_org():
    for path in (
        "/flows",
        "/flows/{flow_id}/versions",
        "/runs/{run_id}",
        "/sites",
        "/devices/{device_id}",
        "/schedules",
        "/secrets/{secret_id}",
        "/variables",
        "/webhooks/{webhook_id}/deliveries",
        "/notifications/destinations",
        "/git-repositories",
        "/file-repositories",
        "/files/{file_id}",
        "/inventory/objects/device",
        "/inventory/object-types",
        "/inventory/object-types/counts",
        "/approvals",
        "/images/repositories",
        "/audit-logs",
        "/audit-logs/filter-options",
        "/audit-logs/stats",
        "/audit-logs/{audit_id}",
        "/audit-logs/resource/{resource_type}/{resource_id}",
    ):
        assert classify_route(path) == "org", path
