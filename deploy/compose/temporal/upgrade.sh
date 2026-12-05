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
#               databases point to. It cannot skip a release they still need.
# --settle N    seconds to keep each server running once it is healthy
#               (default 60, or TEMPORAL_UPGRADE_SETTLE).
#
# It is safe to run again: a release whose schema the databases already hold
# is run again rather than skipped, and running a release twice is harmless.
# While it is in a release, it keeps that release on the temporal-upgrade-state
# volume (through temporal-schema): a release's schema update can finish before
# its server has run, and the schema then looks done. A run that stops resumes
# there, and temporal-schema refuses to start Temporal until one finishes.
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
		echo "temporal-upgrade: stopped during Temporal ${current}. Fix the cause, then run again; it resumes there." >&2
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
read -r history visibility pending < <(printf '%s\n' "${probe}" |
	sed -n 's/^temporal-schema: history=\([^ ]*\) visibility=\([^ ]*\) pending=\([^ ]*\).*$/\1 \2 \3/p' |
	tail -n 1)
[ -n "${pending:-}" ] || die "could not read the schema versions from: ${probe}"
echo "temporal-upgrade: history schema ${history}, visibility schema ${visibility}"

# mark <release> | unmark: record, or clear, the release this run is in.
mark() {
	"${compose[@]}" run --rm --no-deps -T -e TEMPORAL_SCHEMA_MODE=mark \
		-e "TEMPORAL_SCHEMA_PENDING=$1" temporal-schema >/dev/null
}
unmark() {
	"${compose[@]}" run --rm --no-deps -T -e TEMPORAL_SCHEMA_MODE=unmark temporal-schema >/dev/null
}

# Where a run starts: the last release whose schema the databases already hold
# - run it again, it may not have finished - or the first. None when no older
# release left them: no schema, or a first run of temporal-schema that stopped
# part way (it updates history first), which temporal-schema finishes itself.
# held: the databases hold the schema of STEPS[earliest] itself, not only
# something older than the first release.
earliest=''
held=''
if [ "${history}" != none ] && [ "${visibility}" != none ]; then
	earliest=0
	for i in "${!STEPS[@]}"; do
		read -r h v <<<"${LEAVES[$i]}"
		if le "${h}" "${history}" && le "${v}" "${visibility}"; then
			earliest="$i"
			held=1
		fi
	done
fi

# Where this run would start by itself, or nothing to step through.
auto=''
if [ -n "${earliest}" ]; then
	last=$((${#STEPS[@]} - 1))
	read -r last_history _ <<<"${LEAVES[$last]}"
	# The same test as temporal-schema's guard: history alone, because a first
	# run that stopped part way can leave visibility at any version below.
	if ! le "${last_history}" "${history}"; then
		auto="${earliest}"
	fi
	# A run that stopped part way: resume in its release, unless the databases
	# are older than that (they were replaced since), then where they point.
	# A run records a release only once the one before it finished. So when
	# the databases hold that one and have moved past its schema, but not to
	# the recorded release's, the recorded release's schema update stopped
	# part way: resume in it. Databases exactly at the earlier release's schema
	# may also be a restore of a backup taken before that release's server ran
	# (the record is on its own volume), so they run the earlier release again;
	# --from the recorded release still skips it.
	adjacent=''
	if [ "${pending}" != none ]; then
		p="$(step_index "${pending}")" ||
			die "an earlier run recorded Temporal ${pending}, which this script does not step; use --from"
		if [ -n "${held}" ] && [ "${p}" -eq $((earliest + 1)) ]; then
			adjacent=1
		fi
		read -r h v <<<"${LEAVES[$earliest]}"
		if [ -n "${adjacent}" ] && ! { le "${history}" "${h}" && le "${visibility}" "${v}"; }; then
			auto="${p}"
		else
			auto=$((p < earliest ? p : earliest))
		fi
		echo "temporal-upgrade: an earlier run stopped during Temporal ${pending}."
	fi
fi

if [ -n "${from}" ]; then
	start="$(step_index "${from}")" || die "--from must be one of ${STEPS[*]}, not '${from}'"
	[ -n "${earliest}" ] ||
		die "--from ${from}: no older release left these databases; there is nothing to step through."
	limit="${auto:-${earliest}}"
	# The recorded release, when the databases hold the one before it.
	if [ -n "${adjacent:-}" ]; then
		limit="${p}"
	fi
	[ "${start}" -le "${limit}" ] ||
		die "--from ${from} would skip Temporal ${STEPS[$limit]}, which these databases still need. Start at ${STEPS[$limit]} or earlier."
elif [ -n "${auto}" ]; then
	start="${auto}"
else
	if [ "${pending}" != none ]; then
		unmark
	fi
	if [ -n "${earliest}" ]; then
		echo "temporal-upgrade: the databases are at Temporal ${STEPS[${#STEPS[@]} - 1]}'s schema or later; there is nothing to step through."
	else
		echo 'temporal-upgrade: no older release left these databases; there is nothing to step through.'
	fi
	exit 0
fi

# The steps share the databases with whatever server is there (the old
# auto-setup one, or a new one that never started), so it goes first.
echo 'temporal-upgrade: stopping the Temporal server ...'
"${compose[@]}" stop temporal-namespace temporal

for ((i = start; i < ${#STEPS[@]}; i++)); do
	current="${STEPS[$i]}"
	service="temporal-upgrade-${current//./-}"
	mark "${current}"
	echo "temporal-upgrade: Temporal ${current} - updating the schema ..."
	"${compose[@]}" run --rm --no-deps -T "${service}-schema"
	echo "temporal-upgrade: Temporal ${current} - starting the server ..."
	"${compose[@]}" up -d --wait --wait-timeout 600 "${service}-server"
	echo "temporal-upgrade: Temporal ${current} - healthy; letting it settle for ${settle}s ..."
	sleep "${settle}"
	"${compose[@]}" rm -s -f "${service}-server"
done
unmark
current=''

echo "temporal-upgrade: done. Start the stack as usual; temporal-schema then updates the"
echo '  schema to the release the compose files run.'
