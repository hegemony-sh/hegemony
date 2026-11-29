---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when writing Temporal worker code: handler registration, activity implementations, SSH transport, or device interaction logic."
applyTo: "apps/worker/**/*.py"
---
- Add new step logic only via registered handlers (no ad-hoc scripts).
- Handler classes must extend `BaseHandler` and define `handler_id`, `supported_kinds`, and `async def execute()`.
- Handlers must be idempotent (safe to retry by Temporal).
- Always resolve targets via `ctx.get_target_devices()`; never assume a single device.
- Never log secrets.
- Define retry policy per operation type: SSH connect (exponential backoff, 5 attempts), command exec (fixed 1s backoff, 3 attempts, fail fast for non-retryable), HTTP to API (exponential 1–8s, 4 attempts, retry on 429/5xx).
