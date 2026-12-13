<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Contributing to Hegemony

Thanks for helping make Hegemony better. This project is a Temporal-based workflow orchestration platform for network infrastructure automation, with a FastAPI control plane, Temporal workers, scheduler, React/Vite UI, PostgreSQL persistence, and Git-backed configuration workflows.

Hegemony iterates actively; the [Releases page](https://github.com/hegemony-sh/hegemony/releases) lists the current version and its release notes. Review release notes before upgrading, and keep contributions small, well-tested, and tied to a concrete issue or design discussion.

Hegemony is itself developed with AI coding agents, under the gates described in [AI-Assisted Development](docs/development/ai-assisted-development.md). Every change, whoever or whatever drafted it, passes the same checks and a human review.

For the system map, start with [Architecture Overview](docs/architecture/overview.md) and the [Glossary](docs/glossary.md).

## Code of Conduct and security

By participating, you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

Report vulnerabilities privately through the process in [SECURITY.md](SECURITY.md). Do **not** open public issues for vulnerabilities, leaked secrets, exploit details, or suspected compromise.

## Licensing and DCO

The [Code of Conduct](CODE_OF_CONDUCT.md) is adapted third-party documentation
under CC-BY-4.0; preserve its attribution and license when editing it. The
source-code licensing and contribution rules below continue to apply to code.

Hegemony is licensed under **AGPL-3.0-or-later**. See [LICENSE](LICENSE) and [LICENSING.md](LICENSING.md). Your contribution is licensed under the same terms, and contributing it transfers no copyright to the project. There is no Contributor License Agreement.

Instead, every commit must be signed off under the [Developer Certificate of Origin](https://developercertificate.org/) (DCO), version 1.1. A `Signed-off-by:` line certifies that you wrote the change, or otherwise have the right to submit it under the project licence. Sign off with `git commit -s` (`--signoff`), which adds a trailer like this:

```text
Signed-off-by: Your Name <your.email@example.com>
```

The DCO GitHub App checks every commit in a pull request. The name and email in the sign-off must match the commit's author, so commit with the identity you sign off with. Merge commits and commits by GitHub bot accounts (Dependabot, Renovate, `github-actions[bot]`) are skipped.

To add a missing sign-off to every commit on your branch:

```bash
git rebase --signoff origin/main
git push --force-with-lease
```

**Commits written by an AI coding agent** are signed off by the person who directs the agent and submits the work; the agent cannot make the DCO's promise itself. That person is the commit's author and adds their own `Signed-off-by:`, and the agent is credited in a `Co-authored-by:` trailer. An agent must never sign off in its own name. Setting `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` to that person in the agent's environment and having it commit with `git commit -s` produces exactly that.

Licensing questions: [contact@hegemony.sh](mailto:contact@hegemony.sh).

## Prerequisites

Use the same toolchain as CI whenever possible:

| Tool | Expected version or note |
| --- | --- |
| Python | 3.14 for local development and CI parity (3.11.5 or later is supported) |
| uv | Python dependency management and command runner |
| Node.js | 20+ |
| npm | Use the lockfile in `apps/ui/package-lock.json` |
| Docker + Docker Compose | Local dev stack; use Docker Engine 20.10+ with the Compose v2 plugin because the dev stack uses `host-gateway` for `host.docker.internal` |
| Task | Canonical command runner: <https://taskfile.dev/> |
| pre-commit | Installed through the Python environment |

Optional but useful:

- Playwright browser dependencies for UI E2E work.

Every stack, dev included, runs flow containers inside a Docker-in-Docker sandbox container instead of directly on your Docker daemon. The host must therefore allow privileged containers and have IPv6 enabled (the stack network is dual-stack), and its kernel must support iptables, ip6tables and the NFLOG target. See [Production Hardening](docs/deployment/production-hardening.md#host-requirements) for the full list.

## Local setup

The platform installs its plugin packages (the SDKs, the core steps, probes and
transports, the core notification transports and the Vault backend) from PyPI:
`uv.lock` records the exact versions and their hashes, and the images install
those files. The versions are the plugin releases pinned in
`.github/plugin-pins.json`, and `task release:manifest:check` fails if the lock
and the pins disagree. So `uv sync` needs no plugin checkout.

From the Hegemony checkout, use these commands (`--all-extras` installs the
step-handler wheels the api and worker images ship, which the tests import):

```bash
uv sync --frozen --all-extras
task ui:install
uv run pre-commit install
cp deploy/compose/.env.dev.example deploy/compose/.env.dev
task compose:dev:up
```

Review the values in `.env.dev` before you start the stack.

`task compose:dev:up` runs the migration service before starting the dev stack. Use `task db:migrate` later when you need to apply newly added migrations to an already-running local environment. `task dev:up` rebuilds the dev stack and runs the smoke tests against it.

Then open:

- UI: <http://localhost:5173>
- API: <http://localhost:8000>

The Temporal console is not started by the dev stack: it authenticates nobody and is scoped to no organization. Open it on demand with `task compose:temporal:ui:dev` and close it again — see [`docs/operations/temporal-admin-access.md`](docs/operations/temporal-admin-access.md).

The plugin packages live in their own repositories. To change a plugin and
the platform together, finish the setup above first, since a later
`uv sync --frozen --all-extras` puts the PyPI packages back. Then put the four
plugin repositories beside this one and install them into `.venv` in place of
the PyPI packages:

```bash
task siblings:checkout   # clone them, at the pinned commits
task plugins:link        # editable installs of the packages uv.lock names
```

`task plugins:link` leaves `uv.lock` alone, so `uv sync` restores the PyPI
versions. So does every `uv run`, and with it every `task` command built on
`uv run` (`task test` among them): it syncs `.venv` to `uv.lock` before it runs.
While you work on the linked checkouts, keep `UV_NO_SYNC=1` set, for example
`UV_NO_SYNC=1 task test`; unset it, or run `uv sync`, to go back to the PyPI
packages. The release checks (`task release:manifest:check`) also read
these checkouts, so run `task siblings:checkout` before them and after a pull
that moves a pin. It leaves a plugin checkout with uncommitted changes as it is
and says so. The repositories are public, so these clones need no GitHub
credentials. See [Inventory Plugin Development](docs/development/inventory-plugins.md)
for the sibling layout and the provider install model.

To drive Compose without Task, use `deploy/compose/dc.sh`, a thin wrapper around `docker compose` that the compose tasks share. From `deploy/compose`, with `.env.dev` in place:

```bash
cd deploy/compose
./dc.sh run --rm migrate      # Run migrations
./dc.sh up -d                 # Dev stack: base file, default overlays, sandbox
```

For the dev defaults, `./dc.sh up -d` runs:

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.auth.yml \
  -f docker-compose.s3.yml -f docker-compose.otel.yml \
  -f docker-compose.openbao-internal.yml \
  -f docker-compose.openbao-internal-dev.yml -f docker-compose.dind.yml \
  --env-file .env.dev up -d
```

If you call `docker compose` yourself, keep `-f docker-compose.dind.yml`: it provides the sandbox, and the worker refuses to start without one.

Compose tasks accept `SERVICES` to choose a stack's optional overlays (`auth`, `s3`, `otel`, `https`, `registry`, `openbao-internal`, `prod-local`). The Docker-in-Docker sandbox that runs flow containers is not one of them: every stack carries it whatever the list says, so `SERVICES=core` means the base file plus the sandbox, and the old `dind` name is a deprecated no-op. See the root `Taskfile.yml` and `deploy/compose/Taskfile.yml` before adding new compose behavior.

## Project layout

| Path | Purpose |
| --- | --- |
| `apps/api/` | FastAPI control plane, REST routes, SSE, persistence, auth, Git operations |
| `apps/worker/` | Temporal activities/workflows, handler execution, SSH/device interaction |
| `apps/scheduler/` | Scheduler process that triggers due schedules and maintenance ticks via the API |
| `apps/ui/` | React + TypeScript + Vite UI |
| `packages/core/` | Shared enums, settings, logging, and framework-free core utilities |
| `deploy/compose/` | Dockerfiles and compose overlays for local/dev/prod deployment |
| `docs/` | Architecture, feature specs, development guides, release process |
| `tests/` | Python tests for API, worker, scheduler, DB, sync, auth, and domain behavior |

## Branching model

Contributors target `main`, the default branch. `N.x` long-term-support branches take security backports only, and maintainers own them.

```mermaid
gitGraph
  commit id: "main"
  branch feature/my-change
  checkout feature/my-change
  commit id: "work"
  checkout main
  merge feature/my-change
  commit id: "release" tag: "vX.Y.Z"
```

Summary:

1. Create feature/fix branches from `main`.
2. Open pull requests back to `main`.
3. Maintainers start a release by hand; semantic-release picks the version, tags it, and publishes the images.

See [Release Process](docs/development/release-process.md) for the full flow.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/). The commit-msg hook and CI enforce this through `commitlint.config.mjs`.

Allowed types include:

- `feat`
- `fix`
- `docs`
- `style`
- `refactor`
- `perf`
- `test`
- `build`
- `ci`
- `chore`
- `revert`

The scope is optional and free-form: one or more comma-separated names,
each lower-case letters, digits and single dashes, at most 20 characters
(`api`, `tf-state`, `api,ui`). Common scopes:

| Scope | Use for |
| --- | --- |
| `api` | FastAPI routes, schemas, services, and API contracts. |
| `worker` | Temporal worker workflows, activities, handlers, and device execution. |
| `scheduler` | Scheduler process and schedule dispatch behavior. |
| `ui` | React/Vite UI, generated API types, and frontend tests. |
| `core` | Shared framework-light package code in `packages/core`. |
| `ci` | GitHub Actions, hooks, and automated checks. |
| `deploy` | Docker, Compose, runtime images, and deployment manifests. |
| `deps` | Dependency updates and lockfile-only dependency changes. |
| `docs` | Documentation-only changes. |
| `auth` | Authentication, authorization, RBAC, sessions, and tokens (run step tokens included). |
| `db` | Database models, migrations, indexes, and persistence schema. |
| `inventory` | Inventory SDK integration, provider registry, inventory APIs, and object models. |
| `sync` | Platform sync, configuration exchange, import/export, and sync adapters. |
| `notifications` | Email, webhooks, Shoutrrr, and notification delivery. |
| `security` | Security scans, hardening, secrets, and vulnerability fixes. |
| `tests` | Test-only changes that span multiple product areas. |
| `release` | Versioning, changelog, tags, release automation, and publishing. |
| `legal` | Licensing, DCO, REUSE metadata, and legal notices. |
| `openbao` | The bundled OpenBao: bootstrap, policies, and its KV and Transit mounts. |
| `tf-state` | Managed Terraform/OpenTofu state: store, locks, key wrapping, and its API. |

Examples:

```text
feat(api): add run reconciliation endpoint
fix(ui): preserve filters on runs refresh
test(worker): cover monitor retry behavior
feat(worker)!: replace legacy handler payload format

BREAKING CHANGE: handler inputs now require versioned payload envelopes.
```

## Definition of Done

A feature is not done until all relevant layers are complete. Use this checklist before asking for review:

| Area | Done means |
| --- | --- |
| API | Route, schema, error shape, and persistence are implemented when applicable. |
| Worker | Handler/activity, idempotency, and retry policy are implemented when applicable. |
| UI | Page/component wiring, loading/error/empty states, and client/types are updated when applicable. |
| Tests | A change with logic carries a test that fails without it: the happy path, and the failure path it handles. A declarative change needs no test of its own. See [When to add a test](#when-to-add-a-test). |
| Docs | Environment/config additions and migration notes are documented; docs mapped to the changed code in `docs/docs-map.yaml` are updated (or the PR carries the `docs-not-needed` override). |
| Observability | Structured logs include `run_id`, `step_id`, and `device_id` when applicable. |

## Local quality gates

`Taskfile.yml` is the single source of truth for local checks. If CI or pre-commit runs a check, it should be runnable through a Taskfile task. [Developer Commands](docs/reference/commands.md) lists every task with its description.

Run the relevant commands before pushing. For broad changes, run all required rows.

| Change type | Required local checks |
| --- | --- |
| Python/API/worker/scheduler/core | `task py:all`, `uv run ty check --error-on-warning`, `task test` |
| Auth or route changes | `task test:auth:route-coverage` plus targeted auth tests |
| Mutating routes or state-changing services | `task test:audit` (coverage registry, vocabulary, emitter reachability) plus a test that asserts on the audit row |
| Database/schema changes | `task db:revision -- "short message"`, migration review, `task test` |
| API contract changes | `task api:regenerate`, `task api:verify-openapi-sync`, `task api:verify-types-sync` |
| UI changes | `task ui:verify`, `task ui:audit` |
| Markdown/docs | `task docs:all` (lint, links, generated-page sync, claims) |
| Dependency changes | `task py:licenses:check` and/or `task ui:licenses:check` |
| Security-sensitive changes | Relevant targeted tests plus `task security:all` when practical |
| Everything before review | `task precommit` |

Notes:

- `task py:all` runs the non-strict typecheck. The pre-push expectation is strict typing through `uv run ty check --error-on-warning`.
- `task ui:verify` includes UI checks, build, generated-type sync verification, and Playwright smoke E2E.
- `task api:verify-types-sync` checks generated UI API types against Git. If generated files intentionally changed, commit or stage them before treating the check as green.
- Do not bypass hooks with `--no-verify` unless a maintainer explicitly asks you to diagnose hook infrastructure.

## Testing guidelines

### Backend and workflow tests

- Use pytest.
- `task test` runs tests in parallel with pytest-xdist.
- Each test has five minutes, setup and teardown included (pytest-timeout, set in `pyproject.toml`). A test that hangs fails with the stack it was stuck in, so the run still finishes and names it. A test that must wait longer sets `@pytest.mark.timeout(<seconds>)`; `--timeout=0` lifts the limit for one run.
- `task test:serial` is useful for debugging order-sensitive failures.
- Run the tests for the area you changed first (`uv run pytest tests/<area>`), and the whole suite (`task test`) once before review.
- Don't rerun a failing test hoping it passes. Rerun it after a change it covers, as part of the full suite, or to diagnose it (for example `task test:serial` for an order-sensitive failure). A test that passes on a second run without a change is flaky: that is a bug to report, not a pass.
- Keep tests deterministic; avoid network/device dependencies unless the test is explicitly integration-oriented.
- `task test:e2e:flows` runs real flows through a throwaway stack (API, PostgreSQL, Temporal and a worker with the pinned step plugins). Run it when you change the engine, the worker or the plugin pins; see [Flow End-to-End Tests](docs/development/flow-e2e-tests.md).

### When to add a test

A test earns its place by catching a regression that nothing else would catch. Each one costs every later change a slower suite and every reader more code. Before writing one, name the breakage it catches. If the only answer is "someone deletes the line I just added", don't write it.

- **Logic gets a test.** Parsing, branching, permissions, retries, state transitions and error handling get a test that fails without the change: the happy path, and the failure path the change handles.
- **A bug fix gets one test** that fails on the base branch and passes with the fix.
- **A declarative change gets none of its own:** a config value, a default, a string, a dependency bump, a rename, a docs change. The existing gates cover the contracts around them: OpenAPI and type sync, the RBAC and audit registries, the docs checks.
- **A contract between two files is worth a test** when they can drift apart unnoticed, such as the CI job and the compose overlay starting the same image (`tests/deploy/test_objectstore_ci_parity.py`). Restating one file is not: a test that greps the source for the line you added, or asserts a value equals itself, guards nothing.
- **Don't test your own fake.** If a stub or fixture the test writes provides the behaviour under test, nothing real is tested.
- **No change detectors.** Snapshots of large output, exact file lists and exact counts break on unrelated changes and teach people to update them without reading.
- **Check that it fails.** Revert the change, or reason it through, and confirm the test goes red for the reason the change exists.
- **Extend the area's existing test file** rather than adding a new one, and keep tests in proportion to the change.

### UI tests

- E2E tests live in `apps/ui/e2e/` and use `@playwright/test`.
- Smoke tests must be tagged with `@smoke` so they can run quickly in local hooks and CI subsets.
- Smoke tests should be backend-independent by mocking `/api/*` with Playwright routing.
- Prefer role-based locators such as `getByRole`, `getByLabel`, and `getByText`.
- Add `data-testid` only when accessibility-first locators are not practical.
- Update E2E coverage when navigation, critical flows, or page-level states change.

### Auth coverage

When adding or changing API routes, run:

```bash
task test:auth:route-coverage
```

Every API route must be covered by centralized RBAC expectations.

### Audit coverage

Every route that can change state (POST, PUT, PATCH, DELETE) must carry an audit decision in `apps/api/audit_coverage.yaml`: `audited` once the handler emits an entry, `exempt` with a reason when nothing durable changes, or `known_gaps` naming the change that will close it (that list only shrinks). Run:

```bash
task test:audit:coverage
```

[Audit Logging](docs/development/audit-logging.md) explains how to write an entry that answers when, who, object, action, details, and diff.

## Database migrations

Read [Database Migrations](docs/development/migrations.md) before creating a migration.

Rules:

- Use Alembic revisions in `apps/api/alembic/versions/`.
- The chain starts at the 1.0.0 baseline, `001_baseline_1_0_0`. Never edit it: a schema change is a new revision on top, numbered from `002`. Databases created before 1.0.0 are not supported.
- Use the repo naming convention: `YYYYMMDD_NNN_description.py`.
- Use revision IDs such as `NNN_short_description`.
- Set `down_revision` to the previous migration ID.
- Never run migrations on application startup.
- Run migrations explicitly with `task db:migrate`.
- Include downgrade behavior unless a maintainer explicitly approves otherwise.
- Keep the chain equal to the models: `tests/db/test_migration_baseline_postgresql.py` upgrades an empty PostgreSQL database and compares it with them (CI runs it in `postgres-tests`; locally it needs `HEGEMONY_TEST_DATABASE_URL`, see [Database Migrations](docs/development/migrations.md)). What it does not compare (primary keys, an index's access method, defaults no model declares, triggers and the view) needs an assertion of its own in the revision that changes it.
- Mention operator impact in docs or the PR when data migrations, locks, or long-running changes are involved.

Create a migration with:

```bash
task db:revision -- "describe the change"
```

## API contract and generated types

When you touch FastAPI routes, schemas, auth behavior, or OpenAPI-visible response shapes, regenerate and commit the contract artifacts:

```bash
task api:regenerate
```

Commit all applicable outputs:

- `apps/api/openapi.json`
- `apps/ui/src/api/generated/`

Do not hand-edit generated API types. Fix the schema/source and regenerate instead.

The contract is also the published API reference. A new router tag needs a display name, a description and a group in `apps/api/openapi_docs.py`, and an endpoint that only the platform's own worker or UI calls is marked `x-internal` there. See [The contract as a reference](docs/architecture/schema-enforcement.md#the-contract-as-a-reference).

## UI design system

Hegemony UI uses Tailwind v4 and shadcn/ui primitives. Follow [UI Design System](docs/development/ui-design-system.md) and [UI Quality Standards](docs/development/ui-quality.md).

Rules:

- Use shared primitives from `apps/ui/src/components/ui/`.
- Use semantic color tokens; do not hardcode one-off color palettes.
- Do not add page-level CSS files. (Two legacy stylesheets are documented exceptions — see "No Bespoke CSS Rule" in the design system doc; do not add to them.)
- Keep loading, error, and empty states explicit.
- Preserve accessibility with keyboard navigation, labels, and role-aware markup.
- Update generated API types and client wrappers when API payloads change.
- Update Playwright tests when navigation or core user flows change.

## Backend and worker rules

Important architecture constraints:

- Enums for statuses, phases, and kinds live in `packages/core/enums.py`.
- `packages/core/` must not import FastAPI, Temporal, or SQLAlchemy.
- API routers live in `apps/api/routers/`; `apps/api/main.py` should only include routers and app wiring.
- Workers emit events and artifacts through API `/internal/...` endpoints, not direct database writes.
- SSE provides real-time run updates through `/runs/{id}/events`; persisted events live in `run_events`.
- Runtime authorization is centralized through `RBACMiddleware` and the registry in `apps/api/auth/actions.yaml` (`resource:verb` actions with default policies) + `apps/api/auth/routes.yaml` (every route mapped to one action).
- Do not reintroduce scattered per-route `Require*` dependencies; fix permission lookup or docs generation instead.
- For flow graph or Temporal execution changes, follow the flow-pattern guidance in `.github/instructions/flow-patterns.instructions.md`.
- Background monitors must track `step_run_id` for completion status updates.

## Configuration and 12-Factor rules

Configuration comes from environment variables using the `HEGEMONY_*` prefix.

Rules:

- Keep processes stateless.
- Log to stdout/stderr using structured JSON where applicable.
- Do not hardcode hostnames, credentials, paths, or deployment-specific assumptions.
- Do not run migrations on startup.
- Keep secrets out of source, tests, docs, screenshots, and logs.
- If a new required environment variable is introduced, document it and add a safe placeholder to relevant example env files.

See `packages/core/settings.py` and deployment docs for current configuration patterns.

## SPDX and source headers

This repository is [REUSE 3.3](https://reuse.software/spec/) compliant. Every committable file must carry both an `SPDX-FileCopyrightText` and an `SPDX-License-Identifier` tag. Files that cannot carry inline comments (JSON, binaries, lockfiles, generated artifacts) are covered by `REUSE.toml` at the repo root.

<!-- REUSE-IgnoreStart -->

First-party work is work done for Rexonix s.r.o. A first-party file that
carries a header names the copyright holder, Rexonix s.r.o., in
`SPDX-FileCopyrightText` and, directly after it, the author in
`SPDX-FileContributor`. In Python, YAML, TOML, shell and Dockerfiles:

```text
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
```

TypeScript and JavaScript use `//` in place of `#`, and CSS puts the lines in a
`/* */` block with ` * ` before each. Markdown and HTML put the same lines in
one comment block:

```text
<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->
```

A file that cannot carry a header is annotated in `REUSE.toml`, which names the
copyright holder only: reuse 6.2.0 ignores `SPDX-FileContributor` there.

A contributor who does not write on behalf of Rexonix s.r.o. keeps the
copyright in their contribution and may add their own `SPDX-FileCopyrightText`
line to the files they change, as REUSE recommends.

<!-- REUSE-IgnoreEnd -->

Use the REUSE tool to add headers automatically. For first-party work, the
defaults write the header shown above:

```bash
task reuse:annotate -- path/to/file
```

If you keep the copyright in your contribution, pass your own name as `HOLDER`
and leave `CONTRIBUTOR` empty, or set it to yourself:

```bash
task reuse:annotate HOLDER='Jane Doe <jane@example.org>' CONTRIBUTOR='' -- path/to/file
```

Your line gets the current year. On a file that already has a header, this adds
your line and keeps the holders already named there.

Verify locally with `task reuse:lint` (also runs in CI and as a pre-commit hook). Generated files must include the SPDX header at the top of the generated output.

## Dependency policy

Before adding a dependency, ask whether the standard library, an existing dependency, or a small local helper is enough.

If a new dependency is justified:

1. Confirm the license is compatible with AGPL-3.0-or-later (see [LICENSING.md](LICENSING.md#dependency-licenses)).
2. Prefer actively maintained packages with clear security and release practices.
3. Add/update lockfiles using the repo's package manager.
4. Run the relevant license check:
   - Python: `task py:licenses:check`
   - UI: `task ui:licenses:check`
5. If a new license must be allowed, update `.licenses-allowed.txt` and explain why in the PR.

## Pull request workflow

Before opening a PR:

1. Branch from `main`.
2. Keep the change focused; prefer follow-up issues over sprawling PRs.
3. Link the issue when one exists.
4. Use Conventional Commit titles and commits.
5. Fill out the PR template completely.
6. Include screenshots or short recordings for visible UI changes.
7. Mention migrations, config changes, new dependencies, and operational impact.
8. Run the local quality gates relevant to your change.

Using AI coding tools is fine — the maintainers do too. You still own your
patch: submit only code you have read, understood, and can defend in review,
and meet the same Definition of Done. See
[AI-Assisted Development](docs/development/ai-assisted-development.md) for
how this project keeps AI-drafted code to the same standard.

During review:

- Expect review routing from `.github/CODEOWNERS`.
- Respond to feedback with explanatory commits or comments.
- Resolve threads only after the reviewer concern is addressed.
- Avoid force-pushing shared branches unless necessary to keep review understandable.
- Do not mix formatting-only rewrites with behavior changes unless the formatter is part of the change.

## Release process

Contributors usually do not cut releases. Maintainers follow the release process documented in [Release Process](docs/development/release-process.md):

1. Feature work lands in `main`.
2. Maintainers start the Release workflow on `main` (or on an `N.x` line for a security fix).
3. Semantic release creates the tag, GitHub release, changelog, and container images.

## Security and secrets

- Never commit secrets, private keys, tokens, customer data, production configs, or private device output.
- Gitleaks runs in pre-commit and, on the commits a pull request adds, in CI; treat findings seriously.
- Redact logs before attaching them to issues or PRs.
- Use placeholders such as `HEGEMONY_EXAMPLE_SECRET=change-me` in examples.
- Report real vulnerabilities through [SECURITY.md](SECURITY.md), not public issues.

## Documentation changes

Docs should be updated with behavior changes that affect users, operators, contributors, or future maintainers. How the documentation system fits together — generated reference pages, freshness gates, and the docs site — is described in [Documentation System](docs/development/documentation-system.md).

Good docs PRs:

- Link to existing docs instead of duplicating long explanations.
- Update examples when API, CLI, env vars, compose overlays, or UI flows change.
- Mention migrations and operational impact.
- Describe the system as it is now. Do not keep design records, decision logs or the story of how something changed: the pull request records why, and planned work goes in `TODO.md`.
- Never hand-edit pages under `docs/reference/`, or `docs/index.md` — they are generated. Fix the source of truth and run `task docs:generate`.
- New pages are named `lower-kebab-case.md` and open with exactly one H1 naming the page's subject in title case — no "… Guide", no "(Draft)", no version, no subtitle after a dash. Status and phase notes go under the title, where they can change without renaming the page. `tests/docs/test_doc_titles.py` checks this.
- Put placeholders in backticks: `<name>` in bare prose is an HTML tag to the Markdown renderer, so the rest of the sentence disappears. `task docs:verify-claims` catches it.
- `docs/docs-map.yaml` binds UI routes and backend subsystems to the docs that describe them. Changing mapped code without its mapped docs fails the CI `docs-freshness` gate; override honestly with the `docs-not-needed` PR label or a `Docs-Not-Needed: <reason>` commit trailer when a change genuinely needs no doc update. New routes need a docs-map entry (`docs: none` with a reason is fine) — `task test` reminds you.

### What goes where

Treat everything committed here, history included, as public: the source is published under AGPL-3.0-or-later. Put each kind of material in its one place:

| Material | Where |
| --- | --- |
| Capabilities that exist today, and published policies | `docs/`, `SECURITY.md`, `LICENSING.md` |
| Planned or unfinished product work | [`TODO.md`](TODO.md) |
| Compliance gaps and the work to close them | The maintainers' private compliance tracker; the residual risks operators need stay in the [threat model](docs/architecture/threat-model.md) |
| Unresolved vulnerabilities | The private process in [`SECURITY.md`](SECURITY.md), until coordinated disclosure; never an issue, a pull request, a commit or these files |
| The supplier's own material: legal advice, contracts, regulatory filings and accounts | Outside this repository |

A page under `docs/` never describes a feature before it exists. When a change finishes an item in `TODO.md`, the same pull request removes the item, and updates the docs when the change alters what they describe.

### Glossary terms

[`docs/glossary.md`](docs/glossary.md) is the single source of truth for terms used across Hegemony — code, UI, API, documentation, and Temporal handlers. When you introduce or rename a term — in code, the UI, API schemas, or documentation — update the glossary in the **same PR**:

1. **Choose the right section.** Add the term under an existing section or create a new top-level section if it genuinely does not fit.
2. **Write a user-friendly definition.** Avoid circular definitions. Define the term from first principles, then link to related terms and source files.
3. **Cross-link bidirectionally.** If you add a new term that is mentioned in another doc file, add a link back to the glossary from that file.
4. **Keep code citations current.** If the file path or enum name changes, update the citation in the same PR as the code change.
5. **Avoid synonyms.** If you encounter two names for the same thing, pick one as canonical (add it to the glossary), mark the other as a deprecated alias, and harmonize usage across the codebase.
6. **Preserve alphabetical order within sections** where a section lists multiple values in a table.

Drift check: if you notice that a glossary term no longer matches its usage in code or docs, open an issue with the label `docs-drift` and fix it in a follow-up PR.

### Inline documentation conventions

Python:

- Every module starts with a docstring explaining what the module is for and how it fits its subsystem.
- Public classes and non-trivial functions get docstrings. Use Google-style sections (`Args:`, `Returns:`, `Raises:`) when parameters need explanation; short prose is fine otherwise.
- Cross-reference related code with reST roles (`:func:`, `:class:`, `:mod:`) and double-backtick literals — the established house style.
- Pointers into `docs/**/*.md` from docstrings and comments are encouraged; they are validated by `task docs:check-links`, so they cannot silently go stale.

TypeScript/React:

- Every page and non-trivial component file opens with a file-level JSDoc block (immediately after the SPDX header) describing the component's purpose, composition, and UX notes. Exemplar: `apps/ui/src/components/flow/VariablePicker.tsx`.
- Prefer descriptive prose over TSDoc tags; use `//` comments for rationale the code cannot express.

Pydantic `Field(description=...)` doubles as in-app help: `SchemaForm` renders JSON-Schema descriptions as form help text, so config-model and settings descriptions are user-facing documentation — write them accordingly.

Enforced, not merely encouraged: ruff requires a docstring on every module (`D100`), public class (`D101`), and package (`D104`), and `task ui:check:page-docs` requires a JSDoc block on every component under `apps/ui/src/pages/`. Tests are exempt — a test's name is its documentation. Method and function presence rules (`D102`/`D103`) are on as well. Docstring *style* rules stay off: the house style is Google sections plus reST cross-reference roles, which no convention preset encodes exactly.

A pydantic model's docstring is not internal: it becomes the model's JSON Schema `description`, which FastAPI publishes in `openapi.json` and ReDoc, Swagger UI, and the generated TypeScript types all display. Write request and response schema docstrings for the person calling the endpoint.

## Where to ask for help

- Ask a question or discuss an idea in [GitHub Discussions](https://github.com/hegemony-sh/hegemony/discussions).
- Open a GitHub issue for bugs or feature requests.
- Start with [Architecture Overview](docs/architecture/overview.md), [Glossary](docs/glossary.md), and the relevant feature guide in `docs/features/`.
- For security issues, use [SECURITY.md](SECURITY.md).
- For licensing questions, email [contact@hegemony.sh](mailto:contact@hegemony.sh).

Thanks again for contributing. Small, careful PRs make the automation dragon easier to train.
