#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# with-env-file.sh ENV_FILE COMMAND [ARG...]
#
# Runs COMMAND with every variable that ENV_FILE sets removed from its
# environment, so `docker compose --env-file ENV_FILE` takes those values from
# the file.
#
# Compose fills `${VAR}` in the compose files from the calling shell first and
# from --env-file only after it. A POSTGRES_PASSWORD exported in an operator's
# shell or a CI job therefore reached postgres-app, while the API, which loads
# the same file through `env_file:`, kept the file's value, and on a fresh
# volume the database was created with a password the API did not have. dc.sh
# and the compose Taskfile run compose through this script, so the env file is
# the one place a setting comes from.
#
# A variable the file does not set still comes from the shell. So does one the
# file names without a value (a line holding only `NAME`): compose reads that
# from the environment on purpose. A missing ENV_FILE removes nothing, and
# compose reports it.
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "usage: $0 ENV_FILE COMMAND [ARG...]" >&2
  exit 2
fi
ENV_FILE="$1"
shift

# Whether $1 holds the quote $2 that closes a value: a single-quoted value ends
# at the next single quote, a double-quoted one at the next double quote that
# no backslash escapes.
closes() {
  local text="$1"
  if [ "$2" = '"' ]; then
    text="${text//\\\\/}"
    text="${text//\\\"/}"
  fi
  [[ "$text" == *"$2"* ]]
}

# The lines compose's env-file reader takes as a setting: NAME=value or
# NAME: value, optionally after `export`. Comments and blank lines match
# neither form.
SETTING='^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*[=:][[:space:]]*(.*)$'

UNSET=()
if [ -f "$ENV_FILE" ]; then
  # A quoted value can run over several lines, and a line inside it is part of
  # the value even when it looks like a setting. OPEN holds the quote of such a
  # value until the line that closes it.
  OPEN=""
  FIRST=1
  while IFS= read -r line || [ -n "$line" ]; do
    # Compose skips a UTF-8 byte-order mark at the start of the file, which
    # some editors write, so the first setting is still a setting.
    if [ -n "$FIRST" ]; then
      line="${line#$'\xef\xbb\xbf'}"
      FIRST=""
    fi
    if [ -n "$OPEN" ]; then
      if closes "$line" "$OPEN"; then
        OPEN=""
      fi
      continue
    fi
    if [[ "$line" =~ $SETTING ]]; then
      UNSET+=(-u "${BASH_REMATCH[2]}")
      value="${BASH_REMATCH[3]}"
      case "$value" in
        \'* | \"*)
          if ! closes "${value:1}" "${value:0:1}"; then
            OPEN="${value:0:1}"
          fi
          ;;
      esac
    fi
  done < "$ENV_FILE"
fi

# `env -u` rather than `unset`: it also removes a name the shell holds read-only,
# such as UID. The array guard keeps an empty list working under `set -u` in
# bash 3.2, which macOS still ships.
exec env ${UNSET[@]+"${UNSET[@]}"} "$@"
