#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# PostToolUse hook: auto-format files after agent edits.
# Runs ruff (Python) or npm run format (UI) depending on which files changed.
# Called by VS Code Copilot hooks with JSON on stdin.
set -euo pipefail

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)"

INPUT=$(cat)

# Extract tool name from the hook payload — only format after file edits
TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) \
  || TOOL_NAME=$(echo "$INPUT" | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)
case "$TOOL_NAME" in
  editFiles|createFile|create_file|replace_string_in_file|multi_replace_string_in_file|edit_notebook_file)
    ;; # proceed with formatting
  *)
    echo '{"continue": true}'
    exit 0
    ;;
esac

# Check for dirty Python files (unstaged + staged) — scope to changed files only
PY_FILES=$({ git diff --name-only 2>/dev/null; git diff --cached --name-only 2>/dev/null; } | grep '\.py$' | sort -u)
if [[ -n "$PY_FILES" ]]; then
  echo "$PY_FILES" | xargs uv run ruff check --fix 2>/dev/null || true
  echo "$PY_FILES" | xargs uv run ruff format 2>/dev/null || true
fi

# Check for dirty UI files (ts/tsx, unstaged + staged)
if { git diff --name-only 2>/dev/null; git diff --cached --name-only 2>/dev/null; } | grep -qE '\.(ts|tsx)$'; then
  npm --prefix apps/ui run format 2>/dev/null || true
fi

# Return success — never block the agent
echo '{"continue": true}'
