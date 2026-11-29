#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

set -euo pipefail

if ! command -v stat >/dev/null 2>&1; then
  echo "Permission check: stat command not found" >&2
  exit 1
fi

if stat -c "%a" . >/dev/null 2>&1; then
  stat_flavor="gnu"
elif stat -f "%Lp" . >/dev/null 2>&1; then
  stat_flavor="bsd"
else
  echo "Permission check: unsupported stat implementation" >&2
  exit 1
fi

check_all=false
if [ "${1:-}" = "--all" ]; then
  check_all=true
  shift
fi

paths=("$@")
if [ "$check_all" = true ]; then
  while IFS= read -r -d '' path; do
    paths+=("$path")
  done < <(git ls-files -z)
elif [ "${#paths[@]}" -eq 0 ]; then
  while IFS= read -r -d '' path; do
    paths+=("$path")
  done < <(git diff --cached --name-only -z --diff-filter=ACMR)
fi

bad_paths=()
for path in "${paths[@]}"; do
  [ -e "$path" ] || continue
  [ -f "$path" ] || continue
  [ ! -L "$path" ] || continue

  if [ "$stat_flavor" = "gnu" ]; then
    mode=$(stat -c "%a" -- "$path")
  else
    mode=$(stat -f "%Lp" "$path")
  fi
  perms=$((8#$mode))
  if (( (perms & 0044) != 0044 )); then
    bad_paths+=("$mode $path")
  fi
done

if [ "${#bad_paths[@]}" -eq 0 ]; then
  exit 0
fi

cat >&2 <<'EOF'
File permission check failed.

Committed source/generated files must be readable by group and others so the
app/container user can read them after checkout. Fix with chmod, for example:

  chmod 644 path/to/file

For executable scripts, use:

  chmod 755 path/to/script.sh

Offending files:
EOF

printf '  %s\n' "${bad_paths[@]}" >&2
exit 1
