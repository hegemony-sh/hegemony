# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How the OpenAPI contract presents itself to a person reading the reference.

The paths and schemas come from the routers. This module adds what a reader
needs around them: the introduction, a name and a description for every tag,
the groups ReDoc lists the tags under, the server entries, and the
``x-internal`` mark on operations that only the platform's own worker and UI
call. :func:`public_openapi` returns the contract without those operations;
the bundled ReDoc page reads it, and a published reference can apply the same
filter to the committed ``apps/api/openapi.json``.

Nothing here changes how a route behaves.
"""

from __future__ import annotations

import copy
from typing import Any

_HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

API_DESCRIPTION = """\
Hegemony is a self-hosted orchestration platform for long-running network and
infrastructure changes. The web UI is built on this API, so a script can do
what a person does there: manage flows, start and follow runs, decide
approvals, and administer devices, sites, secrets and the platform itself.

## Base URL

Every Hegemony instance serves this API itself. Behind the web UI's reverse
proxy the API lives under `/api`, so the address is
`https://<your-instance>/api`, and the paths in this reference follow it:
`GET /flows` is `https://<your-instance>/api/flows`. An API container reached
directly, without the proxy, serves the same paths without the `/api` prefix.

Each instance also serves this reference for its own version: Swagger UI at
`/api/docs`, ReDoc at `/api/redoc`, and the contract at `/api/openapi.json`.

## How to authenticate

There is no login endpoint. Every request carries a credential in the
`Authorization` header:

```text
Authorization: Bearer <token>
```

Two kinds of token are accepted:

- **API token** (personal access token), for scripts and other automation. An
  administrator creates one in the web UI under **Settings → API Tokens**. It
  starts with `hgm_pat_`, is shown once, and acts as the user who created it,
  in the organization and with the scopes chosen for it.
- **Keycloak access token**, for people. Users sign in through Keycloak
  (OpenID Connect, Authorization Code with PKCE), as the web UI and the
  **Authorize** button of Swagger UI do. `GET /auth/config` returns the
  issuer and client ID of the instance.

With the token in the `HEGEMONY_TOKEN` environment variable:

```bash
curl -H "Authorization: Bearer $HEGEMONY_TOKEN" \\
  https://hegemony.example.com/api/flows
```

`GET /auth/me` shows who the token acts as, and `GET /auth/capabilities`
shows what it may do. A few endpoints need no token: the health probes,
`GET /auth/config`, and `POST /hooks/{path_token}`, which checks the
webhook's own secret (a signature or a shared token).

## Organizations

Business data (flows, runs, devices, sites, secrets and so on) belongs to an
organization, and every request to such data runs in exactly one. The
organization is chosen in this order:

1. An API token bound to an organization always acts in that organization.
2. Otherwise the `X-Org-Id` request header selects it. The value is the
   organization's ID or its slug.
3. Without the header, a user who belongs to exactly one organization acts
   in that one.
4. A platform administrator who sends no header and is not a member of
   exactly one organization acts in the instance's default organization
   (slug `default` unless the instance configures another).

Anyone else who belongs to several organizations and sends no header gets
`400`. Naming an organization the caller is not a member of gives `403`. An
item that belongs to another organization reads as `404`.

```bash
curl -H "Authorization: Bearer $HEGEMONY_TOKEN" -H "X-Org-Id: default" \\
  https://hegemony.example.com/api/devices/search
```

## Roles

What a caller may do depends on their role in the organization: `viewer`,
`auditor`, `approver`, `operator`, `editor` or `admin`. The scopes of an API
token are role names with the same meaning. Administering the platform
itself, for example its settings, needs a platform administrator.

## Lists

Endpoints that return many items share these query parameters. Each endpoint
documents which of them it takes.

- **Pages.** `page` (from 1) and `per_page` (default 50). The response holds
  `items`, `total`, `page`, `per_page` and `total_pages`.
- **Limit and offset.** Some simpler lists take `limit`, and some of those
  also `offset`, instead of pages.
- **Sorting.** `sort_by` names the column and `sort_dir` is `asc` or `desc`.
- **Deleted items.** Most resources are soft-deleted: a deleted item is kept
  and can be restored. Lists hide deleted items by default.
  `include_deleted=true` returns active and deleted items;
  `deleted_only=true` returns only deleted items and wins when both are set.

## Errors

Errors use standard HTTP status codes. The body is JSON with a `detail`
field that says what went wrong, most often as a message:

```json
{"detail": "Flow not found"}
```

| Status | Meaning |
|--------|---------|
| `400` | The request cannot be processed as sent. |
| `401` | The token is missing, invalid or expired. |
| `403` | The token is valid, but its role does not allow the operation. |
| `404` | The item does not exist, or belongs to another organization. |
| `409` | The request conflicts with the current state of the item. |
| `422` | The request failed validation. For a malformed parameter or body, `detail` is a list with one entry per invalid field. Some endpoints return a message or an object instead, as their own documentation says. |
| `503` | A service the request depends on is not available. Try again later. |

## Version

`info.version` is the Hegemony release the contract was generated from. The
value `0.0.0` marks a development build made between releases.
"""

# One row per tag, in the order a reader should meet them:
# (tag, display name, description, group). The tag is what the routers set and
# what generated clients see, so it never changes for the sake of looks: the
# display name does that job.
_INTERNAL_GROUP = "Internal"
_EXTENSIONS_GROUP = "Extensions"

_TAG_CATALOG: tuple[tuple[str, str, str, str], ...] = (
    # Workflows
    (
        "flows",
        "Flows",
        "Create, edit, validate and commit flows, the graphs of steps that describe a change, and manage their attachments and Git sync.",
        "Workflows",
    ),
    (
        "flow-versions",
        "Flow versions",
        "Save a flow's draft, and list, compare and restore its committed versions.",
        "Workflows",
    ),
    (
        "Flow Interface Builder",
        "Flow launch forms",
        "Read and validate the form a flow shows when it is started, and resolve the form's dynamic options.",
        "Workflows",
    ),
    (
        "flow-notifications",
        "Flow notifications",
        "Subscribe notification destinations to the events of one flow.",
        "Workflows",
    ),
    (
        "schedules",
        "Schedules",
        "Start flows on a schedule, and run a schedule at once.",
        "Workflows",
    ),
    (
        "webhooks",
        "Webhooks",
        "Manage the webhooks that let an external system start a flow.",
        "Workflows",
    ),
    (
        "hooks",
        "Webhook trigger",
        "The public endpoint an external system calls to start a flow through a webhook.",
        "Workflows",
    ),
    (
        "variables",
        "Variables",
        "Manage the named, non-secret values that flows read at run time.",
        "Workflows",
    ),
    (
        "variable-contexts",
        "Template variables",
        "List the variables a template can use at a given place in a flow, and validate a template.",
        "Workflows",
    ),
    # Runs
    (
        "runs",
        "Runs",
        "Start flows, list and inspect runs, read their events and artifacts, and pause, resume or cancel them.",
        "Runs",
    ),
    (
        "approvals",
        "Approvals",
        "List the approvals that runs wait for, and approve or reject them.",
        "Runs",
    ),
    (
        "monitors",
        "Run monitors",
        "Read the monitors of a run and the samples they collected.",
        "Runs",
    ),
    # Inventory
    (
        "devices",
        "Devices",
        "Manage and search the devices that flows act on.",
        "Inventory",
    ),
    (
        "sites",
        "Sites",
        "Manage the tree of sites that devices belong to.",
        "Inventory",
    ),
    (
        "inventory",
        "Inventory providers and objects",
        "Configure the providers that import inventory from external systems, start syncs, and browse the imported objects.",
        "Inventory",
    ),
    # Secrets and access
    (
        "secrets",
        "Secrets",
        "Manage the credentials and other secret values that flows use.",
        "Secrets and access",
    ),
    (
        "ssh-host-keys",
        "SSH host keys",
        "Pin and accept the SSH host keys of devices, and set the host key policy.",
        "Secrets and access",
    ),
    (
        "trusted-cas",
        "Trusted certificate authorities",
        "Manage the certificate authorities that steps trust for TLS connections.",
        "Secrets and access",
    ),
    (
        "registry-credentials",
        "Registry credentials",
        "Manage the logins that container steps use to pull images from external registries.",
        "Secrets and access",
    ),
    (
        "api-tokens",
        "API tokens",
        "Create, list and revoke the API tokens (personal access tokens) that scripts authenticate with.",
        "Secrets and access",
    ),
    (
        "auth",
        "Current user and sign-in",
        "Read who the caller is and what they may do, and the sign-in configuration of the instance.",
        "Secrets and access",
    ),
    (
        "orgs",
        "Organizations",
        "Manage organizations and their members.",
        "Secrets and access",
    ),
    # Integrations
    (
        "git-repositories",
        "Git repositories",
        "Connect Git repositories, test and browse them, and start a sync.",
        "Integrations",
    ),
    (
        "file-repositories",
        "File repositories",
        "Configure the storage locations that hold uploaded files.",
        "Integrations",
    ),
    (
        "files",
        "Files",
        "List, download, move and delete the files kept in file repositories.",
        "Integrations",
    ),
    (
        "tf-states",
        "Terraform and OpenTofu states",
        "The HTTP state backend for Terraform and OpenTofu, and the stored states, their versions and their locks.",
        "Integrations",
    ),
    (
        "notifications",
        "Notification destinations",
        "Manage the destinations that notifications are sent to, and test them.",
        "Integrations",
    ),
    (
        "config-exchange",
        "Configuration exchange",
        "Export, import and transfer platform configuration as bundles.",
        "Integrations",
    ),
    (
        "platform-sync",
        "Platform sync",
        "Manage the profiles that export platform configuration to a Git repository, and read their runs.",
        "Integrations",
    ),
    # Administration
    (
        "settings",
        "Settings",
        "Read and change platform settings: secret backends, maintenance jobs, permissions, plugins and configuration.",
        "Administration",
    ),
    (
        "extensions",
        "Extensions",
        "List the installed extensions and switch them on or off.",
        "Administration",
    ),
    (
        "workers",
        "Workers",
        "List the workers that are registered to execute steps.",
        "Administration",
    ),
    (
        "audit",
        "Audit log",
        "Search the audit log of who changed what and when.",
        "Administration",
    ),
    (
        "dashboard",
        "Dashboard and health",
        "Summary numbers for the Home page, and health reports for an organization and for the deployment.",
        "Administration",
    ),
    (
        "binary-artifacts",
        "Binary artifacts",
        "List, download and delete the binary files that runs produced, across all runs.",
        "Administration",
    ),
    (
        "access-review",
        "Access review",
        "Export users, roles and API tokens for a periodic access review.",
        "Administration",
    ),
    (
        "system",
        "Version",
        "Read which Hegemony release, and which build of it, the instance runs.",
        "Administration",
    ),
    (
        "Health",
        "Health probes",
        "Liveness and readiness probes for load balancers and container orchestrators.",
        "Administration",
    ),
    # Internal: left out of the public reference, see public_openapi().
    (
        "internal",
        "Worker callbacks",
        "Internal. Called by the platform's worker and scheduler with their service tokens, not by API users.",
        _INTERNAL_GROUP,
    ),
    (
        "monitors-internal",
        "Monitor callbacks",
        "Internal. Called by the platform's worker to record monitor samples, not by API users.",
        _INTERNAL_GROUP,
    ),
    (
        "auth-bff",
        "Stream tickets",
        "Internal. The web UI exchanges its token for a short-lived, single-use ticket that opens a live stream.",
        _INTERNAL_GROUP,
    ),
    (
        "bff",
        "Live run events",
        "Internal. The live event stream the web UI opens with a stream ticket; scripts read `GET /runs/{run_id}/events`.",
        _INTERNAL_GROUP,
    ),
)

#: Tags whose every operation serves the platform's own worker or UI.
INTERNAL_TAGS = frozenset(tag for tag, _, _, group in _TAG_CATALOG if group == _INTERNAL_GROUP)

#: The ``openapi_tags`` of the FastAPI app: name, display name and description.
OPENAPI_TAGS: list[dict[str, str]] = [
    {"name": tag, "x-displayName": display_name, "description": description}
    for tag, display_name, description, _ in _TAG_CATALOG
]

SERVERS: list[dict[str, Any]] = [
    {
        # Swagger UI and ReDoc take the first server by default. The bundled
        # pages are served from the instance, behind the UI reverse proxy that
        # strips /api, so "Try it out" must prepend /api: a relative URL
        # resolves against the page's own origin.
        "url": "/api",
        "description": (
            "This instance. Use it when you opened this page from a Hegemony "
            "instance: requests go to the same host, through the web UI's "
            "reverse proxy."
        ),
    },
    {
        "url": "https://{host}/api",
        "description": "Your Hegemony instance, by host name.",
        "variables": {
            "host": {
                "default": "hegemony.example.com",
                "description": "Host name of your Hegemony instance, as in the address of its web UI.",
            }
        },
    },
]

_SECURITY_SCHEME_DESCRIPTIONS = {
    "HTTPBearer": (
        "An API token (personal access token, `hgm_pat_...`) or a Keycloak "
        "access token, sent as `Authorization: Bearer <token>`."
    ),
    "ServiceToken": (
        "Internal. The Keycloak access token the platform's own worker or "
        "scheduler gets with its client credentials and sends as "
        "`Authorization: Bearer <token>`. It is not for API users."
    ),
}


def _operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """Every ``(path, method, operation)`` of the schema."""
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return []
    return [
        (path, method, operation)
        for path, path_item in paths.items()
        if isinstance(path_item, dict)
        for method, operation in path_item.items()
        if method in _HTTP_METHODS and isinstance(operation, dict)
    ]


def _uses_service_token(operation: dict[str, Any]) -> bool:
    security = operation.get("security")
    return isinstance(security, list) and any(
        isinstance(requirement, dict) and "ServiceToken" in requirement for requirement in security
    )


def apply_presentation(schema: dict[str, Any], *, ticket_stream_paths: set[str]) -> dict[str, Any]:
    """Add servers, tag groups and the ``x-internal`` marks to a generated schema.

    Runs after the security enrichment, because an operation that takes a
    service token is internal whatever its tag. ``ticket_stream_paths`` are
    the live streams the web UI opens with a stream ticket: the ticket
    endpoints are internal, so the streams that need one are as well.

    A tag the catalog does not know comes from an installed extension. It is
    declared and listed under "Extensions", because ReDoc shows no tag that is
    missing from ``x-tagGroups``.
    """
    schema["servers"] = copy.deepcopy(SERVERS)

    used_tags: list[str] = []
    for path, _, operation in _operations(schema):
        tags = [tag for tag in operation.get("tags", []) if isinstance(tag, str)]
        if (
            _uses_service_token(operation)
            or path in ticket_stream_paths
            or INTERNAL_TAGS.intersection(tags)
        ):
            operation["x-internal"] = True
        for tag in tags:
            if tag not in used_tags:
                used_tags.append(tag)

    declared = schema.setdefault("tags", [])
    known = {tag["name"] for tag in declared if isinstance(tag, dict)}
    catalog = {tag for tag, _, _, _ in _TAG_CATALOG}
    # Grouped whether or not something declared the tag already.
    extension_tags = [tag for tag in used_tags if tag not in catalog]
    declared.extend({"name": tag} for tag in extension_tags if tag not in known)

    groups: dict[str, list[str]] = {}
    for tag, _, _, group in _TAG_CATALOG:
        if tag in known:
            groups.setdefault(group, []).append(tag)
    internal = groups.pop(_INTERNAL_GROUP, [])
    if extension_tags:
        groups[_EXTENSIONS_GROUP] = extension_tags
    if internal:
        groups[_INTERNAL_GROUP] = internal
    schema["x-tagGroups"] = [{"name": name, "tags": tags} for name, tags in groups.items()]

    components = schema.get("components")
    schemes = components.get("securitySchemes") if isinstance(components, dict) else None
    if isinstance(schemes, dict):
        for name, description in _SECURITY_SCHEME_DESCRIPTIONS.items():
            if isinstance(schemes.get(name), dict):
                schemes[name]["description"] = description

    return schema


def public_openapi(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the schema without the operations marked ``x-internal``.

    Paths, tags and tag groups left empty go with them, and so does a security
    scheme that no remaining operation uses. Component schemas stay: they do
    no harm, and pruning them safely means following every reference.
    """
    public = copy.deepcopy(schema)

    paths = public.get("paths")
    if isinstance(paths, dict):
        for path, method, operation in _operations(public):
            if operation.get("x-internal") is True:
                del paths[path][method]
        for path in [path for path, item in paths.items() if not _HTTP_METHODS.intersection(item)]:
            del paths[path]

    remaining = _operations(public)
    used_tags = {tag for _, _, operation in remaining for tag in operation.get("tags", [])}
    used_schemes = {
        name
        for _, _, operation in remaining
        for requirement in operation.get("security") or []
        if isinstance(requirement, dict)
        for name in requirement
    }

    if isinstance(public.get("tags"), list):
        public["tags"] = [
            tag for tag in public["tags"] if isinstance(tag, dict) and tag.get("name") in used_tags
        ]
    if isinstance(public.get("x-tagGroups"), list):
        public["x-tagGroups"] = [
            {**group, "tags": tags}
            for group in public["x-tagGroups"]
            if (tags := [tag for tag in group.get("tags", []) if tag in used_tags])
        ]

    components = public.get("components")
    schemes = components.get("securitySchemes") if isinstance(components, dict) else None
    if isinstance(schemes, dict):
        for name in [name for name in schemes if name not in used_schemes]:
            del schemes[name]

    return public
