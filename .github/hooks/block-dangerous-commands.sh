#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# PreToolUse hook: block dangerous terminal commands before execution.
# Reads the hook payload from stdin and inspects the command field.
set -euo pipefail

INPUT=$(cat)

# Extract tool name from the hook payload (jq preferred, sed fallback)
TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) \
  || TOOL_NAME=$(echo "$INPUT" | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)

# Fail closed: if we couldn't extract a tool name, deny
if [[ -z "$TOOL_NAME" ]]; then
  echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Could not parse tool name from hook payload"}}'
  exit 0
fi

# Only guard terminal/command tools: Copilot's names, then Claude Code's.
case "$TOOL_NAME" in
  run_in_terminal|runCommand|execute_command|Bash)
    ;; # proceed with checks
  *)
    echo '{"continue": true}'
    exit 0
    ;;
esac

# Without jq, the sed fallback reads the whole JSON string, escaped quotes
# included (`echo \"ready\"; git push --force`); a value it cannot read whole
# yields nothing, and the check below denies it.
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null) \
  || COMMAND=$(echo "$INPUT" | sed -nE 's/.*"command"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)".*/\1/p' | head -1)

# Fail closed: if we couldn't extract a command, deny
if [[ -z "$COMMAND" ]]; then
  echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Could not parse command from hook payload"}}'
  exit 0
fi

# Normalise: collapse whitespace, lowercase for matching
CMD_LOWER=$(echo "$COMMAND" | tr '[:upper:]' '[:lower:]' | tr -s ' ')

REASON=""

# git push --force / --force-with-lease[=<ref>:<expect>] / -f (alone or
# combined, e.g. -uf) / +refspec. Each must be a whole argument, so a branch
# named "my-feature" does not match; it ends at whitespace, the end of the
# command, a shell separator (`--force; git status`, `-f&&git status`) or a
# redirection (`--force>push.log`). In a combined short option an `f` after
# `-o` is the push option's value (`-ofast`), not a force flag.
# Quotes and backslashes are dropped first, so a quoted or escaped option
# (`"--force"`, `\--force`) is still one.
if echo "$CMD_LOWER" | tr -d "\"'\\\\" | grep -qE 'git\s+push\b.*(\s-[a-np-z]*f[a-z]*|\s--force[a-z-]*(=[^ ;&|)<>]*)?|\s\+[^ ;&|)<>]+)(\s|$|[;&|)<>])'; then
  REASON="git push --force is blocked — use regular push or request confirmation"
fi

# git reset --hard
if echo "$CMD_LOWER" | grep -qE 'git\s+reset\s+--hard'; then
  REASON="git reset --hard is blocked — this discards uncommitted work"
fi

# --no-verify on git operations
if echo "$CMD_LOWER" | grep -qE 'git\s+.+--no-verify'; then
  REASON="--no-verify bypasses pre-commit/pre-push hooks — not allowed"
fi

# Destructive rm on root, home, or current dir (handles sudo, -rf/-fr, long opts, /*, ~/*, ./*)
if echo "$CMD_LOWER" | grep -qE '(sudo\s+)?rm\s+(-[a-z]*(r[a-z]*f|f[a-z]*r)[a-z]*|--recursive\s+--force|--force\s+--recursive)\s+(/\*?|~(/[^ ]*)?|\./?\.?(/[^ ]*)?|/home(/[^ ]*)?)([[:space:]]|$)'; then
  REASON="Destructive rm on root/home/cwd is blocked"
fi

# DROP TABLE / DROP DATABASE (SQL)
if echo "$CMD_LOWER" | grep -qiE 'drop\s+(table|database)'; then
  REASON="DROP TABLE/DATABASE is blocked — use migrations instead"
fi

# docker system prune -af
if echo "$CMD_LOWER" | grep -qE 'docker\s+system\s+prune\s+.*-a'; then
  REASON="docker system prune -a is blocked — removes all images including in-use"
fi

if [[ -n "$REASON" ]]; then
  ESCAPED_REASON=$(printf '%s' "$REASON" | sed 's/\\/\\\\/g; s/"/\\"/g')
  cat <<EOF
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": "$ESCAPED_REASON"
  }
}
EOF
  exit 0
fi

# Allow everything else
echo '{"continue": true}'
