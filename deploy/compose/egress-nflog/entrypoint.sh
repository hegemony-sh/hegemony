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
set -eu

NFLOG_GROUP="${HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP:?set HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP (must match the value the worker uses)}"
JSON_FILE="${HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE:?set HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE (path on the shared egress-nflog volume)}"
MAX_BYTES="${HEGEMONY_CONTAINER_EGRESS_NFLOG_MAX_BYTES:-104857600}"

mkdir -p "$(dirname "$JSON_FILE")"
sed -e "s/__NFLOG_GROUP__/${NFLOG_GROUP}/" \
    -e "s|__JSON_FILE__|${JSON_FILE}|" \
    /etc/ulogd.conf.tmpl > /etc/ulogd.conf

(
    while true; do
        size="$(stat -c %s "$JSON_FILE" 2>/dev/null || echo 0)"
        if [ "$size" -gt "$MAX_BYTES" ]; then
            : > "$JSON_FILE"
            echo "egress-nflog: stream exceeded ${MAX_BYTES} bytes, truncated" >&2
        fi
        sleep 60
    done
) &

exec ulogd -c /etc/ulogd.conf -v
