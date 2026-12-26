# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Temporal worker runner for Hegemony."""

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import socket
import struct
import sys
import time
from collections.abc import Awaitable, Callable

import dns.exception
import dns.resolver
from temporalio.client import Client
from temporalio.worker import Worker

from packages.core import get_build_info, get_settings, setup_logging, setup_metrics, setup_tracing
from packages.core.service_auth import set_service_kind
from packages.core.tls import accept_private_cas_as_in_1_0

from . import env_reporter
from .api_connectivity import get_tracker
from .api_utils import post_worker_heartbeat
from .egress_enforcement import (
    SANDBOX_ATTESTATION,
    EgressEnforcementError,
    SandboxMarkerUnavailableError,
    attest_sandbox,
)
from .flow_activities import (
    _close_http_client,
    assign_run_shared_worker,
    cleanup_shared_workspace,
    create_approval_request,
    create_step_run,
    dispatch_notification,
    emit_run_event,
    emit_run_event_strict,
    evaluate_branch,
    evaluate_loop,
    evaluate_set_vars,
    execute_step,
    finish_sleep_step,
    pause_run_monitors,
    persist_run_vars,
    prepare_sleep_step,
    record_notification_event,
    record_window_wait,
    render_wait_window_message,
    resume_run_monitors,
    set_run_status_strict,
    settle_window_wait,
    stop_monitor_by_id,
    stop_run_monitors,
    update_approval_status,
    update_run_status,
    update_step_status,
)
from .flow_workflow import FlowExecutionWorkflow
from .notification_workflow import NotificationDispatchWorkflow
from .secret_registry import StepContextExecutor

# Initialize settings, logging, and tracing
settings = get_settings()
setup_logging(settings.log_level)
accept_private_cas_as_in_1_0()
setup_tracing("hegemony-worker")
setup_metrics("hegemony-worker")
# Log in to the API as the workers' Keycloak client. A process that names no
# kind of service cannot log in at all.
set_service_kind("worker")

logger = logging.getLogger(__name__)

# Every Temporal activity this worker registers. Module-level so tests can
# verify each entry still carries @activity.defn (a helper inserted between
# the decorator and the def once silently undecorated an activity and the
# worker crashed at startup).
WORKER_ACTIVITIES = (
    create_step_run,
    evaluate_branch,
    evaluate_loop,
    evaluate_set_vars,
    persist_run_vars,
    execute_step,
    prepare_sleep_step,
    finish_sleep_step,
    update_step_status,
    update_run_status,
    emit_run_event,
    stop_run_monitors,
    stop_monitor_by_id,
    pause_run_monitors,
    resume_run_monitors,
    create_approval_request,
    render_wait_window_message,
    record_window_wait,
    settle_window_wait,
    set_run_status_strict,
    emit_run_event_strict,
    update_approval_status,
    dispatch_notification,
    record_notification_event,
    assign_run_shared_worker,
    cleanup_shared_workspace,
)


#: Upper bound on the reverse lookup that derives the worker id.
_WORKER_ID_LOOKUP_TIMEOUT_SECONDS = 5.0


def _own_addresses(address: str) -> frozenset[str]:
    """Every address of this container's interfaces, with ``address`` among them.

    A container on two networks has an address on each, and the engine may
    answer a name with either. Read from the kernel: IPv4 through the
    ``SIOCGIFADDR`` ioctl per interface, IPv6 from ``/proc/net/if_inet6``.
    Whatever cannot be read leaves just ``address``, which only makes the
    check below stricter.
    """
    found = {address}
    with (
        contextlib.suppress(OSError),
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe,
    ):
        for _index, name in socket.if_nameindex():
            with contextlib.suppress(OSError):
                request = struct.pack("256s", name.encode()[:15])
                reply = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, request)
                found.add(socket.inet_ntoa(reply[20:24]))
    with (
        contextlib.suppress(OSError, ValueError),
        open("/proc/net/if_inet6", encoding="ascii") as table,
    ):
        for line in table:
            raw = bytes.fromhex(line.split()[0])
            found.add(socket.inet_ntop(socket.AF_INET6, raw))
    return frozenset(found)


#: ``SIOCGIFADDR`` from ``<linux/sockios.h>``: an interface's IPv4 address.
_SIOCGIFADDR = 0x8915


def _names_only_this_container(name: str, own: frozenset[str], address: str) -> bool:
    """Whether ``name`` resolves to this container and to nothing else.

    A container's name belongs to one container. A name that also gives
    another container's address is shared (a network alias that several
    replicas carry, for one), and taking it would give two workers one id.
    """
    rdtype = "AAAA" if ":" in address else "A"
    try:
        answer = dns.resolver.resolve(
            f"{name}.", rdtype, search=False, lifetime=_WORKER_ID_LOOKUP_TIMEOUT_SECONDS
        )
    except dns.exception.DNSException:
        return False
    resolved = {record.to_text() for record in answer}
    return bool(resolved) and resolved <= own


def _container_name_from_reverse_target(target: str, address: str) -> str | None:
    """Take the container name out of ``<container name>.<network name>``.

    Both names may contain dots (a Compose service called ``worker.prague``
    gives a container ``stack-worker.prague-1``), so the place to cut is not
    known from the text. With one dot there is one place. Otherwise the engine
    is asked: it resolves a container's own name to that container's
    addresses, so the name is the shortest leading part that resolves to this
    container and to nothing else. A shorter part that is another container's
    name, or an alias that several containers share, gives an address that is
    not this container's and is passed over. One case cannot be told apart:
    an alias that is a leading part of the name and points at this container
    alone. Only a hand-made alias does that; ``HEGEMONY_WORKER_ID`` covers
    such a deployment.

    Returns ``None`` when no part can be confirmed. Guessing would be worse:
    cutting ``worker.prague-1`` and ``worker.prague-2`` both down to ``worker``
    gives two workers one identity and one host queue.
    """
    labels = [label for label in target.split(".") if label]
    if len(labels) < 2:
        return None
    if len(labels) == 2:
        return labels[0]
    own = _own_addresses(address)
    for cut in range(1, len(labels)):
        candidate = ".".join(labels[:cut])
        if _names_only_this_container(candidate, own, address):
            return candidate
    return None


def _derive_worker_id_from_container_name() -> str | None:
    """Best-effort: resolve a stable id from this container's Compose name.

    Compose assigns deterministic container names (e.g.
    ``hegemony-dev-worker-1``) and reuses them across recreation; only the
    container ID changes. Deriving the worker id from the container name keeps
    the per-host task queue stable so a pinned run is not stranded when the
    container is recreated. This lets us keep ``deploy.replicas`` instead of
    declaring one service per worker.

    The name comes from the engine's embedded DNS: on a user-defined network
    (every Compose network is one) it answers a reverse lookup of a
    container's own address with ``<container name>.<network name>``. The
    worker therefore needs no access to the Docker daemon that runs it, and
    mounts no host socket.

    The query goes to the resolver directly. ``socket.gethostbyaddr`` would
    read ``/etc/hosts`` first, where the engine maps the address to the
    container ID — the one name that changes on recreation.

    Returns ``None`` when the name cannot be resolved (no reverse record, as
    on the default bridge or outside a container; no resolver; a timeout; a
    dotted name the resolver does not confirm).
    """
    try:
        address = socket.gethostbyname(socket.gethostname())
        answer = dns.resolver.resolve_address(address, lifetime=_WORKER_ID_LOOKUP_TIMEOUT_SECONDS)
        targets = sorted(record.target.to_text(omit_final_dot=True) for record in answer)
    except (OSError, dns.exception.DNSException) as exc:
        logger.warning(
            "Could not derive worker id from container name; falling back to hostname",
            extra={"action": "worker_id_derive_failed", "error": str(exc)},
        )
        return None
    for target in targets:
        name = _container_name_from_reverse_target(target, address)
        if name:
            return name
    logger.warning(
        "Could not derive worker id from container name; falling back to hostname",
        extra={
            "action": "worker_id_derive_failed",
            "error": f"no container name could be confirmed in {targets!r}",
        },
    )
    return None


def resolve_worker_id() -> str:
    """Resolve this worker's stable identity.

    Precedence: explicit ``HEGEMONY_WORKER_ID`` > Compose container name (a
    reverse lookup against the engine's embedded DNS) > OS hostname. Deriving
    from the container name keeps a replica's id stable across container
    recreation, which keeps its per-host Temporal task queue
    (``hegemony-host-<id>``) valid for pinned runs.
    """
    configured = settings.worker_id.strip()
    if configured:
        return configured
    derived = _derive_worker_id_from_container_name()
    if derived:
        return derived
    return socket.gethostname()


def host_task_queue_for(worker_id: str) -> str:
    """Compute the per-worker host task queue used for shared/explicit steps."""
    return f"hegemony-host-{worker_id}"


class SandboxStartupError(RuntimeError):
    """The worker must not start: container steps have no attested sandbox.

    Container steps run only on the Docker-in-Docker sandbox; there is no
    host-socket fallback. An empty endpoint, a missing token, or a daemon that
    answers but is not the provisioned sandbox is a configuration error that
    no amount of waiting fixes, so :func:`main` turns it into a non-zero exit
    rather than let the worker accept steps it would run somewhere else.
    """


class SandboxAttestationError(SandboxStartupError):
    """The sandbox answered after a degraded start but is not the sandbox.

    Raised by :func:`attest_sandbox_when_reachable`. It is the startup
    refusal, only later: :func:`run_worker` stops its Temporal workers
    gracefully and re-raises it, so the worker exits non-zero through the
    same path, and its restart policy then meets the same refusal at startup
    until the configuration is fixed.
    """


#: How often the worker probes the sandbox daemon, both during the bounded
#: startup wait and while attesting it in the background after a degraded start.
SANDBOX_POLL_INTERVAL_SECONDS = 3.0

#: Upper bound on one ``docker version`` probe.
_SANDBOX_PROBE_TIMEOUT_SECONDS = 5.0

#: How often the background attestation repeats an unchanged failure in the
#: log. A new reason is logged at once; the same one again only this often,
#: so a sandbox that stays down for days does not flood the log, yet any
#: recent stretch of it still says why container steps are refused.
SANDBOX_FAILURE_LOG_INTERVAL_SECONDS = 300.0


def _require_sandbox_endpoint(docker_host: str) -> str:
    """Return the sandbox endpoint, refusing an empty one."""
    endpoint = docker_host.strip()
    if not endpoint:
        raise SandboxStartupError(
            "HEGEMONY_CONTAINER_DOCKER_HOST is empty. Container steps run only on the "
            "Docker-in-Docker sandbox, which deploy/compose/docker-compose.dind.yml "
            "provides and points this setting at (tcp://dind:2375); there is no "
            "fallback to the host Docker daemon, so the worker refuses to start"
        )
    return endpoint


def _require_sandbox_target(docker_host: str | None, token: str | None) -> tuple[str, str]:
    """Return the configured sandbox endpoint and token, refusing either empty.

    ``None`` means "the setting"; tests pass explicit values instead.
    """
    endpoint = _require_sandbox_endpoint(
        settings.container_docker_host if docker_host is None else docker_host
    )
    token = (settings.container_sandbox_token if token is None else token).strip()
    if not token:
        raise SandboxStartupError(
            "HEGEMONY_CONTAINER_SANDBOX_TOKEN is empty (compose sets it from "
            "HEGEMONY_SANDBOX_TOKEN); without it the worker cannot attest that "
            f"{endpoint} is the Docker-in-Docker sandbox, so it refuses to start"
        )
    return endpoint, token


async def _probe_sandbox_daemon(docker_bin: str, env: dict[str, str], timeout: float) -> str | None:
    """Ask the daemon for its version once.

    Returns None when it answered, else why it did not (never empty: the
    reason is logged and shown to container steps).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            docker_bin,
            "version",
            "--format",
            "{{.Server.Version}}",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Own process group, so the timeout path below can kill the
            # probe AND anything it spawned. Killing only the CLI is not
            # enough: a grandchild inherits the pipes, and asyncio's
            # subprocess transport does not finish (communicate() and
            # wait() alike) until every pipe holder is gone — a single
            # orphan would block the drain unboundedly. Verified
            # empirically; a plain kill() left the wait stuck for the
            # orphan's full lifetime.
            start_new_session=True,
        )
    except OSError as exc:
        return str(exc)
    try:
        # asyncio.timeout, not wait_for: on Python 3.11 wait_for returns the
        # answer instead of raising when it is cancelled just as the CLI
        # answers, and the background attestation would then keep probing
        # through the shutdown that cancelled it.
        async with asyncio.timeout(timeout):
            _, stderr = await proc.communicate()
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return "docker version timed out"
    except asyncio.CancelledError:
        # Shutdown while probing: leave no probe behind.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    if proc.returncode == 0:
        return None
    return stderr.decode(errors="replace").strip()[:300] or (
        f"docker version exited {proc.returncode} with no error output"
    )


async def wait_for_sandbox_daemon(
    docker_host: str | None = None,
    timeout_seconds: float | None = None,
    docker_bin: str | None = None,
    poll_interval_seconds: float = SANDBOX_POLL_INTERVAL_SECONDS,
) -> bool:
    """Wait for the flow-container daemon before janitors and pollers start.

    At host boot the Docker daemon auto-starts every container at once —
    compose ``depends_on`` ordering applies to ``compose up`` only — so this
    worker can be starting while the dind sandbox is still booting, and the
    sandbox's DNS name does not even resolve until its container runs.
    Without this gate the startup janitors silently skip their sweeps and
    container.run steps dispatched in the convergence window fail on daemon
    connection errors that would have succeeded moments later.

    Bounded on purpose: past the deadline the worker starts anyway, so a
    genuinely broken sandbox degrades container steps (refused until the
    background attestation in :func:`attest_sandbox_when_reachable` succeeds)
    without also taking down every non-container activity. An empty
    ``container_docker_host`` is not a daemon that is late but one that was
    never configured, so it raises :class:`SandboxStartupError` instead of
    waiting.

    A ``timeout_seconds`` of 0 disables the wait, not the probe: the daemon
    is asked once, with the usual per-probe bound. Skipping the probe would
    make every start with the wait disabled a degraded one, so a daemon that
    answers but is not the sandbox would be found only after the worker had
    connected to Temporal and started polling, and the startup refusal would
    never happen.

    Returns True when the daemon answered, False when it did not in time.
    """
    docker_host = _require_sandbox_endpoint(
        settings.container_docker_host if docker_host is None else docker_host
    )
    if timeout_seconds is None:
        timeout_seconds = settings.container_docker_wait_seconds
    docker_bin = docker_bin or settings.docker_bin
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting
    if timeout_seconds <= 0:
        attempts = 1
        error = await _probe_sandbox_daemon(docker_bin, env, _SANDBOX_PROBE_TIMEOUT_SECONDS)
    else:
        attempts, error = await _poll_sandbox_daemon(
            docker_bin, env, docker_host, timeout_seconds, poll_interval_seconds
        )
    if error is None:
        logger.info(
            "Sandbox daemon is reachable",
            extra={
                "action": "sandbox_daemon_ready",
                "docker_host": docker_host,
                "attempts": attempts,
            },
        )
        return True
    # Seeded here rather than left to the background attestation's first
    # probe: a container step refused in that window should say why too.
    SANDBOX_ATTESTATION.last_error = error
    logger.warning(
        "Sandbox daemon did not answer; starting without it. Container steps "
        "are refused until it answers and is attested",
        extra={
            "action": "sandbox_daemon_wait_timeout",
            "docker_host": docker_host,
            "timeout_seconds": timeout_seconds,
            "attempts": attempts,
            "error": error,
        },
    )
    return False


async def _poll_sandbox_daemon(
    docker_bin: str,
    env: dict[str, str],
    docker_host: str,
    timeout_seconds: float,
    poll_interval_seconds: float,
) -> tuple[int, str | None]:
    """Probe until the daemon answers or ``timeout_seconds`` have passed.

    Returns how many probes ran and the last failure (None once it answered).
    """
    # One total deadline governs everything: each probe's wait and each retry
    # sleep get only the time that remains, so a docker CLI that blocks (or a
    # long sleep) can never stretch the wait past timeout_seconds.
    deadline = time.monotonic() + timeout_seconds
    attempts = 0
    error = "no probe finished before the deadline"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return attempts, error
        attempts += 1
        failure = await _probe_sandbox_daemon(
            docker_bin, env, min(_SANDBOX_PROBE_TIMEOUT_SECONDS, remaining)
        )
        if failure is None:
            return attempts, None
        error = failure
        if attempts == 1:
            logger.info(
                "Waiting for the sandbox daemon before starting janitors and pollers",
                extra={
                    "action": "sandbox_daemon_wait",
                    "docker_host": docker_host,
                    "timeout_seconds": timeout_seconds,
                    "error": error,
                },
            )
        await asyncio.sleep(min(poll_interval_seconds, max(0.0, deadline - time.monotonic())))


async def _attest_or_refuse(
    docker_bin: str,
    docker_host: str,
    token: str,
    refusal: type[SandboxStartupError],
    reason: str,
    before_enabling: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Attest the daemon at ``docker_host``; raise ``refusal`` when it is not the sandbox.

    A marker that could not be read is no finding about the daemon, so
    :class:`SandboxMarkerUnavailableError` propagates unchanged for the
    caller to treat as a daemon that has not answered yet.
    """
    try:
        await attest_sandbox(docker_bin, docker_host, token, before_enabling)
    except SandboxMarkerUnavailableError:
        raise
    except EgressEnforcementError as exc:
        raise refusal(f"{reason}: {exc}") from exc


async def require_sandbox_daemon(
    docker_host: str | None = None,
    token: str | None = None,
    docker_bin: str | None = None,
    timeout_seconds: float | None = None,
    poll_interval_seconds: float = SANDBOX_POLL_INTERVAL_SECONDS,
) -> bool:
    """Gate worker startup on the attested Docker-in-Docker sandbox.

    Three outcomes, ordered by whether time can fix the problem:

    - Configuration that cannot work — an empty endpoint or no sandbox token —
      raises :class:`SandboxStartupError` before anything is probed. Waiting
      would only delay the same refusal.
    - A daemon that does not answer within the bounded wait (or to the one
      probe a disabled wait still makes) returns False and the worker starts
      degraded (see :func:`wait_for_sandbox_daemon`): at host boot the sandbox
      can simply be late, and every non-container activity should keep
      working while it catches up. So does a daemon that answered but whose
      marker could not be read (:class:`SandboxMarkerUnavailableError`): that
      says nothing about which daemon it is. Either way nothing is attested
      yet, so :func:`run_worker` attests the daemon in the background
      (:func:`attest_sandbox_when_reachable`) and container steps are refused
      until that succeeds.
    - A daemon that answers is attested once against the sandbox marker volume
      dind-init stamps with this deployment's token. An answer alone proves
      nothing: a mispointed endpoint (a host daemon's socket that a
      deployment mounted into this container, say) answers just as readily,
      and every flow container would then run on the host daemon.
      A missing marker or a different token raises
      :class:`SandboxStartupError`.

    Returns True when the sandbox answered and was attested (recorded in
    :data:`~apps.worker.egress_enforcement.SANDBOX_ATTESTATION`), False when
    the worker starts degraded.
    """
    docker_host, token = _require_sandbox_target(docker_host, token)
    docker_bin = docker_bin or settings.docker_bin
    if not await wait_for_sandbox_daemon(
        docker_host=docker_host,
        timeout_seconds=timeout_seconds,
        docker_bin=docker_bin,
        poll_interval_seconds=poll_interval_seconds,
    ):
        return False
    try:
        await _attest_or_refuse(
            docker_bin,
            docker_host,
            token,
            SandboxStartupError,
            f"the container daemon at {docker_host} is not the attested "
            "Docker-in-Docker sandbox, so the worker refuses to start",
        )
    except SandboxMarkerUnavailableError as exc:
        SANDBOX_ATTESTATION.last_error = str(exc)
        logger.warning(
            "Sandbox marker could not be read; starting without it. Container "
            "steps are refused until the sandbox is attested",
            extra={
                "action": "sandbox_marker_unavailable",
                "docker_host": docker_host,
                "error": str(exc),
            },
        )
        return False
    logger.info(
        "Sandbox daemon attested",
        extra={"action": "sandbox_daemon_attested", "docker_host": docker_host},
    )
    return True


async def attest_sandbox_when_reachable(
    docker_host: str | None = None,
    token: str | None = None,
    docker_bin: str | None = None,
    poll_interval_seconds: float = SANDBOX_POLL_INTERVAL_SECONDS,
    failure_log_interval_seconds: float = SANDBOX_FAILURE_LOG_INTERVAL_SECONDS,
    before_enabling: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Attest the sandbox after a degraded start, however long it takes.

    :func:`run_worker` runs this as a background task when startup did not
    attest the daemon (it did not answer, or its marker could not be read).
    It probes every ``poll_interval_seconds`` with no deadline until the
    daemon answers and its marker can be read, then attests it.
    ``before_enabling`` runs once the marker has passed (:func:`run_worker`
    sweeps the daemon there), and success then records the endpoint:
    container steps, refused until then, run from that point on. A daemon
    that answers but is not the sandbox — no marker volume, or a different
    token — raises :class:`SandboxAttestationError`, which stops the worker
    exactly as the same finding at startup would have. A marker that could
    not be read is no such finding, so probing simply continues. Shutdown
    cancels it.

    Why the sandbox is not attested yet is logged on the first failure,
    whenever the reason changes, and otherwise every
    ``failure_log_interval_seconds``; the latest reason is also kept in
    ``SANDBOX_ATTESTATION.last_error``, which the refusal a container step
    gets meanwhile quotes.
    """
    docker_host, token = _require_sandbox_target(docker_host, token)
    docker_bin = docker_bin or settings.docker_bin
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting
    logger.warning(
        "Sandbox daemon not attested; container steps are refused until it answers and is attested",
        extra={"action": "sandbox_attestation_deferred", "docker_host": docker_host},
    )
    attempts = 0
    logged_error: str | None = None
    logged_at = 0.0
    while True:
        attempts += 1
        error = await _probe_sandbox_daemon(docker_bin, env, _SANDBOX_PROBE_TIMEOUT_SECONDS)
        if error is None:
            try:
                await _attest_or_refuse(
                    docker_bin,
                    docker_host,
                    token,
                    SandboxAttestationError,
                    f"the container daemon at {docker_host} answered after a degraded start "
                    "but is not the attested Docker-in-Docker sandbox, so the worker stops",
                    before_enabling,
                )
            except SandboxMarkerUnavailableError as exc:
                error = str(exc)
            else:
                break
        SANDBOX_ATTESTATION.last_error = error
        now = time.monotonic()
        if error != logged_error or now - logged_at >= failure_log_interval_seconds:
            logger.warning(
                "Sandbox daemon still not attested; container steps stay refused",
                extra={
                    "action": "sandbox_attestation_probe_failed",
                    "docker_host": docker_host,
                    "error": error,
                    "attempts": attempts,
                },
            )
            logged_error, logged_at = error, now
        await asyncio.sleep(poll_interval_seconds)
    logger.info(
        "Sandbox daemon attested; container steps are enabled",
        extra={
            "action": "sandbox_daemon_attested",
            "docker_host": docker_host,
            "attempts": attempts,
            "deferred": True,
        },
    )


async def _sweep_sandbox_daemon() -> None:
    """Run the janitors that remove containers and networks on the sandbox daemon.

    Only ever against a daemon whose marker has passed: at startup once
    :func:`require_sandbox_daemon` attested it, and after a degraded start
    from :func:`attest_sandbox_when_reachable`, between the marker check and
    enabling container steps. The janitors act on whatever answers at the
    configured endpoint, so an unattested one could be the host daemon (an
    endpoint pointed at the socket this worker mounts) or another stack's
    sandbox. Running before container steps are enabled also keeps the egress
    sweep's chain reap off a daemon this worker's steps are already using.
    Each janitor is best-effort: a failure is logged and never stops the
    worker.
    """
    from .container_cleanup import cleanup_orphaned_containers
    from .egress_enforcement import cleanup_orphaned_egress_networks

    try:
        await cleanup_orphaned_containers()
    except Exception:
        logger.warning("Sandbox cleanup: failed to clean orphaned containers", exc_info=True)
    try:
        await cleanup_orphaned_egress_networks()
    except Exception:
        logger.warning("Sandbox cleanup: failed to sweep egress networks", exc_info=True)


async def _run_container_sweep_loop() -> None:
    """Every HEGEMONY_CONTAINER_SWEEP_INTERVAL_SECONDS, remove step containers of ended runs.

    See :func:`apps.worker.container_cleanup.sweep_containers_of_ended_runs`.
    It acts on the sandbox daemon only while this process has attested it,
    the same check container steps make, so a degraded start sweeps nothing
    until the background attestation passes. Best-effort: a failed sweep is
    logged and the next one runs on schedule.
    """
    from .container_cleanup import sweep_containers_of_ended_runs

    interval = settings.container_sweep_interval_seconds
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        docker_host = (settings.container_docker_host or "").strip()
        if not docker_host or not SANDBOX_ATTESTATION.covers(docker_host):
            continue
        try:
            await sweep_containers_of_ended_runs()
        except Exception:
            logger.warning("Container sweep failed; the next one runs on schedule", exc_info=True)


def _advertised_capabilities() -> list[str]:
    """The capabilities this worker's heartbeat advertises right now.

    ``containers`` only once this process has attested the configured
    sandbox, the same check ``WorkerHandlerServices.container_runtime()``
    makes before every container step (the attested endpoint is the stripped
    setting, so it is stripped here too). After a degraded start the list
    stays empty until the background attestation passes, so shared-worker
    assignment does not pin a run to a worker that would refuse its container
    steps.
    """
    docker_host = (settings.container_docker_host or "").strip()
    return ["containers"] if SANDBOX_ATTESTATION.covers(docker_host) else []


async def _withdraw_advertised_capabilities(worker_id: str, host_queue: str) -> None:
    """Replace what a previous process under this worker id advertised with nothing.

    A worker keeps its id across restarts, and the heartbeat loop starts only
    once the workers run, after startup's bounded sandbox wait
    (``HEGEMONY_CONTAINER_DOCKER_WAIT_SECONDS``). Until then the API still
    holds the previous process's capabilities, ``containers`` included, for up
    to ``HEGEMONY_WORKER_HEARTBEAT_STALE_SECONDS`` after its last heartbeat,
    so assignment could pin a run to this worker before its sandbox is
    attested. One heartbeat with no capabilities, sent before the wait,
    replaces that list: the API does not merge it.

    That heartbeat also marks the worker online before its host queue has a
    consumer. The empty list keeps it ineligible meanwhile, because
    assignment only ever asks for a worker advertising ``containers``.
    Best-effort, like every heartbeat: a failure is logged and startup goes
    on, and the old list then lapses once its last heartbeat is stale.
    """
    try:
        await post_worker_heartbeat(worker_id, host_queue, [])
    except Exception:
        logger.warning(
            "Could not withdraw the capabilities a previous process advertised; "
            "they lapse once its last heartbeat is stale",
            exc_info=True,
        )


async def _run_heartbeat_loop(worker_id: str, host_queue: str, wake: asyncio.Event) -> None:
    """Periodically upsert this worker's heartbeat into the registry.

    Runs only while this process has an active per-host worker consuming the
    advertised queue, so shared-worker assignment never pins runs to a queue
    without a consumer.

    Each heartbeat carries the capabilities as they stand when it is sent
    (:func:`_advertised_capabilities`), and one with none is still sent: the
    API replaces the stored list on every heartbeat, so an empty one also
    clears the ``containers`` a previous process under the same worker id
    left behind, and the worker still counts as online meanwhile.

    ``wake`` cuts the wait between heartbeats short. :func:`run_worker` sets
    it when the background attestation of a degraded start ends, so a
    sandbox attested late is advertised at once rather than up to an interval
    later. It is cleared before the capabilities are read, so a wake that
    arrives while a heartbeat is being sent is never lost. This loop is the
    only sender: a heartbeat posted from the attestation itself could be
    overtaken by one this loop read just before, and the API keeps whichever
    lands last.
    """
    advertised: list[str] | None = None
    while True:
        # Read on every beat, so a value changed in Settings -> Platform
        # Configuration applies to the next wait.
        interval = max(1, settings.worker_heartbeat_interval_seconds)
        wake.clear()
        capabilities = _advertised_capabilities()
        if capabilities != advertised:
            logger.info(
                "Worker capabilities advertised",
                extra={
                    "action": "worker_capabilities_advertised",
                    "worker_id": worker_id,
                    "capabilities": capabilities,
                },
            )
            advertised = capabilities
        try:
            await post_worker_heartbeat(worker_id, host_queue, capabilities)
        except Exception:
            logger.warning("Worker heartbeat failed; will retry", exc_info=True)
        # asyncio.timeout, not wait_for: on Python 3.11 wait_for returns
        # instead of raising when it is cancelled just as the wake arrives,
        # and shutdown does exactly that (cancelling the attestation sets the
        # wake right before this loop is cancelled), so the loop would
        # outlive the worker and hold its shutdown open.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(interval):
                await wake.wait()


async def _run_workers(workers: list[Worker], attestation: asyncio.Task[None] | None) -> None:
    """Run the Temporal workers until they stop or the deferred attestation fails.

    ``attestation`` is the background :func:`attest_sandbox_when_reachable`
    task of a degraded start (None when startup attested the sandbox). Its
    success changes nothing here. Its failure shuts the workers down the way
    a shutdown signal does — cancelling ``Worker.run()`` drains them
    gracefully — and is then re-raised, so the worker exits non-zero.
    """
    runs = asyncio.gather(*(worker.run() for worker in workers))
    try:
        if attestation is not None:
            await asyncio.wait([runs, attestation], return_when=asyncio.FIRST_COMPLETED)
            if attestation.done() and not attestation.cancelled():
                failure = attestation.exception()
                if failure is not None:
                    raise failure
        await runs
    finally:
        # Reached with the workers still running only when this task is being
        # cancelled or the attestation failed: stop them before returning.
        if not runs.done():
            runs.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runs


async def run_worker() -> None:
    """Run the Temporal worker.

    Raises :class:`SandboxStartupError` before connecting to Temporal when
    container steps would have no attested sandbox to run on (see
    :func:`require_sandbox_daemon`). After a degraded start the sandbox is
    attested in the background instead, and a daemon that then fails
    attestation stops the workers and raises :class:`SandboxAttestationError`
    (see :func:`attest_sandbox_when_reachable`).
    """
    logger.info(
        "Worker starting",
        extra={
            "action": "worker_starting",
            **get_build_info().log_fields(),
            "temporal_host": settings.temporal_host,
            "namespace": settings.temporal_namespace,
            "task_queue": settings.temporal_task_queue,
        },
    )
    # Platform settings stored in the UI win over this worker's environment.
    # Load them before anything below reads a setting once for good; a
    # background task follows later changes.
    from .platform_settings import (
        follow_platform_settings,
        load_platform_settings_at_startup,
    )

    await load_platform_settings_at_startup()

    # Discover plugin wheels BEFORE any long-lived resource is opened, so a
    # broken wheel fails the boot early and cannot leak a connected Temporal
    # client (discovery errors from load_entry_point_plugins re-raise).
    #
    # Notification providers: built-in destination types plus out-of-tree
    # wheels in the ``hegemony.notification_providers`` entry-point group.
    # Loading is also lazy on first dispatch; doing it here surfaces plugin
    # discovery in the boot logs (a broken plugin is logged and skipped).
    from .notifications.registry import ensure_providers_loaded as _load_notification_providers

    _load_notification_providers()

    # Same for step handlers: this discovers the wheels in the
    # ``hegemony.step_handlers`` group (all handlers are plugin-supplied).
    from packages.core.step_handlers.registry import ensure_handlers_loaded as _load_step_handlers

    _load_step_handlers()

    # And for the execution layer beneath handlers: probes (monitor checks +
    # one-shot probe.* handlers) and device transports. Both load lazily on
    # first use as well; loading here makes a broken wheel visible at boot
    # instead of mid-flow.
    from packages.core.probes import ensure_probes_loaded as _load_probes
    from packages.core.transports import ensure_transports_loaded as _load_transports

    _load_probes()
    _load_transports()

    # A restart keeps the worker id, so withdraw what the previous process
    # advertised before the sandbox wait below (see
    # _withdraw_advertised_capabilities).
    worker_id = resolve_worker_id()
    settings.worker_id = worker_id
    host_queue = host_task_queue_for(worker_id)
    if settings.shared_workspaces_enabled:
        await _withdraw_advertised_capabilities(worker_id, host_queue)

    # Gate on the flow-container sandbox before connecting to Temporal, so a
    # worker that must refuse to start (no sandbox configured, or a daemon
    # that is not the attested one) exits before any poller, janitor, or
    # client exists. The bounded wait also gives a sandbox that is merely
    # late a head start: at host boot there is no compose ordering — see
    # wait_for_sandbox_daemon. Even a disabled wait probes once, so a daemon
    # that answers is always attested (or refused) here. One that did not
    # answer is attested in the background once the workers run, below.
    sandbox_attested = await require_sandbox_daemon()

    # Connect to Temporal
    client = await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace)

    logger.info(
        "Connected to Temporal",
        extra={
            "action": "temporal_connected",
            "temporal_host": settings.temporal_host,
        },
    )

    # Startup cleanup for orphaned containers and workspaces. The docker
    # janitors sweep only a daemon startup attested; after a degraded start
    # the background attestation sweeps once the marker has passed, before
    # it enables container steps (see _sweep_sandbox_daemon).
    from .container_cleanup import cleanup_stale_shared_workspaces, cleanup_stale_workspaces

    if sandbox_attested:
        await _sweep_sandbox_daemon()
    try:
        await cleanup_stale_workspaces()
    except Exception:
        logger.warning("Startup cleanup: failed to clean stale workspaces", exc_info=True)
    try:
        await cleanup_stale_shared_workspaces()
    except Exception:
        logger.warning("Startup cleanup: failed to clean stale shared workspaces", exc_info=True)

    # Self-register env var names (names only; never values) with the API,
    # and re-register on every API down -> up reconnect.
    get_tracker().register_on_reconnect(env_reporter.report_env_keys)
    # Initial report is best-effort: if the API is down at boot, the reconnect
    # hook above (and any periodic re-register) will recover later. Do not let
    # a transient registration failure block the Temporal worker from starting.
    try:
        await env_reporter.report_env_keys()
    except Exception:
        logger.warning(
            "Initial env-key registration failed; continuing without it",
            exc_info=True,
        )

    # Create and run the worker
    activities = list(WORKER_ACTIVITIES)
    worker = Worker(
        client,
        task_queue=settings.temporal_task_queue,
        workflows=[FlowExecutionWorkflow, NotificationDispatchWorkflow],
        activities=activities,
    )

    # Run the heartbeat loop only when a matching host worker exists.
    # Otherwise the API could pin runs to a per-host queue with no consumer
    # (the withdrawal above advertises nothing, so it cannot).
    host_worker: Worker | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    if settings.shared_workspaces_enabled:
        host_worker = Worker(
            client,
            task_queue=host_queue,
            workflows=[FlowExecutionWorkflow, NotificationDispatchWorkflow],
            activities=activities,
        )
        logger.info(
            "Shared workspaces enabled; registering host task queue",
            extra={
                "action": "host_queue_registered",
                "worker_id": worker_id,
                "host_task_queue": host_queue,
            },
        )
    else:
        logger.info(
            "Shared workspaces disabled; host task queue heartbeat not advertised",
            extra={
                "action": "host_queue_not_advertised",
                "worker_id": worker_id,
                "host_task_queue": host_queue,
            },
        )

    logger.info(
        "Worker running",
        extra={
            "action": "worker_running",
            "task_queue": settings.temporal_task_queue,
            "workflows": ["FlowExecutionWorkflow", "NotificationDispatchWorkflow"],
            "activities": [fn.__name__ for fn in WORKER_ACTIVITIES],
        },
    )

    # Run worker with graceful shutdown support
    # Worker.run() already handles shutdown gracefully when cancelled
    # Slow periodic re-register to handle API restarts during quiet periods
    # (e.g. uvicorn --reload in dev) that the connectivity tracker can't see.
    # Created inside the try so cancellation in finally is always paired.
    reregister_task: asyncio.Task[None] | None = None
    attestation_task: asyncio.Task[None] | None = None
    sweep_task: asyncio.Task[None] | None = None
    platform_settings_task: asyncio.Task[None] | None = None
    heartbeat_wake = asyncio.Event()
    try:
        reregister_task = asyncio.create_task(env_reporter.run_periodic_reregister())
        platform_settings_task = asyncio.create_task(follow_platform_settings())
        sweep_task = asyncio.create_task(_run_container_sweep_loop())
        if not sandbox_attested:
            # Degraded start: container steps are refused (container_runtime())
            # until this attests the daemon, however late it answers, and the
            # daemon is swept only once its marker has passed.
            attestation_task = asyncio.create_task(
                attest_sandbox_when_reachable(before_enabling=_sweep_sandbox_daemon)
            )
            # The heartbeat advertises `containers` only once the sandbox is
            # attested: wake it when the attestation ends so the capability
            # goes out at once. It re-reads the attestation itself, so a wake
            # after a failure or a cancellation only sends one more empty list.
            attestation_task.add_done_callback(lambda _task: heartbeat_wake.set())
        workers = [worker]
        if host_worker is not None:
            heartbeat_task = asyncio.create_task(
                _run_heartbeat_loop(worker_id, host_queue, heartbeat_wake)
            )
            workers.append(host_worker)
        await _run_workers(workers, attestation_task)
    except asyncio.CancelledError:
        logger.info(
            "Worker shutdown requested",
            extra={"action": "worker_shutdown_requested"},
        )
        # Worker.run() handles its own shutdown, just re-raise
        raise
    finally:
        # Stop the background sandbox attestation, if it is still probing.
        if attestation_task is not None:
            attestation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await attestation_task
        # Stop the heartbeat loop.
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat_task
        # Stop following the platform settings.
        if platform_settings_task is not None:
            platform_settings_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await platform_settings_task
        # Stop the container sweep.
        if sweep_task is not None:
            sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sweep_task
        # Stop the periodic env-key re-register loop.
        if reregister_task is not None:
            reregister_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reregister_task
        # Best-effort deregister our env-key entry from the API.
        try:
            await env_reporter.deregister()
        except Exception:
            logger.info("env_reporter.deregister raised; ignoring", exc_info=True)
        # Close the Temporal client's underlying service connection
        # Handle both modern SDK (client.close()) and older SDK (service_client.close())
        # Using getattr since we're doing runtime duck-typing
        close_method = getattr(client, "close", None)
        if close_method is not None and callable(close_method):
            await close_method()
        elif hasattr(client, "service_client"):
            service_client = getattr(client, "service_client", None)
            if service_client is not None and hasattr(service_client, "close"):
                await service_client.close()
        logger.info(
            "Temporal client closed",
            extra={"action": "temporal_client_closed"},
        )
        # Close the shared HTTP client to prevent connection leaks
        await _close_http_client()
        logger.info(
            "HTTP client closed",
            extra={"action": "http_client_closed"},
        )


async def run_with_signal_handling() -> None:
    """Run worker with signal handling for graceful shutdown."""
    shutdown_event = asyncio.Event()
    worker_task: asyncio.Task | None = None

    def signal_handler(sig: signal.Signals) -> None:
        """Handle shutdown signals."""
        logger.info(
            "Received shutdown signal",
            extra={"action": "shutdown_signal", "signal": sig.name},
        )
        shutdown_event.set()
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()

    loop = asyncio.get_running_loop()
    # Calls libraries offload to the default executor keep the step's
    # context, so what they log is masked like the step's own lines.
    loop.set_default_executor(StepContextExecutor(thread_name_prefix="asyncio"))

    # Set up signal handlers
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda s=sig: signal_handler(s))
        except NotImplementedError:
            # Windows doesn't support add_signal_handler for SIGTERM
            # Fall back to signal.signal for basic handling
            signal.signal(sig, lambda s, f, sig=sig: signal_handler(sig))

    # Run the worker
    worker_task = asyncio.create_task(run_worker())

    try:
        await worker_task
    except asyncio.CancelledError:
        logger.info(
            "Worker task cancelled, shutting down gracefully",
            extra={"action": "worker_graceful_shutdown"},
        )
    except SandboxAttestationError as e:
        # The startup refusal, found late: one clear line, no traceback.
        logger.critical(
            f"Worker stopped: {e}",
            extra={"action": "worker_sandbox_attestation_failed", "error": str(e)},
        )
        raise
    except SandboxStartupError as e:
        # A configuration refusal, not a crash: one clear line, no traceback.
        logger.critical(
            f"Worker refused to start: {e}",
            extra={"action": "worker_sandbox_refused", "error": str(e)},
        )
        raise
    except Exception as e:
        logger.exception(
            "Worker crashed with exception",
            extra={"action": "worker_crash", "error": str(e)},
        )
        raise

    logger.info("Worker shutdown complete", extra={"action": "worker_stopped"})


def main() -> None:
    """Entry point for the worker with signal handling."""
    try:
        asyncio.run(run_with_signal_handling())
    except KeyboardInterrupt:
        # Handle Ctrl+C gracefully
        logger.info("Worker interrupted by user")
        sys.exit(0)
    except SandboxStartupError:
        # Already logged by run_with_signal_handling (SandboxAttestationError,
        # the same refusal found after a degraded start, included). Non-zero
        # so the container shows as failed and its restart policy keeps
        # retrying.
        sys.exit(1)


if __name__ == "__main__":
    main()
