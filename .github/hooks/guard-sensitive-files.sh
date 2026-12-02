#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# PreToolUse hook: require user confirmation before modifying sensitive files.
# Reads the hook payload from stdin and checks file paths.
set -euo pipefail

INPUT=$(cat)

# Extract tool name from the hook payload (jq preferred, sed fallback)
TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) \
  || TOOL_NAME=$(echo "$INPUT" | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)

# Track whether this is a read-only file access tool. Secret checks still run
# for reads, but write-only guardrails should not prompt for ordinary source
# and documentation inspection.
IS_READ_ONLY_TOOL=false

# Guard file-related tools and terminal tools that can modify sensitive files
# Tool names: Copilot's first, then Claude Code's on each line.
case "$TOOL_NAME" in
  read_file|Read)
    IS_READ_ONLY_TOOL=true
    ;; # read-only path checks are handled below
  editFiles|createFile|create_file|replace_string_in_file|multi_replace_string_in_file|edit_notebook_file|Edit|Write|MultiEdit|NotebookEdit)
    ;; # proceed with path checks below
  run_in_terminal|runCommand|execute_command|Bash)
    # For terminal tools, only guard likely write operations targeting sensitive files.
    CMD=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null) \
      || CMD=$(echo "$INPUT" | sed -nE 's/.*"command"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)".*/\1/p' | head -1)
    SENSITIVE_CMD_REASON=""
    if echo "$CMD" | grep -qiE '((>|>>)[[:space:]]*|tee[[:space:]]+|sed[[:space:]]+-i[^[:space:]]*[[:space:]]+|cp[[:space:]]+[^[:space:]]+[[:space:]]+|mv[[:space:]]+[^[:space:]]+[[:space:]]+|rm[[:space:]]+)([^;|&]*(\.(env|pem|key|p12|pfx)|/(secrets|credentials)/|\.vault-token|\.npmrc|\.pypirc|\.netrc|\.htpasswd|packages/core/settings\.py|alembic/versions/|\.github/hooks/|\.claude/settings\.json))'; then
      SENSITIVE_CMD_REASON="Terminal command may modify a sensitive file"
    fi
    if [[ -n "$SENSITIVE_CMD_REASON" ]]; then
      ESCAPED=$(printf '%s' "$SENSITIVE_CMD_REASON" | sed 's/\\/\\\\/g; s/"/\\"/g')
      echo "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"ask\",\"permissionDecisionReason\":\"$ESCAPED\"}}"
      exit 0
    fi
    echo '{"continue": true}'
    exit 0
    ;;
  *)
    echo '{"continue": true}'
    exit 0
    ;;
esac

# The files the tool targets: Copilot sends filePath (and, for
# multi_replace_string_in_file, one filePath per entry of replacements);
# Claude Code sends file_path (or notebook_path). Without jq, fall back to
# every path field, read whole, escaped quotes included; no match is no path.
# Any protected target asks for the whole call.
FALLBACK_UNDECODED=false
FILE_PATHS=$(echo "$INPUT" | jq -r '[.tool_input.filePath, .tool_input.file_path, .tool_input.notebook_path, (.tool_input.replacements[]?.filePath)] | map(select(type == "string" and . != "")) | unique | .[]' 2>/dev/null) \
  || {
    RAW_PATHS=$({ echo "$INPUT" | grep -oE '"(filePath|file_path|notebook_path)"[[:space:]]*:[[:space:]]*"([^"\\]|\\.)*"' || true; } \
      | sed -E 's/^"[a-zA-Z_]+"[[:space:]]*:[[:space:]]*"(.*)"$/\1/')
    # Only \" and \\ are decoded here; a path with any other escape cannot be
    # checked as written, so the call asks.
    if printf '%s\n' "$RAW_PATHS" | sed -E 's/\\["\\]//g' | grep -q '[\]'; then
      FALLBACK_UNDECODED=true
    fi
    FILE_PATHS=$(printf '%s\n' "$RAW_PATHS" | sed -E 's/\\(["\\])/\1/g' | sort -u)
  }

if [[ "$FALLBACK_UNDECODED" == "true" ]]; then
  echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"Could not read a target path from the hook payload"}}'
  exit 0
fi

if [[ -z "$FILE_PATHS" ]]; then
  echo '{"continue": true}'
  exit 0
fi

REASON=""

# Sets REASON when FILE_PATH is protected.
check_path() {
  # Native Windows sessions pass backslash paths (`.claude\settings.json`);
  # every rule below is written for forward slashes.
  FILE_PATH="${FILE_PATH//\\//}"

  # .env files (but not .env.*.example files)
  if echo "$FILE_PATH" | grep -qE '(^|/)\.env' \
     && ! echo "$FILE_PATH" | grep -qE '\.env\.[^/]*\.example$'; then
    REASON="Editing .env file — may contain secrets or affect runtime configuration"
  fi

  # Core settings file (centralized HEGEMONY_* runtime configuration)
  if [[ "$IS_READ_ONLY_TOOL" != "true" ]] \
     && echo "$FILE_PATH" | grep -qE '(^|/)packages/core/settings\.py$'; then
    REASON="Editing core settings file — changes affect runtime configuration"
  fi

  # secrets / credentials directories (skip source code paths)
  if echo "$FILE_PATH" | grep -qiE '(^|/)(secrets|credentials)/' \
     && ! echo "$FILE_PATH" | grep -qE '/(src|lib|apps|components|pages|hooks|tests|__tests__|e2e)/'; then
    REASON="Editing file in secrets/credentials directory"
  fi

  # Well-known secret / credential files (exact basenames or patterns)
  BASENAME=$(basename "$FILE_PATH")
  case "$BASENAME" in
    # SSH / TLS keys and certificates
    id_rsa|id_ed25519|id_ecdsa|*.pem|*.key|*.p12|*.pfx|*.jks|*.keystore)
      REASON="Known secret file type ($BASENAME)" ;;
    # Docker / container credentials
    .dockercfg|config.json)
      # config.json only under ~/.docker or similar docker config paths
      if echo "$FILE_PATH" | grep -qiE '(^|/)\.docker/'; then
        REASON="Docker credential config ($BASENAME)"
      fi ;;
    # Cloud / provider credentials (path-scoped to avoid false positives)
    credentials)
      if echo "$FILE_PATH" | grep -qiE '(^|/)(\.(aws|azure|config|gcp)|config)/' ; then
        REASON="Cloud credentials file ($BASENAME)"
      fi ;;
    credentials.json|service-account*.json|gcloud-*.json)
      REASON="Cloud credentials file ($BASENAME)" ;;
    # Kubernetes secrets
    kubeconfig|*.kubeconfig)
      REASON="Kubernetes config ($BASENAME)" ;;
    # GPG / age / SOPS
    *.gpg|*.asc|*.age|.sops.yaml)
      REASON="Encryption / SOPS config ($BASENAME)" ;;
    # Vault / token files
    .vault-token|vault-token|.npmrc|.pypirc|.netrc|.htpasswd)
      REASON="Token or auth file ($BASENAME)" ;;
    # Terraform state (may contain secrets in outputs)
    terraform.tfstate|terraform.tfstate.backup)
      REASON="Terraform state file — may contain secrets ($BASENAME)" ;;
  esac

  # Hook scripts themselves (meta-protection)
  if [[ "$IS_READ_ONLY_TOOL" != "true" ]] \
     && echo "$FILE_PATH" | grep -qE '(\.github/hooks/|(^|/)\.claude/settings\.json$)'; then
    REASON="Editing hook scripts or their wiring — changes affect agent safety guardrails"
  fi

  # Alembic migration files (destructive potential). Changing a migration that
  # already exists can rewrite a database's history; writing a new one is the
  # normal way to change the schema, so only an existing file asks.
  if [[ "$IS_READ_ONLY_TOOL" != "true" ]] \
     && echo "$FILE_PATH" | grep -qE 'alembic/versions/' \
     && [[ -e "$FILE_PATH" ]]; then
    REASON="Editing an existing migration — changes can be destructive to the database"
  fi
}

while IFS= read -r FILE_PATH; do
  [[ -n "$FILE_PATH" ]] || continue
  check_path
  [[ -z "$REASON" ]] || break
done <<< "$FILE_PATHS"

if [[ -n "$REASON" ]]; then
  ESCAPED_REASON=$(printf '%s' "$REASON" | sed 's/\\/\\\\/g; s/"/\\"/g')
  cat <<EOF
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "ask",
    "permissionDecisionReason": "$ESCAPED_REASON"
  }
}
EOF
  exit 0
fi

echo '{"continue": true}'
