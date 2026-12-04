#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Step Temporal's databases through every minor release between the one that
# left them and the one the compose files run.
#
# Temporal supports upgrading the server one minor release at a time: a release
# can run one-off data migrations at startup, which a jump across several
# releases would skip. The temporal-schema job refuses databases more than one
# minor release behind; this is what it points to. For each release from the one
# the databases are at, it updates the schema with that release's admin-tools,
# runs that release's server until it is healthy, lets it settle, and stops it.
# The services live in docker-compose.temporal-upgrade.yml, behind a profile.
#
# Usage:
#   upgrade.sh [--from MINOR] [--settle SECONDS] [--] COMPOSE_COMMAND...
#
# COMPOSE_COMMAND is how this deployment runs Compose, without a subcommand.
# From deploy/compose, the launcher does it:
#   ENV=prod ./temporal/upgrade.sh ./dc.sh
# The Taskfile wraps it too: task compose:temporal:upgrade:prod
#
# --from MINOR  start at this release (1.25 ... 1.31) instead of the one the
#               schema versions point to. Use it to resume a run that stopped
#               after a release's schema step but before its server ran.
# --settle N    seconds to keep each server running once it is healthy
#               (default 60, or TEMPORAL_UPGRADE_SETTLE).
#
# It is safe to run again: a release whose schema the databases already hold
# is run again rather than skipped, and running a release twice is harmless.
# See docs/operations/temporal-upgrade.md.

set -euo pipefail

# The releases in between, and the schema (history, visibility) each leaves.
# Keep in step with docker-compose.temporal-upgrade.yml.
STEPS=(1.25 1.26 1.27 1.28 1.29 1.30 1.31)
LEAVES=("1.14 1.6" "1.14 1.7" "1.16 1.9" "1.17 1.9" "1.18 1.9" "1.18 1.13" "1.19 1.14")

die() {
	echo "temporal-upgrade: $*" >&2
	exit 1
}

from=''
settle="${TEMPORAL_UPGRADE_SETTLE:-60}"
while [ "$#" -gt 0 ]; do
	case "$1" in
	--from)
		[ "$#" -ge 2 ] || die '--from needs a release, such as 1.27'
		from="$2"
		shift 2
		;;
	--settle)
		[ "$#" -ge 2 ] || die '--settle needs a number of seconds'
		settle="$2"
		shift 2
		;;
	--)
		shift
		break
		;;
	-h | --help)
		sed -n '/^# Usage:/,/^# See docs/p' "$0" | sed 's/^# \{0,1\}//'
		exit 0
		;;
	*)
		break
		;;
	esac
done
[ "$#" -gt 0 ] || die 'give the Compose command, such as: ./dc.sh (run from deploy/compose with ENV=prod)'
case "${settle}" in
'' | *[!0-9]*) die "--settle must be a whole number of seconds, not '${settle}'" ;;
esac

overlay="$(cd "$(dirname "$0")/.." && pwd)/docker-compose.temporal-upgrade.yml"
[ -f "${overlay}" ] || die "missing ${overlay}"
compose=("$@" -f "${overlay}" --profile temporal-upgrade)

# le <a> <b>: whether schema version <a> is at most <b>.
le() {
	awk -v a="$1" -v b="$2" 'BEGIN { split(a, x, "."); split(b, y, ".");
		exit !(x[1] + 0 < y[1] + 0 || (x[1] + 0 == y[1] + 0 && x[2] + 0 <= y[2] + 0)) }'
}

step_index() {
	local i
	for i in "${!STEPS[@]}"; do
		if [ "${STEPS[$i]}" = "$1" ]; then
			echo "$i"
			return 0
		fi
	done
	return 1
}

# Every step server, for removing the ones a run left behind.
step_servers=()
for step in "${STEPS[@]}"; do
	step_servers+=("temporal-upgrade-${step//./-}-server")
done

# On any exit part way through a release - a failure, Ctrl-C - show and remove
# its server: it runs detached, and must not stay up beside the stack's own
# server. Then say where to resume. The exit status is kept.
current=''
on_exit() {
	local status=$?
	if [ -n "${current}" ]; then
		local server="temporal-upgrade-${current//./-}-server"
		"${compose[@]}" logs --tail 50 "${server}" >&2 || true
		"${compose[@]}" rm -s -f "${server}" >/dev/null 2>&1 || true
		echo "temporal-upgrade: stopped during Temporal ${current}. Fix the cause, then run again with --from ${current}." >&2
	fi
	exit "${status}"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"${compose[@]}" up -d --wait postgres-temporal
# A run killed outright (SIGKILL, a reboot) cannot clean up after itself.
"${compose[@]}" rm -s -f "${step_servers[@]}" >/dev/null 2>&1 || true

echo 'temporal-upgrade: reading the schema versions ...'
probe="$("${compose[@]}" run --rm --no-deps -T -e TEMPORAL_SCHEMA_MODE=probe temporal-schema)" ||
	die 'could not read the schema versions; see the output above'
read -r history visibility < <(printf '%s\n' "${probe}" |
	sed -n 's/^temporal-schema: history=\([^ ]*\) visibility=\([^ ]*\).*$/\1 \2/p' | tail -n 1)
[ -n "${history:-}" ] || die "could not read the schema versions from: ${probe}"
echo "temporal-upgrade: history schema ${history}, visibility schema ${visibility}"

if [ -n "${from}" ]; then
	start="$(step_index "${from}")" || die "--from must be one of ${STEPS[*]}, not '${from}'"
elif [ "${history}" = none ] || [ "${visibility}" = none ]; then
	# No schema, or a first run of temporal-schema that stopped part way
	# (it updates history first): temporal-schema finishes it on its own.
	echo 'temporal-upgrade: no older release left these databases; there is nothing to step through.'
	exit 0
else
	last=$((${#STEPS[@]} - 1))
	read -r last_history _ <<<"${LEAVES[$last]}"
	# The same test as temporal-schema's guard: history alone, because a first
	# run that stopped part way can leave visibility at any version below.
	if le "${last_history}" "${history}"; then
		echo "temporal-upgrade: the databases are at Temporal ${STEPS[$last]}'s schema or later; there is nothing to step through."
		echo "  If an earlier run stopped after the ${STEPS[$last]} schema step but before its server ran,"
		echo "  run again with --from ${STEPS[$last]}."
		exit 0
	fi
	# Start at the last release whose schema the databases already hold - run it
	# again, it may not have started - or at the first release when they hold none.
	start=0
	for i in "${!STEPS[@]}"; do
		read -r h v <<<"${LEAVES[$i]}"
		if le "${h}" "${history}" && le "${v}" "${visibility}"; then
			start="$i"
		fi
	done
fi

# The steps share the databases with whatever server is there (the old
# auto-setup one, or a new one that never started), so it goes first.
echo 'temporal-upgrade: stopping the Temporal server ...'
"${compose[@]}" stop temporal-namespace temporal

for ((i = start; i < ${#STEPS[@]}; i++)); do
	current="${STEPS[$i]}"
	service="temporal-upgrade-${current//./-}"
	echo "temporal-upgrade: Temporal ${current} - updating the schema ..."
	"${compose[@]}" run --rm --no-deps -T "${service}-schema"
	echo "temporal-upgrade: Temporal ${current} - starting the server ..."
	"${compose[@]}" up -d --wait --wait-timeout 600 "${service}-server"
	echo "temporal-upgrade: Temporal ${current} - healthy; letting it settle for ${settle}s ..."
	sleep "${settle}"
	"${compose[@]}" rm -s -f "${service}-server"
done
current=''

echo "temporal-upgrade: done. Start the stack as usual; temporal-schema then updates the"
echo '  schema to the release the compose files run.'
