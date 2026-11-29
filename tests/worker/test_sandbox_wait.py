# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Startup gate for the sandbox daemon (apps/worker/run.py).

At host boot the Docker daemon auto-starts every container at once, so the
worker can be starting while the dind sandbox is still booting.
``wait_for_sandbox_daemon`` holds the janitors and pollers back for a bounded
window, and ``require_sandbox_daemon`` then attests that the daemon that
answered is the provisioned sandbox. Container steps have no other daemon to
run on, so configuration that cannot reach the sandbox stops the worker from
starting at all. A sandbox that is merely late starts the worker degraded:
``attest_sandbox_when_reachable`` keeps probing in the background, and no
container step runs until it has attested the daemon; until then the worker's
heartbeat does not advertise the ``containers`` capability either, so no
shared or explicit run is pinned to it. These tests drive the
gate with tiny fake ``docker`` binaries instead of monkeypatched settings —
every knob is a parameter.
"""

from __future__ import annotations

import asyncio
import logging
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.worker.egress_enforcement import SANDBOX_ATTESTATION
from apps.worker.run import (
    SandboxAttestationError,
    SandboxStartupError,
    attest_sandbox_when_reachable,
    require_sandbox_daemon,
    wait_for_sandbox_daemon,
)
from packages.core.egress import SANDBOX_MARKER_VOLUME

_TOKEN = "sandbox-token-under-test"


def _fake_docker(tmp_path: Path, script: str) -> str:
    path = tmp_path / "docker"
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _fake_sandbox(
    tmp_path: Path,
    *,
    marker: str | None,
    answers: bool = True,
    marker_unreadable: str | None = None,
) -> str:
    """A fake docker CLI for a daemon with (or without) a sandbox marker.

    ``marker_unreadable``, when given, is the error ``volume inspect`` fails
    with instead of answering: a daemon that stopped answering, not one
    without the marker.

    Every invocation is appended to ``calls`` next to the binary, so a test can
    assert what the gate did and, as importantly, what it never tried.
    """
    calls = tmp_path / "calls"
    if marker_unreadable is not None:
        marker_branch = f'echo "{marker_unreadable}" >&2; exit 1'
    elif marker is not None:
        marker_branch = f'echo "{marker}"; exit 0'
    else:
        marker_branch = (
            f'echo "Error response from daemon: get {SANDBOX_MARKER_VOLUME}: no such volume" >&2; '
            "exit 1"
        )
    version_branch = (
        "echo 28.5.2; exit 0"
        if answers
        else 'echo "Cannot connect to the Docker daemon" >&2; exit 1'
    )
    return _fake_docker(
        tmp_path,
        f'echo "$@" >> "{calls}"\n'
        'case "$1" in\n'
        f"  version) {version_branch} ;;\n"
        f"  volume) {marker_branch} ;;\n"
        "esac\n"
        "exit 2",
    )


def _calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "calls"
    return calls.read_text().splitlines() if calls.exists() else []


async def test_refuses_an_empty_docker_host(tmp_path: Path) -> None:
    """Empty is not a late sandbox but a missing one: refuse, never probe.

    It once meant "use the host daemon". With the sandbox mandatory there is
    no such fallback, so waiting on it would only delay the same refusal.
    """
    missing_binary = str(tmp_path / "never-executed")
    for empty in ("", "   "):
        with pytest.raises(SandboxStartupError, match="HEGEMONY_CONTAINER_DOCKER_HOST is empty"):
            await wait_for_sandbox_daemon(
                docker_host=empty, timeout_seconds=1, docker_bin=missing_binary
            )


async def test_returns_true_when_daemon_answers(tmp_path: Path) -> None:
    docker_bin = _fake_docker(tmp_path, "echo 28.5.2; exit 0")
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375", timeout_seconds=5, docker_bin=docker_bin
        )
        is True
    )


async def test_retries_until_the_daemon_appears(tmp_path: Path) -> None:
    """First attempts fail (dind still booting), a later one succeeds."""
    marker = tmp_path / "attempts"
    docker_bin = _fake_docker(
        tmp_path,
        f'n=$(cat "{marker}" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "{marker}"\n'
        'if [ "$n" -lt 3 ]; then\n'
        '  echo "lookup dind on 127.0.0.11:53: server misbehaving" >&2; exit 1\n'
        "fi\n"
        "echo 28.5.2",
    )
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375",
            timeout_seconds=30,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )
        is True
    )
    assert marker.read_text().strip() == "3"


async def test_gives_up_after_the_deadline_and_reports_it(tmp_path: Path) -> None:
    """Bounded: a dead sandbox must not block non-container work forever."""
    docker_bin = _fake_docker(tmp_path, 'echo "connection refused" >&2; exit 1')
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375",
            timeout_seconds=0.05,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )
        is False
    )


async def test_disabled_wait_still_probes_the_daemon_once(tmp_path: Path) -> None:
    """timeout 0 disables the wait, not the probe.

    Without the probe every start with the wait disabled would be a degraded
    one, and a daemon that answers but is not the sandbox would be found only
    after the worker had connected to Temporal, never refused at startup.
    """
    docker_bin = _fake_sandbox(tmp_path, marker=_TOKEN)
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375", timeout_seconds=0, docker_bin=docker_bin
        )
        is True
    )
    assert _calls(tmp_path) == ["version --format {{.Server.Version}}"]


async def test_disabled_wait_does_not_retry_a_silent_daemon(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One probe, no retries: the worker starts degraded at once, and says why."""
    docker_bin = _fake_sandbox(tmp_path, marker=_TOKEN, answers=False)
    with caplog.at_level(logging.WARNING, logger="apps.worker.run"):
        assert (
            await wait_for_sandbox_daemon(
                docker_host="tcp://dind:2375",
                timeout_seconds=0,
                docker_bin=docker_bin,
                poll_interval_seconds=0.01,
            )
            is False
        )
    assert _calls(tmp_path) == ["version --format {{.Server.Version}}"]
    (record,) = caplog.records
    assert record.__dict__["error"] == "Cannot connect to the Docker daemon"


async def test_a_failed_probe_without_output_still_has_a_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The reason is logged and quoted to refused steps, so it is never blank."""
    docker_bin = _fake_docker(tmp_path, "exit 3")
    with caplog.at_level(logging.WARNING, logger="apps.worker.run"):
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375", timeout_seconds=0, docker_bin=docker_bin
        )
    (record,) = caplog.records
    assert record.__dict__["error"] == "docker version exited 3 with no error output"


async def test_missing_docker_binary_counts_as_unreachable(tmp_path: Path) -> None:
    """An OSError from exec must be retried like any failed probe, not raised."""
    missing_binary = str(tmp_path / "no-such-docker")
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375",
            timeout_seconds=0.05,
            docker_bin=missing_binary,
            poll_interval_seconds=0.01,
        )
        is False
    )


async def test_blocking_docker_cli_cannot_stretch_the_deadline(tmp_path: Path) -> None:
    """One total deadline bounds probes AND sleeps.

    A docker CLI that hangs (half-open TCP to a dying daemon) used to get a
    fixed 5s grace per probe regardless of the configured timeout; the wait
    must instead give each probe only the time that remains.
    """
    import time

    docker_bin = _fake_docker(tmp_path, "sleep 30")
    started = time.monotonic()
    assert (
        await wait_for_sandbox_daemon(
            docker_host="tcp://dind:2375",
            timeout_seconds=0.3,
            docker_bin=docker_bin,
            poll_interval_seconds=0.05,
        )
        is False
    )
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"deadline overshoot: {elapsed:.1f}s for a 0.3s timeout"


# ── Startup attestation (require_sandbox_daemon) ─────────────────────────────


async def test_attests_the_sandbox_once_it_answers(tmp_path: Path) -> None:
    docker_bin = _fake_sandbox(tmp_path, marker=_TOKEN)

    assert (
        await require_sandbox_daemon(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            timeout_seconds=5,
        )
        is True
    )
    calls = _calls(tmp_path)
    assert calls[0].startswith("version")
    assert any(call.startswith(f"volume inspect {SANDBOX_MARKER_VOLUME}") for call in calls)
    # ...and the process now treats that endpoint, and only it, as the sandbox.
    assert SANDBOX_ATTESTATION.covers("tcp://dind:2375")
    assert not SANDBOX_ATTESTATION.covers("unix:///var/run/docker.sock")


@pytest.mark.parametrize(
    ("docker_host", "token", "message"),
    [
        ("", _TOKEN, "HEGEMONY_CONTAINER_DOCKER_HOST is empty"),
        ("tcp://dind:2375", "", "HEGEMONY_CONTAINER_SANDBOX_TOKEN is empty"),
        ("tcp://dind:2375", "   ", "HEGEMONY_CONTAINER_SANDBOX_TOKEN is empty"),
    ],
)
async def test_unusable_configuration_is_refused_before_any_probe(
    tmp_path: Path, docker_host: str, token: str, message: str
) -> None:
    """No endpoint or no token cannot be fixed by waiting, so nothing is probed.

    Refusing only after the bounded wait would also let an unreachable daemon
    turn a configuration error into a degraded start.
    """
    docker_bin = _fake_sandbox(tmp_path, marker=_TOKEN, answers=False)

    with pytest.raises(SandboxStartupError, match=message):
        await require_sandbox_daemon(
            docker_host=docker_host,
            token=token,
            docker_bin=docker_bin,
            timeout_seconds=5,
            poll_interval_seconds=0.01,
        )
    assert _calls(tmp_path) == []


async def test_a_daemon_without_the_marker_is_refused(tmp_path: Path) -> None:
    """An answer is not enough: the host daemon answers just as readily."""
    docker_bin = _fake_sandbox(tmp_path, marker=None)

    with pytest.raises(SandboxStartupError, match="no sandbox marker") as refused:
        await require_sandbox_daemon(
            docker_host="unix:///var/run/docker.sock",
            token=_TOKEN,
            docker_bin=docker_bin,
            timeout_seconds=5,
        )
    # The CLI's own error is kept: it is what tells "no such volume" apart
    # from a daemon that stopped answering after the wait.
    assert "no such volume" in str(refused.value)
    assert "unix:///var/run/docker.sock" in str(refused.value)
    assert SANDBOX_ATTESTATION.endpoint == ""


async def test_a_daemon_with_another_token_is_refused(tmp_path: Path) -> None:
    docker_bin = _fake_sandbox(tmp_path, marker="another-stacks-token")

    with pytest.raises(SandboxStartupError, match="token mismatch"):
        await require_sandbox_daemon(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            timeout_seconds=5,
        )
    assert SANDBOX_ATTESTATION.endpoint == ""


async def test_an_unreachable_sandbox_degrades_instead_of_refusing(tmp_path: Path) -> None:
    """A late sandbox is not a misconfigured one: start degraded, attest nothing.

    Container steps are refused until the background attestation succeeds;
    every other activity keeps working.
    """
    docker_bin = _fake_sandbox(tmp_path, marker=None, answers=False)

    assert (
        await require_sandbox_daemon(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            timeout_seconds=0.05,
            poll_interval_seconds=0.01,
        )
        is False
    )
    calls = _calls(tmp_path)
    assert calls, "the daemon was never probed"
    assert all(call.startswith("version") for call in calls), calls
    assert SANDBOX_ATTESTATION.endpoint == ""
    # A container step refused before the background attestation's first
    # probe quotes this, so it has to be there from the start. Which reason it
    # is depends on timing (the last probe may be cut off by the deadline).
    assert SANDBOX_ATTESTATION.last_error in (
        "docker version timed out",
        "Cannot connect to the Docker daemon",
    )


async def test_an_unreadable_marker_degrades_instead_of_refusing(tmp_path: Path) -> None:
    """A marker the daemon could not report is no verdict about the daemon.

    It answered the probe, then stopped answering before the marker check.
    Refusing to start would send the operator after the marker and its token
    when the daemon was only slow; degrading lets the background attestation
    finish the job once it answers again.
    """
    docker_bin = _fake_sandbox(
        tmp_path,
        marker=_TOKEN,
        marker_unreadable="Cannot connect to the Docker daemon at tcp://dind:2375",
    )

    assert (
        await require_sandbox_daemon(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            timeout_seconds=5,
        )
        is False
    )
    assert [call.split()[0] for call in _calls(tmp_path)] == ["version", "volume"]
    assert SANDBOX_ATTESTATION.endpoint == ""
    assert "Cannot connect to the Docker daemon" in SANDBOX_ATTESTATION.last_error


# ── Background attestation after a degraded start ───────────────────────────


_ORPHAN = "hegemony-0badc0de-0badc0de-a1"
_ORPHAN_NETWORK = "hegemony-egress-0123456789abcdef"


def _late_sandbox(
    tmp_path: Path,
    *,
    marker: str | None,
    silent_probes: int = 0,
    probe_errors: list[str] | None = None,
    unreadable_markers: int = 0,
    orphans: bool = False,
) -> str:
    """A fake docker CLI whose daemon answers only from probe ``silent_probes + 1``.

    ``probe_errors`` spells out what each silent probe fails with instead (its
    length is then the number of silent probes). ``unreadable_markers`` makes
    that many marker checks fail the way a daemon that stopped answering
    does, before it reports the marker. ``orphans`` gives the daemon what the
    docker janitors remove: a long-exited flow container and an idle policy
    network, so a test can see whether they were swept.
    """
    count = tmp_path / "probes"
    marker_count = tmp_path / "marker-reads"
    calls = tmp_path / "calls"
    errors = (
        probe_errors
        if probe_errors is not None
        else ["Cannot connect to the Docker daemon"] * silent_probes
    )
    silent = "".join(
        f'      {n}) echo "{error}" >&2; exit 1 ;;\n' for n, error in enumerate(errors, 1)
    )
    marker_branch = (
        f'echo "{marker}"; exit 0'
        if marker is not None
        else 'echo "Error response from daemon: no such volume" >&2; exit 1'
    )
    janitor_branches = (
        (
            f'  ps) printf "{_ORPHAN}\\tExited (0) 3 weeks ago\\n"; exit 0 ;;\n'
            '  inspect) echo "2020-01-01T00:00:00Z|2020-01-01T00:05:00Z|"; exit 0 ;;\n'
            "  rm) exit 0 ;;\n"
            '  network) case "$2" in\n'
            f"    ls) echo {_ORPHAN_NETWORK} ;;\n"
            "    inspect) echo 0 ;;\n"
            "  esac; exit 0 ;;\n"
        )
        if orphans
        else ""
    )
    return _fake_docker(
        tmp_path,
        f'echo "$@" >> "{calls}"\n'
        'case "$1" in\n'
        "  version)\n"
        f'    n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "{count}"\n'
        '    case "$n" in\n'
        f"{silent}"
        "    esac\n"
        "    echo 28.5.2; exit 0 ;;\n"
        "  volume)\n"
        f'    m=$(cat "{marker_count}" 2>/dev/null || echo 0); m=$((m+1)); '
        f'echo "$m" > "{marker_count}"\n'
        f'    if [ "$m" -le {unreadable_markers} ]; then\n'
        '      echo "Cannot connect to the Docker daemon at tcp://dind:2375" >&2; exit 1\n'
        "    fi\n"
        f"    {marker_branch} ;;\n"
        f"{janitor_branches}"
        "esac\n"
        "exit 2",
    )


async def test_background_attestation_waits_for_the_daemon_then_attests(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No deadline: it keeps probing until the daemon answers, then attests it.

    Nothing is attested while the daemon is silent, so container steps stay
    refused until the marker has actually been checked.
    """
    docker_bin = _late_sandbox(tmp_path, marker=_TOKEN, silent_probes=3)

    with caplog.at_level(logging.INFO, logger="apps.worker.run"):
        await attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )

    calls = _calls(tmp_path)
    assert [call.split()[0] for call in calls] == ["version"] * 4 + ["volume"]
    assert SANDBOX_ATTESTATION.covers("tcp://dind:2375")
    assert "Sandbox daemon attested; container steps are enabled" in [
        record.getMessage() for record in caplog.records
    ]
    # The reason it was refused until now is history once it is attested.
    assert SANDBOX_ATTESTATION.last_error == ""


def _probe_failures(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int]]:
    return [
        (record.__dict__["error"], record.__dict__["attempts"])
        for record in caplog.records
        if record.__dict__.get("action") == "sandbox_attestation_probe_failed"
    ]


@pytest.mark.parametrize(
    ("log_interval", "logged"),
    [
        # A new reason is logged at once, an unchanged one only once the
        # interval has passed...
        (300.0, [("lookup dind: no such host", 1), ("connection refused", 3)]),
        # ...so with no interval every failure is.
        (
            0.0,
            [
                ("lookup dind: no such host", 1),
                ("lookup dind: no such host", 2),
                ("connection refused", 3),
                ("connection refused", 4),
            ],
        ),
    ],
)
async def test_background_attestation_logs_why_the_sandbox_is_not_attested(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    log_interval: float,
    logged: list[tuple[str, int]],
) -> None:
    """A sandbox that stays down must say why, without one line per probe.

    Every container step is refused meanwhile, so the log is where an
    operator finds the endpoint typo or the DNS failure behind it.
    """
    docker_bin = _late_sandbox(
        tmp_path,
        marker=_TOKEN,
        probe_errors=["lookup dind: no such host"] * 2 + ["connection refused"] * 2,
    )

    with caplog.at_level(logging.WARNING, logger="apps.worker.run"):
        await attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
            failure_log_interval_seconds=log_interval,
        )

    assert _probe_failures(caplog) == logged
    assert all(
        record.__dict__["docker_host"] == "tcp://dind:2375"
        for record in caplog.records
        if record.__dict__.get("action") == "sandbox_attestation_probe_failed"
    )
    assert SANDBOX_ATTESTATION.covers("tcp://dind:2375")


async def test_background_attestation_keeps_the_last_failure_for_refused_steps(
    tmp_path: Path,
) -> None:
    """The refusal a container step gets can quote why, not only that."""
    docker_bin = _fake_docker(
        tmp_path, 'echo "lookup sandbox-typo on 127.0.0.11:53: no such host" >&2; exit 1'
    )

    task = asyncio.create_task(
        attest_sandbox_when_reachable(
            docker_host="tcp://sandbox-typo:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )
    )
    try:
        await _until(lambda: "no such host" in SANDBOX_ATTESTATION.last_error, "a recorded failure")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert SANDBOX_ATTESTATION.endpoint == ""


async def test_background_attestation_keeps_probing_while_the_marker_is_unreadable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A daemon that stops answering between probe and marker check is not refused.

    Stopping the worker would be the verdict for a daemon proven not to be
    the sandbox; this one is merely unreachable again, so the task logs it
    and goes back to probing until the marker can be read.
    """
    docker_bin = _late_sandbox(tmp_path, marker=_TOKEN, unreadable_markers=2)

    with caplog.at_level(logging.WARNING, logger="apps.worker.run"):
        await attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )

    assert [call.split()[0] for call in _calls(tmp_path)] == ["version", "volume"] * 3
    assert SANDBOX_ATTESTATION.covers("tcp://dind:2375")
    ((error, attempts),) = _probe_failures(caplog)
    assert attempts == 1
    assert error.startswith("could not read the sandbox marker")
    assert "Cannot connect to the Docker daemon" in error
    # Nothing about this was an egress operation, so nothing says it was.
    assert "egress" not in error


@pytest.mark.parametrize(
    ("marker", "message"),
    [(None, "no sandbox marker"), ("another-stacks-token", "token mismatch")],
)
async def test_background_attestation_failure_is_the_startup_refusal(
    tmp_path: Path, marker: str | None, message: str
) -> None:
    """A late daemon that is not the sandbox stops the worker, like one on time.

    SandboxAttestationError is a SandboxStartupError, so main() exits non-zero
    for it; nothing is recorded as attested.
    """
    docker_bin = _late_sandbox(tmp_path, marker=marker, silent_probes=1)

    with pytest.raises(SandboxAttestationError, match=message) as refused:
        await attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )

    assert isinstance(refused.value, SandboxStartupError)
    assert "answered after a degraded start" in str(refused.value)
    assert SANDBOX_ATTESTATION.endpoint == ""


async def test_background_attestation_refuses_unusable_configuration(tmp_path: Path) -> None:
    docker_bin = _fake_sandbox(tmp_path, marker=_TOKEN)

    with pytest.raises(SandboxStartupError, match="HEGEMONY_CONTAINER_SANDBOX_TOKEN is empty"):
        await attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375", token="", docker_bin=docker_bin
        )
    assert _calls(tmp_path) == []


def _process_is_running(pid: int) -> bool:
    """Whether ``pid`` is alive and not a zombie awaiting its reaper."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False
    return state != "Z"


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
async def test_cancelling_the_background_attestation_kills_its_probe(tmp_path: Path) -> None:
    """Shutdown mid-probe must not leave a docker CLI behind."""
    pid_file = tmp_path / "probe.pid"
    docker_bin = _fake_docker(tmp_path, f'echo $$ > "{pid_file}"\nexec sleep 30')

    task = asyncio.create_task(
        attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375", token=_TOKEN, docker_bin=docker_bin
        )
    )
    deadline = time.monotonic() + 5
    while not (pid_file.exists() and pid_file.read_text().strip()):
        assert time.monotonic() < deadline, "the probe never started"
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    deadline = time.monotonic() + 2
    while _process_is_running(pid):
        assert time.monotonic() < deadline, "the probe outlived its cancelled task"
        await asyncio.sleep(0.01)


async def test_shutdown_as_a_probe_answers_still_stops_the_background_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation that lands just as the docker CLI answers is not lost.

    Shutdown can come at any moment of a probe, including the one between
    the CLI answering and the probe reading its answer. Lost there, the
    attestation would go on probing, and the worker's shutdown, which waits
    for it, would never finish.
    """
    docker_bin = _fake_sandbox(tmp_path, marker=None, answers=False)
    real_communicate = asyncio.subprocess.Process.communicate
    attestation: asyncio.Task | None = None
    shutdown: list[bool] = []

    async def communicate(self, *args, **kwargs):
        answer = await real_communicate(self, *args, **kwargs)
        if not shutdown:
            assert attestation is not None
            shutdown.append(attestation.cancel())
        return answer

    monkeypatch.setattr(asyncio.subprocess.Process, "communicate", communicate)
    attestation = asyncio.create_task(
        attest_sandbox_when_reachable(
            docker_host="tcp://dind:2375",
            token=_TOKEN,
            docker_bin=docker_bin,
            poll_interval_seconds=0.01,
        )
    )

    await asyncio.wait({attestation}, timeout=5)
    lost = not attestation.done()
    while not attestation.done():
        # Stop it anyway, so a lost cancellation fails this test, not the next.
        attestation.cancel()
        await asyncio.wait({attestation}, timeout=0.1)
    assert shutdown == [True]
    assert not lost, "the cancellation was lost and the attestation kept probing"
    assert attestation.cancelled()
    assert len(_calls(tmp_path)) == 1


# ── Where the gate sits in worker startup ────────────────────────────────────


async def test_worker_refuses_to_start_before_connecting_to_temporal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No client, no janitor, no poller: the refusal comes first."""
    import apps.worker.run as worker_run

    connect = AsyncMock(side_effect=AssertionError("Temporal must not be contacted"))
    monkeypatch.setattr(worker_run.Client, "connect", connect)
    monkeypatch.setattr(worker_run.settings, "container_docker_host", "")

    with pytest.raises(SandboxStartupError, match="HEGEMONY_CONTAINER_DOCKER_HOST"):
        await worker_run.run_worker()

    connect.assert_not_awaited()


async def test_worker_starts_degraded_when_the_sandbox_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unreachable sandbox must not stop the worker reaching Temporal."""
    import apps.worker.run as worker_run

    class _ReachedTemporal(Exception):
        pass

    connect = AsyncMock(side_effect=_ReachedTemporal)
    monkeypatch.setattr(worker_run.Client, "connect", connect)
    monkeypatch.setattr(worker_run.settings, "container_docker_host", "tcp://dind:2375")
    monkeypatch.setattr(worker_run.settings, "container_sandbox_token", _TOKEN)
    monkeypatch.setattr(worker_run.settings, "container_docker_wait_seconds", 1)
    monkeypatch.setattr(
        worker_run.settings, "docker_bin", _fake_sandbox(tmp_path, marker=None, answers=False)
    )

    with pytest.raises(_ReachedTemporal):
        await worker_run.run_worker()

    connect.assert_awaited_once()
    # It was probed and never answered, so there was nothing to attest.
    calls = _calls(tmp_path)
    assert calls and all(call.startswith("version") for call in calls), calls


def test_refusal_exits_non_zero_with_one_clear_log_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import apps.worker.run as worker_run

    async def refuse() -> None:
        raise SandboxStartupError("HEGEMONY_CONTAINER_DOCKER_HOST is empty")

    monkeypatch.setattr(worker_run, "run_worker", refuse)

    with caplog.at_level(logging.ERROR, logger=worker_run.logger.name):
        with pytest.raises(SystemExit) as exited:
            worker_run.main()

    assert exited.value.code == 1
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.CRITICAL, "Worker refused to start: HEGEMONY_CONTAINER_DOCKER_HOST is empty")
    ]
    # A configuration refusal is not a crash: no traceback to wade through.
    assert caplog.records[0].exc_info is None


# ── The background attestation inside a running worker ───────────────────────


class _FakeTemporalWorker:
    """Stands in for temporalio's Worker: runs until cancelled, like the real one."""

    instances: list[_FakeTemporalWorker] = []

    def __init__(self, client: object, **kwargs: object) -> None:
        self.started = asyncio.Event()
        self.shut_down = False
        _FakeTemporalWorker.instances.append(self)

    async def run(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Worker.run() drains gracefully on cancellation, then re-raises.
            self.shut_down = True
            raise


@pytest.fixture
def worker_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """run_worker() with Temporal, the API, and the janitors faked out.

    The sandbox side stays real: the settings point at a fake docker CLI that
    each test shapes, and the attestation code under test runs unchanged.
    ``use_real_docker_janitors()`` puts the two janitors that act on the
    sandbox daemon back, for tests about what they may touch.
    """
    import apps.worker.container_cleanup as container_cleanup
    import apps.worker.egress_enforcement as egress_enforcement
    import apps.worker.run as worker_run

    _FakeTemporalWorker.instances = []
    client = SimpleNamespace(close=AsyncMock())
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(worker_run.Client, "connect", connect)
    monkeypatch.setattr(worker_run, "Worker", _FakeTemporalWorker)
    monkeypatch.setattr(
        worker_run, "get_tracker", lambda: SimpleNamespace(register_on_reconnect=lambda hook: None)
    )
    monkeypatch.setattr(worker_run.env_reporter, "report_env_keys", AsyncMock())
    monkeypatch.setattr(worker_run.env_reporter, "run_periodic_reregister", AsyncMock())
    monkeypatch.setattr(worker_run.env_reporter, "deregister", AsyncMock())
    monkeypatch.setattr(worker_run, "_close_http_client", AsyncMock())
    real_docker_janitors = (
        container_cleanup.cleanup_orphaned_containers,
        egress_enforcement.cleanup_orphaned_egress_networks,
    )
    for janitor in ("cleanup_stale_workspaces", "cleanup_stale_shared_workspaces"):
        monkeypatch.setattr(container_cleanup, janitor, AsyncMock())
    docker_janitors = SimpleNamespace(containers=AsyncMock(), networks=AsyncMock())
    monkeypatch.setattr(
        container_cleanup, "cleanup_orphaned_containers", docker_janitors.containers
    )
    monkeypatch.setattr(
        egress_enforcement, "cleanup_orphaned_egress_networks", docker_janitors.networks
    )

    monkeypatch.setattr(worker_run.settings, "worker_id", "worker-under-test")
    monkeypatch.setattr(worker_run.settings, "shared_workspaces_enabled", False)
    monkeypatch.setattr(worker_run.settings, "container_docker_host", "tcp://dind:2375")
    monkeypatch.setattr(worker_run.settings, "container_sandbox_token", _TOKEN)
    # Wait disabled: startup probes the daemon once and does not block on it.
    monkeypatch.setattr(worker_run.settings, "container_docker_wait_seconds", 0)

    def use_docker(docker_bin: str) -> None:
        monkeypatch.setattr(worker_run.settings, "docker_bin", docker_bin)

    def use_real_docker_janitors() -> None:
        containers, networks = real_docker_janitors
        monkeypatch.setattr(container_cleanup, "cleanup_orphaned_containers", containers)
        monkeypatch.setattr(egress_enforcement, "cleanup_orphaned_egress_networks", networks)
        # They read the endpoint through their own module's get_settings. Pin
        # it to the object patched above, so a settings reset elsewhere in
        # this process cannot point them at an endpoint where they find
        # nothing and the test passes without proving anything.
        monkeypatch.setattr(container_cleanup, "get_settings", lambda: worker_run.settings)
        monkeypatch.setattr(egress_enforcement, "get_settings", lambda: worker_run.settings)

    return SimpleNamespace(
        module=worker_run,
        client=client,
        connect=connect,
        docker_janitors=docker_janitors,
        use_docker=use_docker,
        use_real_docker_janitors=use_real_docker_janitors,
    )


async def _until(condition, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


async def test_disabled_wait_still_attests_the_sandbox_in_the_background(
    worker_harness: SimpleNamespace, tmp_path: Path
) -> None:
    """HEGEMONY_CONTAINER_DOCKER_WAIT_SECONDS=0 means "do not block", not "never attest".

    The sandbox misses the one startup probe, so the workers run at once;
    container steps are enabled only once the background task has checked the
    marker, and the workers keep running.
    """
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=_TOKEN, silent_probes=1))

    run = asyncio.create_task(worker_harness.module.run_worker())
    await _until(lambda: SANDBOX_ATTESTATION.covers("tcp://dind:2375"), "the attestation")

    (worker,) = _FakeTemporalWorker.instances
    assert worker.started.is_set() and not worker.shut_down
    assert not run.done()
    assert any(call.startswith("volume inspect") for call in _calls(tmp_path))

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert worker.shut_down


async def test_disabled_wait_refuses_a_daemon_that_is_not_the_sandbox_before_temporal(
    worker_harness: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the wait disabled, a daemon that answers is still attested at startup.

    The mispointed endpoint (here the host socket this container mounts) is
    refused before Temporal is contacted and before any janitor runs, the
    same as with a wait. Found only in the background, it would cost a
    Temporal connection, a sweep of whatever daemon answers, and a start
    that stops again on every restart.
    """
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=None))
    monkeypatch.setattr(
        worker_harness.module.settings, "container_docker_host", "unix:///var/run/docker.sock"
    )

    with pytest.raises(SandboxStartupError, match="refuses to start") as refused:
        await asyncio.wait_for(worker_harness.module.run_worker(), timeout=10)

    assert not isinstance(refused.value, SandboxAttestationError)
    worker_harness.connect.assert_not_awaited()
    worker_harness.docker_janitors.containers.assert_not_awaited()
    worker_harness.docker_janitors.networks.assert_not_awaited()
    assert _FakeTemporalWorker.instances == []
    assert [call.split()[0] for call in _calls(tmp_path)] == ["version", "volume"]


async def test_the_docker_janitors_never_sweep_a_daemon_that_fails_attestation(
    worker_harness: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A degraded start sweeps nothing until the marker has passed.

    The daemon misses the startup probe, then answers without the marker:
    the host daemon behind a mispointed endpoint looks exactly like this, and
    it holds a long-exited flow container and an idle policy network that
    the real janitors would remove. They must never be asked to.
    """
    monkeypatch.setattr(
        worker_harness.module.settings, "container_docker_host", "unix:///var/run/docker.sock"
    )
    worker_harness.use_real_docker_janitors()
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=None, silent_probes=1, orphans=True))

    with pytest.raises(SandboxAttestationError, match="no sandbox marker"):
        await asyncio.wait_for(worker_harness.module.run_worker(), timeout=10)

    assert [call.split()[0] for call in _calls(tmp_path)] == ["version", "version", "volume"]


async def test_a_degraded_start_sweeps_once_the_marker_passes_before_enabling_steps(
    worker_harness: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferred sweep runs between the marker check and enabling container steps.

    After the marker: only the sandbox may be swept. Before enabling steps:
    the egress sweep's chain reap is meant for a daemon no step of this
    worker is using yet.
    """
    import apps.worker.container_cleanup as container_cleanup

    worker_harness.use_real_docker_janitors()
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=_TOKEN, silent_probes=1, orphans=True))
    real_sweep = container_cleanup.cleanup_orphaned_containers
    enabled_when_swept: list[bool] = []

    async def sweep() -> None:
        enabled_when_swept.append(SANDBOX_ATTESTATION.covers("tcp://dind:2375"))
        await real_sweep()

    monkeypatch.setattr(container_cleanup, "cleanup_orphaned_containers", sweep)

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        await _until(lambda: SANDBOX_ATTESTATION.covers("tcp://dind:2375"), "the attestation")
    finally:
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    assert enabled_when_swept == [False]
    calls = _calls(tmp_path)
    marker_check = calls.index(
        next(call for call in calls if call.startswith(f"volume inspect {SANDBOX_MARKER_VOLUME}"))
    )
    swept = calls[marker_check + 1 :]
    assert calls[:marker_check] == ["version --format {{.Server.Version}}"] * 2
    assert f"rm {_ORPHAN}" in swept
    assert f"network rm {_ORPHAN_NETWORK}" in swept


@pytest.mark.parametrize(
    ("marker", "message"),
    [(None, "no sandbox marker"), ("another-stacks-token", "token mismatch")],
)
async def test_a_late_daemon_that_fails_attestation_stops_the_running_worker(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker: str | None,
    message: str,
) -> None:
    """The workers shut down gracefully and the refusal reaches main()."""
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=marker, silent_probes=1))
    real = worker_harness.module.attest_sandbox_when_reachable
    monkeypatch.setattr(
        worker_harness.module,
        "attest_sandbox_when_reachable",
        lambda **kwargs: real(poll_interval_seconds=0.01, **kwargs),
    )

    with pytest.raises(SandboxAttestationError, match=message):
        await asyncio.wait_for(worker_harness.module.run_worker(), timeout=10)

    (worker,) = _FakeTemporalWorker.instances
    assert worker.started.is_set()
    assert worker.shut_down, "the Temporal worker was not shut down"
    worker_harness.client.close.assert_awaited_once()
    assert SANDBOX_ATTESTATION.endpoint == ""


async def test_shutdown_cancels_the_background_attestation(
    worker_harness: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daemon that never answers leaves nothing probing after the worker stops."""
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=None, answers=False))
    tasks: list[asyncio.Task] = []
    real = worker_harness.module.attest_sandbox_when_reachable

    async def recorded(**kwargs) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.append(task)
        await real(**kwargs)

    monkeypatch.setattr(worker_harness.module, "attest_sandbox_when_reachable", recorded)

    run = asyncio.create_task(worker_harness.module.run_worker())
    # The first probe is startup's own; wait for the background task's, so
    # the cancellation lands on a running attestation rather than on startup.
    await _until(lambda: bool(tasks) and len(_calls(tmp_path)) >= 2, "a background probe")
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    (attestation,) = tasks
    assert attestation.cancelled()
    assert SANDBOX_ATTESTATION.endpoint == ""
    # Nothing was attested, so nothing was swept.
    worker_harness.docker_janitors.containers.assert_not_awaited()
    worker_harness.docker_janitors.networks.assert_not_awaited()


async def test_no_background_attestation_after_an_attested_start(
    worker_harness: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=_TOKEN))
    monkeypatch.setattr(worker_harness.module.settings, "container_docker_wait_seconds", 5)
    background = AsyncMock(side_effect=AssertionError("startup already attested"))
    monkeypatch.setattr(worker_harness.module, "attest_sandbox_when_reachable", background)

    run = asyncio.create_task(worker_harness.module.run_worker())
    await _until(lambda: bool(_FakeTemporalWorker.instances), "the Temporal worker")
    await _until(_FakeTemporalWorker.instances[0].started.is_set, "the Temporal worker to run")
    assert SANDBOX_ATTESTATION.covers("tcp://dind:2375")
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    background.assert_not_called()
    # Startup attested the daemon, so startup swept it, once.
    worker_harness.docker_janitors.containers.assert_awaited_once()
    worker_harness.docker_janitors.networks.assert_awaited_once()


def test_late_attestation_failure_exits_non_zero_with_one_clear_log_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import apps.worker.run as worker_run

    async def stop() -> None:
        raise SandboxAttestationError("the container daemon at tcp://dind:2375 is not it")

    monkeypatch.setattr(worker_run, "run_worker", stop)

    with caplog.at_level(logging.ERROR, logger=worker_run.logger.name):
        with pytest.raises(SystemExit) as exited:
            worker_run.main()

    assert exited.value.code == 1
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.CRITICAL, "Worker stopped: the container daemon at tcp://dind:2375 is not it")
    ]
    assert caplog.records[0].exc_info is None


# ── What the heartbeat advertises ───────────────────────────────────────────


@pytest.fixture
def heartbeats(worker_harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> list:
    """Run the host queue's heartbeat and record every one the worker sends.

    Each entry is the capabilities sent and whether the sandbox was attested
    at that moment, so a test can tell ``containers`` sent early from sent at
    the right time. The first is always the empty one startup sends before
    the sandbox wait. The interval is an hour: within a test only that one,
    the loop's first heartbeat and one the attestation wakes can be sent, so
    one that does arrive later was woken, not scheduled.
    """
    sent: list[tuple[list[str], bool]] = []

    async def record(worker_id: str, host_queue: str, capabilities: list[str]) -> None:
        sent.append((list(capabilities), SANDBOX_ATTESTATION.covers("tcp://dind:2375")))

    monkeypatch.setattr(worker_harness.module, "post_worker_heartbeat", record)
    monkeypatch.setattr(worker_harness.module.settings, "shared_workspaces_enabled", True)
    monkeypatch.setattr(worker_harness.module.settings, "worker_heartbeat_interval_seconds", 3600)
    return sent


def _poll_background_attestation_fast(
    worker_harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = worker_harness.module.attest_sandbox_when_reachable
    monkeypatch.setattr(
        worker_harness.module,
        "attest_sandbox_when_reachable",
        lambda **kwargs: real(poll_interval_seconds=0.01, **kwargs),
    )


async def _stop(run: asyncio.Task) -> None:
    """Cancel the worker and see it stop, failing rather than hanging when it does not."""
    run.cancel()
    await asyncio.wait({run}, timeout=10)
    assert run.done(), "the worker did not stop: something it waits on ignored the cancellation"
    with pytest.raises(asyncio.CancelledError):
        run.result()


async def test_a_restart_withdraws_containers_before_the_sandbox_wait(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heartbeats: list,
) -> None:
    """The previous process's ``containers`` is gone before the sandbox is probed.

    A worker keeps its id across restarts, and the API keeps the last list it
    was sent. The heartbeat loop starts only after the bounded wait, so
    without an empty heartbeat first, assignment could pin runs to this
    worker for as long as its sandbox takes to answer.
    """
    probes_made: list[int] = []
    record = worker_harness.module.post_worker_heartbeat

    async def post(*args) -> None:
        probes_made.append(len(_calls(tmp_path)))
        await record(*args)

    monkeypatch.setattr(worker_harness.module, "post_worker_heartbeat", post)
    monkeypatch.setattr(worker_harness.module.settings, "container_docker_wait_seconds", 3600)
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=None, answers=False))

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        await _until(lambda: bool(_calls(tmp_path)), "the sandbox wait")
        assert heartbeats == [([], False)]
        assert probes_made == [0]
        assert not worker_harness.connect.called
    finally:
        await _stop(run)


async def test_an_attested_start_advertises_containers_from_the_first_scheduled_heartbeat(
    worker_harness: SimpleNamespace, tmp_path: Path, heartbeats: list
) -> None:
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=_TOKEN))

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        await _until(lambda: len(heartbeats) >= 2, "the first scheduled heartbeat")
    finally:
        await _stop(run)

    assert heartbeats == [([], False), (["containers"], True)]


async def test_a_degraded_start_advertises_containers_as_soon_as_it_is_attested(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heartbeats: list,
) -> None:
    """Nothing until the sandbox passes, then at once rather than an interval later.

    Before it passes, shared-worker assignment must not pin a run here: every
    container step it would bring is refused. The heartbeat still goes out
    with no capabilities, which keeps the worker online and clears whatever
    a previous process under the same worker id advertised.
    """
    _poll_background_attestation_fast(worker_harness, monkeypatch)
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=_TOKEN, silent_probes=3))

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        await _until(lambda: len(heartbeats) >= 3, "the heartbeat the attestation wakes")
    finally:
        await _stop(run)

    assert heartbeats == [([], False), ([], False), (["containers"], True)]


async def test_an_attestation_that_ends_while_a_heartbeat_is_sent_is_not_missed(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heartbeats: list,
) -> None:
    """The wake that lands mid-heartbeat still gets ``containers`` out at once.

    The loop's first heartbeat read its capabilities before the attestation
    ended, so it carries none; only the wake stands between the attested
    sandbox and an hour's wait for the next one.
    """
    attestations: list[asyncio.Task] = []
    real_attest = worker_harness.module.attest_sandbox_when_reachable

    async def attest(**kwargs) -> None:
        task = asyncio.current_task()
        assert task is not None
        attestations.append(task)
        await real_attest(poll_interval_seconds=0.01, **kwargs)

    record = worker_harness.module.post_worker_heartbeat

    async def post_slowly(*args) -> None:
        await record(*args)
        if len(heartbeats) == 2:
            # Still sending the loop's first heartbeat when the attestation
            # ends and its done callback has run.
            await _until(lambda: bool(attestations) and attestations[0].done(), "attestation")
            await asyncio.sleep(0)

    monkeypatch.setattr(worker_harness.module, "attest_sandbox_when_reachable", attest)
    monkeypatch.setattr(worker_harness.module, "post_worker_heartbeat", post_slowly)
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=_TOKEN, silent_probes=3))

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        await _until(lambda: len(heartbeats) >= 3, "the heartbeat the attestation wakes")
    finally:
        await _stop(run)

    assert heartbeats == [([], False), ([], False), (["containers"], True)]


async def test_a_sandbox_that_never_answers_is_never_advertised(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heartbeats: list,
) -> None:
    """Only empty heartbeats, and shutdown still stops the heartbeat.

    Shutdown cancels the attestation first, which wakes the heartbeat right
    before shutdown cancels it too: the wake must not swallow that
    cancellation and leave the loop, and the worker's shutdown, running.
    """
    _poll_background_attestation_fast(worker_harness, monkeypatch)
    worker_harness.use_docker(_fake_sandbox(tmp_path, marker=None, answers=False))

    run = asyncio.create_task(worker_harness.module.run_worker())
    try:
        # Startup's probe, then a few from the background attestation.
        await _until(lambda: bool(heartbeats) and len(_calls(tmp_path)) >= 4, "probes")
    finally:
        await _stop(run)

    assert heartbeats and all(capabilities == [] for capabilities, _ in heartbeats), heartbeats


async def test_a_late_daemon_that_fails_attestation_is_never_advertised(
    worker_harness: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heartbeats: list,
) -> None:
    _poll_background_attestation_fast(worker_harness, monkeypatch)
    worker_harness.use_docker(_late_sandbox(tmp_path, marker=None, silent_probes=1))

    with pytest.raises(SandboxAttestationError, match="no sandbox marker"):
        await asyncio.wait_for(worker_harness.module.run_worker(), timeout=10)

    assert heartbeats and all(capabilities == [] for capabilities, _ in heartbeats), heartbeats


def test_the_heartbeat_advertises_containers_only_for_the_configured_endpoint(
    monkeypatch: pytest.MonkeyPatch, mark_sandbox_attested
) -> None:
    """The same endpoint container_runtime() checks: the setting, stripped."""
    import apps.worker.run as worker_run

    monkeypatch.setattr(worker_run.settings, "container_docker_host", " tcp://dind:2375 ")

    mark_sandbox_attested("tcp://another-dind:2375")
    assert worker_run._advertised_capabilities() == []

    mark_sandbox_attested("tcp://dind:2375")
    assert worker_run._advertised_capabilities() == ["containers"]
