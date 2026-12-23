<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/webhooks.md (transformed for the in-app Help drawer).
-->

# Webhooks

An endpoint's name follows the platform's
[object name rules](../glossary.md#object-name): trimmed, not blank, at most
128 characters, no word longer than 64, and no control characters. The name is a
label; the endpoint is addressed by its generated token, not its name.

Webhooks let external systems (CI/CD, ITSM, monitoring) trigger Hegemony flows by sending an HTTP POST to a per-endpoint URL.

---

## 1. Overview & Motivation

Webhooks add an event-driven trigger path that complements existing trigger modes:

| Trigger Mode | Source | Endpoint |
|---|---|---|
| Manual | User (UI / curl) | `POST /runs` |
| Scheduled | Timer (the scheduler service polls) | `GET /internal/schedules/due` → `POST /internal/schedules/{id}/trigger` |
| **Webhook** | External system (CI/CD, ITSM, monitoring) | `POST /hooks/{path_token}` |

All three paths converge at shared run orchestration paths (`trigger_schedule_run` for scheduler, `create_run_from_request` for manual/webhook), ensuring consistent run metadata, notifications, and audit trails.

### Trigger Architecture Overview

```mermaid
flowchart LR
    subgraph External
        UI[UI / curl]
        Scheduler["Scheduler (polls due schedules)"]
        Ext[External System]
    end

    subgraph API["API (FastAPI)"]
        PostRuns["POST /runs"]
        IntTrigger["POST /internal/schedules/{id}/trigger"]
        HookTrigger["POST /hooks/{path_token}"]
        TSR["trigger_schedule_run()"]
        CRFR["create_run_from_request()"]
    end

    subgraph Temporal
        FEW["FlowExecutionWorkflow"]
    end

    UI --> PostRuns --> CRFR
    Scheduler --> IntTrigger --> TSR --> CRFR
    Ext --> HookTrigger --> CRFR
    CRFR --> FEW
```

Every path meets in `create_run_from_request()`, which is where run admission
lives. A webhook is an approved trigger there, so it still starts a flow whose
[manual runs are turned off](manual-run-control.md) — that switch refuses only
`POST /runs`, the path a person drives.

### Use cases

| Use Case | Trigger Type |
|---|---|
| Trigger a flow directly (e.g., from CI/CD or monitoring alert) | `flow` |
| Pass payload params/targets to run inputs | `flow` |

---

## 2. Architecture

### Inbound Webhook Sequence (Current)

```mermaid
sequenceDiagram
    participant Caller as External System
    participant Hook as POST /hooks/{token}
    participant Svc as WebhookService
    participant DB as PostgreSQL
    participant RunSvc as RunService
    participant Temporal as Temporal

    Caller->>Hook: POST /hooks/{token}<br/>X-Hegemony-Signature, X-Hegemony-Timestamp, body
    Hook->>Svc: check_global_ingress_limit()
    alt Global backstop exhausted
        Svc-->>Hook: shed before the endpoint lookup
        Hook-->>Caller: 429 Too Many Requests (no delivery recorded)
    end
    Hook->>DB: SELECT endpoint by path_token
    DB-->>Hook: endpoint (supplies rate_limit_per_minute)
    Hook->>Svc: check_ingress_limit(endpoint_id)
    alt Endpoint ingress budget exhausted
        Svc-->>Hook: shed before body read or secret resolution
        Hook-->>Caller: 429 Too Many Requests (no delivery recorded)
    end
    Hook->>DB: resolve the endpoint's secret (Secret, its backend)
    alt Secret or backend unavailable
        Hook-->>Caller: 503 Service Unavailable (no delivery recorded)
    end
    Hook->>Svc: process_webhook_trigger(raw_body, headers, secret)
    Svc->>Svc: check_replay_window(timestamp) (hmac_sha256 only)
    alt Timestamp outside window
        Svc-->>Hook: 401 (delivery recorded)
        Hook-->>Caller: 401
    end
    Svc->>Svc: verify signature or bearer token
    alt Signature or token invalid
        Svc-->>Hook: 401 (delivery recorded)
        Hook-->>Caller: 401
    end
    Svc->>Svc: check_source_ip(source_ip, allowed_ips)
    alt Source IP not allowlisted
        Svc-->>Hook: 403 (delivery recorded)
        Hook-->>Caller: 403
    end
    Svc->>DB: check_idempotency(endpoint_id, idempotency_key)
    alt Duplicate
        DB-->>Svc: existing delivery
        Svc-->>Hook: 409
        Hook-->>Caller: 409 Conflict (delivery_id, run_id)
    end
    Svc->>Svc: check_rate_limit(endpoint_id)
    alt Rate limited
        Svc-->>Hook: 429 (delivery recorded)
        Hook-->>Caller: 429
    end
    Svc->>DB: create pending WebhookDelivery record
    Svc->>DB: load linked flow (webhook_endpoints.flow_id)
    Svc->>RunSvc: create_run_from_request(flow/version)
    RunSvc->>Temporal: start FlowExecutionWorkflow
    Temporal-->>RunSvc: workflow_id
    Svc->>DB: update delivery (status=202, run_ids=[run_id])
    Svc-->>Hook: WebhookTriggerResponse
    Hook-->>Caller: 202 Accepted {delivery_id, triggered_runs[]}
```

### Component Placement

```mermaid
flowchart TB
    subgraph "packages/core"
      Enums["enums.py<br/>WebhookAuthMode<br/>WebhookTargetType"]
    end

    subgraph "apps/api"
        Models["models.py<br/>WebhookEndpoint<br/>WebhookDelivery"]
        Schemas["schemas.py<br/>Webhook*Create/Update/Read"]
        WebhookRouter["routers/webhooks.py<br/>CRUD management"]
        HookRouter["routers/hooks.py<br/>Public trigger"]
        WebhookSvc["services/webhooks.py<br/>HMAC, dedupe, trigger"]
        Perms["auth/actions.yaml + routes.yaml<br/>webhook actions"]
        RunSvc["services/runs.py<br/>create_run_from_request()"]
        Audit["audit.py<br/>emit_audit_log()"]
    end

    Enums --> Models
    Models --> Schemas
    Schemas --> WebhookRouter
    Schemas --> HookRouter
    HookRouter --> WebhookSvc
    WebhookSvc --> RunSvc
    WebhookRouter --> Audit
    HookRouter --> Audit
    WebhookSvc --> Audit
```

---

## 3. Domain Model

### ER Diagram

```mermaid
erDiagram
    WEBHOOK_ENDPOINTS {
        uuid id PK
        string name
        boolean enabled
        string path_token UK
        string description
        uuid secret_id FK
        string auth_mode
        int replay_window_seconds
        int rate_limit_per_minute
        uuid flow_id FK "SET NULL"
        int flow_version "pinned committed version (nullable)"
        jsonb allowed_source_ips_json
        jsonb payload_mapping_json "Reserved"
        timestamptz last_triggered_at
        timestamptz created_at
        timestamptz updated_at
        string created_by
        string updated_by
        timestamptz deleted_at
        string deleted_by
    }

    WEBHOOK_DELIVERIES {
        uuid id PK
        uuid webhook_endpoint_id FK
        string idempotency_key
        boolean signature_valid
        string source_ip
        string request_body_hash
        int response_status
        text error_detail
        jsonb run_ids "run UUIDs (one element)"
        int processing_duration_ms
        timestamptz created_at
    }

    WEBHOOK_ENDPOINTS }o--o| FLOW_DEFINITIONS : "targets one flow"
    SECRETS ||--o{ WEBHOOK_ENDPOINTS : "signs with"
    WEBHOOK_ENDPOINTS ||--o{ WEBHOOK_DELIVERIES : "receives"
```

### Enums (`packages/core/enums.py`)

```python
class WebhookAuthMode(str, Enum):
    """Authentication mode for inbound webhook verification."""
    HMAC_SHA256 = "hmac_sha256"
    HMAC_SHA512 = "hmac_sha512"
    BEARER = "bearer"

class WebhookTargetType(str, Enum):
    """Concrete target type linked to a webhook endpoint."""
    FLOW = "flow"
```

**Current semantic source of truth:**

- Inbound webhooks target **exactly one flow** via the nullable `webhook_endpoints.flow_id` column (strict N:1, mirroring `Schedule.flow_id`).
- `WebhookTargetType` (single value `flow`) survives as response vocabulary: it types `WebhookTriggeredRun.target_type` in the trigger response envelope.
- Fanout is composed inside the flow graph, not at the webhook layer: a webhook that must start several flows targets one parent flow whose nested child flows (`flow.run` steps) run the children.

### WebhookEndpoint Model (`apps/api/models.py`)

Uses `TimestampMixin`, `AuditMixin`, `SoftDeleteMixin`, `OrgScopedMixin` — same pattern as other managed resources.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `UUID` | PK, default `uuid4` | |
| `name` | `String(255)` | NOT NULL | Human-readable name |
| `description` | `Text` | nullable | |
| `enabled` | `Boolean` | NOT NULL, default `True` | Follows `NotificationDestination` pattern |
| `path_token` | `String(64)` | NOT NULL, UNIQUE | Generated via `secrets.token_urlsafe(32)` |
| `secret_id` | `UUID` | FK → `secrets.id`, SET NULL | Reuses existing Secret model |
| `auth_mode` | `Enum(WebhookAuthMode)` | NOT NULL, default `hmac_sha256` | |
| `replay_window_seconds` | `Integer` | NOT NULL, default `300` | Reject timestamps outside window (`hmac_sha256` only) |
| `rate_limit_per_minute` | `Integer` | NOT NULL, default `60` | Per-endpoint rate limit |
| `flow_id` | `UUID` | FK → `flow_definitions.id`, SET NULL, indexed, nullable | The single linked flow (mirrors `Schedule.flow_id`) |
| `flow_version` | `Integer` | nullable | Pinned committed version; `NULL` = latest committed |
| `allowed_source_ips_json` | `JSONB` | nullable | Optional IP allowlist `["10.0.0.0/8"]` |
| `payload_mapping_json` | `JSONB` | default `{}` | Reserved; not read by the trigger path |
| `last_triggered_at` | `DateTimeTZ` | nullable | Last successful trigger time |
| + `TimestampMixin` | | | `created_at`, `updated_at` |
| + `AuditMixin` | | | `created_by`, `updated_by` |
| + `SoftDeleteMixin` | | | `deleted_at`, `deleted_by` |
| + `OrgScopedMixin` | | | `org_id` (NOT NULL, tenant scope) |

### Flow Linkage

Each endpoint links at most one flow through `webhook_endpoints.flow_id`
(`ON DELETE SET NULL`) — the same shape as `Schedule.flow_id`:

- **Triggering with no linked flow** (`flow_id IS NULL`) is rejected with
  `422 "No linked flow"`; the delivery is journaled with that error.
- **Flow deletion is guarded**: deleting a flow (soft or permanent) that a
  non-deleted endpoint references returns `409 Conflict`, and the conflict
  payload lists the referencing endpoints with links to `/webhooks/{id}`.
  `ON DELETE SET NULL` is the database-level backstop for out-of-band
  deletions only.
- **History**: releases before 1.0.0 could link an endpoint to several flows
  through an N:N association table. Nested child flows (`flow.run` steps) made
  webhook-level fanout redundant, so an endpoint now links one flow through
  the single `flow_id` column, and the 1.0.0 schema has no association table.

### WebhookDelivery Model (`apps/api/models.py`)

Immutable journal — no update operations, no soft delete.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `UUID` | PK, default `uuid4` | |
| `webhook_endpoint_id` | `UUID` | FK → `webhook_endpoints.id`, CASCADE, NOT NULL | |
| `idempotency_key` | `String(255)` | nullable | From the `X-Idempotency-Key` header only; absent when the caller sends none |
| `signature_valid` | `Boolean` | NOT NULL | Whether HMAC verification passed |
| `source_ip` | `String(45)` | nullable | Caller IP (IPv4 or IPv6) |
| `request_body_hash` | `String(64)` | nullable | SHA-256 hex digest (never raw body) |
| `response_status` | `Integer` | NOT NULL | HTTP status returned |
| `error_detail` | `Text` | nullable | Error message if failed |
| `run_ids` | `JSONB` | NOT NULL, default `[]` | Array of run UUIDs created by this delivery. A delivery that started a run carries exactly one element |
| `processing_duration_ms` | `Integer` | nullable | Total processing time |
| `created_at` | `DateTimeTZ` | NOT NULL | |

**Constraints:**

- `UniqueConstraint("webhook_endpoint_id", "idempotency_key", name="uq_webhook_deliveries_endpoint_idempotency")` — dedupe enforcement
- `Index("ix_webhook_deliveries_endpoint_id", "webhook_endpoint_id")` — fast delivery log lookups
- `Index("ix_webhook_deliveries_created_at", "created_at")` — retention cleanup

The `run_ids` column is an array, but a delivery records at most one run
UUID.

---

## 4. API Contract

### Management Endpoints (Authenticated)

All management endpoints require authentication and use the standard `AUTH_ERROR_RESPONSES` pattern.

#### `POST /webhooks` — Create Webhook Endpoint

**Request Body** (`WebhookEndpointCreate`):

```json
{
  "name": "CI/CD Deploy Trigger",
  "description": "Triggers production deployment flow on successful build",
  "flow_id": "uuid",
  "secret_id": "uuid",
  "auth_mode": "hmac_sha256",
  "replay_window_seconds": 300,
  "rate_limit_per_minute": 60,
  "flow_version": null,
  "allowed_source_ips": ["10.0.0.0/8", "172.16.0.0/12"],
  "enabled": true
}
```

`flow_id` is **required** — every endpoint links exactly one flow.
`flow_version` optionally pins a committed version (`null` = latest committed).

**Response** (`201 Created`): Full `WebhookEndpoint` read schema (includes generated `path_token`, plus the resolved `flow_id` / `flow_name` / `flow_version`).

#### `GET /webhooks` — List Webhook Endpoints

**Query Parameters**: `include_deleted: bool = False`

**Response**: `list[WebhookEndpointListItem]` (each item carries `flow_id` + `flow_name`)

#### `GET /webhooks/{webhook_id}` — Get Webhook Endpoint

**Response**: Full `WebhookEndpoint` read schema.

#### `PATCH /webhooks/{webhook_id}` — Update Webhook Endpoint

**Request Body** (`WebhookEndpointUpdate`): All fields optional. `flow_id` retargets the endpoint to a different flow; `auth_mode` is immutable after creation.

**Response**: Updated `WebhookEndpoint`.

#### `DELETE /webhooks/{webhook_id}` — Soft Delete

**Response**: `204 No Content`

#### `POST /webhooks/{webhook_id}/restore` — Restore Soft-Deleted

**Response**: Restored `WebhookEndpoint`.

#### `DELETE /webhooks/{webhook_id}/permanent` — Hard Delete (Admin Only)

**Response**: `204 No Content`

#### `POST /webhooks/{webhook_id}/rotate-secret` — Rotate HMAC Secret (Admin Only)

**Request Body**:

```json
{
  "new_secret_id": "uuid"
}
```

**Response**: Updated `WebhookEndpoint`.

#### `POST /webhooks/{webhook_id}/test` — Dry-Run Validation

Validates that the endpoint configuration is viable (linked flow exists, secret resolvable, etc.) without triggering.

**Response**:

```json
{
  "valid": true,
  "checks": {
    "secret_resolvable": true,
    "flow_exists": true
  },
  "errors": []
}
```

#### `GET /webhooks/{webhook_id}/deliveries` — List Delivery Log

**Query Parameters**: `limit: int = 50`, `offset: int = 0`

**Response**: `list[WebhookDeliveryRead]`

### Public Trigger Endpoint

#### `POST /hooks/{path_token}`

Registered under the `webhook:receive` action (`public` policy) in `apps/api/auth/routes.yaml`. HMAC verification handled in the service layer.

**Flow version selection**:

- Callers always invoke the plain trigger URL.
- Version selection is controlled by webhook configuration (`flow_version`):
  - `latest committed` (`flow_version = null`) → uses the linked flow's current committed version; `400` if the flow has no committed version
  - `pinned committed version` → uses the configured committed version and rejects the request with `404` if the linked flow does not have that version

**Request body conventions**:

- The body must be a JSON object. By default the whole object becomes the run's `params`.
- Alternatively, top-level `params` and/or `related_targets` keys are honored explicitly: `params` must be an object, `related_targets` maps target roles to arrays of devices. When either key is present, only those keys are used.
- The values are data. The worker never renders them as templates, so a `{{ ... }}` in a payload reaches the flow as the text that was sent, and each value is checked in full against its field ([Templates in run inputs](flow-interface-builder.md#templates-in-run-inputs)).
- For a flow with an interface, a key that names none of its fields is dropped. A whole body sent as `params` keeps only the fields the flow declares.

**Targeting devices by query**: when the flow's device field allows queries
(`allow_query: true`, see
[Flow Interface Builder](flow-interface-builder.md#device-queries-allow_query)),
`params` may carry a query for it instead of devices, for example
`{"params": {"fleet": {"query": {"tag.role": "edge"}}}}`. The run targets the
devices in the endpoint's organization (and the shared one) that match when
the request arrives; a query that matches none is rejected with `400`.

**Naming a device in `related_targets`**: each entry is either a Hegemony device
UUID, or the pair the inventory sync keys provider-sourced devices on:

```json
{
  "related_targets": {
    "targets": [
      "0b7f1e4c-1f3a-4a1e-9a6b-5c2d8e7f0a11",
      { "provider_id": "netbox:primary", "external_id": "1042" }
    ]
  }
}
```

The second form exists because the system that fires the webhook knows its own
object id and cannot know the UUID Hegemony minted for it. `provider_id` is the
inventory provider's id exactly as it appears on the device — the `provider_id`
field of the device in the API — which is `{type}:{name}` in the default
organization and `{type}:{name}:{org_id}` in every other organization.
`external_id` is the object's id in that provider.

Three limits apply, all deliberate:

- A reference resolves only within the **endpoint's own organization**. A device
  UUID may also name a device in the shared organization; a provider reference
  may not, because a UUID cannot be guessed and `netbox:primary` plus a small
  integer can be.
- At most **100** provider references per request, counted across all roles.
- At most `HEGEMONY_INVENTORY_MAX_RUN_TARGETS` targets in total (UUIDs and
  references together, default 10000) — a run may not have more targets than
  that anyway, and the request is rejected with `422` before any lookup runs.

A reference that names no device in that organization is rejected with `400`,
the same way an unknown device UUID is, and the rejection repeats the
reference: `related_targets names devices not in this organization's
inventory: targets: provider_id='netbox:primary' external_id='1042'`. That text
is recorded in the delivery journal and in the `webhook.rejected` audit entry,
so the usual cause — the source fired before the next sync imported the
object — is visible where an operator looks first. It also means a holder of
the endpoint secret can learn whether a given pair exists in the endpoint's
organization. The secret already allows launching runs against that
organization's devices, so this adds no capability it did not have; treat the
secret accordingly and rotate it if it leaks.

**Required Headers (all auth modes)**:

| Header | Description |
|---|---|
| `Content-Type` | `application/json` |

**Required Headers (signature-based auth: `hmac_sha256`)**:

| Header | Description |
|---|---|
| `X-Hegemony-Signature` | HMAC-SHA256 hex digest |
| `X-Hegemony-Timestamp` | Unix epoch seconds (integer) |

**Required Headers (bearer token auth: `bearer`)**:

| Header | Description |
|---|---|
| `Authorization` | `Bearer <token>` |

**Required Headers (NetBox's signature: `hmac_sha512`)**:

| Header | Description |
|---|---|
| `X-Hook-Signature` | HMAC-SHA512 hex digest of the raw body (no timestamp) |

**Optional Headers**:

| Header | Description |
|---|---|
| `X-Idempotency-Key` | Unique key for deduplication |

**Response Codes**:

| Code | Meaning |
|---|---|
| `202 Accepted` | Trigger accepted, run creation initiated |
| `400 Bad Request` | Linked flow has no committed version |
| `401 Unauthorized` | Invalid signature or expired timestamp |
| `403 Forbidden` | Source IP not allowed (IP-allowlist) |
| `404 Not Found` | Unknown path token or disabled endpoint; pinned `flow_version` not found on the linked flow |
| `409 Conflict` | Duplicate idempotency key |
| `413 Payload Too Large` | Request body exceeds configured max size |
| `422 Unprocessable Entity` | Trigger rejected: no linked flow (`"No linked flow"`), linked flow deleted, linked flow outside the endpoint's org (and not shared-org), or invalid payload |
| `429 Too Many Requests` | Endpoint rate limit exceeded, the request was shed by the ingress limit before processing, or the linked flow is at its [run limits](run-limits.md). `Retry-After` gives the seconds to wait, except at the concurrent-run limit, where the wait is unknown |
| `503 Service Unavailable` | Secret backend unavailable/unresolvable |

**Success Response** (`202`):

```json
{
  "delivery_id": "uuid",
  "triggered_runs": [
    {
      "target_type": "flow",
      "target_id": "uuid",
      "target_name": "Deploy Flow",
      "flow_id": "uuid",
      "flow_name": "Deploy Flow",
      "run_id": "uuid",
      "workflow_id": "string"
    }
  ]
}
```

`triggered_runs` is a list, but it always carries **exactly one element** — the run started for the endpoint's single
linked flow. `target_type` is always `"flow"` (`WebhookTargetType`).

---

## 5. Security

### Who can change an endpoint

Creating, editing, validating and deleting an endpoint needs the `editor`
role (or `admin`), and re-pointing it at another secret needs `admin`
(`webhook:rotate_secret`), through **Rotate secret** or an edit that changes
`secret_id`; an edit that sends the unchanged secret stays an editor's.
Operators and viewers can open an endpoint, and operators can read its
delivery log. The list offers them no change actions, and the endpoint page
shows its change buttons locked, naming the role they need. See the
[permissions reference](../reference/rbac.md).

### HMAC Verification Flow

```mermaid
flowchart TD
    Start([Incoming Request]) --> ResolveSecret["Resolve secret from<br/>Secret / SecretBackend"]
    ResolveSecret -->|Failed| Reject503["503: Secret unavailable<br/>(no delivery recorded)"]
    ResolveSecret -->|OK| ParseHeaders{Parse X-Hegemony-Timestamp<br/>& X-Hegemony-Signature}
    ParseHeaders -->|Missing| Reject401a[401: Missing headers]
    ParseHeaders -->|Present| CheckWindow{Timestamp within<br/>replay_window_seconds?}
    CheckWindow -->|No| Reject401b[401: Timestamp expired]
    CheckWindow -->|Yes| ComputeHMAC["Compute HMAC-SHA256<br/>key=secret<br/>msg=timestamp + '.' + raw_body"]
    ComputeHMAC --> Compare{"hmac.compare_digest()<br/>(constant-time)"}
    Compare -->|Mismatch| Reject401d[401: Invalid signature]
    Compare -->|Match| CheckIP{Source IP in<br/>allowlist?}
    CheckIP -->|Blocked| Reject403[403: IP not allowed]
    CheckIP -->|OK or no list| Accept([Continue to dedupe + trigger])
```

### Signature Algorithm

```text
signature = HMAC-SHA256(
    key = resolved_secret_bytes,
    msg = f"{timestamp}.{raw_body}".encode("utf-8")
).hexdigest()
```

Where:

- `timestamp` = value of `X-Hegemony-Timestamp` header (string, Unix epoch seconds)
- `raw_body` = raw request body bytes decoded as UTF-8
- Comparison uses `hmac.compare_digest()` (constant-time)

Mode `hmac_sha512` checks the signature NetBox puts on a webhook that has a
secret:

```text
X-Hook-Signature = HMAC-SHA512(
    key = resolved_secret_bytes,
    msg = raw_body
).hexdigest()
```

NetBox signs no timestamp, so this mode has no replay window: a captured
request stays valid. Send an `X-Idempotency-Key` (a replay of the same key is
answered `409`), restrict `allowed_source_ips` to NetBox, and keep the
endpoint behind TLS.

### Secret Handling

- Webhook HMAC secrets are stored via the existing `Secret` model and resolved through whichever secret backend the deployment configures.
- `WebhookEndpoint.secret_id` is a FK to `secrets.id`.
- At verification time, the service resolves the secret value through the `SecretBackend` infrastructure.
- **Rotation is a cutover**: rotating repoints the endpoint at the new secret, and only that secret verifies from then on. Update senders before rotating, or deliveries signed with the old secret are rejected.

### Rate Limiting

Two budgets run at different points in the request, for different reasons.

**Delivery limit** — `check_rate_limit`, `rate_limit_per_minute` per endpoint:

- In-memory per-endpoint token bucket — plain synchronous code built on
  `time.monotonic()`; the event loop's single-threaded execution keeps it safe
  without any locking.
- Stored as `dict[UUID, _RateLimitBucket]` in module scope.
- Limits are tracked in memory per API instance; counters reset on restart and are not shared across instances.
- Runs *after* authentication and the idempotency check, so it only meters
  requests that are going to create a delivery.

**Ingress limit** — `check_ingress_limit`, charged in the router right after
the endpoint lookup and before every other cost:

- Because the delivery limit runs fourth, every rejection ahead of it is
  unmetered: a replayed idempotency key costs a `SELECT` and returns 409
  forever, and a bad signature, missing header, stale timestamp or
  secret that resolves to nothing each costs a `create_delivery` write and
  returns 401. (A secret *backend* failure is different: `_resolve_webhook_secret_value`
  raises 503 in the router before the service is reached, so no delivery row is
  written for it.)
  Replaying one captured signed request was therefore unbounded work.
- The budget's size is `rate_limit_per_minute × multiplier`, so it cannot be
  charged until the endpoint row is loaded: a flood still costs one indexed
  `SELECT` each. What it is charged before is the body read and the secret
  resolution, so shed traffic reaches neither the secret backend nor a delivery
  write. (Skipping that `SELECT` too is what the global backstop below is for.)
  **No delivery row is recorded for a shed request** —
  writing one is the cost the guard exists to avoid, so shed traffic does not
  appear in the deliveries list.
- Sized as `rate_limit_per_minute × webhook_ingress_limit_multiplier`
  (default `10`), in a **separate** bucket registry. Both properties are
  deliberate: a shared registry would charge an accepted request twice and make
  endpoints reject at half their configured rate, and a budget at or below the
  delivery limit would convert ordinary retries into 429.
- Ordinary traffic is unaffected. A client retrying a delivery still receives
  `409 Conflict` with the original `delivery_id` — the answer it needs — rather
  than being shed.
- Process-local, with the same caveat as the delivery limit: shedding is not
  shared across replicas, so multi-instance deployments still want an external
  limiter in front.

**Global backstop** — `check_global_ingress_limit`,
`webhook_global_ingress_per_minute` (default `6000`):

- The per-endpoint ingress budget is sized from `rate_limit_per_minute`, so it
  cannot be charged until the endpoint row is loaded — a flood aimed at the
  public path still costs one indexed `SELECT` each. This ceiling is charged
  before that lookup, so the query is skipped too.
- One bucket shared by every endpoint by construction, so it is an aggregate
  ceiling rather than a per-endpoint throughput limit: 6000/minute is 100
  lookups per second for the whole API instance, not per endpoint. It has to be
  sized above the aggregate rate and its bursts, or one busy endpoint sheds
  another's.
- Session acquisition from the pool still happens (it is a FastAPI dependency),
  but no query is issued.

---

## 6. Idempotency & Concurrency

### Dedupe Key Derivation

1. If `X-Idempotency-Key` header is present → use its value.
2. Otherwise → no idempotency enforcement (each request creates a new delivery).

A request refused with `429` does not use up its key: nothing ran, so the caller
can send the same key again once `Retry-After` has passed. A refusal by the
endpoint's rate limit or the flow's run limits keeps its delivery record, without
the key; one by an ingress limit creates no record.

### DB Constraint

```sql
UNIQUE (webhook_endpoint_id, idempotency_key)
```

On conflict: return `409 Conflict` with the existing `delivery_id` and representative `run_id` (if available).

### Webhook Trigger Execution

Webhook-triggered execution resolves the endpoint's **single linked flow** and calls `create_run_from_request()` once:

- The response's `triggered_runs[]` carries exactly one item for the started run.
- The run's event log opens with `Run started by webhook '<endpoint name>'`.
- A webhook that must start several flows targets one parent flow whose graph runs the children as nested child flows (`flow.run` steps) — fanout lives in the flow graph, not the webhook layer.

---

## 7. Observability

### Structured Log Fields

Webhook log entries carry these fields where they apply:

```json
{
  "webhook_endpoint_id": "uuid",
  "delivery_id": "uuid",
  "run_ids": ["uuid"],
  "source_ip": "string",
  "source_ip_masked": "string"
}
```

The service's entries (`services/webhooks.py`) carry the full `source_ip`.
The router's entries (`routers/hooks.py`: a request shed by an ingress limit,
a rejected or an accepted trigger) carry `source_ip_masked` instead, and a
rejected trigger's entry adds `status` and `internal_error_detail`.

### Audit Events

| Action | Event Type | Resource Type |
|---|---|---|
| Create endpoint | `entity.created` | `webhook_endpoint` |
| Update endpoint | `entity.updated` | `webhook_endpoint` |
| Delete endpoint | `entity.deleted` | `webhook_endpoint` |
| Restore endpoint | `entity.restored` | `webhook_endpoint` |
| Rotate secret | `entity.updated` | `webhook_endpoint` |
| Trigger (success) | `webhook.triggered` | `webhook_endpoint` |
| Trigger (rejected) | `webhook.rejected` | `webhook_endpoint` |
| Trigger (duplicate idempotency key) | `webhook.duplicate` | `webhook_endpoint` |
| Run started by a trigger | `run.started` | `run` |

The trigger endpoint is public: the request is authenticated by its HMAC
signature or bearer token, but no user identity is behind it. Its audit entries
record the client address masked to the network (the last IPv4 octet, or the
IPv6 /64) as `source_ip_masked`, and name the actor `system:webhook` rather than
a person. The service's log entries are a separate record and keep the full
address under `source_ip`, so the two fields are not interchangeable.

A restore carries the endpoint as it stands afterwards, so the entry says what
came back rather than only that something did.

A successful trigger records two entries because it changes two objects: one on
the endpoint and one on the run it started. The run's entry carries
`trigger_source: webhook` in its details, so a webhook-started run is told apart
from a manual or scheduled one by that detail rather than by a separate verb —
every run start is the `start` action.

---

## 8. Calling a Webhook Endpoint

Repeatable examples for calling a webhook endpoint in each auth mode (HMAC-SHA256, bearer and NetBox's HMAC-SHA512).

### Prerequisites (applies to every mode)

1. Create a webhook endpoint in UI or via `POST /webhooks`.
2. Capture the generated `path_token`.
3. Ensure the endpoint links a valid flow (`flow_id`).
4. Use a unique `X-Idempotency-Key` per test call unless intentionally testing duplicate handling.
5. Create a secret for the auth mode and link the webhook to it. The endpoint
   reads the secret's folder through the secret's own backend and takes the
   first of the keys `value`, `secret`, `hmac`, `hmac_key`, `token`, `key` it
   finds — or the only key, when the folder holds exactly one. For
   `hmac_sha256` and `hmac_sha512` that value is the signing key; for `bearer` it is the token
   callers send. A Configuration Exchange bundle links the two with
   `secret_ref: <secret name>`; the name is unique within the organization.
6. For local testing two paths can be used:
   - API route: `POST http://localhost:8000/hooks/{path_token}`
   - UI route: `POST http://localhost:5173/api/hooks/{path_token}` (note: CORS may apply, use API route for auth testing to avoid CORS issues)
7. In production, use the northbound app URL under `/api`:
   - `POST https://<app-domain>/api/hooks/{path_token}`

### Local vs Production routing behavior

- **Local development**
  - Direct API call: `http://localhost:8000/hooks/{path_token}`
  - UI/dev-server proxy call: `http://localhost:5173/api/hooks/{path_token}`
  - Vite proxies `/api/*` to API and rewrites `/api` away, so `/api/hooks/...` becomes `/hooks/...` on the backend.

- **Production**
  - UI is served by nginx, and northbound API calls are made via `/api/*` on the app domain.
  - nginx proxies `/api/*` to the API service (`http://api:8000/*`), so externally-visible `POST /api/hooks/{path_token}` maps to backend `POST /hooks/{path_token}`.

- **API prefix convention**
  - Hegemony's northbound convention is `/api` — there is no `/api/v1` prefix for webhook routes.

---

### Bearer mode test

Configure endpoint with:

- `auth_mode = bearer`
- `secret` pointing to a secret containing the expected bearer token value

Send request:

```bash
BODY='{"event":"deploy","env":"dev"}'
WEBHOOK_BEARER_TOKEN='REPLACE_WITH_BEARER_TOKEN'
IDEMPOTENCY_KEY='bearer-test-001'
WEBHOOK_PATH_TOKEN='{path_token}'

curl -i -X POST "http://localhost:8000/hooks/${WEBHOOK_PATH_TOKEN}" \
  -H "Authorization: Bearer ${WEBHOOK_BEARER_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \
  -d "$BODY"
```

Expected outcomes:

- `202 Accepted` when token matches and target trigger succeeds.
- `401 Unauthorized` for missing/invalid `Authorization` header.
- `409 Conflict` when reusing the same idempotency key for the same endpoint.
- `429 Too Many Requests` with `Retry-After` if endpoint rate limit is exceeded.

Notes:

- Bearer mode requires `Authorization: Bearer <token>` and does **not** require `X-Hegemony-Timestamp` / `X-Hegemony-Signature`.
- HMAC mode requires both `X-Hegemony-Timestamp` and `X-Hegemony-Signature`.
- NetBox mode (`hmac_sha512`) requires `X-Hook-Signature` only.
- Hegemony does not inject inbound webhook headers for caller requests; caller must provide headers.

### Recipe: a NetBox event rule starts a flow against the device it is about

NetBox signs a webhook that has a secret with `X-Hook-Signature`
(HMAC-SHA512 over the body, no timestamp), and Hegemony's `hmac_sha512` mode
checks exactly that signature. NetBox also lets a webhook carry extra headers
and render its own body. Together with provider references in
`related_targets`, that is enough for a change in NetBox to start a flow
against the device the change is about, with nothing to install on either
side.

1. In Hegemony, create a webhook endpoint with `auth_mode = hmac_sha512`, link
   the flow it should start, and give it a secret holding the signing secret.
   Restrict `allowed_source_ips` to NetBox's address: the signature carries no
   timestamp, so this and the idempotency key below are what stop a replayed
   request. Note the endpoint's `path_token`.
2. In NetBox, create a **Webhook** (Operations → Integrations → Webhooks):
   - **URL**: `https://<hegemony>/api/hooks/<path_token>`
   - **HTTP method**: `POST`, **HTTP content type**: `application/json`
   - **Secret**: the same signing secret. NetBox then signs every request.
   - **Additional headers**:

     ```text
     X-Idempotency-Key: {{ request.id }}
     ```

     NetBox renders the headers and the body with Jinja2 from the same
     context. The request id makes each delivery its own idempotency key, so a
     NetBox retry of the same event is answered `409` rather than starting a
     second run. (Older NetBox releases expose it as `request_id`.)
   - **Body template**:

     ```json
     {
       "params": {
         "event": "{{ event }}",
         "netbox_device": "{{ data.name }}"
       },
       "related_targets": {
         "targets": [
           {"provider_id": "netbox:primary", "external_id": "{{ data.id }}"}
         ]
       }
     }
     ```

     `data.id` **must be quoted**: `external_id` is text on both sides, and an
     unquoted integer is rejected with `422`. `provider_id` is the id of the
     NetBox provider in Hegemony — `netbox:<name>` in the default organization,
     `netbox:<name>:<org uuid>` in any other (see "provider references" above).
3. In NetBox, create an **Event Rule** (Operations → Integrations → Event
   Rules) for object type `dcim | device`, event `Object updated` (and any
   other events you want), action type *Webhook*, action object the webhook
   from step 2. A condition (for example on `status`) keeps ordinary edits from
   starting runs.

With `auth_mode = bearer` instead, leave the NetBox secret empty and add
`Authorization: Bearer <token>` to the additional headers. That works on
every NetBox release too, but NetBox stores the token in plain text with the
webhook and shows it to anyone who can view webhooks; with `hmac_sha512` the
NetBox side holds only the signing secret, and nothing it sends can be reused
as a credential for another endpoint.

Two limits, stated plainly:

- **A device created in NetBox cannot be targeted until the next provider
  sync.** The reference resolves against Hegemony's own inventory, and a device
  NetBox has just created is not in it yet, so an `Object created` rule that
  targets `{{ data.id }}` is rejected with the `400` above until the sync runs.
  Trigger on `Object updated`, or use the event to start a flow with no
  device target.
- **`payload_mapping_json` is stored but not applied.** The endpoint carries it
  (see the schema above) and Configuration Exchange round-trips it, but the
  trigger path does not read it: the body's `params` are the run's inputs as
  sent. Render the parameters you need in the body template instead.

---

### HMAC mode test

Configure endpoint with:

- `auth_mode = hmac_sha256`
- `secret` pointing to the signing secret

Signature formula:

`signature = HMAC_SHA256(secret, "{timestamp}.{raw_body}")` (hex digest)

Send request:

```bash
BODY='{"event":"deploy","env":"dev"}'
TS=$(date +%s)
SECRET='<hmac-secret>'
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -binary | xxd -p -c 256)
WEBHOOK_PATH_TOKEN='{path_token}'
IDEMPOTENCY_KEY='hmac-test-001'

curl -i -X POST "http://localhost:8000/hooks/${WEBHOOK_PATH_TOKEN}" \
  -H "X-Hegemony-Timestamp: $TS" \
  -H "X-Hegemony-Signature: $SIG" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \
  -d "$BODY"
```

Expected outcomes:

- `202 Accepted` when signature is valid and timestamp is within replay window.
- `401 Unauthorized` for missing headers, invalid signature, or replay-window violation.
- `409 Conflict` for duplicate idempotency key.

Replay-window check (HMAC only):

- Request is accepted only when `abs(now_utc_epoch - X-Hegemony-Timestamp) <= replay_window_seconds`.
- Too-old or too-far-in-future timestamps are rejected.

---

### NetBox mode test (`hmac_sha512`)

Configure endpoint with:

- `auth_mode = hmac_sha512`
- `secret` pointing to the secret NetBox signs with

Signature formula (what NetBox sends):

`X-Hook-Signature = HMAC_SHA512(secret, raw_body)` (hex digest)

Send request:

```bash
BODY='{"params":{"event":"updated"}}'
SECRET='<netbox-webhook-secret>'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha512 -hmac "$SECRET" -binary | xxd -p -c 256)
WEBHOOK_PATH_TOKEN='{path_token}'
IDEMPOTENCY_KEY='netbox-test-001'

curl -i -X POST "http://localhost:8000/hooks/${WEBHOOK_PATH_TOKEN}" \
  -H "X-Hook-Signature: $SIG" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: ${IDEMPOTENCY_KEY}" \
  -d "$BODY"
```

Expected outcomes:

- `202 Accepted` when the signature matches the body.
- `401 Unauthorized` for a missing `X-Hook-Signature` or a wrong signature.
- `409 Conflict` for duplicate idempotency key.

---

### Quick negative tests checklist

- Bearer: wrong token → `401`
- HMAC: tamper body after signing → `401`
- HMAC: stale timestamp (older than replay window) → `401`
- NetBox (`hmac_sha512`): body changed after signing, or signed with another secret → `401`
- Any mode: repeated `X-Idempotency-Key` on same endpoint → `409`
- Any mode: source IP outside `allowed_source_ips` (if configured) → `403`
