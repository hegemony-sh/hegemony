#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# UserPromptSubmit hook: inject convention reminders into every prompt.
# Returns a systemMessage reinforcing the most-violated project conventions.
set -euo pipefail

# Consume stdin (hook payload)
cat > /dev/null

cat <<'EOF'
{
  "continue": true,
  "systemMessage": "Convention reminders: (1) All enums go in packages/core/enums.py — no FastAPI/SQLAlchemy imports there. (2) Workers must never write DB directly — use API internal endpoints. (3) RBAC is enforced by RBACMiddleware only — do not add route-level Depends() guards. (4) Run `task api:regenerate` after any API schema change. (5) Commit messages must follow Conventional Commits: type(scope): description. (6) Every mutating API route must emit an audit entry via emit_audit_log (before/after state) and be registered in apps/api/audit_coverage.yaml — task test:audit:coverage enforces it."
}
EOF
