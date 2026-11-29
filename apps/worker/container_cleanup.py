# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cleanup of orphaned Docker containers and workspaces.

The startup janitors run once before Worker.run() to clean up leftover
containers and workspace directories from previous runs. The container sweep
(:func:`sweep_containers_of_ended_runs`) runs periodically while the worker
runs.
"""

import logging
import subprocess
from datetime import UTC, datetime
from uuid import UUID

from packages.core.enums import RunStatus
from packages.core.settings import get_settings

logger = logging.getLogger(__name__)

# Non-running containers younger than this are left alone: another worker
# replica sharing the Docker daemon may be mid-flight with them — a container
# sits in Created while its owner provisions it via `docker cp` before
# `docker start`, and in Exited briefly while artifacts are harvested.
ORPHAN_GRACE_SECONDS = 3600


def _parse_docker_timestamp(value: str) -> datetime | None:
    """Parse a `docker inspect` RFC3339 timestamp (nanosecond precision).

    Returns None for Docker's zero value (year 1) or unparsable input.
    """
    value = value.strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    # Python's fromisoformat only accepts up to microsecond precision.
    if "." in value:
        head, _, tail = value.partition(".")
        frac = ""
        offset = ""
        for i, ch in enumerate(tail):
            if ch.isdigit():
                frac += ch
            else:
                offset = tail[i:]
                break
        value = f"{head}.{frac[:6] or '0'}{offset}"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if parsed.year < 2000:  # Docker's zero value for e.g. FinishedAt
        return None
    return parsed


async def cleanup_orphaned_containers() -> None:
    """Remove orphaned flow containers, matched by the hegemony.run_id label.

    Called at worker startup to clean up containers left behind by
    previous worker instances that crashed or were killed.

    Flow-created containers carry the labels ``hegemony.run_id``,
    ``hegemony.step_run_id``, and ``hegemony.handler_id`` (and names like
    ``hegemony-<run8>-<step8>-a<attempt>``). Matching on the run_id label's
    presence covers every step handler that creates containers, regardless
    of its handler id — the previous filter pinned the pre-rename
    ``actions.run_container`` handler id and matched nothing.

    Only containers whose last activity (creation, or exit for exited/dead
    ones) is older than ORPHAN_GRACE_SECONDS are removed: replicas share the
    sandbox daemon, so a young Created/Exited container may belong to a
    step another worker is still provisioning or harvesting artifacts from.

    When HEGEMONY_STACK_NAME is set, containers labeled with a different
    ``hegemony.stack`` are left alone — stacks pointed at one sandbox daemon
    must not janitor each other's containers. Containers without the stack
    label (created before stack stamping existed) are still cleaned.

    The janitor sweeps HEGEMONY_CONTAINER_DOCKER_HOST (the Docker-in-Docker
    sandbox), the same daemon the container handler creates flow containers
    on. With the setting empty it sweeps nothing: the docker CLI would fall
    back to its default endpoint, and a janitor must never remove containers
    from a daemon that flow steps do not run on. Worker
    startup refuses an empty setting anyway; this keeps the janitor safe on
    its own. A configured endpoint is no proof either, so the worker calls
    this only once the daemon there has passed the sandbox marker check (see
    ``_sweep_sandbox_daemon`` in ``apps/worker/run.py``): a mispointed
    endpoint, such as a host daemon's socket, must never be swept.
    """
    import asyncio
    import os

    settings = get_settings()

    docker_bin = settings.docker_bin
    stack_name = (settings.stack_name or "").strip()
    # Sweep the same daemon the handler targets, and only that one: DOCKER_HOST
    # is overlaid on each docker call below, never inherited.
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        logger.warning(
            "Skipping orphaned-container cleanup: HEGEMONY_CONTAINER_DOCKER_HOST is empty, "
            "so there is no sandbox daemon to sweep",
            extra={"action": "container_cleanup_no_sandbox"},
        )
        return
    docker_env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting

    try:
        # List all containers created for a flow run
        result = await asyncio.to_thread(
            subprocess.run,
            [
                docker_bin,
                "ps",
                "-a",
                "--filter",
                "label=hegemony.run_id",
                "--format",
                "{{.Names}}\t{{.Status}}",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=docker_env,
        )

        if result.returncode != 0:
            logger.warning(f"Failed to list containers for cleanup: {result.stderr[:200]}")
            return

        removed = 0
        stdout = str(result.stdout or "")
        for line in stdout.strip().splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            name = parts[0].strip()
            status = parts[1].strip() if len(parts) > 1 else ""

            # Only remove exited/dead containers (not running ones, which may belong
            # to another worker replica in multi-replica deployments)
            status_lower = status.lower()
            if not any(s in status_lower for s in ("exited", "dead", "created")):
                logger.info(
                    f"Skipping running container during cleanup: {name} (status: {status})",
                    extra={
                        "action": "container_cleanup_skip",
                        "container_name": name,
                        "status": status,
                    },
                )
                continue

            # Age guard: another replica may still be provisioning (Created)
            # or harvesting artifacts from (Exited) a young container.
            try:
                inspect_result = await asyncio.to_thread(
                    subprocess.run,
                    [
                        docker_bin,
                        "inspect",
                        "-f",
                        '{{.Created}}|{{.State.FinishedAt}}|{{index .Config.Labels "hegemony.stack"}}',
                        name,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    env=docker_env,
                )
            except Exception as e:
                logger.warning(f"Failed to inspect container {name}: {e}")
                continue
            if inspect_result.returncode != 0:
                # Already gone (removed by its owner between ps and inspect)
                continue
            fields = str(inspect_result.stdout or "").strip().split("|")
            created_raw = fields[0] if len(fields) > 0 else ""
            finished_raw = fields[1] if len(fields) > 1 else ""
            container_stack = fields[2].strip() if len(fields) > 2 else ""

            if stack_name and container_stack and container_stack != stack_name:
                logger.info(
                    f"Skipping container from another stack during cleanup: {name} "
                    f"(stack: {container_stack})",
                    extra={
                        "action": "container_cleanup_skip_foreign_stack",
                        "container_name": name,
                        "container_stack": container_stack,
                    },
                )
                continue
            timestamps = [
                ts
                for ts in (
                    _parse_docker_timestamp(created_raw),
                    _parse_docker_timestamp(finished_raw),
                )
                if ts is not None
            ]
            if not timestamps:
                logger.warning(f"Could not determine age of container {name}, skipping")
                continue
            age_seconds = (datetime.now(UTC) - max(timestamps)).total_seconds()
            if age_seconds < ORPHAN_GRACE_SECONDS:
                logger.info(
                    f"Skipping recent container during cleanup: {name} "
                    f"(status: {status}, age: {int(age_seconds)}s)",
                    extra={
                        "action": "container_cleanup_skip_recent",
                        "container_name": name,
                        "status": status,
                        "age_seconds": int(age_seconds),
                    },
                )
                continue

            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    [docker_bin, "rm", name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    env=docker_env,
                )
                if result.returncode == 0:
                    removed += 1
                    logger.info(
                        f"Cleaned up orphaned container: {name} (was: {status})",
                        extra={
                            "action": "container_cleanup",
                            "container_name": name,
                            "previous_status": status,
                        },
                    )
                else:
                    logger.warning(
                        f"Failed to remove container {name}: {result.stderr.strip()}",
                        extra={
                            "action": "container_cleanup_failed",
                            "container_name": name,
                            "returncode": result.returncode,
                        },
                    )
            except Exception as e:
                logger.warning(f"Failed to remove container {name}: {e}")

        if removed:
            logger.info(f"Startup cleanup: removed {removed} orphaned container(s)")

    except FileNotFoundError:
        logger.debug(f"Docker binary not found at '{docker_bin}', skipping cleanup")
    except Exception as e:
        logger.warning(f"Container cleanup failed: {e}")


async def cleanup_stale_workspaces(max_age_seconds: int = 3600) -> None:
    """Remove stale container workspace directories.

    NOTE:
        The current RunContainerHandler creates workspaces via ``tempfile.mkdtemp``
        rather than under a fixed ``${artifact_dir}/container_runs`` directory.
        The OS ``/tmp`` cleanup handles those automatically.

        This function is kept as a hook so that, if container workspace paths
        are standardized in the future, the cleanup logic can be reintroduced
        here without changing callers.

    Args:
        max_age_seconds: Intended maximum workspace age in seconds. Retained
            for API compatibility; currently unused.
    """
    logger.debug(
        "cleanup_stale_workspaces is a no-op; container workspaces use tempfile.mkdtemp",
        extra={"action": "workspace_cleanup", "max_age_seconds": max_age_seconds},
    )


#: Run statuses after which a run's shared workspace is no longer needed.
_ENDED_RUN_STATUSES = frozenset(
    {RunStatus.SUCCESS.value, RunStatus.FAILED.value, RunStatus.CANCELLED.value}
)


class _RunStatusUnavailable(Exception):
    """The API could not say whether a run has ended."""


async def _shared_workspace_run_ended(run_id: str) -> bool:
    """Whether the run owning a shared workspace directory has ended.

    A run the API does not know (deleted, or a directory from another stack's
    database) counts as ended. Raises :class:`_RunStatusUnavailable` when the
    API cannot answer, so the caller keeps the directory.
    """
    import httpx

    from .api_utils import fetch_internal_run

    try:
        run = await fetch_internal_run(run_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return True
        raise _RunStatusUnavailable(str(exc)) from exc
    except httpx.HTTPError as exc:
        raise _RunStatusUnavailable(str(exc)) from exc
    return run.get("status") in _ENDED_RUN_STATUSES


async def cleanup_stale_shared_workspaces(max_age_seconds: int = 86400) -> None:
    """Remove stale per-run shared workspace directories.

    Shared workspaces live under ``settings.shared_workspace_root/<run_id>``.
    They are normally removed when a run reaches a terminal state, but this
    janitor reclaims directories orphaned by a worker crash.

    Age alone says nothing about whether a run still needs its directory: a
    run waiting at an approval for days touches nothing, yet a later step
    (``tf.apply`` reading the plan ``tf.plan`` left in ``/shared``) still
    needs it. So a directory older than ``max_age_seconds`` is removed only
    when the API reports its run ended or does not know the run. While the
    API cannot be reached nothing named after a run is removed; the next
    worker start tries again. Directories not named after a run id are not
    run workspaces and go by age alone.

    Args:
        max_age_seconds: Minimum age (by mtime) before a shared run directory
            is considered. Defaults to 24 hours.
    """
    import os
    import shutil
    import time

    settings = get_settings()
    if not settings.shared_workspaces_enabled:
        return

    root = settings.shared_workspace_root
    if not root or not os.path.isdir(root):
        return

    now = time.time()
    removed = 0
    api_reachable = True
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        logger.warning(f"Failed to scan shared workspace root {root}: {exc}")
        return

    for entry in entries:
        if not entry.is_dir():
            continue
        try:
            age = now - entry.stat().st_mtime
            if age < max_age_seconds:
                continue
        except OSError as exc:
            logger.warning(f"Failed to stat shared workspace {entry.path}: {exc}")
            continue
        if _is_run_id(entry.name):
            if not api_reachable:
                continue
            try:
                if not await _shared_workspace_run_ended(entry.name):
                    continue
            except _RunStatusUnavailable as exc:
                # One failed lookup stands for all: asking again per directory
                # would only repeat the retries and delay the worker's start.
                api_reachable = False
                logger.warning(
                    "Keeping stale shared workspaces: the API could not say whether "
                    f"their runs have ended ({exc})",
                    extra={"action": "shared_workspace_cleanup_deferred"},
                )
                continue
        try:
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
        except OSError as exc:
            logger.warning(f"Failed to remove stale shared workspace {entry.path}: {exc}")

    if removed:
        logger.info(
            "Removed stale shared workspaces",
            extra={"action": "shared_workspace_cleanup", "removed": removed},
        )


#: How long after its run ended a step container is left to its own worker.
#: A run's end cancels its steps; a live worker learns of it at its next
#: heartbeat (within a minute) and stops and removes its step's container
#: itself. With the default sweep interval (60 s) and the longest stop the
#: sweep gives (SWEEP_MAX_STOP_SECONDS), a dead worker's container is gone
#: about five minutes after the run's end at most: inside the run tokens'
#: grace (HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS, at least 480 s advised, 600 s
#: by default), so a tool still running is stopped while its state access
#: lasts and can still save and unlock. Both stopping it at once is harmless.
ENDED_RUN_CONTAINER_AGE_SECONDS = 120

#: Run lookups the sweep has in flight at once.
SWEEP_LOOKUP_CONCURRENCY = 8

#: Most time the sweep gives a running container between SIGTERM and SIGKILL.
#: The container's own stop timeout (a tf step's stop grace period) applies up
#: to this; a container without one gets Docker's 10 s.
SWEEP_MAX_STOP_SECONDS = 120


def _parse_finished_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _ended_run_finished_at(run_id: str) -> datetime | None:
    """When run ``run_id`` ended, or None while it runs or when the API cannot say.

    A run the API does not know is left alone too: unlike a workspace
    directory, a running container of another stack sharing the daemon must
    never be stopped on a guess.
    """
    import httpx

    from .api_utils import fetch_internal_run

    try:
        run = await fetch_internal_run(run_id)
    except httpx.HTTPError:
        return None
    if run.get("status") not in _ENDED_RUN_STATUSES:
        return None
    return _parse_finished_at(run.get("finished_at"))


async def sweep_containers_of_ended_runs(now: datetime | None = None) -> int:
    """Stop and remove step containers whose run ended a while ago; return how many.

    A step's own worker removes its container when the step ends, and on a
    cancellation stops it first (see the step's stop grace period). A worker
    that died does neither: the container runs on in the sandbox, a
    ``tf.apply`` until its step deadline, holding a state lock. Once
    :data:`ENDED_RUN_CONTAINER_AGE_SECONDS` have passed since its run ended,
    such a container is stopped here (SIGTERM, then its own stop timeout up
    to :data:`SWEEP_MAX_STOP_SECONDS`) and removed.

    Containers are found by the ``hegemony.run_id`` label on the sandbox daemon
    (HEGEMONY_CONTAINER_DOCKER_HOST); another stack's containers
    (``hegemony.stack``) and those of runs the API does not report ended are
    left alone. The caller runs this only against an attested sandbox.
    """
    import asyncio
    import os

    settings = get_settings()
    docker_bin = settings.docker_bin
    stack_name = (settings.stack_name or "").strip()
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        return 0
    docker_env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting
    now = now or datetime.now(UTC)

    def run_docker(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [docker_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=docker_env,
        )

    async def docker(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(run_docker, args, timeout)

    listed = await docker(
        [
            "ps",
            "-a",
            "--filter",
            "label=hegemony.run_id",
            "--format",
            '{{.Names}}\t{{.State}}\t{{.Label "hegemony.run_id"}}\t{{.Label "hegemony.stack"}}',
        ],
        timeout=15,
    )
    if listed.returncode != 0:
        logger.warning(f"Container sweep: could not list containers: {listed.stderr[:200]}")
        return 0

    by_run: dict[str, list[tuple[str, str]]] = {}
    for line in str(listed.stdout or "").splitlines():
        fields = line.split("\t")
        if len(fields) < 3 or not fields[0].strip():
            continue
        name, state, run_id = fields[0].strip(), fields[1].strip(), fields[2].strip()
        container_stack = fields[3].strip() if len(fields) > 3 else ""
        if stack_name and container_stack and container_stack != stack_name:
            continue
        if _is_run_id(run_id):
            by_run.setdefault(run_id, []).append((name, state))

    async def remove(run_id: str, finished_at: datetime, name: str, state: str) -> bool:
        if state in ("running", "paused", "restarting"):
            # Never `rm -f` (SIGKILL) a container whose graceful stop did not
            # happen: leave it to the next sweep instead.
            inspected = await docker(["inspect", "-f", "{{.Config.StopTimeout}}", name], timeout=10)
            if inspected.returncode != 0:
                logger.warning(
                    f"Container sweep: could not inspect {name}; retrying next sweep: "
                    f"{str(inspected.stderr or '')[:200]}"
                )
                return False
            raw = str(inspected.stdout or "").strip()
            grace = int(raw) if raw.isdigit() else 10
            grace = min(grace, SWEEP_MAX_STOP_SECONDS)
            stopped = await docker(["stop", "-t", str(grace), name], timeout=grace + 30)
            if stopped.returncode != 0:
                logger.warning(
                    f"Container sweep: could not stop {name}; retrying next sweep: "
                    f"{str(stopped.stderr or '')[:200]}"
                )
                return False
        removed = await docker(["rm", "-f", name], timeout=30)
        if removed.returncode != 0:
            logger.warning(f"Container sweep: could not remove {name}: {removed.stderr[:200]}")
            return False
        logger.info(
            f"Removed step container {name} of run {run_id}, which ended at "
            f"{finished_at.isoformat()} (was {state})",
            extra={
                "action": "container_sweep_removed",
                "container_name": name,
                "run_id": run_id,
                "previous_state": state,
            },
        )
        return True

    # Each run is looked up and its containers handled on their own, a few
    # lookups at a time: a slow or failing lookup (the API client allows 30 s
    # with retries) must not hold back the removal of another run's container.
    lookups = asyncio.Semaphore(SWEEP_LOOKUP_CONCURRENCY)

    async def sweep_run(run_id: str, containers: list[tuple[str, str]]) -> int:
        async with lookups:
            finished_at = await _ended_run_finished_at(run_id)
        if finished_at is None:
            return 0
        if (now - finished_at).total_seconds() < ENDED_RUN_CONTAINER_AGE_SECONDS:
            return 0
        results = await asyncio.gather(
            *(remove(run_id, finished_at, name, state) for name, state in containers),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.warning(f"Container sweep: removal failed: {result!r}")
        return sum(1 for result in results if result is True)

    counts = await asyncio.gather(
        *(sweep_run(run_id, containers) for run_id, containers in by_run.items()),
        return_exceptions=True,
    )
    for count in counts:
        if isinstance(count, BaseException):
            logger.warning(f"Container sweep: run lookup failed: {count!r}")
    return sum(count for count in counts if isinstance(count, int))


def _is_run_id(name: str) -> bool:
    try:
        UUID(name)
    except ValueError:
        return False
    return True
