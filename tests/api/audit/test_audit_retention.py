# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit log retention: batched, self-auditing, and a no-op while unset."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.audit import cleanup_old_audit_logs
from apps.api.models import AuditLog, AuditSink
from apps.api.routers.audit_log import run_audit_log_cleanup
from apps.api.services.audit_sequence import sequence_audit_entries
from apps.api.services.maintenance import JobSpec, _run_claimed_job, build_default_registry
from apps.api.services.maintenance.jobs.audit_log_retention import run as retention_job
from packages.core.enums import MaintenanceJobStatus
from packages.core.settings import get_settings


def _row(age_days: int) -> AuditLog:
    return AuditLog(
        id=uuid4(),
        ts=datetime.now(UTC) - timedelta(days=age_days),
        event_type="entity.created",
        actor_sub="sub-1",
        actor_username="alice",
        resource_type="device",
        resource_id=str(uuid4()),
        action="create",
        outcome="success",
        details_json={},
    )


async def _total(db) -> int:
    return (await db.execute(select(func.count()).select_from(AuditLog))).scalar_one()


async def _pruned_entries(db) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == "audit_log.pruned"))
    return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_cleanup_deletes_only_expired_rows_in_batches_and_records_itself(
    db_session, monkeypatch
):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    db_session.add_all([_row(90), _row(60), _row(45), _row(10), _row(1)])
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session, batch_size=2, max_batches=10)
    await db_session.commit()

    assert result.deleted == 3
    assert result.batches == 2
    assert result.retention_days == 30
    # Two survivors plus the entry that records the pass itself.
    assert await _total(db_session) == 3
    pruned = await _pruned_entries(db_session)
    assert len(pruned) == 1
    assert pruned[0].action == "prune"
    assert pruned[0].resource_type == "audit_log"
    assert pruned[0].details_json["deleted_count"] == 3
    assert pruned[0].details_json["batches"] == 2
    assert pruned[0].details_json["retention_days"] == 30


@pytest.mark.asyncio
async def test_max_batches_bounds_one_pass(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 1)
    db_session.add_all([_row(10) for _ in range(5)])
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session, batch_size=2, max_batches=1)
    await db_session.commit()
    assert (result.deleted, result.batches) == (2, 1)
    assert await _total(db_session) == 3 + 1  # three left over, one pruned entry


@pytest.mark.asyncio
async def test_cleanup_is_a_noop_without_retention(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", None)
    db_session.add(_row(400))
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session)
    assert (result.deleted, result.batches, result.retention_days) == (0, 0, None)
    assert await _total(db_session) == 1
    assert await _pruned_entries(db_session) == []

    job = await retention_job(db_session, datetime.now(UTC))
    assert job.affected == 0
    assert job.notes["skipped"] == "retention not configured"


@pytest.mark.asyncio
async def test_retention_job_runs_as_the_system_actor(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 7)
    db_session.add_all([_row(30), _row(2)])
    await db_session.commit()

    spec = JobSpec(
        name="audit_log_retention",
        interval_seconds=1,
        handler=retention_job,
        lease_seconds=30,
        description="x",
    )
    summary = await _run_claimed_job(db_session, spec, datetime.now(UTC))
    assert summary.status is MaintenanceJobStatus.SUCCESS
    assert summary.affected == 1
    pruned = await _pruned_entries(db_session)
    assert len(pruned) == 1
    assert pruned[0].actor_sub == "system:maintenance"
    assert pruned[0].actor_auth_method == "system"
    assert await _total(db_session) == 2


@pytest.mark.asyncio
async def test_manual_cleanup_route_commits_and_reports_the_true_count(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 7)
    db_session.add_all([_row(30), _row(20), _row(1)])
    await db_session.commit()

    result = await run_audit_log_cleanup(db=db_session)
    assert result.deleted_count == 2
    assert result.retention_days == 7
    assert "2 audit log entries" in result.message
    # Already durable when the response is built.
    await db_session.rollback()
    assert await _total(db_session) == 2
    assert len(await _pruned_entries(db_session)) == 1


@pytest.mark.asyncio
async def test_manual_cleanup_route_without_retention_deletes_nothing(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", None)
    result = await run_audit_log_cleanup(db=db_session)
    assert result.deleted_count == 0
    assert "not configured" in result.message


def test_retention_job_is_registered():
    registry = build_default_registry(get_settings())
    assert "audit_log_retention" in registry
    assert registry["audit_log_retention"].handler is retention_job


@pytest.mark.asyncio
async def test_an_explicit_zero_deletes_nothing_instead_of_falling_back(db_session, monkeypatch):
    """`batch_size or default` turned "delete nothing" into "delete the default"."""
    monkeypatch.setattr(get_settings(), "audit_retention_days", 1)
    db_session.add_all([_row(age_days=10) for _ in range(3)])
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session, batch_size=0)
    assert result.deleted == 0, "an explicit 0 is an instruction, not a missing value"

    result = await cleanup_old_audit_logs(db_session, max_batches=0)
    assert result.deleted == 0
    assert result.batches == 0


@pytest.mark.asyncio
async def test_a_negative_bound_is_refused(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 1)
    with pytest.raises(ValueError):
        await cleanup_old_audit_logs(db_session, batch_size=-1)


# ---------------------------------------------------------------------------
# Audit stream hold
# ---------------------------------------------------------------------------


def _sink(*, delivered_seq: int, enabled: bool = True) -> AuditSink:
    return AuditSink(
        id=uuid4(),
        name=f"siem-{uuid4().hex[:6]}",
        sink_type="fake",
        event_format="hegemony.v1",
        config={},
        enabled=enabled,
        delivered_seq=delivered_seq,
        status="healthy",
        consecutive_failures=0,
        created_at=datetime.now(UTC),
    )


async def _numbered_rows(db, ages: list[int]) -> None:
    db.add_all([_row(age) for age in ages])
    await db.commit()
    await sequence_audit_entries(db)
    await db.commit()


async def _ages_left(db) -> list[int]:
    rows = await db.execute(select(AuditLog.ts).where(AuditLog.event_type == "entity.created"))
    now = datetime.now(UTC)
    return sorted(round((now - ts.replace(tzinfo=UTC)).days) for (ts,) in rows)


@pytest.mark.asyncio
async def test_retention_keeps_what_an_enabled_sink_has_not_received(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    monkeypatch.setattr(get_settings(), "audit_stream_max_hold_days", 30)
    # Oldest first, so seq 1 is 50 days old and seq 3 is 40 days old.
    await _numbered_rows(db_session, [50, 45, 40, 1])
    db_session.add_all([_sink(delivered_seq=1), _sink(delivered_seq=0, enabled=False)])
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session)
    await db_session.commit()

    assert result.deleted == 1
    assert await _ages_left(db_session) == [1, 40, 45]


@pytest.mark.asyncio
async def test_the_hold_ends_after_the_maximum(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    monkeypatch.setattr(get_settings(), "audit_stream_max_hold_days", 10)
    await _numbered_rows(db_session, [50, 45, 35, 1])
    db_session.add(_sink(delivered_seq=0))
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session)
    await db_session.commit()

    assert result.deleted == 2
    assert await _ages_left(db_session) == [1, 35]


@pytest.mark.asyncio
async def test_a_disabled_sink_holds_nothing(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    await _numbered_rows(db_session, [50, 45, 1])
    db_session.add(_sink(delivered_seq=0, enabled=False))
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session)
    await db_session.commit()

    assert result.deleted == 2


@pytest.mark.asyncio
async def test_entries_past_the_hold_are_numbered_before_they_go(db_session, monkeypatch):
    """An entry deleted unnumbered would leave no hole, so no gap would be recorded."""
    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    monkeypatch.setattr(get_settings(), "audit_stream_max_hold_days", 10)
    # A failing sink never let the dispatcher number these.
    db_session.add_all([_row(50), _row(45), _row(1)])
    db_session.add(_sink(delivered_seq=0))
    await db_session.commit()

    result = await cleanup_old_audit_logs(db_session)
    await db_session.commit()

    assert result.deleted == 2
    [(seq,)] = (
        await db_session.execute(
            select(AuditLog.seq).where(AuditLog.event_type == "entity.created")
        )
    ).all()
    # The survivor holds seq 3: seqs 1 and 2 are the hole the sink reports as a gap.
    assert seq == 3


@pytest.mark.asyncio
async def test_retention_takes_the_lock_that_adding_a_sink_takes(db_session, monkeypatch):
    import apps.api.services.audit_sequence as audit_sequence

    monkeypatch.setattr(get_settings(), "audit_retention_days", 30)
    calls: list[str] = []
    real = audit_sequence.lock_audit_sequence

    async def spy(db):
        calls.append("lock")
        await real(db)

    monkeypatch.setattr(audit_sequence, "lock_audit_sequence", spy)
    db_session.add(_row(50))
    await db_session.commit()

    await cleanup_old_audit_logs(db_session)

    assert calls == ["lock"]
