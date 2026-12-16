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
import os
import time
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
