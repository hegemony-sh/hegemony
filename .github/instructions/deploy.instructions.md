---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when working on Docker, compose files, deployment configs, environment variables, settings, or 12-Factor compliance."
applyTo: "deploy/**,packages/core/settings.py,**/.env*,**/Dockerfile*,**/docker-compose*"
# Claude Code reads paths (through .claude/rules/); Copilot reads applyTo. Keep both in step.
paths:
  - "deploy/**"
  - "packages/core/settings.py"
  - "**/.env*"
  - "**/Dockerfile*"
  - "**/docker-compose*"
---
# 12-Factor App Principles

Hegemony follows [12-Factor App](https://12factor.net/) methodology. Non-negotiable:

- **Config from env vars**: Python settings use `HEGEMONY_*` prefix via pydantic-settings (`packages/core/settings.py`). No credentials in code. Secrets from env vars or Docker secrets (`/run/secrets/`).
- **Backing services as attached resources**: Connection strings from env vars (`HEGEMONY_DATABASE_URL`, `HEGEMONY_TEMPORAL_HOST`). No hardcoded hostnames.
- **Stateless processes**: Worker and API are stateless. Session state in database or Temporal.
- **Port binding**: `HEGEMONY_PORT` for API, `PORT` for UI (UI omits the `HEGEMONY_` prefix because it runs in a separate nginx/Vite container with its own conventions). Entrypoint: `python -m apps.api.run`.
- **Disposability**: Fast startup, graceful shutdown. Handle SIGTERM, drain in-flight requests.
- **Dev/prod parity**: Same Docker images, different configs. `.env.dev` / `.env.prod` canonical sources.
- **Logs as event streams**: JSON structured to stdout via `packages/core/logging_setup.py`. No log files.
- **Admin processes**: Migrations via `task db:migrate`. Never on container startup.

## When Adding New Config

1. Add to `packages/core/settings.py` with `HEGEMONY_*` prefix
2. Add to `.env.dev.example` and `.env.prod.example`
3. Never add defaults for secrets (fail fast if missing)

## Stack-Specific Implementation

| Principle | API | Worker | UI | Compose/Deploy |
|-----------|-----|--------|-----|----------------|
| Config | `get_settings()` reads `HEGEMONY_*` | Same settings module | `import.meta.env` | `.env.dev/.env.prod` |
| Backing | `HEGEMONY_DATABASE_URL` | `HEGEMONY_API_BASE_URL` | Proxied via Vite | Service names in compose |
| Port | `HEGEMONY_PORT` → uvicorn | N/A (Temporal polling) | `PORT` env var | Port mappings |
| Dispose | Lifespan handler | Signal handlers | N/A | Health checks |
| Admin | `python -m apps.api.migrate` | N/A | N/A | `migrate` service in compose |
