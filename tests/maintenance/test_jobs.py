# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for individual maintenance job handlers."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import ApprovalRequest, Monitor, Run, RunEvent
from apps.api.services.maintenance import get_rowcount
from apps.api.services.maintenance.jobs import approval_timeouts, run_event_pruning, stale_monitors
from packages.core.enums import ApprovalStatus, EventKind, MonitorCheckId, MonitorStatus, RunStatus


def _run_model(*, status: RunStatus, created_at: datetime | None = None) -> Run:
    run_id = uuid4()
    return Run(
        id=run_id,
        name="Test Run",
        flow_id=None,
        flow_version=1,
        flow_name="Test Flow",
        workflow_id=f"wf-{run_id}",
        status=status,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=created_at or datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_approval_timeouts_expires_only_elapsed_pending_approvals(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    run = _run_model(status=RunStatus.WAITING_APPROVAL, created_at=now - timedelta(hours=1))
    expired = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="approve",
        title="Approve change",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(minutes=10),
        timeout_seconds=60,
        meta_json={},
    )
    not_elapsed = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="approve-later",
        title="Approve later",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(seconds=30),
        timeout_seconds=60,
        meta_json={},
    )
    db_session.add_all([run, expired, not_elapsed])
    await db_session.commit()

    async def fake_trigger_notification_workflow(**_kwargs):
        return {}

    monkeypatch.setattr(
        approval_timeouts,
        "trigger_notification_workflow",
        fake_trigger_notification_workflow,
    )

    result = await approval_timeouts.run(db_session, now)
    await db_session.commit()
    await db_session.refresh(expired)
    await db_session.refresh(not_elapsed)

    assert result.scanned == 1
    assert result.affected == 1
    assert expired.status == ApprovalStatus.EXPIRED
    assert not_elapsed.status == ApprovalStatus.PENDING

    events = list(
        (
            await db_session.execute(
                select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].kind == EventKind.ERROR
    assert events[0].attrs["approval_id"] == str(expired.id)


@pytest.mark.asyncio
async def test_approval_timeouts_records_notification_failures_after_expiring(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    run = _run_model(status=RunStatus.WAITING_APPROVAL, created_at=now - timedelta(hours=1))
    expired = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="approve",
        title="Approve change",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(minutes=10),
        timeout_seconds=60,
        meta_json={},
    )
    db_session.add_all([run, expired])
    await db_session.commit()

    async def fake_trigger_notification_workflow(**_kwargs):
        raise RuntimeError("notification dispatch failed")

    monkeypatch.setattr(
        approval_timeouts,
        "trigger_notification_workflow",
        fake_trigger_notification_workflow,
    )

    result = await approval_timeouts.run(db_session, now)
    await db_session.commit()
    await db_session.refresh(expired)

    assert result.affected == 1
    assert expired.status == ApprovalStatus.EXPIRED
    assert "notification_errors" in result.notes
    errors = result.notes["notification_errors"]
    assert isinstance(errors, list)
    assert str(expired.id) in errors[0]

    events = list(
        (await db_session.execute(select(RunEvent).where(RunEvent.run_id == run.id)))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].attrs["approval_id"] == str(expired.id)


@pytest.mark.asyncio
async def test_approval_timeouts_records_notification_start_errors_after_expiring(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    run = _run_model(status=RunStatus.WAITING_APPROVAL, created_at=now - timedelta(hours=1))
    expired = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="approve",
        title="Approve change",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(minutes=10),
        timeout_seconds=60,
        meta_json={},
    )
    db_session.add_all([run, expired])
    await db_session.commit()

    async def fake_trigger_notification_workflow(**_kwargs):
        return {"error": "temporal unavailable"}

    monkeypatch.setattr(
        approval_timeouts,
        "trigger_notification_workflow",
        fake_trigger_notification_workflow,
    )

    result = await approval_timeouts.run(db_session, now)
    await db_session.commit()
    await db_session.refresh(expired)

    assert result.scanned == 1
    assert result.affected == 1
    assert expired.status == ApprovalStatus.EXPIRED
    assert result.notes == {
        "notification_errors": [f"approval_id={expired.id}: temporal unavailable"]
    }


@pytest.mark.asyncio
async def test_stale_monitors_marks_monitors_stopped_for_terminal_runs(
    db_session: AsyncSession,
) -> None:
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    terminal_run = _run_model(status=RunStatus.SUCCESS, created_at=now - timedelta(hours=1))
    paused_run = _run_model(status=RunStatus.PAUSED, created_at=now - timedelta(hours=1))
    stale = Monitor(
        id=uuid4(),
        run_id=terminal_run.id,
        monitor_id="ping",
        check_id=MonitorCheckId.ICMP_PING,
        status=MonitorStatus.RUNNING,
        config_json={},
        resolved_targets_json=[],
        labels={},
        created_at=now - timedelta(minutes=5),
    )
    still_active = Monitor(
        id=uuid4(),
        run_id=paused_run.id,
        monitor_id="ping",
        check_id=MonitorCheckId.ICMP_PING,
        status=MonitorStatus.RUNNING,
        config_json={},
        resolved_targets_json=[],
        labels={},
        created_at=now - timedelta(minutes=5),
    )
    db_session.add_all([terminal_run, paused_run, stale, still_active])
    await db_session.commit()

    result = await stale_monitors.run(db_session, now)
    await db_session.commit()
    await db_session.refresh(stale)
    await db_session.refresh(still_active)

    assert result.scanned == 1
    assert result.affected == 1
    assert stale.status == MonitorStatus.STOPPED
    assert stale.stopped_at is not None
    assert stale_monitors._as_utc(stale.stopped_at) == now
    assert still_active.status == MonitorStatus.RUNNING


def test_stale_monitor_timestamp_conversion_normalizes_to_utc() -> None:
    source = datetime(2026, 4, 27, 14, tzinfo=timezone(timedelta(hours=2)))

    assert stale_monitors._as_utc(source) == datetime(2026, 4, 27, 12, tzinfo=UTC)


def test_stale_monitors_rowcount_treats_negative_as_unknown() -> None:
    class _Result:
        rowcount = -1

    assert get_rowcount(_Result()) is None


@pytest.mark.asyncio
async def test_run_event_pruning_uses_ts_and_terminal_parent_status(
    db_session: AsyncSession,
) -> None:
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    old = now - timedelta(days=91)
    terminal_run = _run_model(status=RunStatus.SUCCESS, created_at=old)
    active_run = _run_model(status=RunStatus.RUNNING, created_at=old)
    paused_run = _run_model(status=RunStatus.PAUSED, created_at=old)
    db_session.add_all([terminal_run, active_run, paused_run])
    await db_session.flush()

    terminal_event = RunEvent(
        id=uuid4(),
        run_id=terminal_run.id,
        ts=old,
        seq=1,
        kind=EventKind.LOG,
        message="old terminal",
        attrs={},
    )
    active_event = RunEvent(
        id=uuid4(),
        run_id=active_run.id,
        ts=old,
        seq=1,
        kind=EventKind.LOG,
        message="old active",
        attrs={},
    )
    paused_event = RunEvent(
        id=uuid4(),
        run_id=paused_run.id,
        ts=old,
        seq=1,
        kind=EventKind.LOG,
        message="old paused",
        attrs={},
    )
    db_session.add_all([terminal_event, active_event, paused_event])
    await db_session.commit()

    result = await run_event_pruning.run(db_session, now)
    await db_session.commit()

    remaining_ids = set((await db_session.execute(select(RunEvent.id))).scalars().all())
    assert result.affected == 1
    assert terminal_event.id not in remaining_ids
    assert active_event.id in remaining_ids
    assert paused_event.id in remaining_ids


def test_run_event_pruning_rowcount_treats_negative_as_unknown() -> None:
    class _Result:
        rowcount = -1

    assert get_rowcount(_Result()) is None
