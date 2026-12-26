# shellcheck shell=sh
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Logging helpers and the ulogd supervisor for entrypoint.sh, which sources
# this file. Everything the
# container writes to stdout is one JSON object per line with ts, level,
# logger and msg, the shape packages/core/logging_setup.py gives the API,
# worker and scheduler, so the log shipper reads the level as the severity
# (deploy/compose/otel-collector/logs.yaml).
#
# POSIX sh: the image runs Debian's dash.

EGRESS_NFLOG_LOGGER="hegemony.egress_nflog"

# $1 as the inside of a JSON string: backslashes and quotes escaped, control
# characters (newlines and tabs included) turned into spaces.
json_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\000-\037' ' '
}

# One line on stdout: log_json LEVEL LOGGER MESSAGE.
log_json() {
    printf '{"ts":"%s","level":"%s","logger":"%s","msg":"%s"}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" "$1" "$2" "$(json_escape "$3")"
}

# The level for one of ulogd's own numeric levels (ulogd.h): DEBUG 1, INFO 3,
# NOTICE 5, ERROR 7, FATAL 8. NOTICE is what ulogd logs its normal start at,
# so it is INFO here; anything else unknown is INFO too.
ulogd_level() {
    case "$1" in
        1) echo DEBUG ;;
        7) echo ERROR ;;
        8) echo CRITICAL ;;
        *) echo INFO ;;
    esac
}

# Read ulogd's daemon log on stdin and write each line as JSON on stdout.
# ulogd writes "<ctime> <N> file.c:123 message"; the level comes from N and the
# message keeps "file.c:123 message". A line in any other shape (a start-up
# error ulogd prints before its log file is open) is passed on whole, as INFO
# unless it says error.
format_ulogd_log() {
    while IFS= read -r line || [ -n "$line" ]; do
        level=INFO
        msg="$line"
        case "$line" in
            *" <"[0-9]"> "*)
                code="${line#*" <"}"
                code="${code%%">"*}"
                level="$(ulogd_level "$code")"
                msg="${line#*" <$code> "}"
                ;;
            *[Ee][Rr][Rr][Oo][Rr]*)
                level=ERROR
                ;;
        esac
        if [ -n "$msg" ]; then
            log_json "$level" "${EGRESS_NFLOG_LOGGER}.ulogd" "$msg"
        fi
    done
}

# supervise FIFO COMMAND [ARG...]: run COMMAND with its stdout and stderr
# turned into JSON lines on stdout (format_ulogd_log), and return its status.
#
# The calling shell stays PID 1, so it passes TERM, INT and HUP on to COMMAND;
# HUP (ulogd reopens its log file) does not stop the supervisor. A trapped
# signal ends `wait` early, so it waits again until COMMAND has really exited.
# Then it closes its own end of the FIFO, so the reader reads to end of file,
# and waits for it: the last lines COMMAND wrote, a fatal error at start
# included, reach the log before the container exits. The wait is bounded
# (SUPERVISE_DRAIN_SECONDS, 5 by default), so a stuck reader cannot hold the
# exit.
#
# While COMMAND runs, the supervisor holds the FIFO open for writing too: the
# reader then sees no end of file when COMMAND closes and reopens its log file.
# The reader ignores the signals, which go to the supervisor alone, and runs
# without set -e: a line that fails to format must not end it.
#
# COMMAND starts in the background, where a non-interactive shell ignores INT
# for it; ulogd installs its own handler, so INT still reaches it.
supervise() {
    _fifo="$1"
    shift
    mkdir -p "$(dirname "$_fifo")"
    rm -f "$_fifo"
    mkfifo -m 0600 "$_fifo"
    (
        set +e
        trap '' HUP INT TERM
        format_ulogd_log <"$_fifo"
    ) &
    _reader=$!
    # Opened after the reader started and before COMMAND, so only the
    # supervisor and COMMAND hold the write end.
    exec 4>"$_fifo"

    _child=""
    _pending=""
    trap '_supervise_forward TERM' TERM
    trap '_supervise_forward INT' INT
    trap '_supervise_forward HUP' HUP
    "$@" >&4 2>&1 &
    _child=$!
    if [ -n "$_pending" ]; then
        kill -s "$_pending" "$_child" 2>/dev/null || :
    fi

    _status=0
    while :; do
        _status=0
        wait "$_child" || _status=$?
        # Still there (a zombie counts): wait ended for a trapped signal.
        kill -0 "$_child" 2>/dev/null || break
    done
    trap - HUP INT TERM

    exec 4>&-
    (
        sleep "${SUPERVISE_DRAIN_SECONDS:-5}"
        kill -s KILL "$_reader" 2>/dev/null
    ) >/dev/null 2>&1 &
    _watchdog=$!
    wait "$_reader" || :
    kill "$_watchdog" 2>/dev/null || :
    return "$_status"
}

# Pass a signal on to the supervised command, or keep it until it starts.
_supervise_forward() {
    if [ -n "$_child" ]; then
        kill -s "$1" "$_child" 2>/dev/null || :
    else
        _pending="$1"
    fi
}
