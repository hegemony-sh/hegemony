# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for worker scheduler loop logging and trigger outcomes."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from apps.scheduler import scheduler


async def _headers() -> dict[str, str]:
    return {"x-internal": "1"}


@pytest.mark.asyncio
async def test_trigger_schedule_logs_success(monkeypatch, caplog):
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.test"),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=200)
    response.raise_for_status = MagicMock()
    response.content = b'{"schedule_name":"Nightly backup","flow_name":"Core Upgrade"}'
    response.json.return_value = {
        "schedule_name": "Nightly backup",
        "flow_name": "Core Upgrade",
    }

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        result = await scheduler._trigger_schedule(
            client,
            {
                "schedule_id": "sched-1",
                "schedule_name": None,
                "flow_name": None,
            },
        )

    assert result == "triggered"
    assert "Triggered schedule: Nightly backup (sched-1) [flow=Core Upgrade]" in caplog.text


@pytest.mark.asyncio
async def test_trigger_schedule_logs_conflict(monkeypatch, caplog):
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.test"),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=409)
    response.raise_for_status = MagicMock()
    response.content = b""

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        result = await scheduler._trigger_schedule(
            client,
            {
                "schedule_id": "sched-2",
                "schedule_name": "Weekly window",
                "flow_name": "Edge Rollout",
            },
        )

    assert result == "conflict"
    assert (
        "Schedule trigger skipped (conflict): Weekly window (sched-2) [flow=Edge Rollout]"
        in caplog.text
    )
    response.raise_for_status.assert_not_called()


@pytest.mark.asyncio
async def test_run_maintenance_tick_posts_internal_endpoint(monkeypatch, caplog):
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(
            api_base_url="http://api.test",
            maintenance_tick_timeout_seconds=5,
        ),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=200)
    response.raise_for_status = MagicMock()
    response.content = b'{"ran":[{"status":"SUCCESS"}],"skipped":[{}]}'
    response.json.return_value = {"ran": [{"status": "SUCCESS"}], "skipped": [{}]}

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        result = await scheduler._run_maintenance_tick(client)

    assert result == {"ran": 1, "skipped": 1, "failed": 0}
    client.post.assert_awaited_once_with(
        "http://api.test/internal/maintenance/tick",
        headers={"x-internal": "1"},
        timeout=5,
    )
    assert "Maintenance tick summary: ran=1 skipped=1 failed=0" in caplog.text


@pytest.mark.asyncio
async def test_run_maintenance_tick_rejects_malformed_success_payload(monkeypatch):
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(
            api_base_url="http://api.test",
            maintenance_tick_timeout_seconds=5,
        ),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=200)
    response.raise_for_status = MagicMock()
    response.content = b'{"ran":{}}'
    response.json.return_value = {"ran": {}}

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with pytest.raises(ValueError, match="expected ran/skipped lists"):
        await scheduler._run_maintenance_tick(client)


@pytest.mark.asyncio
async def test_run_maintenance_loop_respects_disabled_setting(monkeypatch, caplog):
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(maintenance_enabled=False),
    )

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        await scheduler.run_maintenance_loop(asyncio.Event())

    assert "Maintenance loop disabled by configuration" in caplog.text


@pytest.mark.asyncio
async def test_trigger_schedule_logs_run_limit(monkeypatch, caplog):
    """A 429 is a deliberate skip: the API already rescheduled the occurrence."""
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.test"),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=429)
    response.raise_for_status = MagicMock()
    response.content = b""

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        result = await scheduler._trigger_schedule(
            client,
            {
                "schedule_id": "sched-3",
                "schedule_name": "Hourly sweep",
                "flow_name": "Lab routing health check",
            },
        )

    assert result == "limited"
    assert "Schedule trigger skipped (run limit)" in caplog.text
    # Must return before raise_for_status, otherwise the skip surfaces as an error.
    response.raise_for_status.assert_not_called()


@pytest.mark.asyncio
async def test_trigger_schedule_error_carries_api_detail(monkeypatch, caplog):
    """A refused trigger must log the API's reason, not just '400 Bad Request'."""
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.test"),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=400)
    response.content = b'{"detail":"Input validation errors: Field \'Change reference\'"}'
    response.json.return_value = {"detail": "Input validation errors: Field 'Change reference'"}

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with pytest.raises(scheduler.ScheduleTriggerError) as excinfo:
        await scheduler._trigger_schedule(
            client,
            {
                "schedule_id": "sched-4",
                "schedule_name": "Nightly backup",
                "flow_name": "Backup lab configs",
            },
        )

    assert excinfo.value.status_code == 400
    assert "Change reference" in excinfo.value.detail
    assert "Change reference" in str(excinfo.value)


@pytest.mark.asyncio
async def test_trigger_schedule_error_without_json_body(monkeypatch):
    """A non-JSON error body still reaches the log rather than being dropped."""
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.test"),
    )
    monkeypatch.setattr(scheduler, "get_internal_headers_async", _headers)

    response = MagicMock(status_code=502)
    response.content = b"upstream unavailable"
    response.json.side_effect = ValueError("not json")
    response.text = "upstream unavailable"

    client = MagicMock()
    client.post = AsyncMock(return_value=response)

    with pytest.raises(scheduler.ScheduleTriggerError) as excinfo:
        await scheduler._trigger_schedule(
            client,
            {"schedule_id": "sched-5", "schedule_name": None, "flow_name": None},
        )

    assert excinfo.value.detail == "upstream unavailable"


@pytest.mark.asyncio
async def test_run_schedule_loop_logs_api_detail_on_failure(monkeypatch, caplog):
    """The loop's warning carries the API's reason and status code."""
    stop_event = asyncio.Event()

    async def fake_fetch(_client):
        return [
            {
                "schedule_id": "sched-6",
                "schedule_name": "Nightly backup",
                "flow_name": "Backup lab configs",
            }
        ]

    async def fake_trigger(_client, _schedule):
        raise scheduler.ScheduleTriggerError(400, "Input validation errors: bad change_id")

    monkeypatch.setattr(scheduler, "_fetch_due_schedules", fake_fetch)
    monkeypatch.setattr(scheduler, "_trigger_schedule", fake_trigger)
    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(schedule_poll_interval_seconds=0),
    )

    async def stop_soon():
        await asyncio.sleep(0.05)
        stop_event.set()

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        await asyncio.gather(scheduler.run_schedule_loop(stop_event), stop_soon())

    assert "Input validation errors: bad change_id" in caplog.text
    failure_records = [
        record
        for record in caplog.records
        if getattr(record, "action", None) == "schedule_trigger_error"
    ]
    assert failure_records
    assert failure_records[0].status_code == 400
    assert failure_records[0].detail == "Input validation errors: bad change_id"


@pytest.mark.asyncio
async def test_run_schedule_loop_logs_trigger_summary(monkeypatch, caplog):
    stop_event = asyncio.Event()

    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(
            api_base_url="http://api.test",
            schedule_poll_interval_seconds=3600,
        ),
    )

    async def fake_fetch_due_schedules(_client):
        return [
            {"schedule_id": "due-1", "schedule_name": "S1", "flow_name": "F1"},
            {"schedule_id": "due-2", "schedule_name": "S2", "flow_name": "F2"},
        ]

    async def fake_trigger(_client, schedule):
        stop_event.set()
        return "triggered" if schedule["schedule_id"] == "due-1" else "conflict"

    monkeypatch.setattr(scheduler, "_fetch_due_schedules", fake_fetch_due_schedules)
    monkeypatch.setattr(scheduler, "_trigger_schedule", fake_trigger)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        await scheduler.run_schedule_loop(stop_event)

    assert "Scheduler found 2 due schedule(s)" in caplog.text
    assert "Scheduler trigger summary: due=2 triggered=1 conflicts=1 limited=0 failed=0" in (
        caplog.text
    )


@pytest.mark.asyncio
async def test_run_schedule_loop_counts_run_limited_as_skipped(monkeypatch, caplog):
    """A flow at its run limit is a skipped occurrence, not a trigger failure."""
    stop_event = asyncio.Event()

    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(
            api_base_url="http://api.test",
            schedule_poll_interval_seconds=3600,
        ),
    )

    async def fake_fetch_due_schedules(_client):
        return [
            {"schedule_id": "due-1", "schedule_name": "S1", "flow_name": "F1"},
            {"schedule_id": "due-2", "schedule_name": "S2", "flow_name": "F2"},
        ]

    async def fake_trigger(_client, schedule):
        stop_event.set()
        return "triggered" if schedule["schedule_id"] == "due-1" else "limited"

    monkeypatch.setattr(scheduler, "_fetch_due_schedules", fake_fetch_due_schedules)
    monkeypatch.setattr(scheduler, "_trigger_schedule", fake_trigger)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        await scheduler.run_schedule_loop(stop_event)

    assert "Scheduler trigger summary: due=2 triggered=1 conflicts=0 limited=1 failed=0" in (
        caplog.text
    )
    # The limited occurrence must not be reported as an error.
    assert "Failed to trigger schedule" not in caplog.text


@pytest.mark.asyncio
async def test_run_schedule_loop_logs_trigger_failure(monkeypatch, caplog):
    stop_event = asyncio.Event()

    monkeypatch.setattr(
        scheduler,
        "get_settings",
        lambda: SimpleNamespace(
            api_base_url="http://api.test",
            schedule_poll_interval_seconds=3600,
        ),
    )

    async def fake_fetch_due_schedules(_client):
        return [
            {"schedule_id": "due-ok", "schedule_name": None, "flow_name": None},
            {"schedule_id": "due-fail", "schedule_name": None, "flow_name": None},
        ]

    async def fake_trigger(_client, schedule):
        stop_event.set()
        if schedule["schedule_id"] == "due-fail":
            raise RuntimeError("boom")
        return "triggered"

    monkeypatch.setattr(scheduler, "_fetch_due_schedules", fake_fetch_due_schedules)
    monkeypatch.setattr(scheduler, "_trigger_schedule", fake_trigger)

    with caplog.at_level(logging.INFO, logger="apps.scheduler.scheduler"):
        await scheduler.run_schedule_loop(stop_event)

    assert "Failed to trigger schedule due-fail: boom" in caplog.text
    assert "Scheduler trigger summary: due=2 triggered=1 conflicts=0 limited=0 failed=1" in (
        caplog.text
    )
