# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the worker startup container janitor."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from apps.worker.container_cleanup import (
    _parse_docker_timestamp,
    cleanup_orphaned_containers,
)


def _docker_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"  # nanosecond precision


ZERO_TS = "0001-01-01T00:00:00Z"


def _settings(docker_host: str, stack_name: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        docker_bin="docker", stack_name=stack_name, container_docker_host=docker_host
    )


@pytest.fixture(autouse=True)
def _sandbox_settings(monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str) -> None:
    """Point the janitor at a sandbox daemon; without one it sweeps nothing."""
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings", lambda: _settings(sandbox_docker_host)
    )


def _fake_docker(ps_lines: list[str], inspect_map: dict[str, str]):
    """Build a subprocess.run fake covering docker ps / inspect / rm."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "ps" in cmd:
            return SimpleNamespace(returncode=0, stdout="\n".join(ps_lines) + "\n", stderr="")
        if "inspect" in cmd:
            name = cmd[-1]
            if name not in inspect_map:
                return SimpleNamespace(returncode=1, stdout="", stderr="No such object")
            return SimpleNamespace(returncode=0, stdout=inspect_map[name] + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run, calls


@pytest.mark.asyncio
async def test_cleanup_matches_run_id_label_and_skips_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The janitor must select containers by the hegemony.run_id label.

    Regression: it filtered on ``hegemony.handler_id=actions.run_container``,
    a handler id renamed to ``container.run`` long ago — so it matched
    nothing and orphaned flow containers were never cleaned up.
    """
    old = datetime.now(UTC) - timedelta(hours=3)
    fake_run, calls = _fake_docker(
        [
            "hegemony-run1aaaa-step1aaa-a1\tExited (0) 3 hours ago",
            "hegemony-run2bbbb-step2bbb-a1\tUp 2 hours",
            "hegemony-run3cccc-step3ccc-a1\tCreated",
        ],
        {
            "hegemony-run1aaaa-step1aaa-a1": f"{_docker_ts(old)}|{_docker_ts(old)}",
            "hegemony-run3cccc-step3ccc-a1": f"{_docker_ts(old)}|{ZERO_TS}",
        },
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)

    await cleanup_orphaned_containers()

    ps_call = calls[0]
    assert "ps" in ps_call
    assert "label=hegemony.run_id" in ps_call

    rm_calls = [c for c in calls if "rm" in c]
    removed = {c[-1] for c in rm_calls}
    # Old exited/created containers are removed; the running one (which may
    # belong to another worker replica) is left alone.
    assert removed == {
        "hegemony-run1aaaa-step1aaa-a1",
        "hegemony-run3cccc-step3ccc-a1",
    }


@pytest.mark.asyncio
async def test_cleanup_spares_recent_containers_of_other_replicas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Young non-running containers survive the janitor.

    Another worker replica sharing the Docker daemon may be mid-flight with
    them: Created during docker-cp provisioning before start, or Exited
    moments ago with artifacts not yet harvested.
    """
    now = datetime.now(UTC)
    old = now - timedelta(hours=3)
    recent = now - timedelta(seconds=30)
    fake_run, calls = _fake_docker(
        [
            "hegemony-old1\tExited (0) 3 hours ago",
            "hegemony-provisioning\tCreated",
            "hegemony-just-exited\tExited (0) 30 seconds ago",
        ],
        {
            "hegemony-old1": f"{_docker_ts(old)}|{_docker_ts(old)}",
            "hegemony-provisioning": f"{_docker_ts(recent)}|{ZERO_TS}",
            "hegemony-just-exited": f"{_docker_ts(old)}|{_docker_ts(recent)}",
        },
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)

    await cleanup_orphaned_containers()

    rm_calls = [c for c in calls if "rm" in c]
    assert {c[-1] for c in rm_calls} == {"hegemony-old1"}


@pytest.mark.asyncio
async def test_cleanup_scoped_to_own_stack(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """With HEGEMONY_STACK_NAME set, other stacks' containers are spared.

    Stacks pointed at one sandbox daemon must only reap their own leftovers.
    Unlabeled legacy containers (created before stack stamping) are still
    cleaned.
    """
    old = datetime.now(UTC) - timedelta(hours=3)
    fake_run, calls = _fake_docker(
        [
            "hegemony-own-stack\tExited (0) 3 hours ago",
            "hegemony-other-stack\tExited (0) 3 hours ago",
            "hegemony-legacy-unlabeled\tExited (0) 3 hours ago",
        ],
        {
            "hegemony-own-stack": f"{_docker_ts(old)}|{_docker_ts(old)}|hegemony-dev",
            "hegemony-other-stack": f"{_docker_ts(old)}|{_docker_ts(old)}|hegemony-demo",
            "hegemony-legacy-unlabeled": f"{_docker_ts(old)}|{_docker_ts(old)}|",
        },
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings",
        lambda: _settings(sandbox_docker_host, stack_name="hegemony-dev"),
    )

    await cleanup_orphaned_containers()

    rm_calls = [c for c in calls if "rm" in c]
    assert {c[-1] for c in rm_calls} == {
        "hegemony-own-stack",
        "hegemony-legacy-unlabeled",
    }


@pytest.mark.asyncio
async def test_cleanup_skips_container_that_vanished_before_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A container removed by its owner between ps and inspect is skipped."""
    fake_run, calls = _fake_docker(
        ["hegemony-gone\tExited (0) 2 hours ago"],
        {},  # inspect returns "No such object"
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)

    await cleanup_orphaned_containers()

    assert not [c for c in calls if "rm" in c]


def _fake_docker_capture_env(ps_lines: list[str], inspect_map: dict[str, str]):
    """subprocess.run fake that records the env= passed to every docker call."""
    records: list[tuple[list[str], dict | None]] = []

    def fake_run(cmd, **kwargs):
        records.append((list(cmd), kwargs.get("env")))
        if "ps" in cmd:
            return SimpleNamespace(returncode=0, stdout="\n".join(ps_lines) + "\n", stderr="")
        if "inspect" in cmd:
            name = cmd[-1]
            if name not in inspect_map:
                return SimpleNamespace(returncode=1, stdout="", stderr="No such object")
            return SimpleNamespace(returncode=0, stdout=inspect_map[name] + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run, records


@pytest.mark.asyncio
async def test_cleanup_targets_container_docker_host_daemon(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """With container_docker_host set, every docker call gets DOCKER_HOST.

    The janitor must sweep the same daemon the handler creates containers on,
    so ps / inspect / rm all carry the sandbox daemon's DOCKER_HOST.
    """
    old = datetime.now(UTC) - timedelta(hours=3)
    fake_run, records = _fake_docker_capture_env(
        ["hegemony-old1\tExited (0) 3 hours ago"],
        {"hegemony-old1": f"{_docker_ts(old)}|{_docker_ts(old)}|"},
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings", lambda: _settings(sandbox_docker_host)
    )

    await cleanup_orphaned_containers()

    verbs = {"ps", "inspect", "rm"}
    seen = set()
    for cmd, env in records:
        verb = next((v for v in verbs if v in cmd), None)
        assert verb is not None, cmd
        seen.add(verb)
        assert env is not None, f"{verb} got no env override"
        assert env["DOCKER_HOST"] == sandbox_docker_host
        assert "PATH" in env  # inherited, not replaced
    assert seen == verbs  # ps, inspect, and rm all ran and were checked


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", "   "])
async def test_cleanup_never_sweeps_without_a_sandbox_endpoint(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, empty: str
) -> None:
    """Empty container_docker_host => no docker call at all.

    Inheriting the environment would reach the host daemon through the socket
    the worker mounts for its own identity, and remove containers that flow
    steps never ran there.
    """
    # Recorded rather than raised: the janitor swallows its own exceptions,
    # so a raising fake would pass even if docker had been invoked.
    fake_run, records = _fake_docker_capture_env(["hegemony-old1\tExited (0) 3 hours ago"], {})
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    monkeypatch.setattr("apps.worker.container_cleanup.get_settings", lambda: _settings(empty))

    with caplog.at_level("WARNING", logger="apps.worker.container_cleanup"):
        await cleanup_orphaned_containers()

    assert records == []
    assert "HEGEMONY_CONTAINER_DOCKER_HOST is empty" in caplog.text


def test_parse_docker_timestamp() -> None:
    parsed = _parse_docker_timestamp("2026-07-19T10:00:00.123456789Z")
    assert parsed == datetime(2026, 7, 19, 10, 0, 0, 123456, tzinfo=UTC)
    assert _parse_docker_timestamp("2026-07-19T10:00:00Z") == datetime(
        2026, 7, 19, 10, 0, 0, tzinfo=UTC
    )
    # Docker's zero value (never finished) and junk both parse to None
    assert _parse_docker_timestamp("0001-01-01T00:00:00Z") is None
    assert _parse_docker_timestamp("") is None
    assert _parse_docker_timestamp("not-a-time") is None


# ── Shared run workspaces ─────────────────────────────────────────────────────
# A run waiting at an approval touches nothing in its shared workspace, yet a
# later step (tf.apply reading tf.plan's saved plan) still needs it. Age only
# makes a directory a candidate; the run's status decides.

_DAY = 86400


def _shared_workspace(root, name: str, *, age_seconds: int):
    import os
    import time

    path = root / name
    (path / "tf" / "plan").mkdir(parents=True)
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def _use_shared_root(monkeypatch: pytest.MonkeyPatch, root) -> None:
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings",
        lambda: SimpleNamespace(shared_workspaces_enabled=True, shared_workspace_root=str(root)),
    )


def _fake_run_statuses(monkeypatch: pytest.MonkeyPatch, statuses: dict[str, object]) -> list[str]:
    import httpx

    asked: list[str] = []

    async def fetch_internal_run(run_id: str) -> dict[str, object]:
        asked.append(run_id)
        outcome = statuses[run_id]
        if isinstance(outcome, int):
            request = httpx.Request("GET", f"http://api/internal/runs/{run_id}")
            raise httpx.HTTPStatusError(
                "status", request=request, response=httpx.Response(outcome, request=request)
            )
        if isinstance(outcome, Exception):
            raise outcome
        return {"id": run_id, "status": outcome}

    monkeypatch.setattr("apps.worker.api_utils.fetch_internal_run", fetch_internal_run)
    return asked


@pytest.mark.asyncio
async def test_stale_shared_workspace_of_a_waiting_run_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from uuid import uuid4

    from apps.worker.container_cleanup import cleanup_stale_shared_workspaces

    waiting, ended, deleted, young = (str(uuid4()) for _ in range(4))
    for run_id in (waiting, ended, deleted):
        _shared_workspace(tmp_path, run_id, age_seconds=3 * _DAY)
    _shared_workspace(tmp_path, young, age_seconds=60)
    _shared_workspace(tmp_path, "not-a-run", age_seconds=3 * _DAY)
    _use_shared_root(monkeypatch, tmp_path)
    asked = _fake_run_statuses(
        monkeypatch, {waiting: "WAITING_APPROVAL", ended: "SUCCESS", deleted: 404}
    )

    await cleanup_stale_shared_workspaces()

    assert (tmp_path / waiting / "tf" / "plan").is_dir()
    assert (tmp_path / young).is_dir()
    assert not (tmp_path / ended).exists()
    assert not (tmp_path / deleted).exists()
    assert not (tmp_path / "not-a-run").exists()
    assert young not in asked, "a young directory needs no lookup"


@pytest.mark.asyncio
async def test_stale_shared_workspaces_are_kept_while_the_api_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import httpx

    from apps.worker.container_cleanup import cleanup_stale_shared_workspaces

    first, second = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    for run_id in (first, second):
        _shared_workspace(tmp_path, run_id, age_seconds=3 * _DAY)
    _use_shared_root(monkeypatch, tmp_path)
    asked = _fake_run_statuses(
        monkeypatch, {first: httpx.ConnectError("refused"), second: httpx.ConnectError("refused")}
    )

    await cleanup_stale_shared_workspaces()

    assert (tmp_path / first).is_dir()
    assert (tmp_path / second).is_dir()
    assert len(asked) == 1, "one failed lookup stands for the rest"


# ── periodic sweep of containers whose run ended ────────────────────────────

_ENDED_LONG_AGO = "11111111-0000-4000-8000-000000000001"
_ENDED_JUST_NOW = "11111111-0000-4000-8000-000000000002"
_STILL_RUNNING = "11111111-0000-4000-8000-000000000003"
_UNKNOWN_RUN = "11111111-0000-4000-8000-000000000004"
_OTHER_STACK_RUN = "11111111-0000-4000-8000-000000000005"


def _fake_sweep_docker(ps_lines: list[str], stop_timeouts: dict[str, str]):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        argv = list(cmd)
        calls.append(argv)
        if argv[1] == "ps":
            return SimpleNamespace(returncode=0, stdout="\n".join(ps_lines) + "\n", stderr="")
        if argv[1] == "inspect":
            return SimpleNamespace(
                returncode=0, stdout=stop_timeouts.get(argv[-1], "") + "\n", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run, calls


def _fake_ended_runs(monkeypatch: pytest.MonkeyPatch, now: datetime) -> list[str]:
    import httpx

    asked: list[str] = []
    runs = {
        _ENDED_LONG_AGO: {
            "status": "CANCELLED",
            "finished_at": (now - timedelta(minutes=10)).isoformat(),
        },
        _ENDED_JUST_NOW: {
            "status": "FAILED",
            "finished_at": (now - timedelta(minutes=1)).isoformat(),
        },
        _STILL_RUNNING: {"status": "RUNNING", "finished_at": None},
    }

    async def fetch_internal_run(run_id: str) -> dict[str, object]:
        asked.append(run_id)
        if run_id not in runs:
            request = httpx.Request("GET", f"http://api/internal/runs/{run_id}")
            raise httpx.HTTPStatusError(
                "status", request=request, response=httpx.Response(404, request=request)
            )
        return {"id": run_id, **runs[run_id]}

    monkeypatch.setattr("apps.worker.api_utils.fetch_internal_run", fetch_internal_run)
    return asked


@pytest.mark.asyncio
async def test_sweep_stops_and_removes_containers_of_runs_that_ended_a_while_ago(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """A dead worker's tf.apply keeps running on the sandbox: stop it, gently, then remove it."""
    from apps.worker.container_cleanup import SWEEP_MAX_STOP_SECONDS, sweep_containers_of_ended_runs

    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings",
        lambda: _settings(sandbox_docker_host, stack_name="prod"),
    )
    fake_run, calls = _fake_sweep_docker(
        [
            f"apply\trunning\t{_ENDED_LONG_AGO}\tprod",
            f"plain\trunning\t{_ENDED_LONG_AGO}\t",
            f"slow\trunning\t{_ENDED_LONG_AGO}\tprod",
            f"exited\texited\t{_ENDED_LONG_AGO}\tprod",
            f"young\trunning\t{_ENDED_JUST_NOW}\tprod",
            f"live\trunning\t{_STILL_RUNNING}\tprod",
            f"unknown\trunning\t{_UNKNOWN_RUN}\tprod",
            f"foreign\trunning\t{_OTHER_STACK_RUN}\tstaging",
            "garbage\trunning\tnot-a-run-id\tprod",
        ],
        {"apply": "120", "plain": "<nil>", "slow": "3600"},
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    asked = _fake_ended_runs(monkeypatch, now)

    removed = await sweep_containers_of_ended_runs(now=now)

    assert removed == 4
    stops = {argv[-1]: argv[-2] for argv in calls if argv[1] == "stop"}
    # The container's own stop timeout (a tf step's grace), capped; Docker's 10 s without one.
    assert stops == {"apply": "120", "plain": "10", "slow": str(SWEEP_MAX_STOP_SECONDS)}
    removals = [argv[-1] for argv in calls if argv[1] == "rm"]
    assert sorted(removals) == ["apply", "exited", "plain", "slow"]
    for name in ("apply", "plain", "slow"):
        stop = calls.index(next(argv for argv in calls if argv[1] == "stop" and argv[-1] == name))
        assert stop < calls.index(["docker", "rm", "-f", name])
    # Another stack's run is not even asked about.
    assert _OTHER_STACK_RUN not in asked
    assert sorted(set(asked)) == sorted(
        {_ENDED_LONG_AGO, _ENDED_JUST_NOW, _STILL_RUNNING, _UNKNOWN_RUN}
    )


@pytest.mark.asyncio
async def test_sweep_needs_a_sandbox_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.worker.container_cleanup import sweep_containers_of_ended_runs

    monkeypatch.setattr("apps.worker.container_cleanup.get_settings", lambda: _settings(""))
    fake_run, calls = _fake_sweep_docker([], {})
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)

    assert await sweep_containers_of_ended_runs() == 0
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("attested", "sweeps"), [(True, 2), (False, 0)])
async def test_sweep_loop_runs_only_against_an_attested_sandbox(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str, attested: bool, sweeps: int
) -> None:
    import asyncio

    from apps.worker import run as worker_run

    monkeypatch.setattr(worker_run.settings, "container_sweep_interval_seconds", 1)
    monkeypatch.setattr(worker_run.settings, "container_docker_host", sandbox_docker_host)
    monkeypatch.setattr(worker_run.SANDBOX_ATTESTATION, "covers", lambda host: attested)
    swept: list[int] = []

    async def sweep() -> int:
        swept.append(1)
        return 0

    monkeypatch.setattr("apps.worker.container_cleanup.sweep_containers_of_ended_runs", sweep)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(worker_run.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await worker_run._run_container_sweep_loop()

    assert slept[:2] == [1, 1]
    assert len(swept) == sweeps


@pytest.mark.asyncio
async def test_sweep_loop_is_off_at_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.worker import run as worker_run

    monkeypatch.setattr(worker_run.settings, "container_sweep_interval_seconds", 0)
    await worker_run._run_container_sweep_loop()


@pytest.mark.asyncio
async def test_sweep_never_force_removes_a_container_it_could_not_stop(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """`rm -f` kills; without a graceful stop first, the next sweep tries again."""
    from apps.worker.container_cleanup import sweep_containers_of_ended_runs

    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings", lambda: _settings(sandbox_docker_host)
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        argv = list(cmd)
        calls.append(argv)
        if argv[1] == "ps":
            lines = [f"{name}\trunning\t{_ENDED_LONG_AGO}\t" for name in ("vanished", "stuck")]
            return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n", stderr="")
        if argv[1] == "inspect" and argv[-1] == "vanished":
            return SimpleNamespace(returncode=1, stdout="", stderr="No such object")
        if argv[1] == "stop" and argv[-1] == "stuck":
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon busy")
        return SimpleNamespace(returncode=0, stdout="120\n", stderr="")

    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    _fake_ended_runs(monkeypatch, now)

    assert await sweep_containers_of_ended_runs(now=now) == 0
    assert not any(argv[1] == "rm" for argv in calls)
    assert not any(argv[1] == "stop" and argv[-1] == "vanished" for argv in calls)


@pytest.mark.asyncio
async def test_a_slow_run_lookup_does_not_hold_back_another_runs_removal(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    import asyncio

    from apps.worker.container_cleanup import sweep_containers_of_ended_runs

    now = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "apps.worker.container_cleanup.get_settings", lambda: _settings(sandbox_docker_host)
    )
    fake_run, calls = _fake_sweep_docker(
        [f"stuck\trunning\t{_STILL_RUNNING}\t", f"orphan\texited\t{_ENDED_LONG_AGO}\t"], {}
    )
    monkeypatch.setattr("apps.worker.container_cleanup.subprocess.run", fake_run)
    release = asyncio.Event()

    async def fetch_internal_run(run_id: str) -> dict[str, object]:
        if run_id == _STILL_RUNNING:
            await release.wait()
            return {"id": run_id, "status": "RUNNING", "finished_at": None}
        finished = (now - timedelta(minutes=10)).isoformat()
        return {"id": run_id, "status": "FAILED", "finished_at": finished}

    monkeypatch.setattr("apps.worker.api_utils.fetch_internal_run", fetch_internal_run)
    sweep = asyncio.create_task(sweep_containers_of_ended_runs(now=now))
    for _ in range(200):
        if ["docker", "rm", "-f", "orphan"] in calls:
            break
        await asyncio.sleep(0.01)
    removed_while_waiting = ["docker", "rm", "-f", "orphan"] in calls
    release.set()

    assert await sweep == 1
    assert removed_while_waiting, "the ended run's container waited for an unrelated lookup"
