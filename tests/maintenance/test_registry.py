# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for maintenance job registry and runner."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import MaintenanceJob
from apps.api.services import maintenance as maintenance_registry
from apps.api.services.maintenance import JobResult, JobSpec, list_job_states, run_due_jobs
from packages.core.enums import MaintenanceJobHealth, MaintenanceJobStatus
from packages.core.settings import Settings


@pytest.mark.asyncio
async def test_run_due_jobs_runs_first_tick_then_skips_until_interval(
    db_session: AsyncSession,
) -> None:
    calls: list[str] = []
    now = datetime(2026, 4, 27, tzinfo=UTC)

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        calls.append("called")
        return JobResult(scanned=1, affected=1)

    registry = {
        "demo": JobSpec(name="demo", interval_seconds=300, handler=handler, lease_seconds=60)
    }

    first = await run_due_jobs(db_session, now=now, registry=registry)
    second = await run_due_jobs(db_session, now=now + timedelta(seconds=10), registry=registry)

    assert len(calls) == 1
    assert first.ran[0].status == MaintenanceJobStatus.SUCCESS
    assert second.skipped[0].reason == "not_due"


@pytest.mark.asyncio
async def test_run_due_jobs_skips_disabled_job(db_session: AsyncSession) -> None:
    calls: list[str] = []

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        calls.append("called")
        return JobResult()

    registry = {
        "disabled": JobSpec(
            name="disabled",
            interval_seconds=0,
            handler=handler,
            lease_seconds=60,
        )
    }

    result = await run_due_jobs(
        db_session, now=datetime(2026, 4, 27, tzinfo=UTC), registry=registry
    )

    assert calls == []
    assert result.ran == []
    assert result.skipped[0].reason == "disabled"


@pytest.mark.asyncio
async def test_run_due_jobs_records_failure_without_blocking_other_jobs(
    db_session: AsyncSession,
) -> None:
    now = datetime(2026, 4, 27, tzinfo=UTC)

    async def failing_handler(_db: AsyncSession, _now: datetime) -> JobResult:
        raise RuntimeError("boom")

    async def ok_handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult(scanned=2, affected=1)

    registry = {
        "bad": JobSpec(name="bad", interval_seconds=300, handler=failing_handler, lease_seconds=60),
        "ok": JobSpec(name="ok", interval_seconds=300, handler=ok_handler, lease_seconds=60),
    }

    result = await run_due_jobs(db_session, now=now, registry=registry)

    ran_by_name = {item.name: item for item in result.ran}
    assert set(ran_by_name) == {"bad", "ok"}
    assert ran_by_name["bad"].status == MaintenanceJobStatus.FAILED
    assert ran_by_name["ok"].status == MaintenanceJobStatus.SUCCESS
    failed_row = await db_session.get(MaintenanceJob, "bad")
    assert failed_row is not None
    assert failed_row.last_status == MaintenanceJobStatus.FAILED
    assert failed_row.last_error == "boom"


@pytest.mark.asyncio
async def test_run_due_jobs_persists_last_notes(db_session: AsyncSession) -> None:
    now = datetime(2026, 4, 27, tzinfo=UTC)

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult(scanned=3, affected=2, notes={"notification_errors": 1})

    registry = {
        "notes": JobSpec(name="notes", interval_seconds=300, handler=handler, lease_seconds=60)
    }

    result = await run_due_jobs(db_session, now=now, registry=registry)
    row = await db_session.get(MaintenanceJob, "notes")

    assert result.ran[0].notes == {"notification_errors": 1}
    assert row is not None
    assert row.last_notes_json == {"notification_errors": 1}


@pytest.mark.asyncio
async def test_run_due_jobs_reclaims_expired_running_lease(db_session: AsyncSession) -> None:
    calls: list[str] = []
    now = datetime(2026, 4, 27, tzinfo=UTC)
    db_session.add(
        MaintenanceJob(
            name="stale",
            last_status=MaintenanceJobStatus.RUNNING,
            last_started_at=now - timedelta(hours=1),
            lease_expires_at=now - timedelta(seconds=1),
            updated_at=now - timedelta(hours=1),
        )
    )
    await db_session.commit()

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        calls.append("called")
        return JobResult(scanned=1, affected=1)

    registry = {
        "stale": JobSpec(name="stale", interval_seconds=300, handler=handler, lease_seconds=60)
    }

    result = await run_due_jobs(db_session, now=now, registry=registry)

    assert calls == ["called"]
    assert result.ran[0].status == MaintenanceJobStatus.SUCCESS


@pytest.mark.asyncio
async def test_run_due_jobs_respects_explicit_empty_registry(db_session: AsyncSession) -> None:
    now = datetime(2026, 4, 27, tzinfo=UTC)

    tick = await run_due_jobs(db_session, now=now, registry={})
    states = await list_job_states(db_session, now=now, registry={})

    assert tick.ran == []
    assert tick.skipped == []
    assert states == []


@pytest.mark.asyncio
async def test_renew_job_lease_once_extends_claimed_job(db_session: AsyncSession) -> None:
    claimed_at = datetime(2026, 4, 27, tzinfo=UTC)
    db_session.add(
        MaintenanceJob(
            name="renewing",
            last_status=MaintenanceJobStatus.RUNNING,
            last_started_at=claimed_at,
            lease_expires_at=claimed_at + timedelta(seconds=10),
            updated_at=claimed_at,
        )
    )
    await db_session.commit()

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult()

    spec = JobSpec(name="renewing", interval_seconds=300, handler=handler, lease_seconds=60)
    renewed_at = claimed_at + timedelta(seconds=30)

    renewed = await maintenance_registry._renew_job_lease_once(
        maintenance_registry._lease_session_factory_for(db_session),
        spec,
        claimed_at,
        now=renewed_at,
    )
    row = await db_session.get(MaintenanceJob, "renewing")

    assert renewed is True
    assert row is not None
    assert row.lease_expires_at is not None
    assert maintenance_registry._as_utc(row.lease_expires_at) == renewed_at + timedelta(seconds=60)


@pytest.mark.asyncio
async def test_lease_renewal_stops_when_a_failed_close_hides_its_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renewal cancelled mid-write stops even when its session then fails to close.

    The job cancels the renewal when its handler ends and waits for it. A
    connection the pool drops mid-query fails to close, and that error, not
    the cancellation, leaves the session; a renewal that took it for a missed
    renewal and went on would keep the job waiting forever.
    """
    renewing = asyncio.Event()
    calls = 0

    async def renew_once(*_args: object, **_kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            renewing.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise OperationalError(
                    "ROLLBACK", None, Exception("no active connection")
                ) from None
        return True

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult()

    monkeypatch.setattr(maintenance_registry, "_renew_job_lease_once", renew_once)
    monkeypatch.setattr(maintenance_registry, "_lease_renew_interval_seconds", lambda _spec: 0.01)
    spec = JobSpec(name="renewing", interval_seconds=300, handler=handler, lease_seconds=60)
    renewal = asyncio.create_task(
        maintenance_registry._renew_job_lease_periodically(
            cast(maintenance_registry.LeaseSessionFactory, None), spec, datetime.now(UTC)
        )
    )
    await renewing.wait()

    renewal.cancel()
    try:
        done, _ = await asyncio.wait([renewal], timeout=2)
    finally:
        # A renewal that swallowed the first cancellation stops at the second,
        # in its sleep, so the test fails rather than hangs.
        renewal.cancel()
    assert done == {renewal}, "the renewal went on after it was cancelled"
    assert renewal.cancelled()


@pytest.mark.asyncio
async def test_list_job_states_derives_health_and_schedule(db_session: AsyncSession) -> None:
    now = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)

    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult()

    registry = {
        "healthy": JobSpec(
            name="healthy",
            interval_seconds=300,
            handler=handler,
            lease_seconds=60,
            description="Healthy job",
        ),
        "failed": JobSpec(name="failed", interval_seconds=300, handler=handler, lease_seconds=60),
        "overdue": JobSpec(name="overdue", interval_seconds=300, handler=handler, lease_seconds=60),
        "stale": JobSpec(name="stale", interval_seconds=300, handler=handler, lease_seconds=60),
        "never": JobSpec(name="never", interval_seconds=300, handler=handler, lease_seconds=60),
        "disabled": JobSpec(name="disabled", interval_seconds=0, handler=handler, lease_seconds=60),
    }
    db_session.add_all(
        [
            MaintenanceJob(
                name="healthy",
                last_status=MaintenanceJobStatus.SUCCESS,
                last_started_at=now - timedelta(seconds=70),
                last_finished_at=now - timedelta(seconds=60),
                last_duration_ms=123,
                last_scanned=4,
                last_affected=2,
                last_notes_json={"ok": True},
                updated_at=now - timedelta(seconds=60),
            ),
            MaintenanceJob(
                name="failed",
                last_status=MaintenanceJobStatus.FAILED,
                last_started_at=now - timedelta(seconds=30),
                last_finished_at=now - timedelta(seconds=20),
                last_error="boom",
                updated_at=now - timedelta(seconds=20),
            ),
            MaintenanceJob(
                name="overdue",
                last_status=MaintenanceJobStatus.SUCCESS,
                last_started_at=now - timedelta(seconds=610),
                last_finished_at=now - timedelta(seconds=601),
                updated_at=now - timedelta(seconds=601),
            ),
            MaintenanceJob(
                name="stale",
                last_status=MaintenanceJobStatus.RUNNING,
                last_started_at=now - timedelta(hours=1),
                lease_expires_at=now - timedelta(seconds=1),
                updated_at=now - timedelta(hours=1),
            ),
        ]
    )
    await db_session.commit()

    states = await list_job_states(db_session, now=now, registry=registry, maintenance_enabled=True)
    by_name = {state.name: state for state in states}

    assert by_name["healthy"].health == MaintenanceJobHealth.HEALTHY
    assert by_name["healthy"].enabled is True
    assert by_name["healthy"].description == "Healthy job"
    assert by_name["healthy"].next_run_at == now + timedelta(seconds=240)
    assert by_name["healthy"].notes == {"ok": True}
    assert by_name["failed"].health == MaintenanceJobHealth.FAILED
    assert by_name["failed"].last_error == "boom"
    assert by_name["overdue"].health == MaintenanceJobHealth.OVERDUE
    assert by_name["overdue"].is_overdue is True
    assert by_name["stale"].health == MaintenanceJobHealth.STALE_RUNNING
    assert by_name["stale"].is_running_stale is True
    assert by_name["never"].health == MaintenanceJobHealth.NEVER_RUN
    assert by_name["disabled"].health == MaintenanceJobHealth.DISABLED
    assert by_name["disabled"].enabled is False


@pytest.mark.asyncio
async def test_list_job_states_marks_all_disabled_when_maintenance_disabled(
    db_session: AsyncSession,
) -> None:
    async def handler(_db: AsyncSession, _now: datetime) -> JobResult:
        return JobResult()

    registry = {
        "enabled_job": JobSpec(
            name="enabled_job", interval_seconds=300, handler=handler, lease_seconds=60
        )
    }

    states = await list_job_states(
        db_session,
        now=datetime(2026, 4, 27, tzinfo=UTC),
        registry=registry,
        maintenance_enabled=False,
    )

    assert states[0].enabled is False
    assert states[0].health == MaintenanceJobHealth.DISABLED
    assert states[0].next_run_at is None


def test_build_default_registry_includes_platform_sync_jobs() -> None:
    from apps.api.services.maintenance.jobs.inventory_provider_sync import (
        run as inventory_provider_sync,
    )
    from apps.api.services.maintenance.jobs.platform_sync_export import (
        run as platform_sync_export,
    )

    settings = SimpleNamespace(
        maintenance_job_lease_seconds=777,
        maintenance_run_status_sync_interval_seconds=301,
        maintenance_approval_timeouts_interval_seconds=302,
        maintenance_stale_monitors_interval_seconds=303,
        maintenance_run_event_pruning_interval_seconds=304,
        maintenance_platform_sync_export_interval_seconds=305,
        maintenance_inventory_provider_sync_interval_seconds=307,
        maintenance_inventory_provider_sync_batch_size=20,
        maintenance_file_repository_backfill_interval_seconds=308,
        maintenance_sandbox_image_pruning_interval_seconds=309,
        maintenance_audit_log_retention_interval_seconds=310,
        maintenance_inventory_sync_history_retention_interval_seconds=311,
        maintenance_internal_idempotency_key_pruning_interval_seconds=312,
        maintenance_file_upload_expiry_interval_seconds=313,
        maintenance_connection_check_interval_seconds=314,
    )

    registry = maintenance_registry.build_default_registry(settings=cast(Settings, settings))

    from apps.api.services.maintenance.jobs.sandbox_image_pruning import (
        run as sandbox_image_pruning,
    )

    assert "platform_sync_export" in registry
    assert "inventory_provider_sync" in registry
    assert registry["platform_sync_export"].interval_seconds == 305
    assert registry["inventory_provider_sync"].interval_seconds == 307
    assert registry["platform_sync_export"].lease_seconds == 777
    assert registry["inventory_provider_sync"].lease_seconds == 777
    assert registry["platform_sync_export"].handler is platform_sync_export
    assert (
        registry["platform_sync_export"].description
        == maintenance_registry.JOB_DESCRIPTIONS["platform_sync_export"]
    )
    # A profile only exports: nothing plans drift or applies Git to the platform.
    for removed_job in ("platform_sync_drift_plan", "platform_sync_auto_apply"):
        assert removed_job not in registry
        assert removed_job not in maintenance_registry.JOB_DESCRIPTIONS
    assert registry["inventory_provider_sync"].handler is inventory_provider_sync
    assert (
        registry["inventory_provider_sync"].description
        == maintenance_registry.JOB_DESCRIPTIONS["inventory_provider_sync"]
    )
    assert "sandbox_image_pruning" in registry
    assert registry["sandbox_image_pruning"].interval_seconds == 309
    assert registry["sandbox_image_pruning"].lease_seconds == 777
    assert registry["sandbox_image_pruning"].handler is sandbox_image_pruning
    assert (
        registry["sandbox_image_pruning"].description
        == maintenance_registry.JOB_DESCRIPTIONS["sandbox_image_pruning"]
    )

    # The settings attribute above only proves the field exists; assert the job
    # it configures is actually wired, or a dropped registration still passes.
    from apps.api.services.maintenance.jobs.audit_log_retention import (
        run as audit_log_retention,
    )

    assert "audit_log_retention" in registry
    assert registry["audit_log_retention"].interval_seconds == 310
    assert "inventory_sync_history_retention" in registry
    assert registry["inventory_sync_history_retention"].interval_seconds == 311
    assert registry["internal_idempotency_key_pruning"].interval_seconds == 312
    from apps.api.services.maintenance.jobs.file_upload_expiry import run as file_upload_expiry

    assert registry["file_upload_expiry"].interval_seconds == 313
    assert registry["file_upload_expiry"].handler is file_upload_expiry
    assert registry["audit_log_retention"].lease_seconds == 777
    assert registry["audit_log_retention"].handler is audit_log_retention
    assert (
        registry["audit_log_retention"].description
        == maintenance_registry.JOB_DESCRIPTIONS["audit_log_retention"]
    )
