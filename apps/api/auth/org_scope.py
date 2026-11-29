# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route classification for multi-tenancy enforcement.

Single source of truth for which API surface is **org-scoped** (requests
must resolve an active organization; roles are evaluated against the
caller's membership in it) versus **platform-scoped** (Keycloak realm
roles / PAT scopes apply, no org required).

Only routes whose permission policy is role-based or ``authenticated`` are
ever strictly enforced — ``public``, ``service``, and ``custom``
policies bypass org resolution entirely (webhook triggers and worker
callbacks derive the org from the target row server-side; SSE endpoints
validate the org captured in their ticket).

Kept as plain prefix tables (mirroring routes.yaml's declarative
style) so the mapping is reviewable at a glance and asserted complete by
tests/api/tenancy/test_route_classification.py.
"""

import re
from collections.abc import Sequence
from typing import Literal

RouteScope = Literal["org", "platform"]

# Org-scoped business surface: every route here operates on rows that carry
# (or derive) an org_id, and requires an active-org context.
ORG_PREFIXES: tuple[str, ...] = (
    "/dashboard",
    "/sites",
    "/devices",
    "/flows",
    "/flow-interface",
    "/runs",
    "/schedules",
    "/approvals",
    "/secrets",
    "/tf-states",
    "/variables",
    "/variable-contexts",
    "/webhooks",
    "/notifications",
    "/git-repositories",
    "/file-repositories",
    "/files",
    "/registry-credentials",
    "/ssh-host-keys",
    "/trusted-cas",
    # The audit log reads across tenants, so its router narrows every caller
    # who is not a platform admin to the active organization's entries; its
    # retention cleanup stays platform-scoped (PLATFORM_PATH_PATTERNS).
    "/audit-logs",
)

# Org-scoped exceptions inside otherwise-platform prefixes.
ORG_EXCEPTIONS: tuple[str, ...] = (
    # Generic inventory objects are provider-synced into a destination org;
    # provider configuration itself stays platform-global. The object types and
    # their counts are what the same browse pages read about those objects, under
    # the same permission, so they follow the objects' scope.
    "/inventory/objects",
    "/inventory/object-types",
)

# Platform-scoped paths living inside org prefixes. Principal-less surfaces:
# ticket-auth SSE and worker callbacks cannot send X-Org-Id — they derive the
# org from the target row (and validate it in the handler). And operations
# that span every organization, whose admin policy must mean the platform
# admin, never an organization's. Patterns match both the route template
# ("{run_id}") and concrete paths.
PLATFORM_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/runs/[^/]+/monitors/stream$"),  # custom (SSE ticket)
    re.compile(r"^/audit-logs/cleanup$"),  # admin: retention across every org
)

# Installed extensions add their own org-scoped prefixes (see
# extension_org_prefixes below): the registry extension's /images, for one.
#
# Everything else is platform-scoped. Notable members, for the record:
# /auth, /orgs (org lifecycle is platform; member/IdP-mapping routes use the
# target-org policies in actions.yaml), /api-tokens, /audit-logs/cleanup,
# /settings (permissions included), /extensions (which extensions are enabled; their
# switch is under /settings), /workers, /runtime, /binary-artifacts,
# /inventory (provider configs), /bff, /internal, /hooks, /api/v1/* (internal monitors), docs/health.
# /platform (deployment health) is platform-admin-only and deliberately NOT
# under the org-scoped /dashboard prefix: an org-classified route would let
# an organization admin satisfy its admin policy and read cross-tenant counts.
# /config-exchange and /platform-sync are platform-admin-only subsystems.
# Both are org-aware internally: platform-sync operations bind to their
# profile's org, and config-exchange bundles carry the target org (plus the
# platform org directory) and bind resource applies to it.


def extension_org_prefixes() -> tuple[str, ...]:
    """The organization-scoped prefixes the extensions this process runs own.

    An extension declares them (``Extension.org_prefixes``); the permission
    registry refuses one that would cover a route already declared, so a
    refused extension's prefixes drop out with it.
    """
    from packages.core.extensions import installed_extensions

    return tuple(
        prefix
        for installed in installed_extensions()
        for prefix in installed.extension.org_prefixes
    )


def classify_route(path: str, extension_prefixes: Sequence[str] | None = None) -> RouteScope:
    """Classify an API path as org-scoped or platform-scoped.

    ``extension_prefixes`` replaces the running extensions' own prefixes,
    for the permission registry's checks while it merges extensions.
    """
    for pattern in PLATFORM_PATH_PATTERNS:
        if pattern.match(path):
            return "platform"
    for prefix in ORG_EXCEPTIONS:
        if path == prefix or path.startswith(prefix + "/"):
            return "org"
    if extension_prefixes is None:
        extension_prefixes = extension_org_prefixes()
    for prefix in (*ORG_PREFIXES, *extension_prefixes):
        if path == prefix or path.startswith(prefix + "/"):
            return "org"
    return "platform"
