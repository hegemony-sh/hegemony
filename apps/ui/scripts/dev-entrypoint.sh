#!/bin/sh

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

set -eu

STAMP_FILE="node_modules/.hegemony-deps-hash"
CURRENT_HASH="$({ cat package.json; cat package-lock.json; } | sha256sum | awk '{print $1}')"

needs_install=0

if [ ! -d node_modules ]; then
  needs_install=1
elif [ ! -f "$STAMP_FILE" ]; then
  needs_install=1
elif [ "$(cat "$STAMP_FILE")" != "$CURRENT_HASH" ]; then
  needs_install=1
fi

if [ "$needs_install" -eq 1 ]; then
  echo "[ui-dev] Detected dependency change; running npm ci..."
  npm cache verify
  npm ci \
    --prefer-offline \
    --no-audit \
    --maxsockets=1 \
    --fetch-retries=5 \
    --fetch-retry-mintimeout=10000 \
    --fetch-retry-maxtimeout=120000
  printf '%s\n' "$CURRENT_HASH" > "$STAMP_FILE"
else
  echo "[ui-dev] Dependencies are up to date."
fi

if [ "${HEGEMONY_UI_ENTRYPOINT_CHECK_ONLY:-0}" = "1" ]; then
  exit 0
fi

exec npm run dev -- --host "${HOST:-0.0.0.0}" --port "${PORT:-5173}"
