# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The WinRM shell transport against a real Windows host.

CI runs this on a GitHub-hosted Windows runner whose own WinRM HTTPS listener
is the target (the ``winrm-roundtrip`` job in ``.github/workflows/ci.yml``,
set up by ``scripts/ci/enable-winrm.ps1``). It is skipped unless a host is
configured::

    HEGEMONY_TEST_WINRM_HOST=localhost
    HEGEMONY_TEST_WINRM_USERNAME=hegemony-ci
    HEGEMONY_TEST_WINRM_PASSWORD=...
    HEGEMONY_TEST_WINRM_CA_FILE=C:\\path\\to\\listener.pem   # optional

Run it without the shared conftest files (``--noconftest``): they set up the
API's database, which this test has no use for. The egress gate and the secret
resolver are replaced; both have unit tests of their own
(``tests/worker/test_winrm_transport.py``).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import shutil
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from apps.worker.winrm_transport import open_winrm_transport, winrm_settings

HOST = os.environ.get("HEGEMONY_TEST_WINRM_HOST", "")
USERNAME = os.environ.get("HEGEMONY_TEST_WINRM_USERNAME", "")
PASSWORD = os.environ.get("HEGEMONY_TEST_WINRM_PASSWORD", "")
CA_FILE = os.environ.get("HEGEMONY_TEST_WINRM_CA_FILE", "")

#: Set by the CI job, so a setup that failed to export the host fails the
#: job instead of skipping every test.
REQUIRED = os.environ.get("HEGEMONY_TEST_WINRM_REQUIRED") == "1"

if REQUIRED and not (HOST and USERNAME and PASSWORD):
    raise RuntimeError("HEGEMONY_TEST_WINRM_REQUIRED is set but no WinRM host is configured")

pytestmark = pytest.mark.skipif(
    not (HOST and USERNAME and PASSWORD), reason="no WinRM host configured"
)


@pytest.fixture
async def transport(monkeypatch):
    async def allow(*args, **kwargs):
        return None

    refs = {"user": USERNAME, "pass": PASSWORD}
    # The listener's CA stands in for the organization's trusted CAs.
    org_cas = Path(CA_FILE).read_text(encoding="utf-8") if CA_FILE else ""

    async def resolve(ref, *, source):
        return refs[ref]

    async def trusted_cas():
        return org_cas

    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial_async", allow)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", resolve)
    monkeypatch.setattr(
        "apps.worker.step_handlers.trusted_cas.trusted_ca_certificates", trusted_cas
    )
    winrm: dict[str, object] = {"username_ref": "user", "password_ref": "pass"}
    device = {"id": "win-ci", "mgmt_host": HOST, "access_config": {"winrm": winrm}}
    settings = winrm_settings(device)
    assert settings is not None
    opened = await open_winrm_transport(device, settings, connect_timeout=30)
    try:
        yield opened
    finally:
        await opened.close()


async def test_exit_code_and_both_streams(transport):
    result = await transport.run("echo out-line& echo err-line 1>&2& exit /b 3", timeout=60)

    assert result.exit_code == 3
    assert "out-line" in result.stdout
    assert "err-line" in result.stderr
    assert "err-line" not in result.stdout


async def test_output_is_utf8(transport):
    # PowerShell prints the text the code page (65001) turns into UTF-8 bytes.
    result = await transport.run(
        'powershell -NoProfile -Command "[char]0x010D + [char]0x00E9"', timeout=60
    )

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "čé"


async def test_commands_share_nothing_but_the_shell(transport):
    first = await transport.run("hostname", timeout=60)
    second = await transport.run("hostname", timeout=60)

    assert first.exit_code == second.exit_code == 0
    assert first.stdout.strip() and first.stdout == second.stdout


async def _pings_running(transport, target: str) -> int:
    """How many ping.exe processes on the host are pinging ``target``."""
    count = await transport.run(
        'powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object '
        f"{{ $_.Name -eq 'PING.EXE' -and $_.CommandLine -like '*{target}*' }} | "
        'Measure-Object | ForEach-Object Count"',
        timeout=60,
    )
    assert count.exit_code == 0, count.stderr
    return int(count.stdout.strip())


async def _assert_ping_ends(transport, target: str) -> None:
    """The stopped command is gone from the host, not just from the client."""
    deadline = time.monotonic() + 20
    while await _pings_running(transport, target):
        assert time.monotonic() < deadline, f"ping to {target} still runs on the host"
        await asyncio.sleep(1)


async def test_a_timeout_stops_the_command(transport):
    # Each stop test pings its own address, so the check below finds only its ping.
    target = "127.0.0.37"
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.run(f"ping -n 120 {target}", timeout=3)
    # Bounded by the timeout plus one poll and the stop, not by the command.
    assert time.monotonic() - started < 30
    await _assert_ping_ends(transport, target)

    # The shell still works after the stop.
    result = await transport.run("echo still-here", timeout=60)
    assert "still-here" in result.stdout


async def test_streaming_stops_once_the_caller_has_enough(transport):
    def on_output(stream: str, text: str) -> bool:
        return "Reply from" in text

    target = "127.0.0.38"
    started = time.monotonic()
    result = await transport.run_streaming(f"ping -n 120 {target}", timeout=60, on_output=on_output)

    assert "Reply from" in result.stdout
    assert time.monotonic() - started < 30
    await _assert_ping_ends(transport, target)


# --- shell.file_download's Windows commands -----------------------------------
#
# The step plugin runs these under PowerShell 7 on Linux in its own CI; here
# they meet Windows PowerShell 5.1 and .NET Framework, through WinRM and
# cmd.exe, as a Windows host runs them.

_BODY = bytes(range(256)) * 4099  # about 1 MiB, not a multiple of a buffer size


class _FileServer(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the http.server name
        if self.path == "/dl/token/file.bin":
            self.send_response(200)
            self.send_header("Content-Length", str(len(_BODY)))
            self.end_headers()
            self.wfile.write(_BODY)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base name
        """Keep the test output quiet."""


@pytest.fixture
def file_server() -> Iterator[str]:
    """A download link the Windows host reaches: the runner is the host."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FileServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()


@pytest.fixture
def drop_folder() -> Iterator[Path]:
    """A folder the WinRM account can write to, named to trip cmd.exe and PowerShell.

    Under the system drive's root, not this account's temporary folder: the
    WinRM login is another account.
    """
    root = Path(os.environ.get("SYSTEMDRIVE", "C:") + "\\") / f"hegemony-dl-{secrets.token_hex(4)}"
    folder = root / "O'Brien & [co] %TEMP% $x"
    folder.mkdir(parents=True)
    try:
        yield folder
    finally:
        shutil.rmtree(root, ignore_errors=True)


async def test_file_download_commands_work_on_windows(transport, file_server, drop_folder):
    from hegemony_steps_shell.file_download import _WindowsHost

    host = _WindowsHost()
    dest = str(drop_folder / "file [1].bin")
    part = f"{dest}.0a1b2c3d.part"

    async def run(command: str):
        return await transport.run(command, timeout=120)

    assert (await run(host.is_directory(dest))).exit_code == 1
    assert (await run(host.is_directory(str(drop_folder)))).exit_code == 0
    fetched = await run(host.download(f"{file_server}/dl/token/file.bin", part, 60))
    assert fetched.exit_code == 0, fetched.stderr
    assert Path(part).read_bytes() == _BODY
    summed = await run(host.sha256(part))
    assert summed.stdout.split()[0] == hashlib.sha256(_BODY).hexdigest(), summed.stderr
    moved = await run(host.move(part, dest))
    assert moved.exit_code == 0, moved.stderr
    assert Path(dest).read_bytes() == _BODY and not Path(part).exists()
    assert (await run(host.is_file(dest))).exit_code == 0

    # A second download replaces the file in place.
    Path(part).write_bytes(b"new")
    replaced = await run(host.move(part, dest))
    assert replaced.exit_code == 0, replaced.stderr
    assert Path(dest).read_bytes() == b"new"

    # An HTTP error is one plain line, not PowerShell's serialized error record.
    missing = await run(host.download(f"{file_server}/dl/token/missing", part, 60))
    assert missing.exit_code == 1
    assert "404" in missing.stderr and "CLIXML" not in missing.stderr
    assert (await run(host.remove(part))).exit_code == 0
    assert not Path(part).exists()
