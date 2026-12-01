---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when writing Python backend code: API routes, FastAPI endpoints, worker handlers, Temporal activities, database models, or tests."
applyTo: "apps/**/*.py,packages/**/*.py,tests/**/*.py"
# Claude Code reads paths (through .claude/rules/); Copilot reads applyTo. Keep both in step.
paths:
  - "apps/**/*.py"
  - "packages/**/*.py"
  - "tests/**/*.py"
---
- Search for existing endpoints/handlers before adding new ones; avoid duplicates.
- New API route must also update UI client/types and add at least one test.
- A route that changes state must call `emit_audit_log` (before/after state, enums from `packages/core/enums.py`) and be registered in `apps/api/audit_coverage.yaml`; see `docs/development/audit-logging.md`.
- Workers must not write DB directly; use API internal endpoints.
- Classify errors: domain/validation = non-retryable; transient IO = retryable.
- Handlers must be idempotent (safe to retry) unless explicitly documented.
