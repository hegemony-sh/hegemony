<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Keycloak OIDC Authentication

This document describes the authentication and authorization architecture for Hegemony, implemented using Keycloak as the OIDC identity provider.

---

## Table of Contents

1. [Overview](#overview)
2. [High-Level Architecture](#high-level-architecture)
3. [Keycloak's Role](#keycloaks-role)
4. [Authentication Flows](#authentication-flows)
5. [Role-Based Access Control](#role-based-access-control)
6. [Operating Modes](#operating-modes)
7. [Security Features](#security-features)
8. [Failure Scenarios & Error Handling](#failure-scenarios--error-handling)
9. [BFF Auth Gateway](#bff-auth-gateway)
10. [Internal API Protection](#internal-api-protection)
11. [External Identity Provider Integration](#external-identity-provider-integration)
12. [RBAC Database Schema](#rbac-database-schema)
13. [Configuration Reference](#configuration-reference)
14. [Quick Reference](#quick-reference)
15. [Glossary](#glossary)

---

## Overview

Hegemony uses a modern enterprise authentication architecture:

- **Frontend**: React SPA with PKCE Authorization Code flow via `react-oidc-context`
- **Backend**: FastAPI with JWT validation via JWKS
- **Worker and scheduler**: Each has its own Keycloak client and calls the internal API with a short-lived service token (OAuth 2.0 client credentials)
- **Identity Provider**: Keycloak as the OIDC/OAuth2 identity provider

### Design Principles

| Principle | Implementation |
|-----------|----------------|
| **Zero-trust** | All API requests require authentication except explicitly public endpoints: health checks, the API's own documentation (`/docs`, `/redoc`, `/openapi.json`), the sign-in configuration (`GET /auth/config`) and BFF ticket validation (`GET /auth/bff/validate`, where the ticket is the credential), webhook triggers (`POST /hooks/{path_token}` authenticates by signed payload instead) and file download links (`GET /dl/{token}/{filename}`, where the short-lived token in the path is the credential) |
| **Fail-fast** | Production startup fails if security config is missing |
| **Defense in depth** | Multiple validation layers (JWT + RBAC + service identities) |
| **Separation of duties** | Distinct roles keep building, running and approving apart (editor builds flows, operator runs them, approver approves; neither editor nor operator can approve) |
| **Secure by default** | Auth enabled by default; dev opt-out is explicit and blocked in prod |

---

## High-Level Architecture

### Complete System View

```mermaid
flowchart TB
    subgraph Internet["Browser / External"]
        User([User])
        ExtIdP([External IdP<br/>SAML/LDAP/Social])
    end

    subgraph Frontend["React SPA (UI)"]
        UI[UI Components]
        AuthProvider[AuthProvider<br/>react-oidc-context]
        APIClient[API Client]
        SSEClient[SSE Client]
    end

    subgraph Keycloak["Keycloak (OIDC Provider)"]
        KC_Auth[/Authorization<br/>Endpoint/]
        KC_Token[/Token<br/>Endpoint/]
        KC_JWKS[/JWKS<br/>Endpoint/]
        KC_Broker[Identity<br/>Brokering]
        KC_Users[(User<br/>Federation)]
    end

    subgraph Backend["FastAPI API"]
        AuthConfig[/GET /auth/config/]
        AuthMe[/GET /auth/me/]
        BFF_Ticket[/POST /auth/bff/ticket/]
        JWTValidator[JWT Validator<br/>PyJWKClient]
        RBACRegistry[Permission Registry<br/>auth/actions.yaml + routes.yaml]
        RBACMiddleware[RBAC Middleware<br/>lookup + enforcement]
        InternalAuth[Service Identity<br/>Validator]
        SSE_Stream[/SSE Endpoints/]
        APIEndpoints[API Endpoints]
    end

    subgraph Worker["Temporal Worker"]
        Activities[Flow Activities]
        Handlers[Handlers]
        APIUtils[api_utils.py<br/>get_internal_headers]
    end

    subgraph Databases["Data Layer"]
        AppDB[(PostgreSQL<br/>App DB)]
        TemporalDB[(PostgreSQL<br/>Temporal)]
        KeycloakDB[(PostgreSQL<br/>Keycloak)]
    end

    %% User flows
    User --> UI
    UI --> AuthProvider
    AuthProvider -->|1. PKCE Challenge| KC_Auth
    KC_Auth -->|2. Auth Code| AuthProvider
    AuthProvider -->|3. Exchange Code| KC_Token
    KC_Token -->|4. Access + Refresh| AuthProvider
    AuthProvider --> APIClient
    AuthProvider --> SSEClient

    %% External IdP federation
    ExtIdP <-->|SAML/OIDC/LDAP| KC_Broker
    KC_Broker --> KC_Users

    %% API calls
    APIClient -->|Bearer Token| JWTValidator
    JWTValidator -->|Fetch Keys| KC_JWKS
    JWTValidator --> RBACMiddleware
    RBACRegistry --> RBACMiddleware
    RBACMiddleware --> APIEndpoints
    APIEndpoints --> AppDB

    %% SSE via BFF
    SSEClient -->|1. Get Ticket| BFF_Ticket
    BFF_Ticket -->|Ticket| SSEClient
    SSEClient -->|2. ?ticket=xxx| SSE_Stream

    %% Worker internal calls
    Activities --> APIUtils
    APIUtils -->|1. Client credentials| KC_Token
    APIUtils -->|2. Bearer service token| InternalAuth
    InternalAuth -->|Fetch Keys| KC_JWKS
    InternalAuth --> APIEndpoints

    %% Keycloak DB
    KC_Users --> KeycloakDB
```

### Component Responsibilities

```mermaid
graph LR
    subgraph "Authentication Layer"
        KC[Keycloak]
        JV[JWT Validator]
    end

    subgraph "Authorization Layer"
        RG[RBAC Middleware + Registry]
        IT[Service Identity Auth]
    end

    subgraph "Application Layer"
        API[API Endpoints]
        WORK[Worker Activities]
    end

    KC -->|Issues Tokens| JV
    JV -->|Validates & Extracts Principal| RG
    RG -->|Enforces Roles| API
    IT -->|Validates service token| WORK
    WORK -->|Internal Calls| API
```

---

## Keycloak's Role

Keycloak serves as the **central identity provider** for Hegemony, handling all aspects of identity management:

### Core Responsibilities

```mermaid
mindmap
  root((Keycloak))
    Authentication
      OIDC/OAuth2 Provider
      PKCE Flow for SPA
      Token Issuance
      Session Management
    Authorization
      Realm Roles
      Client Roles
      Role Mappings
      Groups
    Federation
      LDAP/AD Sync
      SAML Identity Brokering
      Social Logins
      Custom IdP
    User Management
      User Storage
      Password Policies
      Brute Force Protection
      Account Lockout
    Token Security
      RS256 JWT Signing
      JWKS Key Rotation
      Token Expiration
      Refresh Tokens
```

### Keycloak Configuration Topology

```mermaid
flowchart LR
    subgraph Realm["hegemony Realm"]
        subgraph Clients
            UI_Client["hegemony-ui<br/>Public (PKCE)"]
            API_Client["hegemony-api<br/>Bearer-only"]
            Auto_Client["hegemony-automation<br/>Confidential<br/>(Service Account)"]
            Worker_Client["hegemony-worker<br/>Confidential<br/>(Service Account only)"]
            Sched_Client["hegemony-scheduler<br/>Confidential<br/>(Service Account only)"]
        end

        subgraph Roles["Realm Roles"]
            admin[admin]
            editor[editor]
            operator[operator]
            approver[approver]
            auditor[auditor]
            viewer[viewer]
        end

        API_Roles["hegemony-api client roles<br/>admin, editor, operator,<br/>auditor, viewer"]
    end

    UI_Client -->|audience mapper| API_Client
    Auto_Client -->|audience mapper| API_Client
    Worker_Client -->|audience mapper| API_Client
    Sched_Client -->|audience mapper| API_Client
    API_Client --- API_Roles
```

The bundled realm (`deploy/compose/keycloak/realm-export.json`) has no
groups and no users. You create them, or federate them from a directory (see
[External Identity Provider Integration](#external-identity-provider-integration)).

### Token Claims Structure

Access tokens issued by Keycloak include:

```json
{
  "sub": "user-uuid",
  "preferred_username": "admin",
  "email": "admin@example.com",
  "realm_access": {
    "roles": ["admin", "editor", "operator", "approver"]
  },
  "resource_access": {
    "hegemony-api": {
      "roles": ["admin"]
    }
  },
  "groups": ["/Admins"],
    "aud": ["hegemony-api"],
    "iss": "http://localhost:8081/realms/hegemony",
  "exp": 1706918400,
  "iat": 1706914800,
  "auth_time": 1706914790
}
```

`auth_time` is when the user last signed in at Keycloak, not when this token
was issued: a token renewed in the background keeps the sign-in's time.
[Step-up authentication](#step-up-authentication) reads it.

---

## Authentication Flows

### User Authentication (Frontend → API)

```mermaid
sequenceDiagram
    participant User
    participant SPA as React SPA
    participant Keycloak
    participant API as FastAPI API

    User->>SPA: Access protected route
    SPA->>SPA: Check auth state (sessionStorage)

    alt Not authenticated
        SPA->>Keycloak: Redirect with PKCE challenge (state: the page asked for)
        Keycloak->>User: Show login form (skipped with an SSO session)
        User->>Keycloak: Enter credentials
        Keycloak->>SPA: Redirect to / with auth code
        SPA->>Keycloak: Exchange code for tokens
        Keycloak->>SPA: Access + Refresh tokens
        SPA->>SPA: Store in sessionStorage
        SPA->>SPA: Return to the page the state names
    end

    SPA->>API: Request with Bearer token
    API->>API: Validate JWT signature (JWKS)
    API->>API: Check claims (iss, aud, exp)
    API->>API: Extract roles from token
    API->>API: Check role requirements
    API->>SPA: Response (200/401/403)
```

### Worker Internal API Calls

```mermaid
sequenceDiagram
    participant Temporal
    participant Worker
    participant KC as Keycloak
    participant API as FastAPI API
    participant DB as PostgreSQL

    Temporal->>Worker: Execute activity
    opt No cached token, or half its lifetime passed
        Worker->>KC: POST /protocol/openid-connect/token<br/>grant_type=client_credentials<br/>(hegemony-worker + secret)
        KC->>Worker: Access token (service account)
    end
    Worker->>API: PATCH /internal/step-runs/{id}<br/>Authorization: Bearer {token}
    API->>API: Validate signature, aud, exp, iss
    API->>API: Check azp is the worker client and the route allows workers
    alt Token valid and route allowed
        API->>DB: Update step run
        API->>Worker: 200 OK
    else Token invalid/missing
        API->>Worker: 401 Unauthorized
    else Route reserved for the scheduler
        API->>Worker: 403 Forbidden
    end
    Worker->>Temporal: Activity complete
```

### Terraform/OpenTofu State Backend

OpenTofu and Terraform reach [managed state](../features/terraform-state.md)
with their `http` backend, which can only send HTTP Basic credentials. So the
two backend paths, `/tf-states/{name}/state` and `/tf-states/{name}/lock`, also
accept `Authorization: Basic`, with a token as the password (the username is
ignored). Every other route refuses Basic, including
`POST /tf-states/{name}/import`, which uploads a state file as a new state: a
script sends its token there as `Authorization: Bearer`.

- A personal access token works as on any route: its scopes are its roles in
  its organization.
- A run step's token (`hgm_run_…`) is minted by the worker through
  `POST /internal/runs/{run_id}/tf-state-access` for one `tf.*` step. It acts
  for the run's organization with the editor role, only on the backend paths,
  and only for the one state it names. Only a digest is stored; it expires, is
  revoked when the step finishes, and stops working at most
  `HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS` (600 by default) after the run ends,
  so a step still stopping can save its state. Audit entries record it as the
  `run_token` authentication method, naming the run and step.

### Platform Registry

A container step pulls from, and caches into, the
[platform registry](../features/container-registries.md) with the Docker
client's own HTTP Basic login, turned into a bearer token on the way: the
registry (zot) takes only tokens the API signs, and sends a client without
one to `GET /registry/token` (policy `custom`, a route of the registry
[extension](../development/extensions.md)). That endpoint answers 404 while
the extension is off (the web image's nginx refuses its public path as
well); 503 while its signing key is missing; 401 with a Basic challenge when the credential is missing or
is not a live run token with a registry scope; 400 for another registry's
service name; and otherwise a signed token carrying the part of the
requested scopes the step is entitled to. What a token leaves out, zot
refuses with a fresh challenge. Only run tokens are accepted there, never a
personal access token or a session. A refused credential is recorded as
[below](#recording-refusals), by the endpoint itself. A `POST` to the same
path (the optional OAuth2 form, which containerd and BuildKit try first) gets
404 whatever it carries, the token specification's sign to use `GET`; its login
is not read, so it is neither a sign-in nor a failed one.

- The run token is minted when the worker asks for one container-backed
  step's access (`POST /internal/runs/{run_id}/step-access`), with the scope
  `registry:step:<org slug>`. The step may pull from its
  organization's namespace, the shared organization's and `global`, and may
  push only into its organization's own cache (`orgs/<slug>/<host>/…`).
  A step that builds an image (`container.build`) is minted the scope
  `registry:build:<org slug>` instead: the same, plus push on the
  organization's own image names (`orgs/<slug>/<image>`, a first segment that
  does not look like a host).
  Deletes and the catalogue are never granted whatever the scope.
- The bearer tokens are Ed25519-signed JWTs (the Docker token
  specification's `access` claim) with a five-minute life, signed with the
  key behind `HEGEMONY_REGISTRY_TOKEN_KEY`; zot verifies them with the public
  key the API writes for it when the registry extension starts. The
  extension's Container Images pages
  sign themselves tokens for the catalogue and for deletes, the two scopes a
  step never gets, and image import and download sign theirs for pushing to
  or pulling from the one repository they write or read. Who may do that is
  decided on the API's routes (`image:manage`, `image:manage_global`), not by
  the grant policy above.
- As with the state backend, only a digest of the run token is stored; it
  expires, is revoked when the step finishes, and stops working at most
  `HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS` after the run ends. Pulls are reads
  and leave no audit entry; the step's run events record which image was
  served and from where.

### Secrets Written by Steps

A step whose handler declares `writes_secrets` (`secret.write`) reads,
writes and deletes secrets of its run's organization through the worker:
`POST /internal/runs/{run_id}/secrets/read`, `…/write` and `…/delete`, with
the worker's service token and the calling step run's id. No run token is minted and
the step's container gets no credential. The API refuses the call unless the
step run is running, its run has not ended, its handler declares
`writes_secrets`, and the organization's setting allows the path: an
organization admin turns [secret writes by
steps](../features/secrets.md#secrets-written-by-steps) on and names the path
prefixes (`PUT /secrets/step-writes`, action `secret:step_writes`, default
policy `admin`); the shared organization never can. The API writes with its
own backend credentials, so the worker's backend access stays read-only, and
records each call as `run:<run id>/<step id>`.

### Inventory Syncs Started by Steps

A step whose handler declares `syncs_inventory` (`inventory.sync`) asks the
API to sync one of its run organization's inventory providers:
`POST /internal/runs/{run_id}/inventory/sync`, with the worker's service token and the
calling step run's id. Syncing a provider is otherwise
`inventory_provider:sync` (default policy `admin`), and any editor can add
a step to a flow, so the API refuses the call unless the step run is running,
its run has not ended, its handler declares `syncs_inventory`, the provider
belongs to the run's organization and is enabled, and an admin has turned on
**Flows may sync this provider** for it (`step_sync_enabled`, set through
`PATCH /inventory/providers/{provider_id}`, which is `inventory_provider:manage`).
The sync is recorded with trigger `flow` and audited as
`run:<run id>/<step id>`.

### Download Links Issued by Steps

A step that stages a file on a target (`netcli.file_download`,
`shell.file_download`) asks the API
for a download link to one file-repository file:
`POST /internal/runs/{run_id}/file-links`, with the worker's service token and the
calling step run's id. The API refuses the call unless the step run is
running and its run has not ended, and it finds only files the run's
organization may read: its own, and those the shared organization publishes.
A file anywhere else is answered like a file that does not exist. Reading a
file is otherwise `file:view` (default policy `viewer`), which every member
who can write a flow already holds, so a link gives a flow nothing its author
could not download.

The link is `GET /dl/{token}/{filename}` under `HEGEMONY_API_EXTERNAL_URL`
(action `file:link_download`, policy `public`): the token is the only
credential, because the HTTP client of a network device sends no header and
often handles neither a query string nor a redirect. The API streams the
file, so a target never talks to the object store.

- The token is a run token (`hgm_run_…`) with the scope
  `file:<file id>@<sha256>`. It opens that one file under its stored name,
  for at most an hour (ten minutes unless the step asks otherwise), and only
  while the file still has the content it had when the link was issued: a
  Git sync that replaces a file under the same id ends its links. A download
  that started in time runs to its end.
- The worker revokes it when the step is done with it
  (`DELETE /internal/runs/{run_id}/file-links/{token_id}`), and the run's end
  ends it like any run token.
- Run tokens are accepted as a bearer credential on the state backend and the
  registry token endpoint only, so the token of a link opens nothing but the
  link; a run token of another scope opens no link.
- Only a digest of the token is stored. The worker adds the token to the
  step's redaction registry before the handler sees the link. The API masks
  it wherever it writes a request path down: its access log, the warning for
  a path no route matches, and the audit entry of a refused request (a link
  asked for with the wrong method is such a request). It records no trace
  span for a link, and answers with `Cache-Control: private, no-store`, so no
  cache answers in the token's place after the link has ended.
- Issuing a link is audited as `run:<run id>/<step id>` reading the file.
  Every failure of the public route (an unknown, expired or revoked token, a
  wrong file name, a file deleted since, an object missing from the store, a
  repository that cannot be reached) answers the same `404`; the reason is in
  the API's log.

A step that takes a file-repository [run source](../features/file-repositories.md#files-in-step-containers-run-sources)
by link gets the same links, one per file the run pinned, with two
differences. Their address is the API as step containers reach it
(`HEGEMONY_SANDBOX_API_BASE_URL`), never a direct download URL, and the
worker opens that endpoint in the step's egress policy, as it does for
managed state. The worker also compares each link's SHA-256 with the pinned
one and fails the step on a mismatch, so a file replaced after the run
started is never read.

A repository that names a direct download URL (`direct_download_url`)
changes where the target goes, not who gets a link. For such a repository the
`url` the API answers with is `<direct_download_url>/<object key>` (and
`direct` is true): a web server near the targets serves the file with no
credential at all, and the API never sees the download. The checks above
still decide whether a step gets the address, and issuing it is audited with
`direct_download: true`, but the address does not expire and cannot be
revoked. Setting it is a repository edit (`file_repository:manage`), so only
an organization admin can open a repository's files to unauthenticated reads
this way. See
[Direct download from the repository](../features/file-repositories.md#direct-download-from-the-repository).

### SSH Host Keys Checked by Steps

Before a shell or network-CLI step logs in to a device or its jump host, the
worker asks the API which [SSH host keys](../features/ssh-host-keys.md) the run's organization
trusts for that host and port: `POST /internal/runs/{run_id}/ssh-host-keys/trust`,
with the worker's service token and the calling step run's id. On first contact it
fetches the host's key without logging in, stores it (`…/learn`), and then
logs in accepting only that key. It also reports a host whose key
did not match (`…/mismatch`). The API refuses all three unless the step run is
running and its run has not ended, and takes the organization from the run.
`learn` stores a key only while the host has none, unless an admin exempted
the host: then it replaces the host's keys. `mismatch` keeps the key the host
presented, one per host and port. Admins manage the keys
under `/ssh-host-keys` (`ssh_host_key:view`, default policy `viewer`;
`ssh_host_key:manage`, `admin`) and choose the mode with
`PUT /ssh-host-keys/policy` (`ssh_host_key:policy`, `admin`), a separate action
because one of the modes switches the check off. The same action exempts
hosts (`/ssh-host-keys/exemptions`), which switches the check off for them.
Operators accept the key a host was last refused for with
`POST /ssh-host-keys/accept` (`ssh_host_key:accept`, `operator`). The route
takes the key from that refusal, never from the caller, and in `strict` mode
it also requires the caller to pass `ssh_host_key:manage`, resolved through
the registry.

### Trusted CAs Applied to Steps

Steps that verify TLS trust the worker's system store plus the
[trusted CAs](../features/trusted-cas.md) of the run's organization. The
worker asks for them with `GET /internal/runs/{run_id}/trusted-cas` and the
worker's service token; the API takes the organization from the run, never from the
caller, so a flow shared from the shared organization trusts the running
organization's CAs and two organizations' lists are never combined. Admins
manage the list under `/trusted-cas` (`trusted_ca:view`, default policy
`viewer`; `trusted_ca:manage`, `admin`). Adding a CA lets servers whose
certificates chain to it pass the organization's TLS checks, which is why
changing the list is an admin action.

### Run Sources Served to Steps

A run's [pinned Git sources](../features/git-integration.md#pinned-run-sources)
are fetched by the API, never by the worker, with the repository's own
credentials. The worker lists them with `GET /internal/runs/{run_id}/sources`
and downloads each archive from
`GET /internal/runs/{run_id}/sources/{source_id}/archive`, with the worker's
service token (`internal:resolve`). The API serves only sources recorded for
that run, so a worker cannot use the routes to read a repository the run's
flow did not name.

People see the same list, without the archives, from `GET /runs/{run_id}/sources`
under `run:view`, scoped like `GET /runs/{run_id}`: a run of another
organization reads as 404. No public route serves an archive's content.

## Role-Based Access Control

Hegemony uses a **centralized permission registry** for API authorization, declared in two files:

- Action registry: `apps/api/auth/actions.yaml` — every **action** is a `resource:verb` key (`flow:view`, `run:trigger`, `secret:manage`) with a default policy and a description. Resources that hold a credential reference (git repositories, file repositories, registry credentials, secret backends, inventory providers, notification destinations) also carry a `:test` action for their connection or login probe, so the right to see a configuration and the right to make the API use its credential stay separate
- Route map: `apps/api/auth/routes.yaml` — every API route belongs to exactly one action and inherits its policy. Every route is listed by its own path, including a fixed sub-path that a sibling's `{param}` wildcard would also match (`GET /inventory/objects/{object_type}/resolve` beside `.../{object_id}`), so the registry, its snapshot test and the generated reference name the route rather than relying on the wildcard
- Loader and lookup: `apps/api/auth/permissions.py` flattens both files into one rule table (`lookup_permission`). Installed [extensions](../development/extensions.md) add their own actions and routes to it at import, in the same shape, and may own organization-scoped prefixes (see [multi-tenancy](multi-tenancy.md#route-classification)); an extension whose actions collide with existing ones, whose routes name actions it did not declare, or whose prefixes would change the scope of a route already declared, is refused and the platform's files load unchanged. The platform's own files are validated on their own first, so a mistake there is never blamed on an extension. An extension's web pages may call only routes it declared, so the web app gates their menu entries and buttons with the same `GET /auth/capabilities` answers as the platform's own pages (`extension:list` lets every signed-in user read which extensions are enabled, with their pages and menu)
- Runtime enforcement: `apps/api/auth/rbac_middleware.py`
- Runtime overrides: the `permission_action_overrides` and `permission_overrides` tables, edited under **Settings → Permissions**
- OpenAPI auth metadata: enriched from the same registry in `apps/api/main.py`

This keeps runtime behavior and documentation aligned without duplicating auth rules in route decorators. The generated [permissions reference](../reference/rbac.md) lists every action with its default policy and routes.

### Actions and Overrides

An action is the unit administrators allocate to roles. Its default policy comes from `actions.yaml`; at runtime two override layers can change it, both persisted in the database, audited, and cached in-process:

| Layer | Table | Settings → Permissions tab | Scope |
|-------|-------|----------------------------|-------|
| Action override | `permission_action_overrides` | **Actions** | Reallocates a whole action to a policy; every route of the action follows |
| Route override | `permission_overrides` | **Routes** | Pins a single method + path to a policy; wins over the action (escape hatch) |

The policy in effect for a request is resolved as **route override → action override → action default**. `public`, `service` and `custom` policies are structural and cannot be overridden at either layer, `permission:manage` is pinned to its default so no override can hand the permission matrix to a lower role, and a target-org policy (`org_member`/`org_admin`) can only be assigned where every affected route carries an `{org_ref}` parameter. Both override layers round-trip through [configuration exchange](../reference/configuration-exchange.md) as the `permission_action_overrides` and `permission_overrides` bundle sections.

#### The `disabled` policy

One override target is not a role. Setting an action or a route to `disabled`
switches it off, and the middleware then refuses every caller — platform admins
included, and in dev mode (`HEGEMONY_AUTH_DISABLED=true`) too. It is
override-only: no action may declare it as its default.

The way back is protected at both layers, so an administrator can always reach
the editor and assign another policy:

- `permission:manage` is pinned, so the editor's own routes accept no override
  at all.
- `auth:me` — the identity and capability lookups the console loads before it
  renders anything — may be reallocated, but never disabled.

Like every override it is enforced from the in-process snapshot, so an instance
that starts while the database is unreachable serves the registry defaults
until its first successful refresh; a disabled endpoint answers normally for
that window.

Every refusal by the kill switch is recorded (see
[Recording Refusals](#recording-refusals)), so a route that stopped answering
can be told apart from one that was switched off.

#### Handler-level narrowing

The middleware decides whether a request may reach a handler at all. A handler
may still refuse a *specific option* within a route its caller legitimately
holds, when that one option is more dangerous than the rest of the route:

| Route | Action (policy) | Narrowed to `admin` in the handler |
|-------|-----------------|------------------------------------|
| `POST`/`PUT /flows…` (including the YAML tab's `POST /flows/{id}/yaml/check` and `PUT /flows/{id}/yaml`) | `flow:manage` (editor) | `container.run` host-access options and egress widening beyond the flow's network policy |
| `/flows/{id}/attachments…`, `POST /flows/{id}/commit` | `flow_attachment:manage`, `flow:commit` (editor) | Changing or publishing attachments a step with host-access options mounts |
| `POST /runs` | `run:trigger` (operator) | `?force=true`, which starts a run of a flow that [refuses manual runs](../features/manual-run-control.md) |

`POST /runs?step_mode=true`, which starts a run in
[step mode](../features/step-mode.md), is narrowed another way: the handler
checks the `run:debug` action through the registry (the action of
`DELETE /runs/{run_id}/step-mode`), so it follows that action's policy and its
overrides instead of a fixed role.

These are deliberately not separate actions: splitting the route would mean an
editor who may create flows could not create ordinary ones, and the registry
would grow an action per dangerous field. They check `principal.has_role("admin")`
and raise 403 naming the restriction, so the refusal reads differently from the
middleware's "you may not call this route".

The narrowing is a property of the handler, not of the registry, so it is not
reallocatable through an override. An administrator who needs to hand one of
these to a lower role changes the code, not the permission matrix.

### Permission Matrix

| Role | Description | Inventory (CRUD) | Build flows | Run flows | Approvals | View All | Audit Log (read) |
|------|-------------|------------------|-------------|-----------|-----------|----------|------------------|
| **admin** | Full administrative access | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **editor** | Builds flows and runs them | ❌ | ✅ | ✅ | ❌ | ✅ | ✅ |
| **operator** | Runs flows and controls runs | ❌ | ❌ | ✅ | ❌ | ✅ | ✅ |
| **approver** | Reviews and approves requests | ❌ | ❌ | ❌ | ✅ | ✅ | ❌ |
| **auditor** | Read-only with audit visibility | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ |
| **viewer** | Basic read-only access | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ |

**Build flows** is everything that changes what a flow does or when it starts:
editing and committing flows and their attachments and notification
subscriptions, git repositories and git sync, schedules and webhooks, listing
the secrets a backend holds, and reading and writing managed Terraform state.
**Run flows** is starting runs, running a schedule now, and cancelling,
pausing and resuming runs, including moving the maintenance window of a
waiting run and starting it before its window. The [RBAC reference](../reference/rbac.md) lists
every action with its default policy.

The **Audit Log** column is the `audit_log:view` action (`auditor` policy, so
`operator`, `editor` and `admin` hold it through the role hierarchy). It is read-only and
organization-scoped: a member reads the entries of the active organization -
listing and filtering them, opening one, its statistics, and an object's
**History** card - and never another organization's or the platform's own.
Only a platform admin, or a platform auditor token (an unbound personal access
token whose one scope is `auditor`), reads every organization's entries, and
only a platform admin runs the retention cleanup (`audit_log:cleanup`). Bulk export in journal
order is its own action, `audit_log:export` (`auditor` policy), scoped the same
way. See [Audit Log](../features/audit-log.md#who-can-see-it).

### Centralized Enforcement Flow

```mermaid
graph TD
    Request[Incoming Request] --> Lookup{"lookup_permission<br/>(method + path)"}
    Lookup -->|rule found| Resolve["Resolve policy name:<br/>route override, then action override,<br/>then action default"]
    Lookup -->|no rule| AuthCheck
    Resolve --> Runtime[Map to runtime policy type]
    Runtime -->|public| Proceed[Proceed to Handler]
    Runtime -->|"authenticated, roles"| AuthCheck{"Valid JWT, PAT<br/>or run token?"}
    Runtime -->|target_org_roles| OrgCheck{"Platform admin, or<br/>required membership in the target org?"}
    Runtime -->|service| InternalCheck{"Valid service token<br/>(worker or scheduler client)?"}
    Runtime -->|custom| Custom[Endpoint-specific auth handling]
    Runtime -->|disabled| Forbidden[403 Forbidden]

    AuthCheck -->|No| Unauthorized[401 Unauthorized]
    AuthCheck -->|Yes| RoleCheck{"Has a required role?<br/>(effective org roles on an org route,<br/>platform roles otherwise)"}

    RoleCheck -->|Yes| StepUp{"Step-up route:<br/>recent sign-in?"}
    RoleCheck -->|No| Forbidden

    StepUp -->|"Yes, or not a step-up route"| Proceed
    StepUp -->|"No (token: 403)"| Unauthorized

    OrgCheck -->|Yes| StepUp
    OrgCheck -->|No| Forbidden

    InternalCheck -->|Yes| KindCheck{"Route allowed<br/>for this kind of service?"}
    InternalCheck -->|No| Unauthorized
    KindCheck -->|Yes| Proceed
    KindCheck -->|No| Forbidden

    Custom --> Proceed
```

The role check is skipped for the `authenticated` policy and for a route no
rule matches. On an org-scoped route the active organization is resolved
before the role check, and a failure there answers 400, 403 or 404 (see
[Multi-tenancy](multi-tenancy.md)).

### Request-Scoped Audit Context

Once a request is admitted, the middleware binds a request-scoped audit context
around the handler: the principal's subject and username, how they
authenticated (`jwt`, `pat`, `run_token`, `internal`, `dev_bypass`, `public`), the client
address, the user agent, and the route. Audit entries read their actor and
client fields from it, so a handler records who acted without threading the
principal through every call, and every entry written during the request agrees
on the answer. The context is reset when the request finishes.

A route whose policy is `public` records a masked client address, because
nothing authenticated the caller. The address is taken from the connection
peer; set `HEGEMONY_TRUST_PROXY_HEADERS` when a trusted proxy appends to
`X-Forwarded-For`, and the header is read from the right instead, because a
caller can only add entries on the left: the right-most entry outside
`HEGEMONY_TRUSTED_PROXY_PEERS` when that lists the proxies, otherwise the entry
`HEGEMONY_TRUSTED_PROXY_HOPS` places from the right
([Audit Log](../features/audit-log.md)).

### Recording Refusals

A refused request never reaches a handler, so the middleware is the only place
that can record it (the registry's token endpoint checks its own credential and
records a refusal the same way). Three kinds of refusal get a row in the audit table:

| Refusal | Entry | Actor |
|---------|-------|-------|
| Authorization failure (403): a known caller lacked the role, the org membership, or the platform standing | `authz.denied` | The caller's principal |
| A valid service token on an internal route not listed for its kind (403, reason `service_route_forbidden`) | `authz.denied` | `service:worker` or `service:scheduler` |
| Authentication failure that still names an identity (401 on a revoked or expired personal access token, or on a refused run step's token) | `auth.failed` | The token's owner, or the run and step |
| A route switched off by the `disabled` policy (403) | `authz.denied` | The caller's address, because the check runs before authentication |

The audited object is the method and the matched route pattern
(`POST /orgs/{org_ref}/members`), not the concrete path, so one route's history
lists every refusal it produced. The recorded policy is the effective one, so a
denial on an overridden route names the policy the override put there. An
*authentication* failure that names nobody is log-only — there is no principal
to attribute it to and any client can produce one at any rate — while the
disabled-policy refusal above is recorded against the caller's address because
the route itself is the object. Bursts are throttled — see
[Access decisions](../features/audit-log.md#access-decisions).

### Policy Mapping Reference

The branch labels in the diagram are the runtime policy types (`roles`,
`target_org_roles`, `service`, …). Policy names in `actions.yaml` (and
in overrides) map to them as follows:

| Policy | Runtime behavior |
|--------|------------------|
| `public` | No authentication required |
| `authenticated` | Any valid JWT or personal access token |
| `viewer`/`auditor`/`operator`/`editor`/`approver`/`admin` | Role-based JWT checks (each role includes those below it: `admin` > `editor` > `operator` > `auditor` > `viewer`; `approver` is a separate branch under `admin`) |
| `org_member`/`org_admin` | Membership in the organization named by the route's `{org_ref}` parameter (any role / the `admin` role); platform admins always pass |
| `service` | A service token of the worker or scheduler client, for a route that kind may call (see [Internal API Protection](#internal-api-protection)) |
| `custom` | Endpoint handles auth explicitly |
| `disabled` | 403 for every caller; assignable only as an override |

The API's own documentation routes are `public` (the `system:docs` action):
Swagger UI at `/docs`, ReDoc at `/redoc`, the contract at `/openapi.json`,
and `/openapi.public.json`, the same contract without the operations that
only the platform's worker and UI call. They describe the API and return no
data of the instance.

The release the instance runs is not public. `GET /system/version` (the
`system:version` action, `authenticated`) returns the version, the commit and
the build date of the image, which the UI shows in the user menu: a version
number tells an anonymous visitor which known vulnerabilities apply. The
liveness and readiness probes return no version. The contract at
`/openapi.json` still carries the release number in `info.version`.

### Route Scope: Org vs Platform

Every route classifies as **org-scoped** or **platform-scoped**
(`apps/api/auth/org_scope.py`), and the classification changes what a role
name means:

| Classification | How it is decided | Who satisfies an `admin` policy |
|---|---|---|
| org | Path is under an `ORG_PREFIXES` entry, or an `ORG_EXCEPTIONS` entry inside a platform prefix (`/inventory/objects` and `/inventory/object-types`) | An **organization** admin of the active org, or a platform admin |
| platform | Everything else | Only a **platform** admin (realm `admin`); an org-local `admin` PAT scope is stripped |

Org-scoped routes defer the role decision until the active organization is
resolved, then evaluate the caller's *effective org roles*. Platform-scoped
routes evaluate realm roles directly.

This is a security boundary, not a formality: putting a route that reads
across tenants under an org prefix would let any organization admin read
every other tenant's data. Deployment-wide endpoints therefore live outside
the org prefixes deliberately - `GET /platform/health` is separate from
`/dashboard/stats` for exactly this reason, and the
[access review export](../guides/organizations.md#access-review)
(`GET /platform/access-review`), which lists every user, membership and token,
is a platform route so that only a platform admin can download it. The same
goes for the platform configuration (`GET /settings/platform-configuration`,
action `platform_configuration:view`), which shows every deployment setting:
`/settings` is a platform namespace, so an organization admin cannot read it.

The audit log is the one org-scoped surface whose rows the ORM tenancy guard
does not filter (its `org_id` is nullable, for platform-level entries), so its
router enforces the boundary itself: every `GET /audit-logs…` handler confines
a caller who is not a platform admin to the active organization's entries (an
entry of another organization answers 404, as if absent). The one exception is
a platform auditor token: an unbound PAT whose scopes are exactly `auditor`
(`is_platform_auditor_token`). It resolves the default organization as a
placeholder, the middleware refuses it on every org-scoped route outside
`PLATFORM_AUDITOR_ACTIONS` (`audit_log:view`, `audit_log:export`), and the
audit-log router adds no organization filter for it. Its
retention cleanup, `POST /audit-logs/cleanup`, deletes across every
organization and is therefore classified platform-scoped
(`PLATFORM_PATH_PATTERNS`), so an organization admin cannot satisfy its `admin`
policy.

A platform-scoped request still resolves the organization it names, but the
middleware also records it in `platform_request_org_id`, and audit entries
written on a platform route do not take their organization from it (see
[Multi-tenancy](multi-tenancy.md#audit)): a platform-wide operation stays a
platform-level entry that only a platform admin, or a platform auditor
token, reads.

### Separation of Duties

Building flows, running them and approving them are three separate roles:
`editor` builds flows (and may run them), `operator` runs them, and `approver`
decides approval requests. Neither `editor` nor `operator` includes `approver`:

```mermaid
flowchart LR
    Editor[Editor<br/>Builds & runs flows] -->|Cannot| Approve((Approve))
    Operator[Operator<br/>Creates & manages runs] -->|Cannot| Approve
    Operator -->|Cannot| Build((Change flows))
    Approver[Approver<br/>Reviews & approves] -->|Cannot| Create((Create runs))

    Admin[Admin] -->|Can| All[Build, run & approve]

    style Approve fill:#f96
    style Build fill:#c9f
    style Create fill:#69f
```

This ensures:

- Editors and operators cannot self-approve their own workflow runs
- Operators cannot change the flows they run, nor their schedules, webhooks
  or git sync
- Approvers cannot create runs they then approve
- Only admins have full access (for emergency situations)

An approval decided by an external system (see
[External approvals](../features/external-approvals.md)) is decided there,
not by `approver`: deciding one in Hegemony needs `approval:override`, which
only admins hold by default.

---

## Operating Modes

Hegemony supports different operating modes for development and production environments.

### Mode Comparison

```mermaid
flowchart TB
    subgraph Development["Development Mode"]
        direction TB
        D1[HEGEMONY_ENVIRONMENT=dev]
        D2[HEGEMONY_AUTH_DISABLED=true<br/>Optional]

        D1 --> D2
        D2 -->|true| MockAuth[Mock Admin Principal<br/>All roles granted<br/>Internal routes not checked]
        D2 -->|false| DevKeycloak[Full Keycloak Auth<br/>Worker and scheduler need<br/>their client secrets]
    end

    subgraph Production["Production Mode"]
        direction TB
        P1[HEGEMONY_ENVIRONMENT=prod]
        P2[HEGEMONY_AUTH_DISABLED<br/>BLOCKED]
        P3[HEGEMONY_WORKER_CLIENT_SECRET<br/>HEGEMONY_SCHEDULER_CLIENT_SECRET]

        P1 --> P2
        P2 -->|true| Fail1[❌ Startup Fails]
        P2 -->|false| P3
        P3 -->|published placeholder| Fail2[❌ API Startup Fails]
        P3 -->|not set| Fail3[❌ That service's API calls fail]
        P3 -->|unique secret| Secure[✅ Fully Secured]
    end
```

### Development Mode Features

When `HEGEMONY_AUTH_DISABLED=true`:

1. **Mock Principal**: All requests receive a mock admin principal with full roles
2. **No Keycloak Required**: Application runs without Keycloak container
3. **BFF Tickets Disabled**: Returns 400 error (tickets require real auth)
4. **Internal Routes Unchecked**: The API accepts worker and scheduler calls without a service token, and the services do not log in to Keycloak

```python
# Mock principal returned when auth disabled
Principal(
    sub="dev-user",
    username="dev",
    email="dev@localhost",
    realm_roles=["admin", "editor", "operator", "auditor"],
    client_roles=["admin"],
    groups=[],
    is_service_account=False,
)
```

### Production Mode Enforcements

| Check | Failure Behavior |
|-------|------------------|
| `HEGEMONY_AUTH_DISABLED=true` | Startup fails with `ValueError` |
| `HEGEMONY_WORKER_CLIENT_SECRET` or `HEGEMONY_SCHEDULER_CLIENT_SECRET` set to a published placeholder | API startup fails with `ValueError` |
| `HEGEMONY_WORKER_CLIENT_SECRET` or `HEGEMONY_SCHEDULER_CLIENT_SECRET` not set | Not a startup error for the API; the worker or scheduler fails its API calls with an error naming the missing variable |
| `HEGEMONY_KEYCLOAK_ISSUER` not set | Startup fails with `ValueError` |
| Keycloak unreachable | 503 Service Unavailable on auth attempts |

### Dual Issuer Configuration (Docker Environments)

In Docker environments, internal and external URLs may differ:

```mermaid
flowchart LR
    subgraph External["Browser Network"]
        Browser[Browser]
    end

    subgraph Docker["Docker Network"]
        API[API Container]
        KC[Keycloak Container<br/>keycloak:8081]
    end

    Browser -->|http://localhost:8081| KC
    API -->|http://keycloak:8081| KC
```

Configuration:

```bash
# Internal URL for JWKS fetch (API → Keycloak)
HEGEMONY_KEYCLOAK_ISSUER=http://keycloak:8081/realms/hegemony

# External URL for browser redirects (Browser → Keycloak)
HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=http://localhost:8081/realms/hegemony
```

In production (`KC_HOSTNAME_STRICT=true`), Keycloak also takes its hostname
from `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER`: the auth overlay starts it through
`deploy/compose/keycloak/keycloak-start.sh`, which sets `KC_HOSTNAME` to the
issuer's part before `/realms/` unless `KC_HOSTNAME` is set. Keycloak then
writes that address into every token, discovery document and sign-in page,
also when the API, the workers and `keycloak-init` reach it at
`keycloak:8081`. The API fetches signing keys from `HEGEMONY_KEYCLOAK_ISSUER`
directly, not through the discovery document, so the internal calls keep
working. In dev (`KC_HOSTNAME_STRICT=false`) Keycloak takes its address from
each request instead.

---

## Security Features

### Token Storage Strategy

Hegemony uses a **hybrid approach** to token storage:

```mermaid
flowchart TB
    subgraph "Current Implementation"
        direction TB
        subgraph "Standard API Calls"
            SS[sessionStorage<br/>JWT Access Token]
            APIClient[API Client] -->|Bearer Token| SS
        end

        subgraph "SSE/EventSource (BFF Pattern)"
            BFF[BFF Ticket Endpoint]
            Ticket[Single-use Ticket<br/>Server-side store]
            SSE[SSE Stream]

            SS -->|JWT| BFF
            BFF -->|Generate| Ticket
            Ticket -->|?ticket=xxx| SSE
        end
    end
```

| Storage Type | Used For | XSS Risk | Persistence |
|--------------|----------|----------|-------------|
| **sessionStorage** | JWT tokens for API calls | ⚠️ Readable by JS | Cleared on tab close |
| **BFF tickets** | SSE connections | ✅ Server-side only | Single-use, 5-min TTL |

**XSS Mitigation:**

- sessionStorage clears tokens when browser/tab closes (vs localStorage which persists)
- BFF tickets for SSE are already immune to XSS (server-side storage)
- Tokens are renewed in the browser by `oidc-client-ts` (`automaticSilentRenew`), not by the API

Because sessionStorage belongs to one tab, a link opened in a new tab or
window (a bookmark, NetBox's run links) starts without tokens and signs in
again; Keycloak's SSO session makes that silent. The redirect URI is the UI's
root, so the page the link named travels in the OIDC `state` of the sign-in
request, and the callback returns to it through the router
(`apps/ui/src/auth/returnTo.ts`). Only a path on the UI's own origin is
followed: an absolute URL, a protocol-relative `//host`, a backslash or a
control character falls back to `/`, so the state cannot be turned into an
open redirect.

### JWT Validation Security

The JWT validator (`jwt_validator.py`) implements:

| Security Feature | Implementation |
|------------------|----------------|
| **Algorithm restriction** | Only RS256 accepted |
| **Signature verification** | Via JWKS public keys |
| **Issuer validation** | Must match `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` when it is set, otherwise `HEGEMONY_KEYCLOAK_ISSUER` (one issuer, not either) |
| **Audience validation** | Must include `HEGEMONY_KEYCLOAK_AUDIENCE` (default `hegemony-api`) |
| **Expiration check** | With 30-second clock skew tolerance |
| **Required claims** | `exp`, `iat`, `sub` must be present |
| **JWKS caching** | Configurable TTL (default 1 hour) |

### Service Token Security

A service token is checked by `validate_service_token` in `jwt_validator.py`
and then by `identify_service` in `apps/api/auth/service_identity.py`:

| Security Feature | Implementation |
|------------------|----------------|
| **Signature and algorithm** | RS256 only, keys from the realm's JWKS |
| **Issuer validation** | `HEGEMONY_KEYCLOAK_ISSUER` or `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER`. A service asks Keycloak at the internal address. With a fixed hostname (production, `KC_HOSTNAME_STRICT=true`) Keycloak names the public address as the issuer; without one (dev) it names the address it was asked at. Both are the same realm, signed with the same keys |
| **Audience validation** | Must include `HEGEMONY_KEYCLOAK_AUDIENCE` (default `hegemony-api`) |
| **Expiration check** | With 30-second clock skew tolerance |
| **Required claims** | `exp`, `iat`, `sub`, `azp` |
| **Service account only** | `azp` must equal the `client_id` claim, which only a client's own service-account token carries |
| **Known clients only** | `azp` must be `HEGEMONY_WORKER_CLIENT_ID` or `HEGEMONY_SCHEDULER_CLIENT_ID`; any other client, `hegemony-automation` included, is refused |

The token is short-lived (the realm's access token lifespan, 5 minutes by
default), so a leaked token stops working soon. The client secret that gets
new tokens never travels to the API.

### Keycloak Security Features

The realm export and `keycloak-init` give the realm:

| Feature | Configuration |
|---------|---------------|
| **Brute force protection** | `failureFactor: 5`, lockout after 5 failures |
| **Account lockout** | Max 15-minute wait, not permanent |
| **SSL requirement** | `sslRequired: external` |
| **Registration disabled** | No self-registration |
| **Token lifespans** | Access: 5 min, Session idle: 30 min, Session max: 10 hr |
| **Password policy** | 12 to 128 characters, not the username or email, none of the last 5 |
| **Multi-factor authentication** | A one-time code at every sign-in for the `admin` realm role and `hegemony-api` client role |

#### Password policy

The realm sets `length(12) and maxLength(128) and notUsername and notEmail and
passwordHistory(5)`. It follows current guidance (the US National Institute of
Standards and Technology's SP 800-63B, and OWASP ASVS 2.1): length counts, so
there are no rules about character classes and no forced expiry, and long
passphrases fit.

- **Existing deployments.** A realm import never changes a realm that already
  exists, so `keycloak-init` gives a realm with no password policy this one. A
  policy set in the Keycloak administration console (**Authentication →
  Policies → Password policy**) is kept as it is.
- **Existing passwords.** Keycloak checks the policy when a password is set, so
  a password set before keeps working until it is next changed.
- **Breached passwords.** Keycloak can also refuse passwords on a list of known
  breached ones (the **Password blacklist** policy, which reads a file from its
  data directory). The bundled realm ships no such list.

#### Multi-factor authentication

Users with the `admin` realm role, or the `admin` role of the `hegemony-api`
client (the API takes either for an administrator), give a one-time code from
an authenticator app (TOTP, a time-based one-time password, as FreeOTP, Google
Authenticator or Microsoft Authenticator make) every time they sign in. At their first sign-in,
Keycloak asks them to set the app up. Other users can set one up in the
Account Console (**Account security → Signing in**), and from then on they
give a code too.

`keycloak-init` builds a browser flow for this, `hegemony browser`, and makes
it the realm's browser flow. It does so for new and existing realms alike: a
realm import never changes a realm that already exists. The flow is Keycloak's
built-in `browser` flow without Kerberos (off by default) and Organizations
(the realm does not use them), with the one-time code in three parts:

```text
hegemony browser
├── Cookie                                                    ALTERNATIVE
├── Identity Provider Redirector                              ALTERNATIVE
└── hegemony browser forms                                    ALTERNATIVE
    ├── Username Password Form                                REQUIRED
    ├── hegemony browser admin one-time code                  CONDITIONAL
    │   ├── Condition - user role: admin                      REQUIRED
    │   └── OTP Form                                          REQUIRED
    ├── hegemony browser hegemony-api admin one-time code     CONDITIONAL
    │   ├── Condition - user role: hegemony-api.admin         REQUIRED
    │   ├── Condition - sub-flow executed: not the admin part REQUIRED
    │   └── OTP Form                                          REQUIRED
    └── hegemony browser optional one-time code               CONDITIONAL
        ├── Condition - user configured                       REQUIRED
        ├── Condition - sub-flow executed: not the admin part REQUIRED
        ├── Condition - sub-flow executed: not the hegemony-api part REQUIRED
        └── OTP Form                                          REQUIRED
```

The conditions in each part must all hold. Each part skips the users an
earlier part asked for the code, so a user with both `admin` roles is asked
once. It checks whether that part ran, not whether the user lacks its role:
Keycloak finds a condition on a deleted role false for everyone, negated or
not, so a part that skipped `not hegemony-api.admin` would ask nobody once
that role was deleted. The `hegemony-api` part, and its condition in the last
part, are there only when the realm has that client role, as the bundled
realm does. The client is the one `HEGEMONY_KEYCLOAK_AUDIENCE` names.

- **When it starts.** At each user's next sign-in. A session that is already
  open keeps going until it ends.
- **A lost authenticator.** In the Keycloak administration console, open
  **Users →** the user **→ Credentials** and delete the **otp** credential. At
  the next sign-in the user sets up a new one.
- **Your own changes.** `keycloak-init` builds the flow once. At every later
  run, before it uses the flow, it brings the conditions of its parts in line:
  the `hegemony-api` part asks the `admin` role of the client
  `HEGEMONY_KEYCLOAK_AUDIENCE` names now (and is added if the flow was built
  when that client had no such role, or turned off while it has none), and
  the parts skip the users an earlier part asked as shown above. It leaves the
  rest as it is, so other changes you make under **Authentication → Flows →
  hegemony browser** stay: a `hegemony-api` part you disabled stays disabled,
  and the run then reports the code required for the `admin` role only, and
  flows you nest inside a part are left alone.
  A flow whose parts were renamed or removed is used without that check, with
  a warning, whatever the current audience, as is a `hegemony-api` part moved
  ahead of the `admin` part, which asks users with both roles twice. With the
  optional part moved ahead of the `admin` part, no `hegemony-api` part can be
  added between them: the flow is used as it is, with a warning that the
  client role is not asked, until you put the parts back in order.
  A realm whose browser flow is neither the built-in `browser` nor
  `hegemony browser` is left alone entirely.
- **An interrupted build.** `keycloak-init` builds the flow as
  `hegemony browser incomplete` and names it `hegemony browser` only once it
  is whole. If it stops part-way, its next run deletes the incomplete flow and
  builds it again. Changes to a flow already built are made the same way: a
  new condition or part stays disabled until it is complete, and the next run
  finishes what a stopped one began.
- **A code from everyone.** In the **Condition - user role** step of the
  `admin` part, change the role to `default-roles-hegemony`, which every user
  of the realm has. That part then asks everyone for a code, and the others,
  which skip the users it asked, never run.
- **Security keys and passkeys.** Keycloak's WebAuthn steps can ask for these
  instead of a code, or as well; see "WebAuthn" in Keycloak's *Server
  Administration Guide*.
- **An outside identity provider.** A user who signs in through an identity
  provider (the **Identity Provider Redirector**) never reaches the
  Keycloak forms, so require multi-factor authentication at that provider.
- **Turning it off.** `HEGEMONY_ADMIN_MFA_REQUIRED=false` makes
  `keycloak-init` set the built-in `browser` flow back at its next run. It
  keeps `hegemony browser`, and `true` uses it again. Do this only where a
  code from administrators is not wanted, such as a throwaway demo. Setting
  the built-in flow back in the administration console does not last:
  `keycloak-init` sets `hegemony browser` again at its next run.

### Step-up Authentication

Some actions need more than a signed-in user with the right role. The user
must also have signed in **recently**, so the action cannot be done from a
session left open, or with a token taken from the browser. This is step-up
authentication (the OAuth 2.0 Step Up Authentication Challenge Protocol,
RFC 9470).

These routes need it:

| Action | Routes |
|--------|--------|
| `secret_backend:manage` | Create, change and delete a secret backend |
| `permission:manage` | Set and clear an action or route override |
| `org_member:manage` | Add, change and remove an organization member |
| `api_token:manage` | Issue a personal access token |
| `platform_configuration:manage` | Change or reset a platform setting under Settings → Platform Configuration |
| `audit_sink:manage` | Add, change and delete an audit stream sink under Settings → Audit Streaming |

The generated [permissions reference](../reference/rbac.md) marks each route.
Reading, such as listing backends, tokens or the permission matrix, needs no
fresh sign-in.

#### How it works

```mermaid
sequenceDiagram
    participant User
    participant SPA as React SPA
    participant API as FastAPI API
    participant Keycloak

    User->>SPA: Delete secret backend
    SPA->>API: DELETE /settings/secrets-backends/{id}
    API->>API: Role check passes
    API->>API: auth_time older than the limit
    API->>SPA: 401, WWW-Authenticate: Bearer error="insufficient_user_authentication", max_age="300"
    SPA->>User: "Confirm it is you"
    User->>SPA: Sign in again
    SPA->>Keycloak: Sign-in in a pop-up window, max_age=300
    Keycloak->>User: Password, and the one-time code
    Keycloak->>SPA: New tokens
    SPA->>API: DELETE again, with the new token
    API->>SPA: 204
```

1. The middleware checks the role first, so only a caller who may do the
   action is asked to sign in again.
2. It then compares the token's `auth_time` with the clock. A sign-in older
   than `HEGEMONY_STEP_UP_MAX_AGE_SECONDS` (300 by default), a token with no
   `auth_time`, or one more than a minute in the future, is answered:

   ```text
   HTTP/1.1 401 Unauthorized
   WWW-Authenticate: Bearer error="insufficient_user_authentication",
       error_description="A more recent authentication is required", max_age="300"

   {"detail": "This action needs a fresh sign-in", "code": "step_up_required", "max_age": 300}
   ```

3. The web app shows a **Confirm it is you** dialog. Its button opens
   Keycloak in a pop-up window, asking for a sign-in no older than `max_age`.
   The page stays as it was, so nothing typed is lost.
4. Keycloak runs its browser flow again. With the bundled realm an
   administrator gives the password and the one-time code (see
   [Multi-factor authentication](#multi-factor-authentication)).
5. The web app repeats the request once with the new token. If that is
   refused too, the page shows the error; there is no second prompt.

The web app treats this 401 differently from an expired session: it never
starts the ordinary sign-in redirect, and cancelling the dialog leaves the
user signed in on the same page.

#### Tokens and service accounts

A personal access token or a service account (the `hegemony-automation`
client) cannot sign in again. On these routes it is refused with 403, and the
refusal is recorded in the audit log as `authz.denied` with the reason
`step_up_token`. Set `HEGEMONY_STEP_UP_ALLOW_TOKENS=true` to let them
through, for example when a pipeline manages secret backends. A stolen token
then passes too, which is what the check is there to stop.

#### Choosing the actions

The routes above are the default, declared in `apps/api/auth/actions.yaml`
(the `step_up` field). An administrator changes it per action under
**Settings → Permissions → Actions**, in the **Fresh sign-in** column:

| Choice | Effect |
|--------|--------|
| **Default** | What the registry declares for the action |
| **Required** | Every route of the action that changes something (any method but `GET` and `HEAD`) asks, and so do the routes the registry marks |
| **Not required** | No route of the action asks |

- The choice is stored in `permission_step_up_overrides`, audited
  (`permission.step_up_override.created`, `.updated`, `.deleted`), applied at
  once on the API instance that saved it and within 30 seconds on the others.
- Changing it is itself a `permission:manage` route that asks for a fresh
  sign-in.
- `permission:manage` cannot be switched: it guards this switch, and turning
  its check off would let a session left open turn off every other one. An
  action whose policy signs nobody in (`public`, `service`, `custom`) cannot
  be switched either.
- **Required** also refuses personal access tokens and service accounts on
  those routes (see below). Check what calls an action before switching it
  on: a pipeline, or a run step's token on managed state.
- The choices travel in a
  [configuration exchange](../reference/configuration-exchange.md) bundle, as
  the `permission_step_up_overrides` section. An import applies an entry only
  if the caller could make the same change in the editor (the role for
  `permission:manage`), and rejects an action that may not be switched. The
  import asks for the fresh sign-in the editor asks for (see below).

#### What to know

- **What it proves.** That the user signed in again within the limit. It
  does not prove a one-time code was used: that depends on the realm's
  browser flow. With `HEGEMONY_ADMIN_MFA_REQUIRED=false`, or for a user who
  is not a realm administrator and has set up no authenticator app (an
  organization admin can be one), the fresh sign-in is a password only.
- **The `auth_time` claim.** The access token must carry it. The bundled
  realm's `hegemony-ui` client has a mapper for it, and `keycloak-init` adds
  the mapper to a realm that was imported before it existed (it runs each
  time the stack starts). A realm you manage yourself needs the same: a
  **User Session Note** mapper for the note `AUTH_TIME`, or Keycloak's
  built-in `basic` client scope. Without the claim every step-up action is
  refused, however recently the user signed in.
- **An outside identity provider.** A user who signs in through one signs in
  again there. Whether it asks for a password or a code again is that
  provider's decision.
- **Overrides.** Giving an action to another role under **Settings →
  Permissions** keeps the check. Which actions ask is a separate switch; see
  [Choosing the actions](#choosing-the-actions).
- **Configuration exchange.** A
  [configuration exchange](../reference/configuration-exchange.md) import or
  apply that changes organizations, members, IdP mappings, permission
  overrides, which actions ask for a fresh sign-in, platform settings, or
  that adds or changes a secret backend asks for the fresh sign-in the
  matching route asks for, platform admins included.
  The web app asks the user to sign in again and repeats the import, as on the
  page; a personal access token or a service account is refused (403) unless
  `HEGEMONY_STEP_UP_ALLOW_TOKENS` is set. A preview does not ask. Other
  sections do not ask.
- **Not in the audit log.** The 401 is the ordinary first half of every
  step-up, so it is written to the API log only. The action itself is
  audited as before, once it goes ahead.
- **Pop-ups.** The sign-in window opens from a click, which browsers allow.
  A browser set to block every pop-up needs an exception for the site.
- **Turning it off.** `HEGEMONY_STEP_UP_MAX_AGE_SECONDS=0`. A very short
  limit (under a minute) can expire while the user is still signing in.
- **Dev mode.** With `HEGEMONY_AUTH_DISABLED=true` there is no sign-in, and
  the check passes.

---

## Failure Scenarios & Error Handling

### Authentication Failure Flow

```mermaid
flowchart TD
    Request[API Request] --> AuthDisabled{HEGEMONY_AUTH_DISABLED?}
    AuthDisabled -->|true| MockPrincipal[Return Mock Principal]
    AuthDisabled -->|false| HasToken{Has Bearer Token?}

    HasToken -->|No| NoToken[401 Unauthorized<br/>Missing authentication token]
    HasToken -->|"Yes, hgm_pat_ prefix"| PAT[Personal access token lookup]
    HasToken -->|Yes, a JWT| Validator{JWT Validator<br/>Available?}

    Validator -->|No| ConfigError[503 Service Unavailable<br/>Authentication service not configured]
    Validator -->|Yes| FetchJWKS{Fetch JWKS<br/>from Keycloak}

    FetchJWKS -->|Network Error| JWKSFail[503 Service Unavailable<br/>Auth service temporarily unavailable<br/>Retry-After: 30]
    FetchJWKS -->|Success| ValidateToken{Validate Token}

    ValidateToken -->|Expired| Expired[401 Unauthorized<br/>Token expired]
    ValidateToken -->|Invalid Signature| Invalid[401 Unauthorized<br/>Invalid or expired token]
    ValidateToken -->|Wrong Issuer| Invalid
    ValidateToken -->|Wrong Audience| Invalid
    ValidateToken -->|Valid| ExtractPrincipal[Extract Principal]

    PAT -->|Unknown or revoked| Invalid
    PAT -->|Expired| Expired
    PAT -->|Valid| RoleCheck

    ExtractPrincipal --> RoleCheck{Role Guard<br/>Check}
    RoleCheck -->|Insufficient| Forbidden[403 Forbidden<br/>Insufficient permissions]
    RoleCheck -->|Sufficient| Success[✅ Proceed to Handler]
```

### Error Response Catalog

| HTTP Status | Scenario | Response Body | Recovery Action |
|-------------|----------|---------------|-----------------|
| **401** | Missing token | `{"detail": "Missing authentication token"}` | Login via Keycloak |
| **401** | Expired token | `{"detail": "Token expired"}` | Refresh token or re-login |
| **401** | Invalid token | `{"detail": "Invalid or expired token"}` | Re-login |
| **401** | Missing service token on an internal route | `{"detail": "Missing service token"}` | Set `HEGEMONY_WORKER_CLIENT_SECRET` / `HEGEMONY_SCHEDULER_CLIENT_SECRET` for the calling service |
| **401** | Bad service token on an internal route | `{"detail": "Invalid service token"}`, `"Service token expired"` or `"Not a platform service token"` | Check the client ID and secret match the Keycloak client; check the realm's audience mapper |
| **401** | Sign-in too old for the action | `{"detail": "This action needs a fresh sign-in", "code": "step_up_required", "max_age": 300}` | Sign in again ([step-up](#step-up-authentication)) |
| **403** | Insufficient roles | `{"detail": "Insufficient permissions. Required role: X"}` | Request role assignment |
| **403** | A service calls an internal route not listed for its kind | `{"detail": "This service may not call this route"}` | The scheduler and the workers each call only their own routes ([Internal API Protection](#internal-api-protection)) |
| **403** | Token on a step-up route | `{"detail": "This action needs a fresh sign-in, which an access token or a service account cannot give"}` | Do it signed in, or set `HEGEMONY_STEP_UP_ALLOW_TOKENS` |
| **503** | Keycloak unreachable | `{"detail": "Authentication service temporarily unavailable"}` | Retry after 30 seconds |
| **503** | Auth not configured | `{"detail": "Authentication service not configured"}` | Check Keycloak config |

### Silent Token Renewal

The UI handles token refresh automatically:

```mermaid
sequenceDiagram
    participant SPA
    participant OIDC as react-oidc-context
    participant KC as Keycloak

    Note over SPA,KC: Token approaching expiry

    OIDC->>OIDC: automaticSilentRenew=true
    OIDC->>KC: Silent refresh request
    alt Refresh successful
        KC->>OIDC: New access token
        OIDC->>SPA: Token updated
    else Refresh failed
        OIDC->>SPA: silentRenewError event
        SPA->>SPA: Log a warning, keep the current token
        Note over SPA,KC: When the token expires, the API answers 401<br/>and the 401 recovery below signs in again
    end
```

### API 401 Recovery

When the API returns 401, the UI handles it gracefully:

```mermaid
sequenceDiagram
    participant UI
    participant API
    participant AuthProvider

    UI->>API: Request with Bearer token
    API->>UI: 401 Unauthorized

    UI->>UI: Dispatch AUTH_UNAUTHORIZED_EVENT
    AuthProvider->>AuthProvider: Handle event
    AuthProvider->>AuthProvider: Clear user state, removeUser()
    AuthProvider->>AuthProvider: signinRedirect()
```

A 401 that carries the step-up challenge
(`insufficient_user_authentication`) dispatches no event: the
[step-up](#step-up-authentication) dialog handles it instead
(`apps/ui/src/api/client.ts`).

---

## BFF Auth Gateway

The BFF (Backend-for-Frontend) auth gateway handles SSE/EventSource connections where browsers cannot use Authorization headers.

The gateway issues single-use, server-side tickets for SSE/EventSource connections (implementation: `routers/bff.py`). Regular API calls authenticate with a Bearer token.

### BFF Ticket Flow

```mermaid
sequenceDiagram
    participant Browser
    participant API as API (/auth/bff/ticket)
    participant Store as Ticket store
    participant SSE as SSE Endpoint

    Browser->>API: POST /auth/bff/ticket<br/>Authorization: Bearer {jwt}
    API->>API: Validate JWT (RBAC middleware)
    API->>API: Generate cryptographic ticket
    API->>Store: Store ticket with principal (max 10 per user)
    API->>Browser: {ticket, expires_at, ttl_seconds: 300}

    Browser->>SSE: GET /runs/{id}/monitors/stream?ticket=...
    SSE->>Store: Consume ticket (single-use)
    Store->>SSE: Principal
    SSE->>SSE: Check the run's organization
    SSE->>Browser: SSE stream
```

The SSE endpoints run in the API process and read the ticket store through
the `TicketPrincipal` dependency; they do not call `GET /auth/bff/validate`.
The run-event stream, `GET /bff/runs/{run_id}/events/stream`, works the same
way.

### Ticket Security Properties

- **Cryptographically random**: 256-bit tokens via `secrets.token_urlsafe(32)`
- **Short-lived**: 5-minute TTL (`TICKET_TTL_SECONDS` in `routers/bff.py`; not a setting)
- **Single-use**: Tickets are consumed on first validation
- **Rate-limited**: Max 10 active tickets per user

#### Rate Limit Behavior

When a user already holds 10 active (unexpired, unused) tickets:

- `POST /auth/bff/ticket` answers **HTTP 429** (`Too many active tickets. Maximum: 10`) and issues no ticket;
  `Retry-After` gives the seconds until the first of them expires
- No existing ticket is evicted; the ones the user holds stay valid
- A slot frees up when a ticket is used or expires (5 minutes at most), so the client can retry

The check and the store happen in one step, so concurrent requests cannot push a user past the limit.

### Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/auth/bff/ticket` | POST | Exchange JWT for session ticket |
| `/auth/bff/validate` | GET | Validate and consume ticket |

---

## Internal API Protection

### Service Identities

Internal endpoints (policy `service`) accept
only a platform service's own Keycloak token. The worker and the scheduler
each have a confidential client: `hegemony-worker` and `hegemony-scheduler`
(names set by `HEGEMONY_WORKER_CLIENT_ID` and `HEGEMONY_SCHEDULER_CLIENT_ID`).

- **Getting a token.** A process sends its client ID and secret
  (`HEGEMONY_WORKER_CLIENT_SECRET` or `HEGEMONY_SCHEDULER_CLIENT_SECRET`) to
  `{HEGEMONY_KEYCLOAK_ISSUER}/protocol/openid-connect/token` with the OAuth 2.0
  client credentials grant, and sends the access token as
  `Authorization: Bearer` (`packages/core/service_auth.py`,
  `get_internal_headers()` in `apps/worker/api_utils.py`). The client ID and
  secret go in the form body, not a Basic header, so a secret with `+` or `/`
  arrives intact. A client that lives longer than one token (shared, or open
  for a whole step) is built with `internal_auth()` instead, which sets the
  current token on every request. If the API answers 401 (for example after
  the realm's signing key was rotated), that client, and the worker's retry
  helpers, drop the token, log in again and send the request once more,
  unless its body was a stream: then the 401 is the answer, and the next
  request logs in. Such a re-login happens at most once every
  5 seconds per process, logged as a warning that names the client: when
  the API keeps refusing new tokens (a client ID, audience or issuer it does
  not accept), a 401 within that window is returned as it is, without a
  login or a second send. A request whose token another request already
  replaced is sent again with the newer one, at no login. Each
  process names itself in its `run.py` with `set_service_kind("worker")` or
  `set_service_kind("scheduler")`; a process that names no kind cannot log
  in, so nothing becomes a worker by accident.
- **Renewal.** The token is cached and renewed at half its lifetime, on a
  background thread, so a caller that holds a valid token does not wait for
  Keycloak at renewal. A call waits for a login only when there is no usable
  token: a process's first call, and the retry after the API refused the
  token (the 401 above). If
  Keycloak is down at renewal, the process keeps using the current token
  while it is valid and tries a new login at most every 5 seconds.
- **Checking it.** `RBACMiddleware._enforce_service_identity` in
  `apps/api/auth/rbac_middleware.py` checks the token as described in
  [Service Token Security](#service-token-security). The client the token was
  issued to (`azp`) says which kind of service is calling; nothing else in the
  request is trusted for this.
- **Per-route allow-list.** `apps/api/auth/internal_access.yaml` lists, for
  each internal route and method, the kinds of service that may call it.
  A route it does not list is refused to every service, so a new internal
  route is reachable only once someone says who calls it. A test holds the
  list to the internal routes of `routes.yaml`, both ways. Today:

| Service | May call |
|---------|----------|
| Scheduler | The routes of `internal:scheduler` and `internal:platform_configuration` |
| Worker | Every other internal route, and `internal:platform_configuration` |

- **Not a user.** A token issued to `hegemony-worker` or
  `hegemony-scheduler` is refused on every user route, also where the API
  accepts one issuer for both (`HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` unset).

```mermaid
flowchart TD
    Request[Service API Call] --> HeaderCheck{"Authorization: Bearer?"}

    HeaderCheck -->|Missing| Reject401[401 service_token_missing]
    HeaderCheck -->|Present| JWKS{Keycloak configured<br/>and JWKS reachable?}
    JWKS -->|No| Reject503["503 + Retry-After: 30"]
    JWKS -->|Yes| Validate{Signature, aud, exp,<br/>internal or public issuer?}
    Validate -->|Expired| Reject401b[401 service_token_expired]
    Validate -->|Invalid| Reject401c[401 service_token_invalid]
    Validate -->|Valid| SA{azp equals client_id?}
    SA -->|No| Reject401d[401 service_token_not_service_account]
    SA -->|Yes| Known{azp is the worker<br/>or scheduler client?}
    Known -->|No| Reject401e[401 service_client_unknown]
    Known -->|Yes| Kind{Route listed for this kind<br/>in internal_access.yaml?}
    Kind -->|No| Reject403[403 service_route_forbidden<br/>audited as authz.denied]
    Kind -->|Yes| Process[Process Request]
```

A missing or bad token names no identity, so it is logged and not audited.
A valid service on a route not listed for its kind is audited as
`authz.denied` with actor `service:worker` or `service:scheduler`. The actor
names the kind and stays that way: when step leases add an identity per
worker, its id is recorded in a field of its own, so a search on the actor
keeps finding every call of that kind. With
`HEGEMONY_AUTH_DISABLED=true` internal routes are not checked; that setting
is refused in production.

#### Setting up the clients

`deploy/compose/keycloak/realm-export.json` ships both clients without a
secret: confidential, service accounts only, with the standard, implicit and
direct-grant flows off, and mappers for `sub`, `client_id` and the
`hegemony-api` audience. `deploy/compose/keycloak/keycloak-init.sh` (step 11)
creates a client that is missing, adds any missing mapper, and sets each
client's secret from its environment variable on every run.
`docker-compose.auth.yml` requires both secrets for `keycloak-init`. To rotate
a secret, change the variable and run `up` again.

In production the API refuses to start if either secret is one of the
placeholders published in the `.env` examples or the demo stack. A missing
secret is not a startup error for the API, so a deployment can keep the
secrets out of the API's environment; the worker or scheduler then fails its
API calls with an error naming the missing variable.

### Repeated Writes

A worker that sends a write and loses the answer (a dropped connection, a
timeout, its activity retried) cannot tell whether the API applied it. So it
names each write with an `Idempotency-Key` header and sends the same key
when it tries again (`apps/api/internal_idempotency.py`):

- The first request with a key is processed. A later one with the same key
  gets the first one's answer back, with `Idempotent-Replayed: true`, and
  writes nothing. The key names the write; a repeat may carry a value that
  changed in between, and only its method and path must match (else 422).
- Only internal routes (policy `service`) and only writes (POST, PUT,
  PATCH, DELETE). A request without the header is processed as always.
- Keys are kept per kind of service, so the worker and the scheduler never
  share one. All workers share the kind `worker`, which is fine while every
  worker is trusted alike. An edge worker, or a gateway that forwards for
  many, must not: the first request with a key wins, so one that guesses
  another worker's key could answer that worker's write. For edge kinds the
  key space must include the worker's identity or its step lease.
- Only a success (2xx) is kept. A refused or failed write applied nothing,
  so its next try is processed again; and an error answer may echo the
  request (a validation error lists the fields it got, a secret's values
  included), so none is stored.
- An answer marked `Cache-Control: no-store` is not kept either. Routes that
  hand out a credential mark theirs with the `no_store` dependency (a
  secret's values, a managed state token, a file link, a registry
  password), so no credential reaches the database; a repeat of such a
  write is processed again. Every internal write route is listed in
  `tests/api/test_internal_idempotency.py` as kept or `no_store`, so a new
  route fails that test until someone decides.
- The answer is kept before it is sent, so a connection lost while sending
  it does not free the key of an applied write.
- A repeat that arrives while the first is still processed gets 503 with
  `Retry-After: 1` and `Idempotent-In-Progress: true`. The worker's retry
  helpers keep asking for up to 5 minutes for such an answer, since the
  write is underway, and a monitor's end write takes it as done by the other
  path. The request processing a key renews its claim every 30
  seconds; a claim not renewed for 2 minutes (the API stopped while
  processing it) is given up, and the next try takes the key. Only the
  request holding the claim can complete or free it, so a long write (an
  inventory sync) is never run twice.
- The answers are kept for `HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS`
  (24 by default); the `internal_idempotency_key_pruning` maintenance job
  deletes older ones, in bounded batches.

On the worker, the retry helpers in `apps/worker/api_utils.py` send one key
on every attempt of a write, and `ServiceAuth` keeps a write's key on its
401 resend. A write sent once carries no key, so it costs the API nothing
extra. A write that a later code path
can repeat uses a key named after what it writes: a monitor's end writes
(`monitor:<hash of monitor and step run>:step-end`, `…:egress-report`,
`…:completion-event`; hashed, since a monitor id may hold spaces), so a stop that repeats them after its wait records
each once.

One gap remains: the API applying a write and stopping before it keeps the
answer. The key is free again after 2 minutes, and a retry writes again.

### Router Separation

Internal and public monitor endpoints are separated into distinct routers:

| Router | Path Prefix | Auth | Purpose |
|--------|-------------|------|---------|
| `monitors.py` | `/runs/{id}/monitors` | `viewer` policy via its action in `apps/api/auth/routes.yaml` (enforced by `RBACMiddleware`); the `…/monitors/stream` route is `custom` and takes a BFF ticket | UI queries |
| `monitors_internal.py` | `/api/v1/monitors` | `service` policy via its action in `apps/api/auth/routes.yaml` (enforced by `RBACMiddleware`) | Worker ingestion |

---

## External Identity Provider Integration

Keycloak supports federation with external identity providers, enabling enterprise SSO scenarios.

### Supported Federation Methods

```mermaid
flowchart TB
    subgraph External["External Identity Sources"]
        LDAP[(LDAP/AD<br/>User Directory)]
        SAML[SAML 2.0<br/>Enterprise IdP]
        OIDC_Ext[External OIDC<br/>Provider]
        Social[Social Logins<br/>Google, GitHub, etc.]
    end

    subgraph Keycloak["Keycloak Identity Brokering"]
        UserFed[User Federation<br/>LDAP/AD Sync]
        IdPBroker[Identity Provider<br/>Brokering]
        UserStore[(Keycloak<br/>User Store)]
    end

    subgraph App["Hegemony"]
        API[FastAPI API]
        UI[React UI]
    end

    LDAP -->|Sync/Proxy| UserFed
    UserFed --> UserStore

    SAML -->|SAML Assertion| IdPBroker
    OIDC_Ext -->|OIDC Token| IdPBroker
    Social -->|OAuth2| IdPBroker
    IdPBroker -->|First Login Flow| UserStore

    UserStore -->|Issue JWT| API
    API --> UI
```

### LDAP/Active Directory Integration

For enterprise environments using LDAP or Active Directory:

```mermaid
sequenceDiagram
    participant User
    participant KC as Keycloak
    participant LDAP as AD/LDAP

    User->>KC: Login with username/password
    KC->>LDAP: Bind with user credentials
    alt Bind successful
        LDAP->>KC: User attributes (groups, email, etc.)
        KC->>KC: Map LDAP groups to realm roles
        KC->>User: Issue access token with roles
    else Bind failed
        KC->>User: Authentication failed
    end
```

**Configuration (Keycloak Admin Console)**:

1. Navigate to **User Federation** → **Add Provider** → **LDAP**
2. Configure connection settings (URL, bind DN, bind credential)
3. Set up **Mappers** for:
   - Username (e.g., `sAMAccountName`)
   - Email
   - Groups → Realm roles mapping

### SAML 2.0 Identity Provider

For SAML-based SSO with enterprise identity providers:

```mermaid
sequenceDiagram
    participant User
    participant UI as Hegemony UI
    participant KC as Keycloak
    participant SAML as SAML IdP

    User->>UI: Access protected route
    UI->>KC: Redirect to Keycloak
    KC->>SAML: SAML AuthnRequest
    SAML->>User: Enterprise login form
    User->>SAML: Authenticate
    SAML->>KC: SAML Response (signed assertion)
    KC->>KC: Validate signature, extract attributes
    KC->>KC: Map SAML attributes to claims
    KC->>UI: OIDC tokens (with mapped roles)
    UI->>User: Authenticated session
```

**Configuration**:

1. Navigate to **Identity Providers** → **Add Provider** → **SAML v2.0**
2. Import metadata from enterprise IdP
3. Configure **Mappers** for attribute-to-role mapping
4. Set up **First Login Flow** for user provisioning

### Social Login Integration

For development or external collaborator access:

| Provider | Configuration | Use Case |
|----------|---------------|----------|
| **GitHub** | OAuth2 App credentials | Developer access |
| **Google** | OAuth2 client ID/secret | Corporate Google Workspace |
| **Microsoft** | Azure AD app registration | Microsoft 365 organizations |

### Role Mapping from External IdPs

Keycloak can map external IdP attributes to Hegemony roles:

```mermaid
flowchart LR
    subgraph External["External IdP"]
        LDAPGroups["LDAP Groups<br/>CN=NetworkOps,OU=Groups"]
        SAMLAttr["SAML Attribute<br/>memberOf: NetOps"]
    end

    subgraph Keycloak["Keycloak Mappers"]
        GroupMapper[Group Mapper]
        AttrMapper[Attribute Mapper]
    end

    subgraph Roles["Realm Roles"]
        operator[operator]
        approver[approver]
    end

    LDAPGroups --> GroupMapper
    SAMLAttr --> AttrMapper
    GroupMapper --> operator
    GroupMapper --> approver
    AttrMapper --> operator
```

---

## Configuration Reference

### Complete Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| **Core Auth** ||||
| `HEGEMONY_KEYCLOAK_ISSUER` | Yes* | - | Keycloak realm URL for API (e.g., `http://keycloak:8081/realms/hegemony`) |
| `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` | No | - | Keycloak realm URL for browser redirects (if different from internal) |
| `HEGEMONY_KEYCLOAK_AUDIENCE` | No | `hegemony-api` | Expected audience claim in access tokens |
| `HEGEMONY_KEYCLOAK_UI_CLIENT_ID` | No | `hegemony-ui` | OIDC client ID for the UI |
| `HEGEMONY_KEYCLOAK_JWKS_CACHE_TTL` | No | `3600` | JWKS cache TTL in seconds |
| **Auth Control** ||||
| `HEGEMONY_AUTH_DISABLED` | No | `false` | Disable auth for dev (**blocked in prod**) |
| `HEGEMONY_ENVIRONMENT` | No | `dev` | Environment (`dev`, `prod`, `production`) |
| `HEGEMONY_STEP_UP_MAX_AGE_SECONDS` | No | `300` | Oldest sign-in accepted on [step-up](#step-up-authentication) routes; `0` turns the check off |
| `HEGEMONY_STEP_UP_ALLOW_TOKENS` | No | `false` | Let personal access tokens and service accounts call step-up routes |
| **Service Identities** ||||
| `HEGEMONY_WORKER_CLIENT_ID` | No | `hegemony-worker` | Keycloak client the workers log in with |
| `HEGEMONY_WORKER_CLIENT_SECRET` | Yes* (worker, keycloak-init) | - | That client's secret; generate with `openssl rand -base64 32` |
| `HEGEMONY_SCHEDULER_CLIENT_ID` | No | `hegemony-scheduler` | Keycloak client the scheduler logs in with |
| `HEGEMONY_SCHEDULER_CLIENT_SECRET` | Yes* (scheduler, keycloak-init) | - | That client's secret; generate with `openssl rand -base64 32` |

*Required when `HEGEMONY_AUTH_DISABLED=false`

### keycloak-init Variables

The API does not call Keycloak's admin API; there is no user sync job. The
bundled `keycloak-init` container (`deploy/compose/keycloak/keycloak-init.sh`)
configures the realm after import and reads:

| Variable | Required | Description |
|----------|----------|-------------|
| `KEYCLOAK_URL` | No | Internal Keycloak base URL (default `http://keycloak:8081`) |
| `KEYCLOAK_ADMIN` | Yes | Keycloak admin username |
| `KEYCLOAK_ADMIN_PASSWORD` | Yes | Keycloak admin password |
| `KC_REALM_NAME` | No | Realm name (default `hegemony`) |
| `HEGEMONY_UI_PUBLIC_URL` | Yes | Public UI URL, for the `hegemony-ui` redirect URIs and web origins |
| `KEYCLOAK_IMPORTED_USERS` | No | Space-separated usernames from the realm import that get the realm's default roles |
| `HEGEMONY_ADMIN_MFA_REQUIRED` | No | `false` stops requiring a one-time code from the `admin` role ([Multi-factor authentication](#multi-factor-authentication)); default `true` |
| `HEGEMONY_KEYCLOAK_AUDIENCE` | No | The API's client, whose `admin` role also needs the one-time code; default `hegemony-api`, as for the API |
| `HEGEMONY_WORKER_CLIENT_SECRET`, `HEGEMONY_SCHEDULER_CLIENT_SECRET` | Yes | Set on the worker and scheduler clients on every run ([Service Identities](#service-identities)) |
| `HEGEMONY_WORKER_CLIENT_ID`, `HEGEMONY_SCHEDULER_CLIENT_ID` | No | Those clients, which must differ (`keycloak-init` stops otherwise); default `hegemony-worker`, `hegemony-scheduler` |

### Client Configuration Summary

| Client ID | Type | Flow | Purpose |
|-----------|------|------|---------|
| `hegemony-ui` | Public | Authorization Code + PKCE | React SPA authentication |
| `hegemony-api` | Bearer-only | - | Access token audience target |
| `hegemony-automation` | Confidential | Client Credentials | CI/CD and automation service accounts; refused on internal routes |
| `hegemony-worker` | Confidential, service account only | Client Credentials | Workers' calls to internal routes |
| `hegemony-scheduler` | Confidential, service account only | Client Credentials | The scheduler's calls to internal routes |

---

## RBAC Database Schema

Hegemony stores RBAC data in the following tables:

### users

Local user profiles, taken from the token's claims: created on first login,
with username and email updated on later logins:

| Column | Type | Description |
|--------|------|-------------|
| `id` | UUID | Primary key |
| `sub` | VARCHAR(255) | Keycloak subject ID (unique, indexed) |
| `username` | VARCHAR(255) | Username (indexed) |
| `email` | VARCHAR(255) | Email address |
| `display_name` | VARCHAR(255) | Display name |
| `is_active` | BOOLEAN | Account active status |
| `created_at` | TIMESTAMPTZ | Creation timestamp |
| `updated_at` | TIMESTAMPTZ | Last update timestamp |
| `last_login_at` | TIMESTAMPTZ | Last login timestamp |

### organizations

Multi-tenant organization boundaries. These tables are actively enforced —
see [Multi-Tenancy](multi-tenancy.md) for the full model (header contract,
per-org RBAC, scope matrix, and integrity rules).

| Column | Type | Description |
|--------|------|-------------|
| `id` | UUID | Primary key |
| `slug` | VARCHAR(100) | URL-safe identifier (unique, indexed, immutable) |
| `name` | VARCHAR(255) | Organization name |
| `description` | TEXT | Description |
| `is_active` | BOOLEAN | Organization active status |
| `is_shared` | BOOLEAN | The designated shared organization (at most one) |
| `created_at` | TIMESTAMPTZ | Creation timestamp |
| `updated_at` | TIMESTAMPTZ | Last update timestamp |
| `settings_json` | JSONB | Organization-specific settings |

### org_memberships

User-organization role bindings:

| Column | Type | Description |
|--------|------|-------------|
| `id` | UUID | Primary key |
| `user_id` | UUID | FK to users.id (CASCADE delete) |
| `org_id` | UUID | FK to organizations.id (CASCADE delete) |
| `role` | VARCHAR(50) | Role within organization (default: viewer) |
| `source` | VARCHAR(20) | How it was granted: `manual` (API or UI) or `idp` (from an identity-provider claim); default `manual` |
| `created_at` | TIMESTAMPTZ | Creation timestamp |
| `updated_at` | TIMESTAMPTZ | Last update timestamp |

**Constraints**: Unique constraint on (`user_id`, `org_id`) - one membership per user per org.

### audit_logs

Security event logging:

| Column | Type | Description |
|--------|------|-------------|
| `id` | UUID | Primary key |
| `org_id` | UUID | Organization id, deliberately not a foreign key so an entry keeps naming a deleted organization (nullable; NULL for platform-level events). Stamped from the active-org context |
| `ts` | TIMESTAMPTZ | Event timestamp (indexed) |
| `event_type` | VARCHAR(100) | Event type (indexed) |
| `actor_sub` | VARCHAR(255) | Actor's Keycloak subject ID (indexed) |
| `actor_username` | VARCHAR(255) | Actor's username |
| `actor_auth_method` | VARCHAR(32) | How the actor authenticated (`jwt`, `pat`, `run_token`, ...) |
| `resource_type` | VARCHAR(100) | Type of resource affected |
| `resource_id` | VARCHAR(255) | ID of resource affected |
| `resource_name` | VARCHAR(255) | Display name of the resource at the time of the event |
| `action` | VARCHAR(100) | Action performed |
| `outcome` | VARCHAR(50) | Success/failure outcome |
| `details_json` | JSONB | Additional event details |
| `client_ip` | VARCHAR(45) | Client IP address |
| `user_agent` | TEXT | Client user agent |
| `org_visible` | BOOLEAN | Whether members of `org_id` may read the entry (default true) |

## User Provisioning

There is no sync job and nothing to configure for one. The current
implementation uses token-based RBAC. Users are provisioned on first
authenticated request; new users with no membership auto-join the `default`
org when `HEGEMONY_ORG_AUTO_JOIN=true` (the default). See
[Multi-Tenancy](multi-tenancy.md) for org resolution and per-org role
semantics.

---

## Quick Reference

### Auth Flow Cheat Sheet

| Scenario | Authentication Method | Token/Credential |
|----------|----------------------|------------------|
| User → UI → API | Bearer Token | Keycloak JWT |
| Worker / scheduler → API | Bearer Token | Keycloak JWT from its own client (`hegemony-worker`, `hegemony-scheduler`) |
| SSE/EventSource | Query param ticket | BFF session ticket |
| CI/CD → API | Bearer Token | `hegemony-automation` client credentials |
| Dev mode | Mock Principal | No token required |

### Common Troubleshooting

| Symptom | Likely Cause | Solution |
|---------|--------------|----------|
| 401 on all requests | Token expired or invalid | Re-login, check token expiry |
| 503 "Auth service unavailable" | Keycloak unreachable | Check Keycloak container, network |
| 403 on specific endpoint | Missing required role | Check user's Keycloak roles |
| "Confirm it is you" appears again after signing in, or the action fails with "needs a fresh sign-in" | The access token carries no `auth_time`, or the identity provider did not ask the user to sign in again | Check the token's claims; see [Step-up authentication](#step-up-authentication) |
| 403 "needs a fresh sign-in" for a script | A token or service account called a step-up route | Do it signed in, or set `HEGEMONY_STEP_UP_ALLOW_TOKENS=true` |
| Startup fails in prod | A worker or scheduler client secret is a published placeholder | Generate a unique secret (`openssl rand -base64 32`) and run `up` again so keycloak-init sets it |
| Worker or scheduler calls fail with "... is not set" | `HEGEMONY_WORKER_CLIENT_SECRET` or `HEGEMONY_SCHEDULER_CLIENT_SECRET` missing in that service's environment | Set it to the value keycloak-init put on the client |
| 401 on internal routes from the worker or scheduler | The client secret differs from the one on the Keycloak client, or the client lacks the `client_id` or audience mapper | Run `up` again so keycloak-init sets the secret and adds missing mappers |
| SSE connection fails | Invalid ticket | Get fresh ticket from `/auth/bff/ticket` |
| Token issuer mismatch | Docker network vs browser URL | Configure `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` |

---

## Glossary

| Term | Full Name | Description |
|------|-----------|-------------|
| **ABAC** | Attribute-Based Access Control | Authorization model that evaluates attributes (user, resource, environment) to make access decisions. More granular than RBAC. |
| **AD** | Active Directory | Microsoft's directory service for Windows domain networks, commonly used for enterprise user/group management. |
| **API** | Application Programming Interface | Set of protocols and tools for building software applications. In this context, the FastAPI backend. |
| **ASVS** | Application Security Verification Standard | OWASP's list of security requirements for web applications, used here for the password policy. |
| **BFF** | Backend-for-Frontend | Architecture pattern where a dedicated backend handles auth for a specific frontend, keeping tokens server-side. |
| **CI/CD** | Continuous Integration / Continuous Deployment | Automation practices for building, testing, and deploying code changes. |
| **CORS** | Cross-Origin Resource Sharing | HTTP mechanism that allows a server to indicate allowed origins for cross-origin requests. |
| **CRUD** | Create, Read, Update, Delete | The four basic operations of persistent storage. |
| **IdP** | Identity Provider | Service that creates, maintains, and manages identity information (e.g., Keycloak, Okta, Azure AD). |
| **JWT** | JSON Web Token | Compact, URL-safe token format for securely transmitting claims between parties. Signed with RS256 in this system. |
| **JWKS** | JSON Web Key Set | A set of public keys used to verify JWT signatures. Fetched from Keycloak's `/protocol/openid-connect/certs` endpoint. |
| **LDAP** | Lightweight Directory Access Protocol | Protocol for accessing and maintaining distributed directory information services (user directories). |
| **OAuth2** | Open Authorization 2.0 | Industry-standard authorization framework for token-based access delegation. |
| **OIDC** | OpenID Connect | Identity layer built on top of OAuth2, adding authentication and user identity claims. |
| **OWASP** | Open Worldwide Application Security Project | Non-profit that publishes web security guidance, among it the ASVS. |
| **PKCE** | Proof Key for Code Exchange | OAuth2 extension for public clients (SPAs) that prevents authorization code interception attacks. Pronounced "pixy". |
| **RBAC** | Role-Based Access Control | Authorization model where permissions are assigned to roles, and users are assigned roles. |
| **RS256** | RSA Signature with SHA-256 | Asymmetric signing algorithm using RSA keys. Keycloak signs JWTs with private key; API verifies with public key. |
| **SAML** | Security Assertion Markup Language | XML-based standard for exchanging authentication and authorization data between IdPs and service providers. |
| **SPA** | Single-Page Application | Web app that loads a single HTML page and dynamically updates content. The React UI is an SPA. |
| **SSE** | Server-Sent Events | HTTP-based protocol for servers to push real-time updates to clients. Used for live monitor streaming. |
| **SSO** | Single Sign-On | Authentication scheme allowing users to log in once and access multiple applications. |
| **TLS** | Transport Layer Security | Cryptographic protocol for secure communication over networks (HTTPS). |
| **TTL** | Time To Live | Duration for which a token, ticket, or cached item remains valid before expiration. |
| **UUID** | Universally Unique Identifier | 128-bit identifier standard (e.g., `550e8400-e29b-41d4-a716-446655440000`). Used for database primary keys. |
| **XSS** | Cross-Site Scripting | Security vulnerability where attackers inject malicious scripts into web pages viewed by other users. |

### Keycloak-Specific Terms

| Term | Description |
|------|-------------|
| **Realm** | A Keycloak namespace that manages a set of users, credentials, roles, and groups. Hegemony uses the `hegemony` realm. |
| **Client** | An application or service that can request authentication. Hegemony has five: `hegemony-ui`, `hegemony-api`, `hegemony-automation`, `hegemony-worker`, `hegemony-scheduler`. |
| **Realm Roles** | Roles defined at the realm level, shared across all clients. Primary authorization mechanism in Hegemony. |
| **Client Roles** | Roles scoped to a specific client. The API adds the roles of its own client (`hegemony-api`, the audience) to the realm roles, so its `admin` client role also makes a platform admin. |
| **Protocol Mapper** | Configures how user attributes and roles are mapped into token claims. |
| **Identity Brokering** | Keycloak feature that delegates authentication to external identity providers (SAML, OIDC, social logins). |
| **User Federation** | Keycloak feature that syncs users from external directories (LDAP, Active Directory). |
| **Bearer-only Client** | A client that only validates tokens and never initiates authentication flows. The `hegemony-api` client is bearer-only. |
| **Public Client** | A client that cannot securely store secrets (e.g., SPAs). Uses PKCE for security. The `hegemony-ui` client is public. |
| **Confidential Client** | A client that can securely store secrets (e.g., backend services). The `hegemony-automation`, `hegemony-worker` and `hegemony-scheduler` clients are confidential. |
