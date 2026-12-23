# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the host MonitorManager.

The monitor.* handlers and their target resolution moved to the
hegemony-steps-monitor wheel (tested there); MonitorManager stays host.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from apps.worker.monitor_handlers import SHUTDOWN_FAILURE


class TestMonitorManager:
    """Test MonitorManager keying and lifecycle."""

    def test_make_key_creates_composite_key(self):
        """Test that _make_key creates run_id:monitor_id composite."""
        from apps.worker.monitor_handlers import MonitorManager

        manager = MonitorManager()
        key = manager._make_key("run-123", "my-monitor")
        assert key == "run-123:my-monitor"

    def test_make_key_handles_special_characters(self):
        """Test key generation with UUIDs and special chars."""
        from apps.worker.monitor_handlers import MonitorManager

        manager = MonitorManager()
        run_id = "550e8400-e29b-41d4-a716-446655440000"
        monitor_id = "check_connectivity_step"
        key = manager._make_key(run_id, monitor_id)
        assert key == f"{run_id}:{monitor_id}"


class TestMonitorConfigRedaction:
    """Credentials must not reach the persisted monitor config.

    ``monitors.config_json`` is stored verbatim and served by the monitors
    read API to any principal that can read the run — no secret-read
    permission involved. Template refs resolve *before* the handler runs, so
    a ``socks_proxy`` written as
    ``socks5://user:{{ secret('vault://lab/bastion/password') }}@dind:1080``
    (the field's own placeholder shape) arrives here holding a plaintext
    bastion password.
    """

    def test_userinfo_is_stripped_from_urls(self):
        from apps.worker.monitor_handlers import redact_url_credentials

        assert redact_url_credentials("socks5://u:pw@dind:1080") == "socks5://***@dind:1080"
        # Passwords may legally contain "/" and "@" — exactly the cases that
        # break naive urlsplit-based parsing, so they must still be covered.
        assert redact_url_credentials("socks5://u:a/b@dind:1080") == "socks5://***@dind:1080"
        assert redact_url_credentials("socks5://u:p@ss@dind:1080") == "socks5://***@dind:1080"

    def test_credential_less_values_pass_through(self):
        from apps.worker.monitor_handlers import redact_url_credentials

        assert redact_url_credentials("socks5h://dind:1080") == "socks5h://dind:1080"
        assert redact_url_credentials("192.0.2.10") == "192.0.2.10"
        assert redact_url_credentials("") == ""

    def test_redaction_is_deep_and_does_not_mutate_the_live_config(self):
        from apps.worker.monitor_handlers import redact_monitor_config

        config: dict[str, Any] = {
            "monitor_id": "m1",
            "check_id": "tcp_connect",
            "options": {"socks_proxy": "socks5://user:s3cret@dind:1080", "port": 22},
            "target_selectors": [{"type": "ip", "addresses": ["192.0.2.10"]}],
        }
        redacted = redact_monitor_config(config)

        assert redacted["options"]["socks_proxy"] == "socks5://***@dind:1080"
        assert "s3cret" not in str(redacted)
        # Non-credential structure survives untouched...
        assert redacted["options"]["port"] == 22
        assert redacted["target_selectors"] == [{"type": "ip", "addresses": ["192.0.2.10"]}]
        # ...and the live dict handed to the probe layer keeps the real URL.
        assert config["options"]["socks_proxy"] == "socks5://user:s3cret@dind:1080"

    async def test_create_monitor_record_posts_redacted_config(self, monkeypatch):
        """The credential never leaves the worker: assert on the wire payload."""
        from apps.worker.monitor_handlers import MonitorManager

        posted: dict = {}

        class _FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"id": "mon-db-1"}

        class _FakeClient:
            async def post(self, url, json):
                posted.update(json)
                return _FakeResponse()

        manager = MonitorManager()
        monkeypatch.setattr(manager, "_get_client", lambda: _fake_client_coro(_FakeClient()))
        config = {
            "monitor_id": "m1",
            "check_id": "tcp_connect",
            "options": {"socks_proxy": "socks5://user:s3cret@dind:1080"},
            # Labels are posted as their own column, not as part of
            # config_json — so redacting only the latter left this path open.
            # They are user-authored and template-resolved just like options,
            # and the same read API serves them.
            "labels": {"via": "socks5://user:s3cret@dind:1080", "tier": "lab"},
        }
        await manager._create_monitor_record(
            run_id="run-1", step_id="s1", config=config, resolved_targets=[]
        )

        assert posted["config_json"]["options"]["socks_proxy"] == "socks5://***@dind:1080"
        assert posted["labels"]["via"] == "socks5://***@dind:1080"
        # Non-credential labels survive intact.
        assert posted["labels"]["tier"] == "lab"
        assert "s3cret" not in str(posted)


async def _fake_client_coro(client):
    return client


# ==============================================================================
# Keying per step run, and stop/pause/resume across workers
# ==============================================================================


class _Rows:
    """The monitor rows every worker reaches through the API, in memory.

    Mirrors the API's rules: an ended row never moves back, an update naming
    ``if_status_in`` applies only from those statuses, and a pause or resume
    carrying its request time applies only to rows with no later one
    recorded (and records it). ``down`` makes every call fail as if the API
    were unreachable.
    """

    def __init__(self) -> None:
        self.status: dict[str, Any] = {}
        self.owner: dict[str, tuple[str, str, str | None]] = {}
        self.requested: dict[str, Any] = {}
        self.down = False

    def check_up(self) -> None:
        import httpx

        if self.down:
            raise httpx.ConnectError("api down")

    def _not_later(self, db_id, requested_at) -> bool:
        recorded = self.requested.get(db_id)
        return recorded is None or recorded <= requested_at

    def update(self, db_id, status, *, if_status_in=None, control_requested_at=None):
        from packages.core.enums import MonitorStatus

        self.check_up()
        ended = {MonitorStatus.STOPPED, MonitorStatus.COMPLETED, MonitorStatus.FAILED}
        current = self.status[db_id]
        if (
            (status not in ended and current in ended)
            or (if_status_in is not None and current not in if_status_in)
            or (
                control_requested_at is not None
                and not self._not_later(db_id, control_requested_at)
            )
        ):
            return current
        self.status[db_id] = status
        if control_requested_at is not None:
            self.requested[db_id] = control_requested_at
        return status

    def set_status(
        self,
        run_id,
        status,
        *,
        step_run_id=None,
        monitor_id=None,
        without_step_run=False,
        requested_at=None,
    ) -> int:
        from packages.core.enums import MonitorStatus

        self.check_up()
        ended = {MonitorStatus.STOPPED, MonitorStatus.COMPLETED, MonitorStatus.FAILED}
        sources = {
            MonitorStatus.STOPPED: {
                MonitorStatus.PENDING,
                MonitorStatus.RUNNING,
                MonitorStatus.PAUSED,
            },
            MonitorStatus.PAUSED: {MonitorStatus.RUNNING},
            MonitorStatus.RUNNING: {MonitorStatus.PAUSED},
        }[status]
        matching = [
            db_id
            for db_id, (row_run, row_monitor, row_step_run) in self.owner.items()
            if row_run == run_id
            and (step_run_id is None or row_step_run == step_run_id)
            and (not without_step_run or row_step_run is None)
            and (monitor_id is None or row_monitor == monitor_id)
        ]
        if requested_at is not None:
            for db_id in matching:
                if self.status[db_id] not in ended and self._not_later(db_id, requested_at):
                    self.requested[db_id] = requested_at
            matching = [db_id for db_id in matching if self.requested.get(db_id) == requested_at]
        updated = 0
        for db_id in matching:
            if self.status[db_id] in sources:
                self.status[db_id] = status
                updated += 1
        return updated


def _worker(rows: _Rows):
    """A MonitorManager standing for one worker process, its API calls on ``rows``."""
    from unittest.mock import AsyncMock

    from apps.worker.monitor_handlers import CheckResult, MonitorManager
    from packages.core.enums import MonitorStatus

    manager = MonitorManager()

    async def create(run_id, step_id, config, resolved_targets, step_run_id=None):
        db_id = f"db-{len(rows.owner) + 1}"
        rows.owner[db_id] = (run_id, config["monitor_id"], step_run_id)
        rows.status[db_id] = MonitorStatus.PENDING
        return db_id

    async def update(
        db_id,
        status,
        total_ticks=None,
        total_samples=None,
        *,
        if_status_in=None,
        started=False,
        control_requested_at=None,
    ):
        return rows.update(
            db_id, status, if_status_in=if_status_in, control_requested_at=control_requested_at
        )

    async def read(state):
        # Like the real reader: an unreachable API reads as "unknown".
        return None if rows.down else rows.status.get(state.monitor_db_id)

    async def set_rows(run_id, status, **filters):
        return rows.set_status(run_id, status, **filters)

    manager._create_monitor_record = create  # type: ignore[method-assign]
    manager._update_monitor_status = update  # type: ignore[method-assign]
    manager._read_record_status = read  # type: ignore[method-assign]
    manager.set_run_records_status = set_rows  # type: ignore[method-assign]
    manager._emit_samples = AsyncMock()  # type: ignore[method-assign]
    manager._complete_step_on_monitor_end = AsyncMock()  # type: ignore[method-assign]
    manager._probe_target = AsyncMock(return_value=CheckResult(ok=True))  # type: ignore[method-assign]
    return manager


def _config(interval_ms: int = 10) -> dict[str, Any]:
    # monitor.connectivity's default monitor_id is the node id: every pass of
    # the node in a loop starts a monitor under the same one.
    return {
        "monitor_id": "node-mon",
        "check_id": "tcp_connect",
        "schedule": {"schedule_mode": "until_join", "interval_ms": interval_ms},
        "options": {"port": 22},
    }


def _target():
    from apps.worker.monitor_handlers import resolved_target_from_dict

    return resolved_target_from_dict(
        {
            "instance_id": "node-mon:ip:192.0.2.1",
            "selector_index": 0,
            "selector_type": "ip",
            "address": "192.0.2.1",
        }
    )


async def _start(manager, step_run_id: str | None, interval_ms: int = 10) -> str:
    return await manager.start_monitor(
        run_id="run-1",
        step_id="node-mon",
        step_run_id=step_run_id,
        config=_config(interval_ms),
        resolved_targets=[_target()],
    )


async def _until(predicate, timeout: float = 2.0) -> None:
    import asyncio

    async def _poll():
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout)


@pytest.fixture
def fast_record_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apps.worker.monitor_handlers.RECORD_CHECK_INTERVAL_SECONDS", 0.01)


@pytest.fixture(autouse=True)
def no_end_write_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    # A monitor's end writes wait for the API to come back; the fakes answer at once.
    monkeypatch.setattr("apps.worker.monitor_handlers._END_WRITE_RETRY_DELAYS_SECONDS", (0, 0, 0))


class TestMonitorsPerStepRun:
    """A monitor node in a loop starts one monitor per pass."""

    async def test_two_passes_of_one_node_both_run_on_one_worker(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        first = await _start(worker, "sr-1")
        second = await _start(worker, "sr-2")

        assert first != second
        assert rows.status == {first: MonitorStatus.RUNNING, second: MonitorStatus.RUNNING}

        # Stopping one pass leaves the other running.
        assert await worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="x")
        assert rows.status[first] == MonitorStatus.STOPPED
        assert rows.status[second] == MonitorStatus.RUNNING
        [remaining] = worker._monitors.values()
        assert remaining.step_run_id == "sr-2" and not remaining.task.done()

        await worker.stop_all_for_run("run-1")
        assert not worker._monitors

    async def test_a_retry_of_the_step_run_keeps_its_monitor(self):
        rows = _Rows()
        worker = _worker(rows)
        first = await _start(worker, "sr-1")

        assert await _start(worker, "sr-1") == first
        assert len(rows.owner) == 1

        await worker.stop_all_for_run("run-1")

    async def test_without_a_step_run_a_repeat_start_is_still_refused(self):
        rows = _Rows()
        worker = _worker(rows)
        await _start(worker, None)

        with pytest.raises(ValueError, match="already running"):
            await _start(worker, None)

        await worker.stop_all_for_run("run-1")


@pytest.mark.usefixtures("fast_record_checks")
class TestMonitorsAcrossWorkers:
    """The stop/pause/resume activity may run on a worker that lacks the monitor."""

    async def test_a_stop_on_another_worker_reaches_the_monitor_through_its_row(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner, other = _worker(rows), _worker(rows)
        # A long interval: the row is still read between ticks.
        db_id = await _start(owner, "sr-1", interval_ms=60_000)
        [state] = owner._monitors.values()

        assert await other.stop_everywhere("run-1", reason="join_fired:j1", step_run_id="sr-1")

        await _until(lambda: state.task.done())
        assert state.stop_reason == "stopped_externally"
        assert rows.status[db_id] == MonitorStatus.STOPPED
        assert not owner._monitors

    async def test_a_stop_for_one_pass_leaves_the_other_pass_running(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner, other = _worker(rows), _worker(rows)
        first = await _start(owner, "sr-1")
        second = await _start(owner, "sr-2")

        assert await other.stop_everywhere("run-1", reason="join_fired:j1", step_run_id="sr-1")

        await _until(
            lambda: rows.status[first] == MonitorStatus.STOPPED and len(owner._monitors) == 1
        )
        assert rows.status[second] == MonitorStatus.RUNNING

        await owner.stop_all_for_run("run-1")

    async def test_pause_and_resume_on_another_worker_reach_the_monitor(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner, other = _worker(rows), _worker(rows)
        await _start(owner, "sr-1")
        [state] = owner._monitors.values()

        assert await other.set_run_records_status("run-1", MonitorStatus.PAUSED) == 1
        await _until(lambda: state.pause_event.is_set())
        ticks = state.total_ticks

        assert await other.set_run_records_status("run-1", MonitorStatus.RUNNING) == 1
        await _until(lambda: not state.pause_event.is_set() and state.total_ticks > ticks)

        await owner.stop_all_for_run("run-1")

    async def test_a_paused_monitor_still_stops_with_its_row(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner, other = _worker(rows), _worker(rows)
        await _start(owner, "sr-1")
        [state] = owner._monitors.values()
        # As pause_run_monitors does: the rows first, then this worker's monitors.
        await owner.set_run_records_status("run-1", MonitorStatus.PAUSED)
        await owner.pause_all_for_run("run-1")

        assert await other.stop_everywhere("run-1", reason="run_end", step_run_id="sr-1")

        await _until(lambda: state.task.done())
        assert state.stop_reason == "stopped_externally"

    async def test_stop_everywhere_raises_when_nothing_stopped_and_the_api_fails(self):
        import httpx

        rows = _Rows()
        worker = _worker(rows)

        async def unreachable(*args, **kwargs):
            raise httpx.ConnectError("api down")

        worker.set_run_records_status = unreachable
        with pytest.raises(httpx.ConnectError):
            await worker.stop_everywhere("run-1", reason="x", step_run_id="sr-1")

    async def test_stop_everywhere_keeps_a_local_stop_when_the_api_fails(self):
        import httpx

        rows = _Rows()
        worker = _worker(rows)
        await _start(worker, "sr-1")

        async def unreachable(*args, **kwargs):
            raise httpx.ConnectError("api down")

        worker.set_run_records_status = unreachable
        assert await worker.stop_everywhere("run-1", reason="x", step_run_id="sr-1")
        assert not worker._monitors


class TestEndedRowsStand:
    """A stop written to a monitor's row is never undone by a later write."""

    async def test_a_stop_that_reached_the_new_row_first_stops_the_monitor_at_once(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        create = owner._create_monitor_record

        async def create_then_stopped(*args, **kwargs):
            db_id = await create(*args, **kwargs)
            # The join's stop lands on the row while it is still pending.
            rows.status[db_id] = MonitorStatus.STOPPED
            return db_id

        owner._create_monitor_record = create_then_stopped
        db_id = await _start(owner, "sr-1", interval_ms=60_000)

        # Without waiting for a row read (one every five seconds).
        await _until(lambda: not owner._monitors, timeout=1.0)
        assert rows.status[db_id] == MonitorStatus.STOPPED

    @pytest.mark.usefixtures("fast_record_checks")
    async def test_an_ended_row_wins_over_a_local_change_that_raced_its_read(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        await _start(owner, "sr-1")
        [state] = owner._monitors.values()

        async def read_raced_by_a_resume(read_state):
            read_state.local_changes += 1
            return MonitorStatus.STOPPED

        owner._read_record_status = read_raced_by_a_resume

        await _until(lambda: state.task.done())
        assert state.stop_reason == "stopped_externally"


@pytest.mark.usefixtures("fast_record_checks")
class TestPauseWhenRowsCannotBeWritten:
    """A failed row write is retried by Temporal, and never reverts the local half."""

    @staticmethod
    async def _run(activity_fn, worker, attempt: int, scheduled_at=None):
        from datetime import UTC, datetime
        from unittest.mock import MagicMock, patch

        activity_mock = MagicMock()
        activity_mock.info.return_value.attempt = attempt
        # When the workflow scheduled the pause or resume: later per call.
        activity_mock.info.return_value.scheduled_time = scheduled_at or datetime.now(UTC)
        with (
            patch("apps.worker.flow_activities.activity", activity_mock),
            patch("apps.worker.monitor_handlers.get_monitor_manager", return_value=worker),
        ):
            return await activity_fn("run-1")

    async def test_a_non_final_attempt_fails_so_temporal_retries(self):
        import httpx

        from apps.worker.flow_activities import pause_run_monitors

        rows = _Rows()
        owner = _worker(rows)
        await _start(owner, "sr-1")
        [state] = owner._monitors.values()
        rows.down = True

        with pytest.raises(httpx.ConnectError):
            await self._run(pause_run_monitors, owner, attempt=1)
        assert not state.pause_event.is_set()

        rows.down = False
        await owner.stop_all_for_run("run-1")

    async def test_a_pause_on_the_final_attempt_holds_and_writes_its_row_later(self):
        import asyncio

        from apps.worker.flow_activities import pause_run_monitors
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        db_id = await _start(owner, "sr-1")
        [state] = owner._monitors.values()
        rows.down = True

        assert await self._run(pause_run_monitors, owner, attempt=2) == 1
        assert state.pause_event.is_set()

        # The API answers again; the row still says running from before.
        rows.down = False
        await _until(lambda: rows.status[db_id] == MonitorStatus.PAUSED)
        await asyncio.sleep(0.05)
        assert state.pause_event.is_set()

        await owner.stop_all_for_run("run-1")

    async def test_a_resume_on_the_final_attempt_holds_and_writes_its_row_later(self):
        import asyncio

        from apps.worker.flow_activities import pause_run_monitors, resume_run_monitors
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        db_id = await _start(owner, "sr-1")
        [state] = owner._monitors.values()
        await self._run(pause_run_monitors, owner, attempt=1)
        assert rows.status[db_id] == MonitorStatus.PAUSED
        rows.down = True

        await self._run(resume_run_monitors, owner, attempt=2)
        assert not state.pause_event.is_set()

        rows.down = False
        await _until(lambda: rows.status[db_id] == MonitorStatus.RUNNING)
        await asyncio.sleep(0.05)
        assert not state.pause_event.is_set()

        await owner.stop_all_for_run("run-1")


class TestJoinStopsLegacyMonitors:
    """A monitor row from before step runs were recorded is reached by node id."""

    @staticmethod
    def _legacy_row(rows: _Rows) -> str:
        from packages.core.enums import MonitorStatus

        # Started by a worker from before the change: its row has no step run.
        rows.owner["db-legacy"] = ("run-1", "mon", None)
        rows.status["db-legacy"] = MonitorStatus.RUNNING
        return "db-legacy"

    @staticmethod
    async def _stop(worker, *args):
        from unittest.mock import MagicMock, patch

        from apps.worker.flow_activities import stop_monitor_by_id

        with (
            patch("apps.worker.flow_activities.activity", MagicMock()),
            patch("apps.worker.monitor_handlers.get_monitor_manager", return_value=worker),
        ):
            return await stop_monitor_by_id(*args)

    async def test_a_pre_patch_join_stops_the_legacy_row_by_node_id(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        db_id = self._legacy_row(rows)

        assert await self._stop(_worker(rows), "run-1", "mon", "join_fired:j1")
        assert rows.status[db_id] == MonitorStatus.STOPPED

    async def test_a_join_naming_a_step_run_still_reaches_a_legacy_row(self):
        """A run patched while an older worker started the monitor (a rolling deploy)."""
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        db_id = self._legacy_row(rows)
        # Another pass of the node, with its step run recorded, keeps running.
        rows.owner["db-new"] = ("run-1", "mon", "sr-2")
        rows.status["db-new"] = MonitorStatus.RUNNING

        assert await self._stop(_worker(rows), "run-1", "mon", "join_fired:j1", "sr-1")
        assert rows.status[db_id] == MonitorStatus.STOPPED
        assert rows.status["db-new"] == MonitorStatus.RUNNING


class TestStartHealth:
    """Starting a monitor reports success only for a monitor that samples."""

    async def test_a_retry_after_a_failed_finalization_starts_a_new_monitor(self):
        import contextlib

        import httpx

        rows = _Rows()
        worker = _worker(rows)
        first = await _start(worker, "sr-1")
        [old] = worker._monitors.values()

        # The final status update fails: the loop is over all the same.
        rows.down = True
        with contextlib.suppress(httpx.HTTPError):
            await worker.stop_all_for_run("run-1")
        assert old.task.done()
        rows.down = False

        second = await _start(worker, "sr-1")

        assert second != first
        [new] = worker._monitors.values()
        assert new is not old and not new.task.done()
        await worker.stop_all_for_run("run-1")

    async def test_a_stopped_row_answered_slowly_is_never_probed(self):
        import asyncio

        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        create, update = worker._create_monitor_record, worker._update_monitor_status

        async def create_then_stopped(*args, **kwargs):
            db_id = await create(*args, **kwargs)
            rows.status[db_id] = MonitorStatus.STOPPED  # the join got there first
            return db_id

        async def slow_update(*args, **kwargs):
            await asyncio.sleep(0.05)  # the start's PATCH is in flight
            return await update(*args, **kwargs)

        worker._create_monitor_record = create_then_stopped
        worker._update_monitor_status = slow_update
        await _start(worker, "sr-1")

        await _until(lambda: not worker._monitors, timeout=1.0)
        worker._probe_target.assert_not_awaited()


class TestPauseOrder:
    """A pause or resume written late never overrides a later one."""

    @staticmethod
    async def _paused_unsynced(rows: _Rows, worker, at):
        """A monitor whose pause (asked for ``at``) could not be written."""
        from apps.worker.flow_activities import pause_run_monitors

        await _start(worker, "sr-1")
        [state] = worker._monitors.values()
        rows.down = True
        await TestPauseWhenRowsCannotBeWritten._run(
            pause_run_monitors, worker, attempt=2, scheduled_at=at
        )
        rows.down = False
        assert state.pause_event.is_set() and state.unsynced_status is not None
        return state

    @staticmethod
    async def _follow_now(worker, state) -> None:
        state.record_checked_at = float("-inf")
        await worker._follow_record(state)

    async def test_a_resume_handled_elsewhere_wins_over_a_late_pause_write(self):
        """The resume changed nothing on this row, yet it is the later request."""
        from datetime import UTC, datetime, timedelta

        from apps.worker.flow_activities import resume_run_monitors
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner, other = _worker(rows), _worker(rows)
        paused_at = datetime.now(UTC)
        state = await self._paused_unsynced(rows, owner, paused_at)
        db_id = state.monitor_db_id

        await TestPauseWhenRowsCannotBeWritten._run(
            resume_run_monitors, other, attempt=1, scheduled_at=paused_at + timedelta(seconds=30)
        )
        assert rows.status[db_id] == MonitorStatus.RUNNING
        await self._follow_now(owner, state)

        assert rows.status[db_id] == MonitorStatus.RUNNING
        assert not state.pause_event.is_set()
        assert state.unsynced_status is None
        await owner.stop_all_for_run("run-1")

    async def test_a_resume_landing_while_the_late_pause_write_is_in_flight_wins(self):
        import asyncio
        from datetime import UTC, datetime, timedelta

        from apps.worker.flow_activities import resume_run_monitors
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        paused_at = datetime.now(UTC)
        state = await self._paused_unsynced(rows, owner, paused_at)
        db_id = state.monitor_db_id
        update = owner._update_monitor_status

        async def update_after_a_resume(*args, **kwargs):
            # The resume commits on this worker while the write is on the wire.
            await TestPauseWhenRowsCannotBeWritten._run(
                resume_run_monitors,
                owner,
                attempt=1,
                scheduled_at=paused_at + timedelta(seconds=30),
            )
            await asyncio.sleep(0)
            return await update(*args, **kwargs)

        owner._update_monitor_status = update_after_a_resume
        await self._follow_now(owner, state)
        owner._update_monitor_status = update

        assert rows.status[db_id] == MonitorStatus.RUNNING
        assert not state.pause_event.is_set()
        # Nothing left to write that would pause it on a later read.
        await self._follow_now(owner, state)
        assert rows.status[db_id] == MonitorStatus.RUNNING
        assert not state.pause_event.is_set()
        await owner.stop_all_for_run("run-1")

    async def test_a_late_resume_write_wins_over_an_earlier_pause(self):
        """The other direction: a resume that could not be written is the later request."""
        from datetime import UTC, datetime, timedelta

        from apps.worker.flow_activities import pause_run_monitors, resume_run_monitors
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        owner = _worker(rows)
        db_id = await _start(owner, "sr-1")
        [state] = owner._monitors.values()
        paused_at = datetime.now(UTC)
        await TestPauseWhenRowsCannotBeWritten._run(
            pause_run_monitors, owner, attempt=1, scheduled_at=paused_at
        )
        rows.down = True
        await TestPauseWhenRowsCannotBeWritten._run(
            resume_run_monitors, owner, attempt=2, scheduled_at=paused_at + timedelta(seconds=30)
        )
        rows.down = False

        await self._follow_now(owner, state)

        assert rows.status[db_id] == MonitorStatus.RUNNING
        assert not state.pause_event.is_set()
        await owner.stop_all_for_run("run-1")


class TestServicesMonitorScope:
    """services.start_monitor/stop_monitor take the step run and run bound by execute_step."""

    @pytest.fixture
    def bound(self):
        from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

        token = bind_step_run(StepRunBinding(run_id="run-1", step_run_id="sr-7", attempt=1))
        yield
        reset_step_run(token)

    @pytest.fixture
    def manager(self, monkeypatch: pytest.MonkeyPatch):
        from unittest.mock import AsyncMock, MagicMock

        manager = MagicMock()
        manager.start_monitor = AsyncMock(return_value="db-1")
        manager.stop_everywhere = AsyncMock(return_value=True)
        manager.stop_monitor = AsyncMock(return_value=True)
        monkeypatch.setattr("apps.worker.monitor_handlers.get_monitor_manager", lambda: manager)
        return manager

    @pytest.mark.usefixtures("bound")
    async def test_stop_monitor_is_scoped_to_the_bound_run(self, manager):
        from apps.worker.step_handlers.services import WorkerHandlerServices

        assert await WorkerHandlerServices().stop_monitor("node-mon", reason="step_requested")

        manager.stop_everywhere.assert_awaited_once_with(
            "run-1", reason="step_requested", monitor_id="node-mon"
        )
        manager.stop_monitor.assert_not_awaited()

    @pytest.mark.usefixtures("bound")
    async def test_stop_monitor_returns_false_when_the_api_is_unreachable(self, manager):
        """The SDK contract is a bool: an unreachable API is "nothing stopped"."""
        import httpx

        from apps.worker.step_handlers.services import WorkerHandlerServices

        manager.stop_everywhere.side_effect = httpx.ConnectError("api down")

        assert await WorkerHandlerServices().stop_monitor("node-mon") is False

    async def test_stop_monitor_outside_a_step_stops_nothing(self, manager):
        from apps.worker.step_handlers.services import WorkerHandlerServices

        assert not await WorkerHandlerServices().stop_monitor("node-mon")

        manager.stop_everywhere.assert_not_awaited()
        manager.stop_monitor.assert_not_awaited()

    @pytest.mark.usefixtures("bound")
    async def test_start_monitor_keys_by_the_bound_step_run(self, manager):
        from apps.worker.step_handlers.services import WorkerHandlerServices

        await WorkerHandlerServices().start_monitor(
            _config(),
            [
                {
                    "instance_id": "t1",
                    "selector_index": 0,
                    "selector_type": "ip",
                    "address": "192.0.2.1",
                }
            ],
            run_id="run-1",
            step_id="node-mon",
            step_run_id=None,
            phase=None,
        )

        assert manager.start_monitor.await_args.kwargs["step_run_id"] == "sr-7"


class TestWorkerShutdown:
    """A monitor whose worker shuts down is interrupted, not completed.

    A graceful shutdown ends the worker's event loop, which cancels the tasks
    still running: the monitor loops, with no stop asked for.
    """

    @staticmethod
    async def _shut_down(state) -> None:
        """Cancel the running loop as the event loop's shutdown does."""
        import asyncio
        import contextlib

        state.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await state.task

    async def test_the_monitor_fails_and_its_step_is_not_marked_successful(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1")
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)

        await self._shut_down(state)

        assert rows.status[db_id] == MonitorStatus.FAILED
        assert state.stop_reason == "worker_shutdown"
        worker._complete_step_on_monitor_end.assert_awaited_once_with(
            state, failure=SHUTDOWN_FAILURE
        )
        assert not worker._monitors

    async def test_a_stop_asked_for_first_still_stops_the_monitor(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1")
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)

        # The stop is asked for; the shutdown cancels the loop before it ends.
        state.stop_reason = "join_fired:j1"
        state.stop_event.set()
        await self._shut_down(state)

        assert rows.status[db_id] == MonitorStatus.STOPPED
        worker._complete_step_on_monitor_end.assert_awaited_once_with(state, failure=None)

    async def test_a_stop_written_elsewhere_and_not_yet_read_stands(self):
        """The row says stopped (a join on another worker): the monitor was stopped."""
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        # A long interval: the loop does not read its row again before the shutdown.
        db_id = await _start(worker, "sr-1", interval_ms=60_000)
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)
        assert rows.set_status("run-1", MonitorStatus.STOPPED, step_run_id="sr-1") == 1

        await self._shut_down(state)

        assert rows.status[db_id] == MonitorStatus.STOPPED
        assert state.stop_reason == "stopped_externally"
        worker._complete_step_on_monitor_end.assert_awaited_once_with(state, failure=None)

    async def test_a_stop_landing_while_the_shutdown_is_recorded_stands(self):
        """A join stops the row just before the shutdown's write: the stop wins."""
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1", interval_ms=60_000)
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)
        update = worker._update_monitor_status

        async def a_join_stops_the_row_first(monitor_db_id, status, *args, **kwargs):
            if status == MonitorStatus.FAILED:
                rows.set_status("run-1", MonitorStatus.STOPPED, step_run_id="sr-1")
            return await update(monitor_db_id, status, *args, **kwargs)

        worker._update_monitor_status = a_join_stops_the_row_first

        await self._shut_down(state)

        assert rows.status[db_id] == MonitorStatus.STOPPED
        assert state.stop_reason == "stopped_externally"
        worker._complete_step_on_monitor_end.assert_awaited_once_with(state, failure=None)

    async def test_the_interrupted_step_fails_with_the_reason(self, monkeypatch):
        """What the step and the run's events say about an interrupted monitor."""
        from unittest.mock import AsyncMock, MagicMock

        from apps.worker.monitor_handlers import MonitorManager, MonitorState
        from packages.core.enums import MonitorCheckId

        client = MagicMock()
        client.patch = AsyncMock(return_value=MagicMock())
        client.post = AsyncMock(return_value=MagicMock())
        manager = MonitorManager()
        monkeypatch.setattr(manager, "_get_client", AsyncMock(return_value=client))
        state = MonitorState(
            key="run-1:node-mon:sr-1",
            monitor_db_id="db-1",
            run_id="run-1",
            step_id="node-mon",
            step_run_id="sr-1",
            monitor_id="node-mon",
            phase=None,
            check_id=MonitorCheckId("tcp_connect"),
            targets=[_target()],
            interval_ms=10,
            options={},
            schedule_mode="until_join",
            total_ticks=3,
            total_samples=3,
        )

        await manager._complete_step_on_monitor_end(state, failure=SHUTDOWN_FAILURE)

        update = client.patch.await_args.kwargs["json"]
        assert update["status"] == "FAILED"
        assert update["error"] == (
            "Monitor interrupted: the worker running it shut down before the monitor finished"
        )
        assert update["result_json"]["summary"].startswith("Monitor interrupted after 3 samples")
        [event] = [call.kwargs["json"] for call in client.post.await_args_list]
        assert event["kind"] == "error"
        assert event["message"].startswith("Monitor 'node-mon' interrupted after 3 samples")


class TestLoopFailure:
    """A sampling loop that raises fails its monitor, unless a stop got there first."""

    @staticmethod
    async def _crashed(worker) -> str:
        # The loop raises where it hands its first samples to the API.
        worker._emit_samples.side_effect = RuntimeError("sample write broke")
        db_id = await _start(worker, "sr-1", interval_ms=60_000)
        await _until(lambda: not worker._monitors)
        return db_id

    async def test_the_monitor_and_its_step_fail_with_the_error(self):
        from apps.worker.monitor_handlers import MonitorFailure
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await self._crashed(worker)

        assert rows.status[db_id] == MonitorStatus.FAILED
        assert not worker._monitors
        [call] = worker._complete_step_on_monitor_end.await_args_list
        assert call.kwargs["failure"] == MonitorFailure(
            "failed", "its sampling loop raised RuntimeError: sample write broke"
        )

    async def test_a_stop_landing_while_the_failure_is_recorded_stands(self):
        """A join stops the row just before the failure's write: the stop wins."""
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        update = worker._update_monitor_status

        async def a_join_stops_the_row_first(monitor_db_id, status, *args, **kwargs):
            if status == MonitorStatus.FAILED:
                rows.set_status("run-1", MonitorStatus.STOPPED, step_run_id="sr-1")
            return await update(monitor_db_id, status, *args, **kwargs)

        worker._update_monitor_status = a_join_stops_the_row_first
        db_id = await self._crashed(worker)

        assert rows.status[db_id] == MonitorStatus.STOPPED
        [call] = worker._complete_step_on_monitor_end.await_args_list
        assert call.args[0].stop_reason == "stopped_externally"
        assert call.kwargs["failure"] is None

    async def test_the_failed_step_says_why(self, monkeypatch):
        """What the step and the run's events say about a loop that raised."""
        from unittest.mock import AsyncMock, MagicMock

        from apps.worker.monitor_handlers import MonitorFailure, MonitorManager, MonitorState
        from packages.core.enums import MonitorCheckId

        client = MagicMock()
        client.patch = AsyncMock(return_value=MagicMock())
        client.post = AsyncMock(return_value=MagicMock())
        manager = MonitorManager()
        monkeypatch.setattr(manager, "_get_client", AsyncMock(return_value=client))
        state = MonitorState(
            key="run-1:node-mon:sr-1",
            monitor_db_id="db-1",
            run_id="run-1",
            step_id="node-mon",
            step_run_id="sr-1",
            monitor_id="node-mon",
            phase=None,
            check_id=MonitorCheckId("tcp_connect"),
            targets=[_target()],
            interval_ms=10,
            options={},
            schedule_mode="count",
            total_ticks=2,
            total_samples=2,
        )
        failure = MonitorFailure("failed", "its sampling loop raised RuntimeError: boom")

        await manager._complete_step_on_monitor_end(state, failure=failure)

        update = client.patch.await_args.kwargs["json"]
        assert update["status"] == "FAILED"
        assert update["error"] == "Monitor failed: its sampling loop raised RuntimeError: boom"
        assert update["result_json"]["summary"].startswith("Monitor failed after 2 samples")
        [event] = [call.kwargs["json"] for call in client.post.await_args_list]
        assert event["kind"] == "error"
        assert event["message"].startswith("Monitor 'node-mon' failed after 2 samples")


class TestEndNotRecorded:
    """A monitor whose end the API cannot take at once still closes its step."""

    async def test_a_stopped_monitor_closes_its_step_while_the_api_is_down(self):
        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1")
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)
        rows.down = True

        await worker.stop_all_for_run("run-1")

        assert rows.status[db_id] == MonitorStatus.RUNNING  # never written
        worker._complete_step_on_monitor_end.assert_awaited_once_with(state, failure=None)
        assert not worker._monitors

    async def test_a_failed_loop_fails_its_step_while_the_api_is_down(self):
        from apps.worker.monitor_handlers import MonitorFailure

        rows = _Rows()
        worker = _worker(rows)

        def the_api_goes_down(_samples):
            rows.down = True
            raise RuntimeError("sample write broke")

        worker._emit_samples.side_effect = the_api_goes_down
        await _start(worker, "sr-1", interval_ms=60_000)

        await _until(lambda: worker._complete_step_on_monitor_end.await_count == 1)
        [call] = worker._complete_step_on_monitor_end.await_args_list
        assert call.kwargs["failure"] == MonitorFailure(
            "failed", "its sampling loop raised RuntimeError: sample write broke"
        )

    async def test_the_end_is_recorded_once_the_api_answers_again(self):
        import httpx

        from packages.core.enums import MonitorStatus

        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1")
        [state] = worker._monitors.values()
        await _until(lambda: state.total_ticks > 0)
        update = worker._update_monitor_status
        attempts: list[MonitorStatus] = []

        async def restarting(monitor_db_id, status, *args, **kwargs):
            attempts.append(status)
            if attempts.count(MonitorStatus.STOPPED) == 1:
                raise httpx.ConnectError("api restarting")
            return await update(monitor_db_id, status, *args, **kwargs)

        worker._update_monitor_status = restarting

        await worker.stop_monitor("node-mon", run_id="run-1", reason="manual")

        assert attempts.count(MonitorStatus.STOPPED) == 2
        assert rows.status[db_id] == MonitorStatus.STOPPED

    @staticmethod
    def _closing(monkeypatch, patch_outcomes):
        """A manager whose step close meets ``patch_outcomes``, and the state to close."""
        from unittest.mock import AsyncMock, MagicMock

        from apps.worker.monitor_handlers import MonitorManager, MonitorState
        from packages.core.enums import MonitorCheckId

        client = MagicMock()
        client.patch = AsyncMock(side_effect=patch_outcomes)
        client.post = AsyncMock(return_value=MagicMock())
        manager = MonitorManager()
        monkeypatch.setattr(manager, "_get_client", AsyncMock(return_value=client))
        state = MonitorState(
            key="run-1:node-mon:sr-1",
            monitor_db_id="db-1",
            run_id="run-1",
            step_id="node-mon",
            step_run_id="sr-1",
            monitor_id="node-mon",
            phase=None,
            check_id=MonitorCheckId("tcp_connect"),
            targets=[_target()],
            interval_ms=10,
            options={},
            schedule_mode="count",
            total_ticks=2,
            total_samples=2,
        )
        return manager, state, client

    async def test_closing_the_step_is_tried_again_after_a_transient_failure(self, monkeypatch):
        from unittest.mock import MagicMock

        import httpx

        manager, state, client = self._closing(
            monkeypatch, [httpx.ConnectError("api restarting"), MagicMock()]
        )

        await manager._complete_step_on_monitor_end(state)

        assert client.patch.await_count == 2
        assert client.patch.await_args.kwargs["json"]["status"] == "SUCCESS"

    async def test_a_refused_step_close_is_not_tried_again(self, monkeypatch):
        import httpx

        request = httpx.Request("PATCH", "http://api/internal/step-runs/sr-1")
        refused = httpx.Response(404, request=request)
        manager, state, client = self._closing(monkeypatch, [refused])

        await manager._complete_step_on_monitor_end(state)

        assert client.patch.await_count == 1


class TestEndWritesAndServiceLogin:
    """A monitor's end write retries a transient login failure, not a refused credential."""

    async def test_a_transient_login_failure_is_retried(self):
        from apps.worker.monitor_handlers import _with_end_write_retries
        from packages.core.service_auth import ServiceLoginError

        calls = 0

        async def write() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ServiceLoginError("Keycloak cannot be reached: ConnectError")
            return "done"

        assert await _with_end_write_retries(write, "the end of monitor m") == "done"
        assert calls == 2

    async def test_a_refused_credential_is_not_retried(self):
        from apps.worker.monitor_handlers import _with_end_write_retries
        from packages.core.service_auth import ServiceLoginError

        calls = 0

        async def write() -> str:
            nonlocal calls
            calls += 1
            raise ServiceLoginError("Keycloak refused the login", transient=False)

        with pytest.raises(ServiceLoginError):
            await _with_end_write_retries(write, "the end of monitor m")
        assert calls == 1

    @pytest.mark.parametrize(("retry_after", "waits"), [("7", [7.0]), ("3600", [])])
    async def test_a_rate_limited_end_write_waits_as_asked(self, monkeypatch, retry_after, waits):
        import httpx

        from apps.worker import monitor_handlers

        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(monitor_handlers.asyncio, "sleep", sleep)
        request = httpx.Request("PATCH", "http://api/x")
        answers = [
            httpx.Response(429, headers={"Retry-After": retry_after}, request=request),
            httpx.Response(200, request=request),
        ]

        async def write() -> str:
            answers.pop(0).raise_for_status()
            return "done"

        if waits:
            assert await monitor_handlers._with_end_write_retries(write, "the end") == "done"
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await monitor_handlers._with_end_write_retries(write, "the end")
        assert slept == waits


class TestStopPastTheWait:
    """A stop that outlasts its wait still closes the monitor's step."""

    async def test_a_cancelled_end_still_closes_the_step(self, monkeypatch):
        import asyncio

        from packages.core.enums import MonitorStatus

        monkeypatch.setattr("apps.worker.monitor_handlers._STOP_WAIT_SECONDS", 0.05)
        rows = _Rows()
        worker = _worker(rows)
        db_id = await _start(worker, "sr-1")
        real_update = worker._update_monitor_status
        slow = {"left": 1}

        async def update(*args, **kwargs):
            # The loop's own end write hangs (Keycloak or the API down past
            # the wait); the stop's own attempt after the cancel goes through.
            if slow["left"] and kwargs.get("status", args[1] if len(args) > 1 else None) in (
                MonitorStatus.STOPPED,
                MonitorStatus.COMPLETED,
            ):
                slow["left"] -= 1
                await asyncio.sleep(5)
            return await real_update(*args, **kwargs)

        worker._update_monitor_status = update
        assert await worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="x")

        assert rows.status[db_id] == MonitorStatus.STOPPED
        worker._complete_step_on_monitor_end.assert_awaited_once()
        assert not worker._monitors

    async def test_a_failure_cut_short_by_the_stop_keeps_its_outcome(self, monkeypatch):
        """The loop failed and was still writing its end: the step closes as failed."""
        import asyncio

        from packages.core.enums import MonitorStatus

        monkeypatch.setattr("apps.worker.monitor_handlers._STOP_WAIT_SECONDS", 0.05)
        rows = _Rows()
        worker = _worker(rows)
        worker._emit_samples.side_effect = RuntimeError("emit broke")
        real_update = worker._update_monitor_status
        writing = asyncio.Event()
        slow = {"left": 1}

        async def update(*args, **kwargs):
            if slow["left"] and kwargs.get("status", args[1:2] and args[1]) == MonitorStatus.FAILED:
                slow["left"] -= 1
                writing.set()
                await asyncio.sleep(5)
            return await real_update(*args, **kwargs)

        worker._update_monitor_status = update
        db_id = await _start(worker, "sr-1")
        await asyncio.wait_for(writing.wait(), 2)
        await worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="manual")

        assert rows.status[db_id] == MonitorStatus.FAILED
        worker._complete_step_on_monitor_end.assert_awaited_once()
        assert worker._complete_step_on_monitor_end.await_args.kwargs["failure"] is not None

    async def test_a_cancel_during_a_probe_does_not_repeat_the_end(self, monkeypatch):
        """Cancelled mid-probe, the loop still writes its end: the stop does not again."""
        import asyncio

        from packages.core.enums import MonitorStatus

        monkeypatch.setattr("apps.worker.monitor_handlers._STOP_WAIT_SECONDS", 0.05)
        rows = _Rows()
        worker = _worker(rows)
        probing = asyncio.Event()

        async def hang(*args, **kwargs):
            probing.set()
            await asyncio.sleep(5)

        worker._probe_target.side_effect = hang
        real_update = worker._update_monitor_status
        ends: list[MonitorStatus] = []

        async def update(*args, **kwargs):
            status = kwargs.get("status", args[1:2] and args[1])
            if status in (MonitorStatus.STOPPED, MonitorStatus.COMPLETED, MonitorStatus.FAILED):
                ends.append(status)
            return await real_update(*args, **kwargs)

        worker._update_monitor_status = update
        await _start(worker, "sr-1")
        await asyncio.wait_for(probing.wait(), 2)
        await worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="manual")

        assert ends == [MonitorStatus.STOPPED]
        worker._complete_step_on_monitor_end.assert_awaited_once()

    async def test_two_stops_past_the_wait_end_the_monitor_once(self, monkeypatch):
        import asyncio

        from packages.core.enums import MonitorStatus

        monkeypatch.setattr("apps.worker.monitor_handlers._STOP_WAIT_SECONDS", 0.05)
        rows = _Rows()
        worker = _worker(rows)
        real_update = worker._update_monitor_status
        slow = {"left": 1}

        async def update(*args, **kwargs):
            status = kwargs.get("status", args[1:2] and args[1])
            if slow["left"] and status in (MonitorStatus.STOPPED, MonitorStatus.COMPLETED):
                slow["left"] -= 1
                await asyncio.sleep(5)
            return await real_update(*args, **kwargs)

        worker._update_monitor_status = update

        async def slow_close(*args, **kwargs):
            await asyncio.sleep(0.05)  # gives the other stop its chance to close again

        worker._complete_step_on_monitor_end.side_effect = slow_close
        await _start(worker, "sr-1")
        results = await asyncio.gather(
            worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="a"),
            worker.stop_monitor(None, run_id="run-1", step_run_id="sr-1", reason="b"),
        )
        assert results == [True, True]
        worker._complete_step_on_monitor_end.assert_awaited_once()

    async def test_stop_everywhere_survives_a_failed_login_after_a_local_stop(self):
        from packages.core.service_auth import ServiceLoginError

        rows = _Rows()
        worker = _worker(rows)
        await _start(worker, "sr-1")

        async def refuse(*args, **kwargs):
            raise ServiceLoginError("Keycloak cannot be reached: ConnectError")

        worker.set_run_records_status = refuse
        assert await worker.stop_everywhere("run-1", reason="x", step_run_id="sr-1")


@pytest.mark.asyncio
async def test_a_repeated_monitor_end_sends_the_same_keys(monkeypatch):
    """A stop that repeats a monitor's end writes names them as the loop did, so the API
    records each once."""
    from unittest.mock import AsyncMock, MagicMock

    from apps.worker.monitor_handlers import MonitorManager, MonitorState
    from packages.core.enums import MonitorCheckId

    client = MagicMock()
    client.patch = AsyncMock(return_value=MagicMock())
    client.post = AsyncMock(return_value=MagicMock())
    manager = MonitorManager()
    monkeypatch.setattr(manager, "_get_client", AsyncMock(return_value=client))
    state = MonitorState(
        key="run-1:node-mon:sr-1",
        monitor_db_id="db-1",
        run_id="run-1",
        step_id="node-mon",
        step_run_id="sr-1",
        monitor_id="node-mon",
        phase=None,
        check_id=MonitorCheckId("tcp_connect"),
        targets=[_target()],
        interval_ms=10,
        options={},
        schedule_mode="until_join",
        total_ticks=3,
        total_samples=3,
    )
    state.policy_denied_samples["r1"] = 1  # so the egress report is sent too

    def keys() -> list[str]:
        calls = client.patch.await_args_list + client.post.await_args_list
        return [call.kwargs["headers"]["Idempotency-Key"] for call in calls]

    await manager._complete_step_on_monitor_end(state, failure=None)
    first = keys()
    client.patch.reset_mock()
    client.post.reset_mock()
    await manager._complete_step_on_monitor_end(state, failure=None)

    assert keys() == first
    assert len(first) == 3 and len(set(first)) == 3
    assert all(key.startswith("monitor:") for key in first)


@pytest.mark.parametrize("monitor_id", ["WAN health", "linka-č1", "a" * 300])
def test_an_end_write_key_is_valid_for_any_monitor_id(monitor_id):
    """A monitor id may hold spaces or non-ASCII; the key must still pass the API's check."""
    from apps.api.internal_idempotency import _KEY_RE
    from apps.worker.monitor_handlers import MonitorState, _end_write_key  # noqa: F401

    state = cast("MonitorState", SimpleNamespace(monitor_id=monitor_id, step_run_id="sr-1"))
    key = _end_write_key(state, "step-end")
    assert _KEY_RE.match(key)
    assert key.isascii()
    assert key == _end_write_key(state, "step-end")
    other = cast("MonitorState", SimpleNamespace(monitor_id=monitor_id, step_run_id="sr-2"))
    assert key != _end_write_key(other, "step-end")


@pytest.mark.asyncio
async def test_an_end_event_the_other_path_is_recording_logs_no_error(caplog, monkeypatch):
    """When the loop and a stop race, the losing path gets an in-progress 503: not a failure."""
    import logging
    from unittest.mock import AsyncMock

    from apps.worker import api_utils
    from apps.worker.monitor_handlers import MonitorManager, MonitorState

    busy = SimpleNamespace(
        status_code=503,
        headers={"Idempotent-In-Progress": "true"},
        raise_for_status=lambda: (_ for _ in ()).throw(AssertionError("must not raise")),
    )
    replayed = SimpleNamespace(status_code=201, headers={}, raise_for_status=lambda: None)
    client = SimpleNamespace(post=AsyncMock(side_effect=[busy, busy, replayed]))
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    state = cast(
        MonitorState,
        SimpleNamespace(run_id="run-1", step_run_id="sr-1", step_id="mon", monitor_id="WAN"),
    )
    with caplog.at_level(logging.DEBUG, logger="apps.worker.monitor_handlers"):
        await MonitorManager()._emit_run_log_event(
            client,
            "http://api",
            state,
            None,
            "done",
            {},
            what="completion event",
            idempotency_key="k",
        )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert client.post.await_count == 3  # waited for the other path's answer


@pytest.mark.asyncio
async def test_a_step_end_waits_while_the_other_path_writes_it(monkeypatch):
    """An in-progress 503 is not success: the close repeats its key until it gets an answer."""
    from unittest.mock import AsyncMock, MagicMock

    from apps.worker import api_utils
    from apps.worker.monitor_handlers import MonitorManager, MonitorState
    from packages.core.enums import MonitorCheckId

    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    busy = MagicMock(status_code=503, headers={"Idempotent-In-Progress": "true"})
    done = MagicMock(status_code=200, headers={})
    client = MagicMock()
    client.patch = AsyncMock(side_effect=[busy, busy, done])
    client.post = AsyncMock(return_value=MagicMock(status_code=201, headers={}))
    manager = MonitorManager()
    monkeypatch.setattr(manager, "_get_client", AsyncMock(return_value=client))
    state = MonitorState(
        key="run-1:node-mon:sr-1",
        monitor_db_id="db-1",
        run_id="run-1",
        step_id="node-mon",
        step_run_id="sr-1",
        monitor_id="node-mon",
        phase=None,
        check_id=MonitorCheckId("tcp_connect"),
        targets=[_target()],
        interval_ms=10,
        options={},
        schedule_mode="until_join",
        total_ticks=3,
        total_samples=3,
    )
    await manager._complete_step_on_monitor_end(state, failure=None)
    assert client.patch.await_count == 3
    keys = {c.kwargs["headers"]["Idempotency-Key"] for c in client.patch.await_args_list}
    assert len(keys) == 1
    done.raise_for_status.assert_called_once()
