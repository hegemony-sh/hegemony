# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the egress-nflog container writes to its own log.

Every line on its stdout is one JSON object with a level, as the rest of the
stack writes (packages/core/logging_setup.py), so the log shipper reads the
severity. The packet records go to the stream file the worker tails; that file
is not the container log, and its format does not change.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
EGRESS_DIR = REPO_ROOT / "deploy" / "compose" / "egress-nflog"
ENTRYPOINT = EGRESS_DIR / "entrypoint.sh"
LOG_LIB = EGRESS_DIR / "log.sh"
TEMPLATE = EGRESS_DIR / "ulogd.conf.tmpl"
DOCKERFILE = REPO_ROOT / "deploy" / "compose" / "Dockerfile.egress-nflog"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")


def _lines(output: str) -> list[dict[str, str]]:
    lines = [json.loads(line) for line in output.splitlines()]
    for line in lines:
        assert {"ts", "level", "logger", "msg"} <= set(line), line
    return lines


def _format_ulogd(text: str) -> list[dict[str, str]]:
    result = subprocess.run(
        ["sh", "-c", f'. "{LOG_LIB}"; format_ulogd_log'],
        input=text,
        capture_output=True,
        text=True,
        check=True,
    )
    return _lines(result.stdout)


def test_ulogd_daemon_lines_become_json_with_their_level() -> None:
    lines = _format_ulogd(
        "Fri Dec 25 15:00:00 2026 <5> ulogd.c:843 building new pluginstance stack\n"
        'Fri Dec 25 15:00:00 2026 <7> ulogd_inppkt_NFLOG.c:667 unable to bind "group" \\ 32\n'
        "Fri Dec 25 15:00:00 2026 <1> ulogd.c:1 debug\twith a tab\n"
        "Fri Dec 25 15:00:00 2026 <8> ulogd.c:2 fatal\n"
        "ERROR: a start-up line in no ulogd shape\n"
        "no newline at the end"
    )
    assert [(line["level"], line["msg"]) for line in lines] == [
        ("INFO", "ulogd.c:843 building new pluginstance stack"),
        ("ERROR", 'ulogd_inppkt_NFLOG.c:667 unable to bind "group" \\ 32'),
        ("DEBUG", "ulogd.c:1 debug with a tab"),
        ("CRITICAL", "ulogd.c:2 fatal"),
        ("ERROR", "ERROR: a start-up line in no ulogd shape"),
        ("INFO", "no newline at the end"),
    ]
    assert {line["logger"] for line in lines} == {"hegemony.egress_nflog.ulogd"}


def test_entrypoint_reports_missing_settings_as_json() -> None:
    """A missing setting stops the container with a CRITICAL JSON line, not the
    shell's plain-text ``parameter not set``."""
    result = subprocess.run(
        ["sh", str(ENTRYPOINT)],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stderr == ""
    (line,) = _lines(result.stdout)
    assert line["level"] == "CRITICAL"
    assert line["logger"] == "hegemony.egress_nflog"
    assert "HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP" in line["msg"]


def test_entrypoint_writes_no_plain_text_and_supervises_ulogd() -> None:
    script = ENTRYPOINT.read_text(encoding="utf-8")
    code = [line.split("#", 1)[0] for line in script.splitlines()]
    assert not any(line.strip().startswith("echo ") for line in code)
    assert ":?" not in "\n".join(code)
    # ulogd's daemon log (stdout, which ulogd.conf names as its log file, and
    # stderr) goes to the reader through supervise, which passes its status on.
    # No -v, which copies every line to stderr too.
    assert "supervise /run/egress-nflog/ulogd.log ulogd -c /etc/ulogd.conf || status=$?" in script
    assert 'exit "$status"' in script
    assert " -v" not in "\n".join(code)
    template = TEMPLATE.read_text(encoding="utf-8")
    assert 'logfile="/dev/stdout"' in template


#: A ulogd line, as ulogd writes it: ctime, level, source position, message.
_ULOGD_LINE = "Fri Dec 25 15:00:00 2026 <{level}> ulogd.c:1 {message}"


def _supervise_command(tmp_path: Path, stand_in: str) -> list[str]:
    """``sh -c`` running ``supervise`` on a stand-in for ulogd, as the entrypoint does."""
    script = tmp_path / "ulogd"
    script.write_text(f"#!/bin/sh\n{stand_in}", encoding="utf-8")
    script.chmod(0o755)
    return [
        "sh",
        "-c",
        f'. "{LOG_LIB}"; set -eu; s=0; supervise "{tmp_path / "log.fifo"}" "{script}" || s=$?; '
        'exit "$s"',
    ]


def test_a_fatal_error_at_start_is_logged_and_its_status_passed_on(tmp_path: Path) -> None:
    """ulogd that fails at once: its error was lost when the kernel killed the
    reader together with ulogd as PID 1. The supervisor waits for the reader,
    every time, and exits with ulogd's own status for the restart policy."""
    fatal = _ULOGD_LINE.format(level=8, message="unable to bind to group 32")
    command = _supervise_command(tmp_path, f"echo '{fatal}' >&2\nexit 3\n")
    for _ in range(20):
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 3
        (line,) = _lines(result.stdout)
        assert line["level"] == "CRITICAL"
        assert line["msg"] == "ulogd.c:1 unable to bind to group 32"


def _read_until(proc: subprocess.Popen[str], text: str, timeout: float = 10) -> list[str]:
    """Lines from ``proc``'s stdout up to and including one that holds ``text``."""
    import selectors
    import time

    assert proc.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not selector.select(timeout=0.1):
            continue
        line = proc.stdout.readline()
        assert line, f"stdout closed before {text!r}: {lines}"
        lines.append(line)
        if text in line:
            return lines
    raise AssertionError(f"no line with {text!r} in time: {lines}")


def test_signals_reach_ulogd_and_its_last_line_is_logged(tmp_path: Path) -> None:
    """HUP reaches ulogd (it reopens its log) without stopping anything, and
    later lines are still logged; TERM stops it promptly, and the line ulogd
    logs on its way out reaches the log."""
    stand_in = f"""
trap 'echo "{_ULOGD_LINE.format(level=5, message="reopened")}"' HUP
trap 'echo "{_ULOGD_LINE.format(level=5, message="exiting")}"; exit 0' TERM
echo "{_ULOGD_LINE.format(level=5, message="started")}"
while :; do sleep 0.1; done
"""
    proc = subprocess.Popen(
        _supervise_command(tmp_path, stand_in), stdout=subprocess.PIPE, text=True
    )
    try:
        _read_until(proc, "started")
        proc.send_signal(signal.SIGHUP)
        _read_until(proc, "reopened")
        assert proc.poll() is None
        proc.send_signal(signal.SIGHUP)
        _read_until(proc, "reopened")
        proc.send_signal(signal.SIGTERM)
        rest = _read_until(proc, "exiting")
        assert proc.wait(timeout=5) == 0
    finally:
        proc.kill()
        proc.wait()
    assert json.loads(rest[-1])["msg"] == "ulogd.c:1 exiting"


def test_the_stream_file_the_worker_tails_is_unchanged() -> None:
    """The packet records stay ulogd's JSON in the file on the shared volume."""
    template = TEMPLATE.read_text(encoding="utf-8")
    json_section = template.split("[json1]", 1)[1]
    assert 'file="__JSON_FILE__"' in json_section
    assert "sync=1" in json_section
    assert "timestamp=1" in json_section


def test_the_image_ships_the_log_helpers_beside_the_entrypoint() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "deploy/compose/egress-nflog/log.sh" in dockerfile
    assert '. "$(dirname "$(readlink -f "$0")")/log.sh"' in ENTRYPOINT.read_text(encoding="utf-8")
    assert 'ENTRYPOINT ["/usr/local/lib/egress-nflog/entrypoint.sh"]' in dockerfile
