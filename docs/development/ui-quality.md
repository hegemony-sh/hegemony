<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# UI Quality Tooling

## Purpose

The React + TypeScript UI is formatted and linted with the **OXC toolchain**
(Oxfmt and Oxlint). The aims are:

* fast feedback
* minimal configuration
* no formatter/linter conflicts
* predictable behavior across contributors and CI

It follows the same single-tool approach as Ruff on the backend.

Target path: `apps/ui`

---

## Tooling Model (Important)

This setup intentionally splits responsibility:

### Formatting

* **Oxfmt**
  Handles all formatting concerns:

  * whitespace
  * quotes
  * wrapping
  * commas

There are **no stylistic lint rules**.

### Linting

* **Oxlint**
  Focuses on:

  * correctness
  * suspicious patterns
  * performance pitfalls

Oxlint is **not** a plugin-based linter like ESLint.
It does **not** attempt to replicate framework-specific rule ecosystems.

In addition to Oxlint, the enforced UI gate also includes:

* **stylelint** via `npm run lint:css`
* **eslint-plugin-tailwindcss** via `npm run lint:tailwind`. Its
  `no-custom-classname` rule allows a short whitelist in
  `eslint.tailwind.config.mjs`, including React Flow's interaction helper
  classes (`nodrag`, `nopan`, `nowheel`), which canvas nodes use to stop a
  drag, pan or wheel-zoom from starting inside them.

### Type Safety

* **TypeScript (`tsc --noEmit`)**
  Enforces type correctness. `npm run typecheck` checks two projects: the app
  (`tsconfig.json`, `src/`) and the Playwright tests (`e2e/tsconfig.json`:
  `e2e/` and `playwright.config.ts`, with Node types). The E2E check catches
  API mocks whose shape does not match the generated API types, such as a
  missing required field or one the API does not have. It does not check
  mock values against real backend responses. `npm run typecheck:e2e` runs
  the E2E part alone.

Oxlint does **not** replace TypeScript type checking.

---

## What This Toolchain Does *Not* Do

This is intentional and by design:

* No React-hooks exhaustive dependency enforcement
* No JSX a11y plugin rules
* No broad framework plugin ecosystem beyond focused checks (for example Tailwind class linting)
* No arbitrary plugin ecosystem

These concerns are handled via:

* TypeScript
* code review
* shared patterns
* tests

---

## 1) Versions

`oxfmt` and `oxlint` are dev dependencies in `apps/ui/package.json`, pinned to
exact versions (no `^` ranges), because the toolchain changes quickly. Update
them deliberately, in a pull request of their own.

---

## 2) Formatter configuration

`apps/ui/.oxfmtrc.json`:

```json
{
  "$schema": "https://raw.githubusercontent.com/oxc-project/oxc/main/crates/oxfmt/schema.json",
  "printWidth": 100,
  "semi": true,
  "singleQuote": true,
  "trailingComma": "all"
}
```

Keep formatting rules minimal to reduce churn.

Generated modules under `src/generated/` are emitted byte-exact by
`scripts/generate-docs.py` and verified by `task docs:verify-sync`, so they
are excluded from formatting via `apps/ui/.prettierignore` (oxfmt reads it by
default) - formatters must never rewrite verified generated output.

---

## 3) Linter configuration

`apps/ui/.oxlintrc.json` (excerpt):

```json
{
  "$schema": "https://raw.githubusercontent.com/oxc-project/oxc/main/crates/oxlint/schema.json",
  "rules": {
    "correctness": "warn",
    "suspicious": "warn",
    "perf": "warn"
  }
}
```

Category rules (`correctness`, `suspicious`, `perf`) run as warnings; individual
rules are promoted to `error` where the codebase satisfies them (see
`no-restricted-imports` in `.oxlintrc.json`).

---

## 4) Ignore files

OXC tools (`oxfmt` and `oxlint`) ignore `node_modules`, `dist`, `build`, and
`coverage` by default, so those need no configuration.

The two tools take additional exclusions from **different** files - there is no
`.oxfmtignore` or `.oxlintignore`:

| Tool | Exclusion mechanism | Current entries |
| --- | --- | --- |
| `oxfmt` | `apps/ui/.prettierignore` (and `.gitignore`), read by default - confirmed by `npx oxfmt --help` under "Ignore Options" | `src/generated/`, `e2e/fixtures/step-handler-types.json`, `e2e/fixtures/registry-extension.json` |
| `oxlint` | the `ignorePatterns` array in `apps/ui/.oxlintrc.json` | see that file |

Every current `oxfmt` entry is a generated artifact whose bytes a generator
owns and a gate verifies (`task docs:verify-sync`, `task docs:verify-fixtures`,
and for the registry extension's page fixture a test in
`tests/api/test_images.py`, regenerated with
`uv run python -m tests.api.registry_extension`).
That is the bar for adding an entry: a formatter and a byte-exact generator
cannot both own one file. Do not exclude hand-written source to avoid fixing it.

---

## 5) UI package.json scripts

The scripts in `apps/ui/package.json`:

```json
{
  "scripts": {
    "dev": "vite",
    "build": "tsc -b && vite build",

    "format": "oxfmt .",
    "format:check": "oxfmt . --check",

    "lint": "oxlint .",
    "lint:fix": "oxlint . --fix",
    "lint:css": "stylelint src/**/*.css",
    "lint:css:fix": "stylelint src/**/*.css --fix",
    "lint:tailwind": "eslint --config eslint.tailwind.config.mjs 'src/**/*.{tsx,jsx}'",

    "audit:ci": "node scripts/audit-ci.mjs",
    "test:audit-policy": "node --test scripts/audit-policy.test.mjs",

    "check:api-headers": "node scripts/check-api-headers.mjs",
    "check:contract-types": "node scripts/check-contract-types.mjs",
    "check:e2e-route-fallback": "node scripts/check-e2e-route-fallback.mjs",
    "check:page-docs": "node scripts/check-page-docs.mjs",

    "typecheck": "tsc --noEmit && npm run typecheck:e2e",
    "typecheck:e2e": "tsc --noEmit -p e2e/tsconfig.json",
    "preview": "vite preview",

    "test:e2e": "playwright test",
    "shots": "DOCS_SHOTS=true playwright test --project=docs-shots",
    "test:e2e:smoke": "playwright test -g @smoke --project=chromium",
    "test:e2e:ui": "playwright test --ui",
    "test:e2e:coverage": "COVERAGE=true playwright test",

    "coverage:report": "node scripts/generate-v8-coverage.mjs --html",
    "coverage:summary": "node scripts/generate-v8-coverage.mjs --summary",

    "generate:types": "node scripts/generate-types.mjs"
  }
}
```

### Notes on `format:check`

* `oxfmt --check` fails when a file is not formatted, without changing it.

### Notes on `generate:types`

> **Canonical local workflow:** use `task api:regenerate` instead of running `npm run generate:types` directly.
> The Taskfile task also exports the OpenAPI spec and lints it with Spectral before regenerating UI TypeScript types.

---

## 6) Single formatter/linter stack

The UI has a single formatter/linter stack (Oxfmt + Oxlint). The only ESLint
artifact is `eslint.tailwind.config.mjs`, required by `npm run lint:tailwind`,
`task ui:lint:tailwind`, and CI; `.prettierignore` remains because oxfmt reads
it for exclusions.

---

## 7) Pre-commit integration (repo root)

The canonical pre-commit hooks are defined in `.pre-commit-config.yaml` at the repo root — treat that file as the **source of truth**.

The current UI hooks use Taskfile tasks as entry points and cover:

```yaml
- repo: local
  hooks:
    - id: ui-format-check
      name: "UI: format (oxfmt, auto-fix)"
      entry: task ui:format
      language: system
      pass_filenames: false
      files: ^apps/ui/

    - id: ui-lint
      name: "UI: lint (oxlint, auto-fix)"
      entry: task ui:lint:fix
      language: system
      pass_filenames: false
      files: ^apps/ui/

    - id: ui-lint-css
      name: "UI: CSS lint (stylelint, auto-fix)"
      entry: task ui:lint:css:fix
      language: system
      pass_filenames: false
      files: ^apps/ui/src/.*\.css$

    - id: ui-lint-tailwind
      name: "UI: Tailwind lint (eslint-plugin-tailwindcss)"
      entry: task ui:lint:tailwind
      language: system
      pass_filenames: false
      files: ^apps/ui/src/.*\.(tsx|jsx)$

    - id: ui-typecheck
      name: "UI: typecheck (tsc)"
      entry: task ui:typecheck
      language: system
      pass_filenames: false
      files: ^apps/ui/

    - id: ui-api-headers
      name: "UI: API auth headers check"
      entry: task ui:check:api-headers
      language: system
      pass_filenames: false
      files: ^apps/ui/src/api/client\.ts$

    - id: ui-page-docs
      name: "UI: page doc blocks check"
      entry: task ui:check:page-docs
      language: system
      pass_filenames: false
      files: ^apps/ui/src/pages/.*\.tsx$

    - id: ui-e2e-route-fallback
      name: "UI: E2E route.fallback() check"
      entry: task ui:check:e2e-route-fallback
      language: system
      pass_filenames: false
      files: ^apps/ui/e2e/.*\.ts$

    - id: ui-e2e-smoke
      name: "UI: E2E smoke tests (manual)"
      entry: task ui:e2e:smoke
      language: system
      pass_filenames: false
      files: ^apps/ui/
      stages: [manual]
```

The format, lint and CSS hooks fix what they can in place; CI runs the
check-only forms (`format:check`, `lint`, `lint:css`).

Run `task precommit` to execute all default-stage (`pre-commit`) hooks locally. To also run hooks configured for the `manual` stage (`ui-e2e-smoke`), run `pre-commit run --all-files --hook-stage manual`.

---

## 8) CI enforcement

CI must gate on these checks:

```bash
# All checks in task ui:all (format, lint, CSS, Tailwind, typecheck, api-headers,
# contract-types, page-docs, e2e-route-fallback):
task ui:all

# Additional CI gates — also required before pushing:
task api:verify-types-sync           # verifies generated TS types are up-to-date
npm --prefix apps/ui run build
task ui:audit                        # npm audit --audit-level=high, through audit-policy.mjs
```

Run `task ui:verify` for lint/typecheck/build/types-sync parity with CI, plus `task ui:audit` for npm audit parity.

`task ui:audit` fails on any high or critical finding except the few advisories
`apps/ui/scripts/audit-policy.mjs` allows, each under a narrow condition the
script checks and prints when it applies: React Router's stale RSC advisory
while the locked releases are vendor-patched, and the `braces` stack-exhaustion
advisory (GHSA-vfj7-8cjw-p6xm) and the `picomatch` extglob advisory
(GHSA-fc5q-39xc-vjpf), neither with a fixed release yet, while every locked
copy of the package is a development dependency. An allowance comes out once
its fix ships.

### E2E dev server and workers

`playwright.config.ts` starts the Vite dev server itself. Two details matter:

* **Port.** Locally it is a fixed `5173`, so `reuseExistingServer` can attach to
  a server you already have running — the biggest saving in the edit-test loop.
  Under `CI` it asks the kernel for a free ephemeral port instead. The
  self-hosted runners are separate users on one host and therefore share a
  loopback interface, so a fixed port is a single global resource: two E2E jobs
  anywhere in the repository used to collide on it, and the second to start
  failed before running a test. Set `E2E_PORT` to pin a port yourself.
* **Workers.** Four by default, overridable with `E2E_WORKERS`. Every test
  mocks its own API surface through `page.route` and gets its own browser
  context, and workers are separate processes, so nothing is shared but the
  dev server — which only serves modules.

### E2E route handlers: `fallback()`, not `continue()`

E2E runs start no API. In a `page.route` handler, `route.continue()` sends the
request to the real network: Vite's proxy logs `ECONNREFUSED 127.0.0.1:8000`,
and the request skips the shared mocks in `e2e/mocks/api.ts` and the
unmocked-request tracker in `e2e/fixtures/base.ts`. A handler that does not
serve a request passes it on with `route.fallback()`, which reaches the next
handler: a shared mock, or the tracker, which fails the test.

`task ui:check:e2e-route-fallback` (also in CI and pre-commit) rejects
`.continue(` calls under `apps/ui/e2e`; mentions in comments and strings do not
count. If a call really must reach the network, end the line holding
`.continue(` with `// e2e-allow-continue: <reason>`.

---

## 9) VS Code notes (pragmatic expectations)

* OXC provides a VS Code extension
* Binary auto-detection may not work in all environments
* Formatting-on-save is optional

If formatting on save is unreliable:

* run `npm run format` manually
* rely on pre-commit and CI for enforcement

---

## Guarantees

* formatting is deterministic
* linting catches correctness/suspicious/perf issues
* TypeScript errors are blocked via `tsc --noEmit`
* pre-commit and CI enforce the same rules
* no ESLint/Prettier configuration exists except `eslint.tailwind.config.mjs` (required for Tailwind class linting)
* contributors do not need to think about style decisions

---

### Writing UI code

When writing or changing UI code, by hand or with any tooling:

* follow TypeScript strictness
* do not rely on ESLint-specific patterns
* assume formatting will be handled automatically by Oxfmt
* treat lint warnings as signals, not noise

---
