---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

name: new-api-endpoint
description: "Add or change a REST API endpoint in Hegemony (apps/api/routers): routing, schemas, RBAC registry, audit coverage, regenerated UI types and tests. Use whenever a task adds a route or changes a route's request or response."
argument-hint: "Describe the endpoint (resource, methods, purpose)"
---
Add a new API endpoint to Hegemony.

## Steps

1. Search existing routers to find the right file or avoid duplicates:

   ```bash
   ls apps/api/routers/
   ```

2. Add the route in the appropriate `apps/api/routers/*.py` file (or create a new router if it's a new domain).
3. If creating a new router, register it in `apps/api/main.py`.
4. Define request/response schemas in `apps/api/schemas.py`.
5. If persistence is needed, add the DB model in `apps/api/models.py` and create a migration.
6. If the endpoint changes state, emit an audit entry with `emit_audit_log` (before/after snapshots from the router's `*_AUDIT_FIELDS`, vocabulary from `packages/core/enums.py`) and register the route in `apps/api/audit_coverage.yaml`; a read-only POST goes under `exempt:` with a reason. `task test:audit:coverage` fails until you do. See `docs/development/audit-logging.md`.
7. Regenerate API types and update UI client:

   ```bash
   task api:regenerate
   ```

   This regenerates `apps/ui/src/api/generated/api-types.ts`. Update any UI component call sites that consume the new endpoint.
8. Add at least one happy-path and one failure-path test.

## Conventions

- Routes live in `apps/api/routers/`, `main.py` only includes routers
- RBAC is centralized via `RBACMiddleware` — do NOT add `dependencies=[Require*]` guards
- Internal worker and scheduler endpoints use the `/internal/` prefix and require the calling service's Keycloak token (`Authorization: Bearer`). List the route under an `internal:*` action in `apps/api/auth/routes.yaml`: the scheduler may call only `internal:scheduler` and `internal:platform_configuration`, a worker every other internal action (`apps/api/auth/service_identity.py`)
- All enums in `packages/core/enums.py` — must NOT import FastAPI, SQLAlchemy, or Pydantic (keep enums as pure Python datatypes)
