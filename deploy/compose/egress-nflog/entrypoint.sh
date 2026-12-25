#!/bin/sh
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Render the ulogd config from the environment, cap the stream file's growth,
# and run ulogd under a supervisor that logs its output as JSON.
#
# The size cap is the rotation story, deliberately primitive: ulogd2 has no
# built-in rotation, and a full logrotate sidecar for one file is more moving
# parts than the problem deserves. Truncating a file ulogd holds open with
# O_APPEND is safe — the next write lands at the new end of file — and the
# worker only ever reads the tail, so losing the oldest lines costs exactly
# the history the cap exists to bound. The NFLOG rules are rate-limited at
# the source, so hitting the cap at all takes a sustained flood.
#
# Container log: one JSON object per line on stdout (log.sh). The packet
# records go to the stream file, as before; that file is the worker's
# contract and its format does not change here. ulogd's own daemon log is
# plain text, so this shell stays PID 1 and supervises ulogd (log.sh,
# supervise): ulogd's stdout and stderr go into a FIFO, a reader turns each
# line into JSON, signals are passed on to ulogd, and once ulogd has exited
# the shell waits for the reader to log its last lines, a fatal error at
# start included, before it exits with ulogd's status.
set -eu

# log.sh sits beside this script, in the repository and in the image.
# shellcheck disable=SC1091
. "$(dirname "$(readlink -f "$0")")/log.sh"

fail() {
    log_json CRITICAL "$EGRESS_NFLOG_LOGGER" "$1"
    exit 1
}

NFLOG_GROUP="${HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP:-}"
JSON_FILE="${HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE:-}"
MAX_BYTES="${HEGEMONY_CONTAINER_EGRESS_NFLOG_MAX_BYTES:-104857600}"
[ -n "$NFLOG_GROUP" ] \
    || fail "set HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP (must match the value the worker uses)"
[ -n "$JSON_FILE" ] \
    || fail "set HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE (path on the shared egress-nflog volume)"

mkdir -p "$(dirname "$JSON_FILE")"
sed -e "s/__NFLOG_GROUP__/${NFLOG_GROUP}/" \
    -e "s|__JSON_FILE__|${JSON_FILE}|" \
    /etc/ulogd.conf.tmpl > /etc/ulogd.conf

(
    while true; do
        size="$(stat -c %s "$JSON_FILE" 2>/dev/null || echo 0)"
        if [ "$size" -gt "$MAX_BYTES" ]; then
            : > "$JSON_FILE"
            log_json WARNING "$EGRESS_NFLOG_LOGGER" \
                "stream exceeded ${MAX_BYTES} bytes, truncated"
        fi
        sleep 60
    done
) &

log_json INFO "$EGRESS_NFLOG_LOGGER" \
    "starting ulogd: NFLOG group ${NFLOG_GROUP}, stream file ${JSON_FILE}"

# ulogd.conf sets logfile="/dev/stdout", which under supervise is the FIFO.
# No -v: it copies every daemon line to stderr as well, which would reach the
# reader twice.
status=0
supervise /run/egress-nflog/ulogd.log ulogd -c /etc/ulogd.conf || status=$?
exit "$status"
