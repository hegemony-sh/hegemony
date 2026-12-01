#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# PostToolUse hook: format the file an agent just wrote.
# Called by Copilot (.github/hooks/post-edit-format.json) and Claude Code
# (.claude/settings.json) with the hook payload as JSON on stdin.
#
# It formats only; it never applies lint fixes. A lint autofix between two
# edits undoes work in progress (an import added in one edit is "unused" until
# the next edit uses it), and pre-commit runs the linters on the finished
# change anyway. It touches only the edited file, never other uncommitted work.
set -euo pipefail

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)"

INPUT=$(cat)

# Extract tool name from the hook payload — only format after file edits.
# Copilot's names first, then Claude Code's.
TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) \
  || TOOL_NAME=$(echo "$INPUT" | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)
case "$TOOL_NAME" in
  editFiles|createFile|create_file|replace_string_in_file|multi_replace_string_in_file|edit_notebook_file|Edit|Write|MultiEdit)
    ;; # proceed with formatting
  *)
    echo '{"continue": true}'
    exit 0
    ;;
esac

# Copilot sends filePath; Claude Code sends file_path.
FILE_PATH=$(echo "$INPUT" | jq -r '.tool_input.filePath // .tool_input.file_path // empty' 2>/dev/null) \
  || FILE_PATH=$(echo "$INPUT" | sed -n 's/.*"\(filePath\|file_path\)"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\2/p' | head -1)
ROOT=$(pwd)
FILE_PATH=${FILE_PATH#"$ROOT"/}

if [[ -n "$FILE_PATH" && -f "$FILE_PATH" ]]; then
  case "$FILE_PATH" in
    *.py)
      uv run ruff format --quiet "$FILE_PATH" 2>/dev/null || true
      ;;
    apps/ui/*.ts|apps/ui/*.tsx)
      (cd apps/ui && npx --no-install oxfmt "${FILE_PATH#apps/ui/}" >/dev/null 2>&1) || true
      ;;
  esac
fi

# Return success — never block the agent
echo '{"continue": true}'
