#!/bin/sh
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Render the ulogd config from the environment, cap the stream file's growth,
# and hand PID 1 to ulogd.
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
# plain text, so ulogd's stdout and stderr go into a FIFO, and a reader
# started before ulogd turns each line into JSON on the container's stdout.
# ulogd itself is still exec'd and stays PID 1, so `docker stop` signals it
# directly. The trade-offs, both limited to ulogd's daemon log (the packet
# stream file is not affected):
# - If the reader died, ulogd would go on running and its daemon log would be
#   dropped without a trace: as PID 1 it ignores SIGPIPE, and it does not stop
#   on a failed log write. The reader holds the FIFO open for reading and
#   writing, so it never sees end of file, even when ulogd reopens its log file
#   on SIGHUP, and it runs without set -e.
# - When ulogd exits, the kernel kills the reader with it, so the last lines
#   ulogd wrote may not be read: the line it logs on shutdown, and a fatal
#   error at start. A container that keeps restarting with no error logged
#   needs ulogd run by hand in it to see the error. Keeping those lines would
#   take a shell as PID 1 that waits for the reader, which gives up exec'ing
#   ulogd.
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

LOG_FIFO=/run/egress-nflog/ulogd.log
mkdir -p "$(dirname "$LOG_FIFO")"
rm -f "$LOG_FIFO"
mkfifo -m 0600 "$LOG_FIFO"
(
    # Off here: a failed line must not end the reader (see above).
    set +e
    exec 3<>"$LOG_FIFO"
    format_ulogd_log <&3
) &

log_json INFO "$EGRESS_NFLOG_LOGGER" \
    "starting ulogd: NFLOG group ${NFLOG_GROUP}, stream file ${JSON_FILE}"

# ulogd.conf sets logfile="/dev/stdout", which after this redirection is the
# FIFO. No -v: it copies every daemon line to stderr as well, which would
# reach the reader twice.
exec ulogd -c /etc/ulogd.conf >"$LOG_FIFO" 2>&1
