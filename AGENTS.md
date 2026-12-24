<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Hegemony Agent Instructions

This file is the one set of instructions for every coding agent: GitHub Copilot, Codex and other tools read `AGENTS.md` directly, and Claude Code reads it through `CLAUDE.md`. Change the rules here, not in a tool-specific copy.

## Area rules

Rules for one part of the tree live in `.github/instructions/`. Copilot loads them through `applyTo`, and Claude Code through the `.claude/rules/` links and their `paths`. If your tool loads neither, read the matching file before you edit that area:

| Area | Rules |
| --- | --- |
| Python in `apps/`, `packages/`, `tests/` | [backend](.github/instructions/backend.instructions.md) |
| Worker (`apps/worker/`) | [worker](.github/instructions/worker.instructions.md) |
| Flow graph and execution engine | [flow patterns](.github/instructions/flow-patterns.instructions.md) |
| UI (`apps/ui/`) | [UI](.github/instructions/ui.instructions.md), and for components and pages [design system](.github/instructions/ui-design-system.instructions.md) |
| Compose, Dockerfiles, env files, settings | [deploy and 12-Factor](.github/instructions/deploy.instructions.md) |
| Reviewing code, designs or specs | [review voice](.github/instructions/voice.instructions.md) |

## Non-negotiables (every change)

- Start with a short plan listing files to touch in: API + Worker + UI + Tests/Docs.
- Before creating anything new, search the repo for overlap and name the existing code you reuse or extend.
- Prefer reuse/refactor over creating parallel implementations. If new code is needed, explain why reuse is not possible.
- End with verification steps (commands + what success looks like).
- A new file starts with an SPDX header. Only work done for Rexonix s.r.o. uses the first-party header shown in [CONTRIBUTING.md](CONTRIBUTING.md#spdx-and-source-headers), which names Rexonix s.r.o. as the copyright holder and Jakub Trávník as the author. Other work names the person who holds its copyright, as that section explains.

## Definition of Done (feature complete means ALL that apply)

- API: route + schema + error shape + persistence (if any)
- Worker: handler/activity + idempotency + retry policy
- UI: page/component wiring + loading/error/empty states + client/types updated
- Tests: a change with logic carries a test that fails without it (the happy path, and the failure path it handles); a declarative change needs none of its own. Read "When to add a test" in `CONTRIBUTING.md` before writing one.
- Docs: any env/config additions + migration note if DB changed
- Observability: structured logs include run_id/step_id/device_id when applicable

## Tooling + CI/Pre-commit Parity (non-negotiable)

### Single source of truth for checks

- Prefer `Taskfile.yml` tasks as the canonical way to run checks locally.
- If CI runs a check, there must be a Taskfile command for it (or the CI must call the Taskfile task).
- If pre-commit runs a check, it must also be runnable via a Taskfile task.

### Required local verification before marking work “done”

Run the relevant commands (at minimum):

- Python: `task py:all` and `task test`
  > **Note:** `task py:all` runs `py:typecheck` (non-strict). The pre-push hook runs `py:typecheck:strict` (`uv run ty check --error-on-warning`). Run `uv run ty check --error-on-warning` locally to catch warnings before pushing.
- UI: `task ui:verify` (runs `ui:all` — format, lint, CSS/Tailwind lint, typecheck, api-headers, contract-types, page-docs, e2e-route-fallback — plus `api:verify-types-sync` to verify generated types are in sync, build, and Playwright smoke E2E) and `task ui:audit`

### UI E2E rules (Playwright)

- E2E tests live in `apps/ui/e2e/` and use `@playwright/test`.
- Keep “smoke” tests deterministic and backend-independent by mocking `/api/*` using Playwright routing.
- Tag smoke tests with `@smoke` so we can run a fast subset locally / pre-commit.
- Prefer role-based locators (`getByRole`, `getByLabel`, `getByText`) and only add `data-testid` when necessary.

### CI expectation

- CI must run full Playwright E2E (`npm --prefix apps/ui run test:e2e`) on pushes to `main` and on PRs that touch UI paths.
- On failure, CI should upload the Playwright HTML report as an artifact.

## Architecture Overview

Hegemony is a **Temporal-based workflow orchestration platform** for network infrastructure automation. The system has clear component boundaries:

```text
UI (React/Vite) → API (FastAPI) → Temporal → Worker (Python) → Network Devices
                       ↓
                  PostgreSQL (App DB)
                       ↓
                  Git Remotes (HTTPS/SSH) — clone/fetch/push via API only
Scheduler (Python) → API (/internal/schedules/due, /internal/schedules/{id}/trigger)
```

- **API** (`apps/api/`): Control plane, REST endpoints, SSE streaming, database persistence, **Git operations** (clone/fetch/push)
- **Worker** (`apps/worker/`): Temporal activities, handler execution, SSH transport
- **Scheduler** (`apps/scheduler/`): Polls due schedules and triggers runs via `/internal/schedules/due` and `/internal/schedules/{id}/trigger`
- **Packages** (`packages/core/`): Shared enums, settings, logging (NO framework imports)
- **UI** (`apps/ui/`): React TypeScript app with Vite

## Key Patterns

> **Detailed patterns** (where handlers live, flow graph model, token-based scheduler, fork/join, failure policies, trigger limits) are in the `.github/instructions/flow-patterns.instructions.md` file.

### Database Migrations

> ⚠️ **MUST READ [`migrations.md`](docs/development/migrations.md) before creating any migration.**

Alembic migrations live in `apps/api/alembic/versions/`. Quick reference:

| Aspect | Convention |
|--------|------------|
| File naming | `YYYYMMDD_NNN_description.py` (e.g., `20260204_024_add_jobs.py`) |
| Revision ID | `NNN_short_description` (e.g., `024_add_jobs`) |
| down_revision | Previous migration's revision ID |

The detailed guide in `docs/development/migrations.md` covers:

- Complete file template (copy-paste ready)
- Common patterns (tables, enums, indexes, FKs)
- Pre-flight checklist
- Troubleshooting

## Developer Commands

```bash
# Start dev stack (default overlays: auth + s3 + otel + openbao-internal)
task compose:dev:up

# Start dev stack with only core services (no auth/s3/otel/openbao-internal)
task compose:dev:up SERVICES=core

# Rebuild specific container after code changes
task compose:dev:rebuild:worker
task compose:dev:rebuild:api
task compose:dev:rebuild:ui
task compose:dev:rebuild:scheduler

# Start prod stack (GHCR images + auth + s3 + otel; openbao-internal is opt-in)
task compose:prod:up

# Start prod stack built from local source
task compose:prod:up SERVICES=auth,s3,otel,prod-local

# Opt-in internal OpenBao in production (when explicitly desired)
task compose:prod:up SERVICES=auth,s3,otel,openbao-internal

# Run db migrations
task db:migrate

# Regenerate API client/types
task api:regenerate         # Recommended: export OpenAPI + generate TS types (no containers)

# Run tests
task test

# Pre-commit checks
task precommit

# View logs (dev)
task compose:dev:logs -- worker
task compose:dev:logs -- api
task compose:dev:logs -- ui
task compose:dev:logs -- scheduler
```

## Critical Conventions

1. **Enums in `packages/core/enums.py`**: All status values, phases, kinds must be defined here. This module must NOT import FastAPI, Temporal, or SQLAlchemy.

2. **Activity results go through API**: Workers emit events/artifacts via HTTP to `API_BASE_URL/internal/...` endpoints, not direct DB writes.

3. **SSE for real-time updates**: Event Streaming in UI  `/runs/{id}/events` SSE endpoint. Events are stored in `run_events` table.

4. **Target resolution**: Steps can target devices via:
   - `target_selectors: [{type: role, role: "upgraded_device"}]` - resolves from flow context
   - `targets: [{type: ip, addresses: ["8.8.8.8"]}]` - direct IP targeting

5. **Monitor lifecycle**: Background monitors run async, track `step_run_id` for status updates on completion. Schedule modes: `count`, `duration`, `until_join`.

6. **RBAC is centralized**: Runtime authorization is enforced by `RBACMiddleware` using the registry in `apps/api/auth/actions.yaml` (`resource:verb` actions with default policies) and `apps/api/auth/routes.yaml` (every route mapped to one action) via `lookup_permission()`. Do **not** reintroduce scattered `dependencies=[Require*]` route guards. If auth docs/OpenAPI drift, fix generation logic (registry-driven), not individual route decorators.

7. **Audit coverage is enforced**: every mutating route (POST/PUT/PATCH/DELETE) must emit an audit entry via `emit_audit_log` with before/after state and be registered in `apps/api/audit_coverage.yaml` (or be `exempt` with a reason). `task test:audit:coverage` fails otherwise; see `docs/development/audit-logging.md`.

8. **Regenerate the API contract with the change**: after any change to an API route or schema, run `task api:regenerate` and commit `apps/api/openapi.json` and `apps/ui/src/api/generated/` in the same change. CI fails when they drift.

## 12-Factor App Principles

Hegemony follows [12-Factor App](https://12factor.net/) methodology. **Non-negotiable.**

> Full 12-Factor details are in the `.github/instructions/deploy.instructions.md` file.

Key rules: all config from `HEGEMONY_*` env vars, stateless processes, logs to stdout (JSON), no hardcoded hostnames, migrations via `task db:migrate` (never on startup). See `packages/core/settings.py` for the settings module.

## File Locations for Common Tasks

| Task | Location |
|------|----------|
| Add step handler | `hegemony-step-plugins` repo: a wheel under `plugins/` claiming a namespace prefix (`hegemony.step_handlers` entry point, `hegemony_step_sdk.BaseHandler`); see its CONVENTIONS.md |
| Add API endpoint | routes live in `apps/api/routers/`, `apps/api/main.py` only includes routers |
| Add DB model | `apps/api/models.py` + migration |
| Add enum value | `packages/core/enums.py` |
| Add check type | `hegemony-step-plugins` repo: a probe under `probes/` (`hegemony.probes` entry point, `hegemony_step_sdk.BaseProbe`) — serves monitors and one-shot `probe.*` handlers |
| UI components | `apps/ui/src/pages/` or `apps/ui/src/components/` |
| Git operations | `apps/api/services/git_ops.py` (clone/fetch/push subprocess) |
| Git sync (pull) | `apps/api/services/sync/flow_git/pull.py` |
| Git push | `apps/api/services/sync/flow_git/push.py` |
| Exploded format | `apps/api/services/sync/serialization/layouts/exploded.py` |
| Async push dispatcher | `apps/api/services/sync/flow_git/queue.py` |
| Git repo CRUD | `apps/api/routers/git_repositories.py` |
| Git cache | `apps/api/services/sync/transport/git.py` |

## UI Design System (Critical Rules)

Hegemony UI follows a strict design system to prevent drift and ensure consistency. **All UI changes must comply.**

> Full UI design system rules are in `.github/instructions/ui-design-system.instructions.md`. Canonical spec: `docs/development/ui-design-system.md`.

**Non-negotiable summary:** Tailwind v4 + shadcn/ui only. No page-level CSS files. Semantic color tokens only. Compose shared primitives from `components/ui/`. Update E2E when navigation changes.

## Release Process & Conventional Commits

### Commit Message Format

All commits **must** follow [Conventional Commits](https://www.conventionalcommits.org/):

```text
type(scope): description

[optional body]

[optional BREAKING CHANGE: description]
```

**Allowed types:** `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`

**Scopes:** optional and free-form (lower-case letters, digits and single dashes, at most 20 characters, comma-separated for several). Common ones: `api`, `worker`, `scheduler`, `ui`, `core`, `ci`, `deploy`, `deps`, `docs`, `auth`, `db`, `inventory`, `sync`, `notifications`, `security`, `tests`, `release`, `legal`, `openbao`, `tf-state`

### DCO sign-off

Every commit needs a `Signed-off-by:` trailer under the Developer Certificate of Origin; the DCO app rejects a pull request with an unsigned commit. An agent never signs off in its own name: the person directing the session certifies the commit. Commit with `git commit -s` while `GIT_AUTHOR_NAME`/`GIT_AUTHOR_EMAIL` and `GIT_COMMITTER_NAME`/`GIT_COMMITTER_EMAIL` name that person, so the sign-off matches the author, and credit the agent in a `Co-authored-by:` trailer. See [CONTRIBUTING.md](CONTRIBUTING.md#licensing-and-dco).

### Version Bumps

| Commit prefix | Bump |
|---|---|
| `fix(...)` | PATCH |
| `fix(deps)` for a dependency update that fixes a vulnerability in what ships; `build(deps)` and `chore(deps)` release nothing | PATCH |
| `feat(...)` | MINOR |
| `!` before the colon on any type, or `BREAKING CHANGE:` | MAJOR |

### Release Pipeline

1. Features → `main` (via PRs); `N.x` LTS lines take security backports only
2. Start a release by hand: `task release:run` (or `task release:run -- N.x`) dispatches `release.yml`, which runs:
   - **release gate**: every plugin pin in `.github/plugin-pins.json` must be a released tag (`task release:manifest:check` is the offline form CI runs on every PR); writes `hegemony-release.json`
   - **semantic-release**: tag `vX.Y.Z`, GitHub Release (with `hegemony-release.json` attached), CHANGELOG
   - **docker-publish**: 5 images to GHCR (`api`, `worker`, `scheduler`, `ui`, `egress-nflog`)
   - **notify-demo**: `repository_dispatch` (`platform-release`) to `hegemony-demo` (releases from `main` only)

### Docker Images

```text
ghcr.io/<OWNER>/hegemony/{api,worker,scheduler,ui,egress-nflog}:X.Y.Z
```

See `docs/development/release-process.md` for full details.

## Specs & Documentation

Architecture docs live in `docs/architecture/overview.md`. Feature guides live in `docs/features/`. Contributor guides for larger subsystems live in `docs/development/` (for example `docs/development/extensions.md`); they describe the current system, not its history. UI design system rules in `docs/development/ui-design-system.md`. The documentation system itself (generated reference pages, freshness gates) is described in `docs/development/documentation-system.md`.
