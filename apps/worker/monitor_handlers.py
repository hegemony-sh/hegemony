# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Background connectivity-monitor machinery (host-owned).

``MonitorManager`` runs long-running monitors that continuously probe targets
during a flow run and emit samples to the API. The ``monitor.*`` step handlers
themselves live out-of-tree in the ``hegemony-steps-monitor`` wheel and drive
this manager through ``HandlerServices.start_monitor`` / ``stop_monitor``; the
manager and the graph engine's monitor-node semantics (until-join, run cleanup)
stay host-side.

A monitor runs in the memory of the worker that started it and is keyed by the
step run that started it, so a monitor step in a loop starts one monitor per
pass. The workflow's stop, pause and resume activities can run on any worker:
what they cannot reach in their own process they write to the monitor's row,
and the loop running the monitor reads that row every
:data:`RECORD_CHECK_INTERVAL_SECONDS` and follows it.
"""

import asyncio
import contextlib
import hashlib
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

import httpx

from packages.core.enums import (
    MonitorCheckId,
    MonitorStatus,
    MonitorTargetType,
)
from packages.core.retry_after import MAX_RETRY_AFTER_SECONDS, rate_limit_wait
from packages.core.service_auth import RETRY_SECONDS as LOGIN_RETRY_SECONDS, ServiceLoginError
from packages.core.settings import get_settings

from .api_utils import IDEMPOTENCY_KEY_HEADER, _wait_for_first_request, internal_auth

# Probe implementations come from the hegemony.probes registry (probe wheels);
# this adapter maps MonitorCheckId -> probe and returns a CheckResult.
from .checks import (
    CheckResult,
    execute_check,
)

logger = logging.getLogger(__name__)

#: How often a monitor loop reads its row for a stop, pause or resume written
#: by another worker (or by the run's end). Also bounds how long a loop with a
#: long interval sleeps between reads.
RECORD_CHECK_INTERVAL_SECONDS = 5.0

#: How often a paused loop checks for a local resume or stop.
_PAUSE_POLL_SECONDS = 0.5

#: Row statuses that mean the monitor is over, whoever wrote them.
_ENDED_STATUSES = frozenset({MonitorStatus.STOPPED, MonitorStatus.COMPLETED, MonitorStatus.FAILED})

#: Row statuses of a monitor that has not ended.
_LIVE_STATUSES = (MonitorStatus.PENDING, MonitorStatus.RUNNING, MonitorStatus.PAUSED)

#: Stop reason of a loop cancelled with no stop asked for: the worker running
#: it is shutting down, and the event loop cancels the tasks still running.
WORKER_SHUTDOWN = "worker_shutdown"

#: Why a monitor the worker's shutdown interrupted ended, as its step reports it.
_INTERRUPTED = "the worker running it shut down before the monitor finished"

#: Stop reason of a loop that raised: the monitor failed, not its probes.
LOOP_FAILED = "exception"

#: How much of a loop's exception its step's error repeats.
_FAILURE_TEXT_LIMIT = 300

#: Waits between attempts at a monitor's end writes (its record's final
#: status, its step's close), so a short API outage, such as a restart, does
#: not lose them.
_END_WRITE_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0)

#: How long a stop waits for the monitor's loop to end it before cancelling
#: the loop and ending the monitor itself.
_STOP_WAIT_SECONDS = 10.0

#: API answers worth another attempt: it is restarting or overloaded.
_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

_T = TypeVar("_T")


def _is_transient(exc: httpx.HTTPError) -> bool:
    """Whether a failed API call may succeed if made again shortly."""
    if isinstance(exc, ServiceLoginError):
        return exc.transient
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _TRANSIENT_STATUS_CODES
    return isinstance(exc, httpx.TransportError)


def _end_write_key(state: "MonitorState", write: str) -> str:
    """The ``Idempotency-Key`` of one of a monitor's end writes.

    The same for every try of that write, whichever path makes it (the loop,
    or a stop's fallback after it waited too long), so the API applies it
    once. The ids are hashed: a monitor id may
    hold characters a key cannot (spaces, non-ASCII).
    """
    ids = hashlib.sha256(f"{state.monitor_id}\0{state.step_run_id}".encode()).hexdigest()
    return f"monitor:{ids[:40]}:{write}"


def _written_elsewhere(resp: Any) -> bool:
    """The API is still processing this end write's key for the other path.

    The loop and a stop's fallback can both make an end write. The caller waits for that request's answer with the same key; only a
    success counts as written, since a first request that fails frees the key.
    """
    return (
        getattr(resp, "status_code", None) == 503
        and str(getattr(resp, "headers", {}).get("Idempotent-In-Progress", "")).lower() == "true"
    )


async def _with_end_write_retries(write: Callable[[], Awaitable[_T]], what: str) -> _T:
    """Make one of a monitor's end writes, again after a transient API failure."""
    for delay in _END_WRITE_RETRY_DELAYS_SECONDS:
        try:
            return await write()
        except ServiceLoginError as exc:
            # Keycloak briefly unreachable is retried like the API, but no
            # sooner than the login's own pause allows; a refused or missing
            # credential is not retried.
            if not exc.transient:
                raise
            asked = min(exc.retry_after or 0.0, MAX_RETRY_AFTER_SECONDS)
            delay = max(delay, LOGIN_RETRY_SECONDS, asked)
            logger.warning(f"Could not log in to record {what}, retrying in {delay}s: {exc}")
        except httpx.HTTPError as exc:
            if not _is_transient(exc):
                raise
            asked = rate_limit_wait(getattr(exc, "response", None))
            if asked is not None:
                if asked > MAX_RETRY_AFTER_SECONDS:
                    raise
                delay = max(delay, asked)
            logger.warning(f"Could not record {what}, retrying in {delay}s: {exc}")
        await asyncio.sleep(delay)
    return await write()


@dataclass(frozen=True)
class MonitorFailure:
    """Why a monitor's step fails: how the monitor ended, and the reason."""

    ended: str
    reason: str


#: The worker running the monitor shut down before the monitor finished.
SHUTDOWN_FAILURE = MonitorFailure("interrupted", _INTERRUPTED)

# Global monitor manager (initialized per worker)
_monitor_manager: "MonitorManager | None" = None


def get_monitor_manager() -> "MonitorManager":
    """Get or create the global monitor manager."""
    global _monitor_manager
    if _monitor_manager is None:
        _monitor_manager = MonitorManager()
    return _monitor_manager


@dataclass
class ResolvedTarget:
    """A resolved target address for monitoring."""

    instance_id: str
    selector_index: int
    selector_type: MonitorTargetType
    role: str | None
    device_id: str | None
    address: str
    # Set by the flow egress gate at monitor start (the loop's task carries a
    # frozen copy of the step's policy context, so the verdict is taken once,
    # where the binding is unambiguous): a blocked target is never dialed and
    # reports a failed ``policy_denied`` sample every tick — kernel parity with
    # a container whose packets to a denied address are dropped while it runs.
    policy_denial: str | None = None


def resolved_target_from_dict(data: dict[str, Any]) -> ResolvedTarget:
    """Build a :class:`ResolvedTarget` from a monitor wheel's plain target dict.

    The ``monitor.*`` handler wheel resolves targets to dicts with a string
    ``selector_type`` (``"role"``/``"ip"``); the host maps it to the enum here.
    """
    return ResolvedTarget(
        instance_id=data["instance_id"],
        selector_index=data["selector_index"],
        selector_type=MonitorTargetType(data["selector_type"]),
        role=data.get("role"),
        device_id=data.get("device_id"),
        address=data["address"],
    )


# A URL carrying userinfo ("scheme://user:pass@host:port"). Matched greedily up
# to the LAST "@" so a password containing "/" or "@" (legal, and what breaks
# naive urlsplit parsing) is still fully covered. Over-redacting a credential-
# less URL that happens to carry "@" in its path is the safe direction here:
# this only rewrites the copy persisted for display.
_URL_USERINFO_RE = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<userinfo>.+)@(?P<host>[^@]*)$"
)


def redact_url_credentials(value: str) -> str:
    """Replace a URL's userinfo with ``***``; other strings pass through."""
    match = _URL_USERINFO_RE.match(value)
    if not match:
        return value
    return f"{match['scheme']}***@{match['host']}"


def redact_monitor_config(config: Any) -> Any:
    """Deep copy of ``config`` with credentials stripped from URL values.

    Monitor config is persisted verbatim (``monitors.config_json``) and served
    by the monitors read API to any principal that can read the run — no
    secret-read permission involved. Template refs are resolved *before* the
    handler runs, so a field like ``socks_proxy``
    (``socks5://user:{{ secret(...) }}@dind:1080``) reaches this layer holding
    a plaintext bastion password. Redact at the persistence boundary rather
    than per known field name, so any future credential-bearing URL is covered
    too. The live options dict handed to the probe layer keeps the full URL.
    """
    if isinstance(config, dict):
        return {key: redact_monitor_config(value) for key, value in config.items()}
    if isinstance(config, list):
        return [redact_monitor_config(item) for item in config]
    if isinstance(config, str):
        return redact_url_credentials(config)
    return config


def format_monitor_egress_report(state: "MonitorState") -> str | None:
    """End-of-monitor egress statistics, or None when nothing was blocked.

    The per-tick ``policy_denied`` samples carry the denial detail live; this
    is the summary a reader sees next to "Monitor completed" — how much of the
    monitor's probing the flow egress policy actually blocked, per target.
    """
    if not state.policy_denied_samples:
        return None
    denial_by_address = {t.address: t.policy_denial for t in state.targets if t.policy_denial}
    details = []
    for address, count in state.policy_denied_samples.items():
        denial = denial_by_address.get(address) or "refused by the flow egress policy"
        # The stored denial is the full gate message; keep the rule part.
        reason = denial.split("refused by the flow egress policy: ", 1)[-1]
        details.append(f"{address}: {count}x blocked ({reason})")
    blocked = sum(state.policy_denied_samples.values())
    return (
        f"Egress report [monitor '{state.monitor_id}']: {blocked} of {state.total_samples} "
        f"probe(s) blocked by the flow egress policy — " + "; ".join(details)
    )


@dataclass
class MonitorState:
    """State for a running monitor."""

    key: str  # run_id:monitor_id, plus :step_run_id when a step run started it
    monitor_db_id: str
    run_id: str
    step_id: str | None
    step_run_id: str | None  # Database ID of StepRun - for updating status on completion
    monitor_id: str
    phase: str | None  # Phase from handler context (PREPARE, IMPLEMENTATION, VERIFY, etc.)
    check_id: MonitorCheckId
    targets: list[ResolvedTarget]
    interval_ms: int
    options: dict[str, Any]
    # Schedule info
    schedule_mode: str = "count"  # count, duration, or until_join
    max_count: int | None = None
    duration_sec: float | None = None
    started_at: datetime | None = None
    # Runtime state
    task: asyncio.Task | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)  # When set = paused
    # Reason for stopping: manual, count_limit, duration_limit, join_fired,
    # worker_shutdown, ...
    stop_reason: str | None = None
    # How the loop decided the monitor ends, and how far its end writes got:
    # a stop that has to cancel the loop finishes from here, without
    # changing the outcome or repeating a write that was made.
    end_status: MonitorStatus | None = None
    end_failure: MonitorFailure | None = None
    end_recorded: bool = False
    step_closed: bool = False
    # Held by a stop that finishes the end itself, so two stops of the same
    # monitor do not both make its end writes.
    end_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    total_ticks: int = 0
    total_samples: int = 0
    # Samples short-circuited by the flow egress policy, per target address —
    # the statistics behind the end-of-monitor egress report.
    policy_denied_samples: dict[str, int] = field(default_factory=dict)
    # Event-loop time the loop last read its row (see _follow_record).
    record_checked_at: float = 0.0
    # Bumped by every local pause/resume, so a row read that raced one is
    # not applied over it.
    local_changes: int = 0
    # Paused/running as a local pause or resume set it when the row could not
    # be written then, and when that pause or resume was asked for. Until the
    # loop has written it, the row's own paused/running is older than the
    # local state and is not followed — unless a later request is recorded.
    unsynced_status: MonitorStatus | None = None
    unsynced_requested_at: datetime | None = None


class MonitorManager:
    """Manages running connectivity monitors.

    Monitors are background tasks that periodically probe targets
    and emit samples. Each monitor runs until explicitly stopped
    or until the workflow completes.
    """

    def __init__(self) -> None:
        self._monitors: dict[str, MonitorState] = {}
        self._http_client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create the HTTP client; it sets a current service token on each request."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=30.0, auth=internal_auth())
        return self._http_client

    def _make_key(self, run_id: str, monitor_id: str, step_run_id: str | None = None) -> str:
        """Create the lookup key: one monitor per run, id and starting step run.

        A monitor step in a loop starts one monitor per pass under the same
        ``monitor_id`` (the node id by default); the step run tells them apart.
        """
        if step_run_id is None:
            return f"{run_id}:{monitor_id}"
        return f"{run_id}:{monitor_id}:{step_run_id}"

    @staticmethod
    def _is_live(state: MonitorState) -> bool:
        """Whether the monitor's loop runs and has not been told to stop."""
        return state.task is not None and not state.task.done() and not state.stop_event.is_set()

    def _matching(
        self,
        *,
        run_id: str | None,
        monitor_id: str | None,
        step_run_id: str | None,
    ) -> list[MonitorState]:
        """Running monitors that match every filter given."""
        return [
            state
            for state in self._monitors.values()
            if (run_id is None or state.run_id == run_id)
            and (monitor_id is None or state.monitor_id == monitor_id)
            and (step_run_id is None or state.step_run_id == step_run_id)
        ]

    async def start_monitor(
        self,
        run_id: str,
        step_id: str | None,
        step_run_id: str | None,
        config: dict[str, Any],
        resolved_targets: list[ResolvedTarget],
        phase: str | None = None,
    ) -> str:
        """Start a new monitor.

        Args:
            run_id: Workflow run ID.
            step_id: Step ID that started this monitor (optional).
            step_run_id: Database ID of StepRun (for status updates on completion).
            config: Monitor configuration from flow.
            resolved_targets: Pre-resolved target addresses.
            phase: Phase from handler context (PREPARE, IMPLEMENTATION, etc.).

        Returns:
            Database ID of the created monitor.
        """
        monitor_id = config["monitor_id"]
        key = self._make_key(run_id, monitor_id, step_run_id)

        existing = self._monitors.get(key)
        if existing is not None and self._is_live(existing):
            if step_run_id is not None:
                # A retry of the step run that started it: the monitor is
                # already running, so starting it is done.
                logger.info(f"Monitor {monitor_id} already running for step run {step_run_id}")
                return existing.monitor_db_id
            raise ValueError(f"Monitor already running: {monitor_id} (run={run_id})")
        if existing is not None:
            # Its loop has ended or is ending (a failed finalization can leave
            # the entry behind): start afresh rather than report a dead one.
            logger.info(f"Monitor {monitor_id}: replacing an entry whose loop is not running")
            self._monitors.pop(key, None)

        check_id = MonitorCheckId(config["check_id"])

        # Create monitor record in API
        monitor_db_id = await self._create_monitor_record(
            run_id=run_id,
            step_id=step_id,
            config=config,
            resolved_targets=resolved_targets,
            step_run_id=step_run_id,
        )

        # Extract schedule and options
        schedule = config.get("schedule", {})
        interval_ms = schedule.get("interval_ms", 5000)
        schedule_mode = schedule.get("schedule_mode", "count")
        max_count = schedule.get("count") if schedule_mode == "count" else None
        duration_sec = schedule.get("duration_s") if schedule_mode == "duration" else None

        # Get check-specific options from 'options' key or fallback to check_id key
        check_options = config.get("options", {}) or config.get(check_id.value, {}) or {}

        # Create state
        state = MonitorState(
            key=key,
            monitor_db_id=monitor_db_id,
            run_id=run_id,
            step_id=step_id,
            step_run_id=step_run_id,
            monitor_id=monitor_id,
            phase=phase,
            check_id=check_id,
            targets=resolved_targets,
            interval_ms=interval_ms,
            options=check_options,
            schedule_mode=schedule_mode,
            max_count=max_count,
            duration_sec=duration_sec,
            started_at=datetime.now(UTC),
        )

        # Registered before the row says running, so a stop or pause arriving
        # meanwhile finds it; the loop starts only once the row has answered.
        self._monitors[key] = state

        # Update status to running — only from pending, so a stop that reached
        # the new row first stands, and the loop then never probes.
        try:
            status = await self._update_monitor_status(
                monitor_db_id,
                MonitorStatus.RUNNING,
                if_status_in=(MonitorStatus.PENDING,),
                started=True,
            )
        except BaseException:  # also a cancelled start: leave no entry behind
            if self._monitors.get(key) is state:
                del self._monitors[key]
            raise
        if status in _ENDED_STATUSES:
            logger.info(
                f"Monitor {monitor_id} was stopped before it started (row is {status.value})"
            )
            state.stop_reason = "stopped_externally"
            state.stop_event.set()

        # Start background task
        state.task = asyncio.create_task(
            self._monitor_loop(state),
            name=f"monitor-{monitor_id}",
        )

        blocked = sum(1 for t in resolved_targets if t.policy_denial)
        logger.info(
            f"Started monitor {monitor_id} (db_id={monitor_db_id}) "
            f"with {len(resolved_targets)} targets"
            + (f" ({blocked} blocked by the flow egress policy)" if blocked else "")
            + f", interval={interval_ms}ms"
        )

        return monitor_db_id

    async def stop_monitor(
        self,
        monitor_id: str | None,
        run_id: str | None = None,
        reason: str = "manual",
        *,
        step_run_id: str | None = None,
    ) -> bool:
        """Stop running monitors on this worker.

        Args:
            monitor_id: Monitor ID to stop (every match when several runs, or
                several passes of a loop, share it). None with ``step_run_id``.
            run_id: Only monitors of this run. If None, matches in every run.
            reason: Reason for stopping (manual, run_completed, step_completed, etc.).
            step_run_id: Only the monitors this step run started.

        Returns:
            True if a monitor was stopped, False if none matched.
        """
        if monitor_id is None and step_run_id is None:
            raise ValueError("stop_monitor needs a monitor_id or a step_run_id")
        states = self._matching(run_id=run_id, monitor_id=monitor_id, step_run_id=step_run_id)
        if not states:
            # Normal when another worker runs it: stop_everywhere then marks its row.
            logger.info(
                f"Monitor {monitor_id or ''} (step run {step_run_id}) not running on this worker"
            )
            return False
        for state in states:
            await self._stop_state(state, reason)
        return True

    async def _stop_state(self, state: MonitorState, reason: str) -> None:
        """Signal one local monitor to stop and wait for its loop to finalize it."""
        # Set stop reason for finalization logic
        state.stop_reason = reason

        # Signal stop - the loop will exit and handle finalization
        state.stop_event.set()
        logger.info(f"Stop signal sent to monitor {state.monitor_id} (key={state.key})")

        # Wait for task to finish gracefully (don't cancel - let it complete the callback)
        if state.task and not state.task.done():
            try:
                await asyncio.wait_for(state.task, timeout=_STOP_WAIT_SECONDS)
                logger.info(f"Monitor {state.monitor_id} task completed gracefully")
                return
            except TimeoutError:
                # Only cancel if it doesn't stop gracefully
                logger.warning(f"Monitor {state.monitor_id} didn't stop gracefully, cancelling")
                state.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await state.task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise  # this stop itself is being cancelled
                # Another stop of the same monitor gave up waiting and
                # cancelled the loop: finish the end with it, below.
                logger.info(f"Monitor {state.monitor_id} was cancelled by another stop")
            # The loop's own end was cut short (its end writes may still have
            # been waiting out an API or login outage): finish it here with
            # the outcome the loop decided (a stop, if it decided none), and
            # only the writes it did not make.
            async with state.end_lock:
                if not state.end_recorded:
                    try:
                        await self._end_record(state)
                    except Exception as exc:
                        logger.error(f"Monitor {state.monitor_id}: its end was not recorded: {exc}")
                if state.step_run_id and not state.step_closed:
                    await self._complete_step_on_monitor_end(state, failure=state.end_failure)
                    state.step_closed = True

    async def stop_everywhere(
        self,
        run_id: str,
        *,
        reason: str,
        monitor_id: str | None = None,
        step_run_id: str | None = None,
        without_step_run: bool = False,
    ) -> bool:
        """Stop a run's matching monitors, whichever worker runs them.

        Monitors on this worker stop at once; then the matching rows are marked
        stopped, which the worker running any other match follows within
        :data:`RECORD_CHECK_INTERVAL_SECONDS` (rows of monitors stopped here are
        already final and stay as they are). ``without_step_run`` narrows the
        match to monitors that recorded no step run.

        Returns:
            Whether any monitor was stopped, here or through its row.

        Raises:
            httpx.HTTPError, ServiceLoginError: the rows could not be marked
                (the API or the worker's Keycloak login failed) and no monitor
                stopped here.
        """
        if without_step_run:
            states = [
                state
                for state in self._matching(run_id=run_id, monitor_id=monitor_id, step_run_id=None)
                if state.step_run_id is None
            ]
            for state in states:
                await self._stop_state(state, reason)
            stopped = bool(states)
        else:
            stopped = await self.stop_monitor(
                monitor_id, run_id=run_id, reason=reason, step_run_id=step_run_id
            )
        try:
            marked = await self.set_run_records_status(
                run_id,
                MonitorStatus.STOPPED,
                step_run_id=step_run_id,
                monitor_id=monitor_id,
                without_step_run=without_step_run,
            )
        except httpx.HTTPError as exc:
            if not stopped:
                raise
            logger.warning(
                f"Stopped monitors locally, but could not mark rows of run {run_id}: {exc}"
            )
            marked = 0
        if marked:
            logger.info(
                f"Marked {marked} monitor row(s) of run {run_id} stopped for the workers "
                f"running them (monitor={monitor_id}, step run={step_run_id})"
            )
        return stopped or marked > 0

    async def set_run_records_status(
        self,
        run_id: str,
        status: MonitorStatus,
        *,
        step_run_id: str | None = None,
        monitor_id: str | None = None,
        without_step_run: bool = False,
        requested_at: datetime | None = None,
    ) -> int:
        """Move a run's monitor rows to ``status`` (stopped, paused or running).

        Only rows in a state the change applies to move (see
        ``POST /api/v1/monitors/set-status-for-run``). ``requested_at`` orders
        a pause or resume against others: it is recorded on the rows, and a
        row with a later one recorded keeps its status. Returns how many moved.

        Raises:
            httpx.HTTPError: the API could not be reached or refused the change.
        """
        client = await self._get_client()
        api_base_url = get_settings().api_base_url
        payload: dict[str, Any] = {"status": status.value}
        if step_run_id is not None:
            payload["step_run_id"] = step_run_id
        if monitor_id is not None:
            payload["monitor_id"] = monitor_id
        if without_step_run:
            payload["without_step_run"] = True
        if requested_at is not None:
            payload["requested_at"] = requested_at.isoformat()
        resp = await client.post(
            f"{api_base_url}/api/v1/monitors/set-status-for-run/{run_id}", json=payload
        )
        resp.raise_for_status()
        return int(resp.json().get("updated", 0))

    async def stop_all_for_run(self, run_id: str) -> int:
        """Stop all monitors for a workflow run.

        Args:
            run_id: Workflow run ID.

        Returns:
            Number of monitors stopped.
        """
        states = self._matching(run_id=run_id, monitor_id=None, step_run_id=None)
        for state in states:
            await self._stop_state(state, "run_completed")
        return len(states)

    async def pause_all_for_run(
        self,
        run_id: str,
        *,
        record_written: bool = True,
        requested_at: datetime | None = None,
    ) -> int:
        """Pause all monitors for a workflow run on this worker.

        Paused monitors stop collecting samples until resumed.
        Called when a workflow enters a wait state (approval, sleep with pause_monitors).

        Args:
            run_id: Workflow run ID.
            record_written: Whether the run's rows were marked paused already
                (:meth:`set_run_records_status`). When they could not be, each
                monitor writes its own row once the API answers, and does not
                follow the row's older status meanwhile.
            requested_at: When the pause was asked for; a row with a later
                pause or resume recorded wins over this one's late write.

        Returns:
            Number of monitors paused.
        """
        return self._set_local_pause(
            run_id, paused=True, record_written=record_written, requested_at=requested_at
        )

    async def resume_all_for_run(
        self,
        run_id: str,
        *,
        record_written: bool = True,
        requested_at: datetime | None = None,
    ) -> int:
        """Resume all paused monitors for a workflow run on this worker.

        Called when a workflow exits a wait state (approval approved, sleep completed, resume signal).

        Args:
            run_id: Workflow run ID.
            record_written: As for :meth:`pause_all_for_run`.
            requested_at: As for :meth:`pause_all_for_run`.

        Returns:
            Number of monitors resumed.
        """
        return self._set_local_pause(
            run_id, paused=False, record_written=record_written, requested_at=requested_at
        )

    def _set_local_pause(
        self,
        run_id: str,
        *,
        paused: bool,
        record_written: bool,
        requested_at: datetime | None,
    ) -> int:
        """Pause or resume this worker's monitors of a run; returns how many changed."""
        status = MonitorStatus.PAUSED if paused else MonitorStatus.RUNNING
        count = 0
        for state in self._matching(run_id=run_id, monitor_id=None, step_run_id=None):
            state.local_changes += 1
            state.unsynced_status = None if record_written else status
            state.unsynced_requested_at = None if record_written else requested_at
            if state.pause_event.is_set() == paused:
                continue
            if paused:
                state.pause_event.set()
            else:
                state.pause_event.clear()
            logger.info(
                f"{'Paused' if paused else 'Resumed'} monitor {state.monitor_id} for run {run_id}"
                + ("" if record_written else " (its row is written once the API answers)")
            )
            count += 1
        return count

    async def _monitor_loop(self, state: MonitorState) -> None:
        """Background loop that runs probes at the configured interval."""
        logger.info(
            f"Monitor loop started: {state.monitor_id}, interval={state.interval_ms}ms, mode={state.schedule_mode}"
        )

        loop = asyncio.get_running_loop()
        interval_sec = state.interval_ms / 1000.0
        terminal_status: MonitorStatus | None = None
        failure: MonitorFailure | None = None
        # The row was just written by start_monitor; first read one check
        # interval from now.
        state.record_checked_at = loop.time()

        try:
            while not state.stop_event.is_set():
                # Follow a stop or pause written to the row elsewhere (another
                # worker's activity, the run's end, the run's deletion).
                await self._follow_record(state)
                if state.stop_event.is_set():
                    break

                # Wait if paused (approval, sleep step, or workflow pause)
                if state.pause_event.is_set():
                    logger.info(f"Monitor {state.monitor_id} is paused, waiting for resume...")
                    # Wait until unpaused or stopped, here or through the row
                    while state.pause_event.is_set() and not state.stop_event.is_set():
                        await self._wait_for_stop(state, _PAUSE_POLL_SECONDS)
                        await self._follow_record(state)
                    if state.stop_event.is_set():
                        break
                    logger.info(f"Monitor {state.monitor_id} resumed")

                # Check schedule limits before running probe
                if state.schedule_mode == "count" and state.max_count is not None:
                    if state.total_ticks >= state.max_count:
                        logger.info(
                            f"Monitor {state.monitor_id} reached count limit ({state.max_count})"
                        )
                        state.stop_reason = state.stop_reason or "count_limit"
                        terminal_status = MonitorStatus.COMPLETED
                        break
                elif (
                    state.schedule_mode == "duration"
                    and state.duration_sec is not None
                    and state.started_at
                ):
                    elapsed = (datetime.now(UTC) - state.started_at).total_seconds()
                    if elapsed >= state.duration_sec:
                        logger.info(
                            f"Monitor {state.monitor_id} reached duration limit ({state.duration_sec}s)"
                        )
                        state.stop_reason = state.stop_reason or "duration_limit"
                        terminal_status = MonitorStatus.COMPLETED
                        break

                next_tick = loop.time() + interval_sec
                state.total_ticks += 1

                logger.info(f"Monitor {state.monitor_id} tick {state.total_ticks}")

                # Run all probes concurrently
                probe_tasks = [self._probe_target(state, target) for target in state.targets]
                results = await asyncio.gather(*probe_tasks, return_exceptions=True)

                # Process results and emit samples
                samples = []
                for target, result in zip(state.targets, results, strict=False):
                    if isinstance(result, Exception):
                        logger.error(f"Probe exception for {target.address}: {result}")
                        check_result = CheckResult(
                            ok=False,
                            error_kind="exception",
                            error_detail=str(result),
                        )
                    else:
                        check_result = result

                    sample = self._build_sample(state, target, check_result)
                    samples.append(sample)
                    state.total_samples += 1
                    if check_result.error_kind == "policy_denied":
                        state.policy_denied_samples[target.address] = (
                            state.policy_denied_samples.get(target.address, 0) + 1
                        )

                # Emit samples to API
                if samples:
                    await self._emit_samples(samples)
                    logger.info(f"Monitor {state.monitor_id} emitted {len(samples)} samples")

                # Wait for next tick, reading the row on the way so a long
                # interval does not delay a stop or pause written elsewhere.
                while not state.stop_event.is_set() and not state.pause_event.is_set():
                    remaining = next_tick - loop.time()
                    if remaining <= 0:
                        break
                    await self._wait_for_stop(state, min(remaining, RECORD_CHECK_INTERVAL_SECONDS))
                    await self._follow_record(state)
        except asyncio.CancelledError:
            if not state.stop_event.is_set():
                # Cancelled with no stop asked for: the worker is shutting
                # down. The monitor did not finish, so it must not be
                # recorded as completed, nor its step as a success.
                logger.warning(
                    f"Monitor {state.monitor_id} interrupted: the worker is shutting down"
                )
                state.stop_reason = WORKER_SHUTDOWN
                terminal_status = MonitorStatus.FAILED
                failure = SHUTDOWN_FAILURE
            raise
        except Exception as e:
            logger.exception(f"Monitor {state.monitor_id} loop failed: {e}")
            terminal_status = MonitorStatus.FAILED
            state.stop_reason = state.stop_reason or LOOP_FAILED
            failure = MonitorFailure(
                "failed",
                f"its sampling loop raised {type(e).__name__}: {e}"[:_FAILURE_TEXT_LIMIT],
            )
        finally:
            logger.info(
                f"Monitor loop ended: {state.monitor_id}, total_samples={state.total_samples}"
            )

            # Determine terminal status if not already set
            if terminal_status is None:
                if state.stop_event.is_set():
                    # Stopped externally - check if it was a "natural" completion
                    if state.stop_reason in ("run_completed", "step_completed"):
                        terminal_status = MonitorStatus.COMPLETED
                    else:
                        terminal_status = MonitorStatus.STOPPED
                else:
                    # Loop exited without stop_event - shouldn't happen, treat as completed
                    terminal_status = MonitorStatus.COMPLETED

            state.end_status = terminal_status
            state.end_failure = failure
            try:
                await self._end_record(state)
            except Exception as exc:
                # The monitor has ended all the same: its step is closed below.
                logger.error(f"Monitor {state.monitor_id}: its end was not recorded: {exc}")

            # Close the step via API when the monitor ends: a success, or a
            # failure when the worker's shutdown interrupted it or its loop
            # raised
            if state.step_run_id:
                await self._complete_step_on_monitor_end(state, failure=state.end_failure)
                state.step_closed = True

    async def _end_record(self, state: MonitorState) -> None:
        """Write the monitor's end as the loop decided it (``state.end_status``)."""
        if state.end_status == MonitorStatus.FAILED:
            # Failed (the worker shut down, or the loop raised) only while the
            # row is live, in one conditional update: a stop written elsewhere
            # (a join, the run's end) stands, whether it landed before the
            # failure or while it is recorded.
            row_status = await self._finalize(
                state, MonitorStatus.FAILED, if_status_in=_LIVE_STATUSES
            )
            if row_status in _ENDED_STATUSES and row_status != MonitorStatus.FAILED:
                self._stop_externally(state, row_status)
                await self._record_totals(state, row_status)
                state.end_failure = None
        else:
            await self._finalize(state, state.end_status or MonitorStatus.STOPPED)
        state.end_recorded = True

    @staticmethod
    async def _wait_for_stop(state: MonitorState, timeout: float) -> None:
        """Sleep up to ``timeout`` seconds, waking early when the monitor is stopped."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(state.stop_event.wait(), timeout=timeout)

    async def _follow_record(self, state: MonitorState) -> None:
        """Apply a stop, pause or resume written to the monitor's row elsewhere.

        Reads the row at most every :data:`RECORD_CHECK_INTERVAL_SECONDS`. An
        ended (or deleted) row stops the loop like a local stop, always.
        ``paused`` and ``running`` pause and resume it — unless a local pause
        or resume raced the read (the next read decides), or could not write
        the row: then the loop writes the local state to the row first.
        """
        now = asyncio.get_running_loop().time()
        if now - state.record_checked_at < RECORD_CHECK_INTERVAL_SECONDS:
            return
        state.record_checked_at = now
        local_changes = state.local_changes
        status = await self._read_record_status(state)
        if status is None or state.stop_event.is_set():
            return
        if status in _ENDED_STATUSES:
            self._stop_externally(state, status)
            return
        if state.local_changes != local_changes:
            return
        if state.unsynced_status is not None:
            await self._write_unsynced_status(state, status)
        elif status == MonitorStatus.PAUSED and not state.pause_event.is_set():
            logger.info(f"Monitor {state.monitor_id} paused through its row")
            state.pause_event.set()
        elif status == MonitorStatus.RUNNING and state.pause_event.is_set():
            logger.info(f"Monitor {state.monitor_id} resumed through its row")
            state.pause_event.clear()

    @staticmethod
    def _stop_externally(state: MonitorState, status: MonitorStatus) -> None:
        """Stop the loop because its row says the monitor has ended."""
        logger.info(f"Monitor {state.monitor_id} was stopped externally (row is {status.value})")
        state.stop_reason = "stopped_externally"
        state.stop_event.set()

    async def _write_unsynced_status(self, state: MonitorState, row_status: MonitorStatus) -> None:
        """Write the paused/running state a local pause or resume could not write.

        The write carries when that pause or resume was asked for, and the API
        refuses it when a later one is recorded on the row (one handled by
        another worker meanwhile, even one that changed nothing here): the
        loop then drops its own and takes the row's status.
        """
        wanted = state.unsynced_status
        if wanted is None:
            return
        if row_status != wanted:
            changes = state.local_changes
            other = (
                MonitorStatus.RUNNING if wanted == MonitorStatus.PAUSED else MonitorStatus.PAUSED
            )
            try:
                row_status = (
                    await self._update_monitor_status(
                        state.monitor_db_id,
                        wanted,
                        if_status_in=(other,),
                        control_requested_at=state.unsynced_requested_at,
                    )
                    or row_status
                )
            except Exception as exc:
                logger.warning(f"Monitor {state.monitor_id}: row still not writable: {exc}")
                return
            if row_status in _ENDED_STATUSES:
                self._stop_externally(state, row_status)
                return
            if state.local_changes != changes:
                return  # a newer local pause/resume decides
        logger.info(f"Monitor {state.monitor_id}: row now says {row_status.value}")
        state.unsynced_status = None
        state.unsynced_requested_at = None
        # Refused as older than what the row records: follow the row.
        if row_status == MonitorStatus.PAUSED:
            state.pause_event.set()
        elif row_status == MonitorStatus.RUNNING:
            state.pause_event.clear()

    async def _probe_target(
        self,
        state: MonitorState,
        target: ResolvedTarget,
    ) -> CheckResult:
        """Execute a single probe against a target."""
        if target.policy_denial:
            # Blocked by the flow egress policy at monitor start — never
            # dialed; every tick reports why instead of a silent timeout.
            return CheckResult(
                ok=False,
                error_kind="policy_denied",
                error_detail=target.policy_denial,
            )
        return await execute_check(
            check_id=state.check_id,
            address=target.address,
            options=state.options,
        )

    def _build_sample(
        self,
        state: MonitorState,
        target: ResolvedTarget,
        result: CheckResult,
    ) -> dict[str, Any]:
        """Build a sample record for the API."""
        return {
            "id": str(uuid.uuid4()),
            "run_id": state.run_id,
            "monitor_db_id": state.monitor_db_id,
            "step_id": state.step_id,
            "monitor_id": state.monitor_id,
            "check_id": state.check_id.value,
            "ts": result.ts.isoformat(),
            "target_instance_id": target.instance_id,
            "selector_index": target.selector_index,
            "selector_type": target.selector_type.value,
            "role": target.role,
            "device_id": target.device_id,
            "address": target.address,
            "ok": result.ok,
            "metrics_json": result.metrics,
            "error_kind": result.error_kind,
            "error_detail": result.error_detail,
            "raw_text": result.raw_text,
        }

    async def _create_monitor_record(
        self,
        run_id: str,
        step_id: str | None,
        config: dict[str, Any],
        resolved_targets: list[ResolvedTarget],
        step_run_id: str | None = None,
    ) -> str:
        """Create monitor record in API."""
        client = await self._get_client()
        api_base_url = get_settings().api_base_url
        payload = {
            "run_id": run_id,
            "step_id": step_id,
            "step_run_id": step_run_id,
            "monitor_id": config["monitor_id"],
            "check_id": config["check_id"],
            "status": MonitorStatus.PENDING.value,
            # Redacted: this row is served unredacted by the monitors read API
            # to anyone who can read the run (see redact_monitor_config).
            "config_json": redact_monitor_config(config),
            "resolved_targets_json": [
                {
                    "instance_id": t.instance_id,
                    "selector_index": t.selector_index,
                    "selector_type": t.selector_type.value,
                    "role": t.role,
                    "device_id": t.device_id,
                    "address": t.address,
                }
                for t in resolved_targets
            ],
            # Redacted for the same reason as config_json above: labels are
            # user-authored values that go through the same template
            # resolution, so one can just as easily hold a credential-bearing
            # URL — and this column is served by the same read API.
            "labels": redact_monitor_config(config.get("labels", {})),
        }

        resp = await client.post(f"{api_base_url}/api/v1/monitors", json=payload)
        resp.raise_for_status()
        return resp.json()["id"]

    async def _finalize(
        self,
        state: MonitorState,
        status: MonitorStatus,
        *,
        if_status_in: tuple[MonitorStatus, ...] | None = None,
    ) -> MonitorStatus | None:
        """Finalize a monitor by updating status and removing from manager.

        Removed even when the update fails: the loop is over either way, and a
        dead entry would make a retry of its step run report a monitor that
        never samples. Only this monitor's entry is removed, never one that
        replaced it under the same key. ``if_status_in`` limits the update as
        in :meth:`_update_monitor_status`; returns the row's status afterwards.
        The update is made again through a short API outage.
        """
        try:
            row_status = await _with_end_write_retries(
                lambda: self._update_monitor_status(
                    state.monitor_db_id,
                    status=status,
                    total_ticks=state.total_ticks,
                    total_samples=state.total_samples,
                    if_status_in=if_status_in,
                ),
                f"the end of monitor {state.monitor_id}",
            )
        finally:
            if self._monitors.get(state.key) is state:
                del self._monitors[state.key]
        logger.info(
            f"Finalized monitor {state.monitor_id} with status "
            f"{(row_status or status).value}, reason={state.stop_reason}"
        )
        return row_status

    async def _record_totals(self, state: MonitorState, status: MonitorStatus) -> None:
        """Write the loop's totals to a row that ended elsewhere, keeping its status."""
        try:
            await self._update_monitor_status(
                state.monitor_db_id,
                status=status,
                total_ticks=state.total_ticks,
                total_samples=state.total_samples,
                if_status_in=(status,),
            )
        except Exception as exc:
            logger.warning(f"Monitor {state.monitor_id}: totals not recorded: {exc}")

    async def _update_monitor_status(
        self,
        monitor_db_id: str,
        status: MonitorStatus,
        total_ticks: int | None = None,
        total_samples: int | None = None,
        *,
        if_status_in: tuple[MonitorStatus, ...] | None = None,
        started: bool = False,
        control_requested_at: datetime | None = None,
    ) -> MonitorStatus | None:
        """Update monitor status in API; returns the status the row has afterwards.

        The API never moves an ended row back to pending, running or paused,
        ``if_status_in`` limits the change to those statuses, and
        ``control_requested_at`` to rows with no later pause or resume
        recorded: the returned status tells whether the change applied (None
        when unreadable). ``started`` stamps the start time.
        """
        client = await self._get_client()
        api_base_url = get_settings().api_base_url
        payload: dict[str, Any] = {"status": status.value}
        if started:
            payload["started_at"] = datetime.now(UTC).isoformat()
        if status in _ENDED_STATUSES:
            payload["stopped_at"] = datetime.now(UTC).isoformat()
        if total_ticks is not None:
            payload["total_ticks"] = total_ticks
        if total_samples is not None:
            payload["total_samples"] = total_samples
        if if_status_in is not None:
            payload["if_status_in"] = [allowed.value for allowed in if_status_in]
        if control_requested_at is not None:
            payload["control_requested_at"] = control_requested_at.isoformat()

        resp = await client.patch(
            f"{api_base_url}/api/v1/monitors/{monitor_db_id}",
            json=payload,
        )
        resp.raise_for_status()
        try:
            return MonitorStatus(resp.json().get("status"))
        except (ValueError, AttributeError):
            return None

    async def _read_record_status(self, state: MonitorState) -> MonitorStatus | None:
        """Read the status of the monitor's row; None when it cannot be read.

        A missing row (the run was deleted) reads as ``stopped``.
        """
        try:
            client = await self._get_client()
            api_base_url = get_settings().api_base_url
            resp = await client.get(
                f"{api_base_url}/api/v1/monitors/{state.monitor_db_id}",
            )
            if resp.status_code == 404:
                # Monitor was deleted - treat as stopped
                return MonitorStatus.STOPPED
            resp.raise_for_status()
            return MonitorStatus(resp.json().get("status"))
        except Exception as e:
            logger.warning(f"Failed to check monitor status: {e}")
            return None

    async def _emit_samples(self, samples: list[dict[str, Any]]) -> None:
        """Emit samples to API."""
        client = await self._get_client()
        api_base_url = get_settings().api_base_url
        try:
            resp = await client.post(
                f"{api_base_url}/api/v1/monitor-samples/batch",
                json={"samples": samples},
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            # Log response body for debugging validation errors
            body = e.response.text if e.response else "no response"
            logger.error(
                f"Failed to emit {len(samples)} samples: {e.response.status_code} - {body}"
            )
        except Exception as e:
            logger.error(f"Failed to emit {len(samples)} samples: {e}")

    async def _complete_step_on_monitor_end(
        self, state: MonitorState, *, failure: MonitorFailure | None = None
    ) -> None:
        """Update step status and emit completion event when monitor ends.

        This is called from the monitor loop when it exits, allowing the
        handler to return immediately while the monitor runs in background.
        ``failure``: the monitor failed (the worker's shutdown interrupted it,
        or its loop raised), not a stop or its schedule — the step then fails
        with the reason and is not marked successful. Closing the step is
        tried again through a short API outage.
        """
        if not state.step_run_id:
            return

        # Calculate duration
        duration_sec = 0.0
        if state.started_at:
            duration_sec = (datetime.now(UTC) - state.started_at).total_seconds()
        duration_str = (
            f"{int(duration_sec)}s"
            if duration_sec < 60
            else f"{int(duration_sec / 60)}m {int(duration_sec % 60)}s"
        )

        client = await self._get_client()
        api_base_url = get_settings().api_base_url
        blocked_samples = sum(state.policy_denied_samples.values())

        samples = f"{state.total_samples} samples in {duration_str}"
        if failure is not None:
            status = "FAILED"
            ended = f"{failure.ended} after {samples}: {failure.reason}"
        else:
            status = "SUCCESS"
            ended = f"completed: {samples}"

        # Update step status (SUCCESS, or FAILED with the reason) with finished_at
        update: dict[str, Any] = {
            "status": status,
            "finished_at": datetime.now(UTC).isoformat(),
            "result_json": {
                "summary": f"Monitor {ended}",
                "metrics": {
                    "total_samples": state.total_samples,
                    "total_ticks": state.total_ticks,
                    "schedule_mode": state.schedule_mode,
                    "duration_sec": round(duration_sec, 1),
                    "policy_blocked_samples": blocked_samples,
                },
            },
        }
        if failure is not None:
            update["error"] = f"Monitor {failure.ended}: {failure.reason}"

        async def close_step() -> None:
            async def patch() -> Any:
                return await client.patch(
                    f"{api_base_url}/internal/step-runs/{state.step_run_id}",
                    headers={IDEMPOTENCY_KEY_HEADER: _end_write_key(state, "step-end")},
                    json=update,
                )

            resp = await patch()
            if _written_elsewhere(resp):
                # The other path is writing it: wait for that answer (a replay),
                # or process it again with the same key if that path failed.
                resp = await _wait_for_first_request(patch, resp)
            resp.raise_for_status()

        try:
            await _with_end_write_retries(close_step, f"the end of step {state.step_run_id}")
            logger.info(f"Updated step {state.step_run_id} status to {status}")
        except Exception as e:
            logger.error(f"Failed to update step status for {state.step_run_id}: {e}")

        # Emit completion event - carry the step's phase, or none at all
        phase = state.phase or None

        # End-of-monitor egress statistics, before the completion event (the
        # same reading order as a container step's report before its result).
        egress_report = format_monitor_egress_report(state)
        if egress_report:
            logger.info(
                egress_report,
                extra={
                    "action": "monitor_egress_report",
                    "run_id": state.run_id,
                    "step_id": state.step_id,
                    "step_run_id": str(state.step_run_id),
                    "monitor_id": state.monitor_id,
                    "policy_blocked_samples": blocked_samples,
                },
            )
            await self._emit_run_log_event(
                client,
                api_base_url,
                state,
                phase,
                egress_report,
                {
                    "monitor_id": state.monitor_id,
                    "policy_blocked_samples": blocked_samples,
                    "policy_blocked_by_target": dict(state.policy_denied_samples),
                },
                what="egress report",
                idempotency_key=_end_write_key(state, "egress-report"),
            )
        await self._emit_run_log_event(
            client,
            api_base_url,
            state,
            phase,
            f"Monitor '{state.monitor_id}' {ended}",
            {
                "monitor_id": state.monitor_id,
                "check_id": state.check_id.value,
                "total_samples": state.total_samples,
                "total_ticks": state.total_ticks,
                "schedule_mode": state.schedule_mode,
                "duration_sec": round(duration_sec, 1),
            },
            what="completion event",
            kind="error" if failure is not None else "log",
            idempotency_key=_end_write_key(state, "completion-event"),
        )

    async def _emit_run_log_event(
        self,
        client: Any,
        api_base_url: str,
        state: "MonitorState",
        phase: str | None,
        message: str,
        attrs: dict[str, Any],
        *,
        what: str,
        kind: str = "log",
        idempotency_key: str,
    ) -> None:
        """POST one run event (a log line by default), swallowing transport failures.

        Both end-of-monitor events carry the same envelope (step_run_id,
        step_id, phase, kind) and the same "never fail the monitor over a log
        line" handling, so they share one implementation rather than two copies
        that can drift apart. ``idempotency_key`` names the event for this
        monitor, so a stop that repeats the monitor's end records it once.
        """

        async def post() -> Any:
            return await client.post(
                f"{api_base_url}/internal/runs/{state.run_id}/events",
                headers={IDEMPOTENCY_KEY_HEADER: idempotency_key},
                json={
                    "step_run_id": str(state.step_run_id),
                    "step_id": state.step_id,
                    "phase": phase,
                    "kind": kind,
                    "message": message,
                    "attrs": attrs,
                },
            )

        try:
            resp = await post()
            if _written_elsewhere(resp):
                logger.debug(f"{what} for {state.monitor_id} is being recorded by the other path")
                resp = await _wait_for_first_request(post, resp)
            resp.raise_for_status()
        except Exception as exc:
            logger.error(
                f"Failed to emit {what} for {state.monitor_id}: {exc}",
                extra={"run_id": state.run_id, "step_id": state.step_id},
            )
