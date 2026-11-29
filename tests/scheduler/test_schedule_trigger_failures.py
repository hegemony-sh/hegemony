# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A refused schedule trigger must be recorded, and must not be retried forever.

The internal trigger endpoint claims a due schedule by clearing ``next_run_at``.
When run creation was refused (invalid flow inputs, a deleted flow) the claim
used to roll back with the reason discarded, so the scheduler re-triggered the
same doomed occurrence on every poll — 15 seconds apart, indefinitely, with
nothing on the schedule to say why.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.models import Base, FlowDefinition, Schedule as ScheduleModel
from apps.api.routers.internal import trigger_schedule_internal
from apps.api.services.schedules import (
    _advance_past_occurrence,
    record_transient_failure,
    record_trigger_failure,
)
from packages.core import ScheduleStatus, ScheduleType


def _aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; compare them in UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _detach(session: AsyncSession) -> None:
    """Drop the fixture's instances from the identity map.

    The claiming UPDATE carries a ``next_run_at <= now`` clause that SQLAlchemy
    also evaluates in Python against session-resident rows. SQLite returns
    naive datetimes, so a resident fixture row would make that comparison raise
    where Postgres (which stores the offset) never does.
    """
    session.expunge_all()


@pytest_asyncio.fixture
async def db_session():
    """An isolated in-memory database for one test."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def due_schedule(db_session: AsyncSession) -> ScheduleModel:
    """A recurring schedule that is due right now."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Backup lab configs",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    schedule = ScheduleModel(
        id=uuid4(),
        name="Nightly config backup",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 2 * * *",
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add(schedule)
    await db_session.commit()
    await db_session.refresh(schedule)
    return schedule


class TestRecordTriggerFailure:
    """Unit behaviour of the helper the endpoint uses."""

    def test_records_reason_and_advances_recurring(self) -> None:
        """A recurring schedule keeps its cadence and stops being due now."""
        schedule = ScheduleModel(
            id=uuid4(),
            name="Nightly",
            flow_id=uuid4(),
            flow_name="Backup",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            cron_expression="0 2 * * *",
            next_run_at=None,  # claimed by the trigger endpoint
            related_targets_json={},
            params_json={},
        )

        record_trigger_failure(schedule, "Input validation errors: Field 'Change reference'")

        assert schedule.last_error == "Input validation errors: Field 'Change reference'"
        assert schedule.last_error_at is not None
        # Advanced to the next cron slot, so the next poll no longer sees it due.
        next_run_at = schedule.next_run_at
        assert next_run_at is not None
        assert _aware(next_run_at) > datetime.now(UTC)

    def test_one_time_schedule_stops_instead_of_retrying(self) -> None:
        """A one-time schedule has no next slot, and a retry changes nothing.

        Rescheduling it would re-run the same refused request every few minutes
        for as long as the schedule exists.
        """
        schedule = ScheduleModel(
            id=uuid4(),
            name="One shot",
            flow_id=uuid4(),
            flow_name="Backup",
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.ACTIVE,
            run_at=datetime.now(UTC),
            next_run_at=None,
            related_targets_json={},
            params_json={},
        )

        record_trigger_failure(schedule, "Flow has no committed version")

        assert schedule.next_run_at is None
        assert schedule.last_error == "Flow has no committed version"
        # Still active, so the operator can fix the cause and use Run Now.
        assert schedule.status == ScheduleStatus.ACTIVE

    def test_run_limit_skip_still_retries_a_one_time_schedule(self) -> None:
        """A transient limit must not drop a one-time schedule's only run."""
        schedule = ScheduleModel(
            id=uuid4(),
            name="One shot",
            flow_id=uuid4(),
            flow_name="Backup",
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.ACTIVE,
            run_at=datetime.now(UTC),
            next_run_at=None,
            related_targets_json={},
            params_json={},
        )

        _advance_past_occurrence(schedule, now=datetime.now(UTC), retry_one_time=True)

        next_run_at = schedule.next_run_at
        assert next_run_at is not None
        assert _aware(next_run_at) > datetime.now(UTC) + timedelta(minutes=1)
        # A limit skip is routine, so it leaves no error behind.
        assert schedule.last_error is None

    def test_inactive_schedule_is_not_rescheduled(self) -> None:
        """A schedule disabled by a deleted flow must never become due again."""
        schedule = ScheduleModel(
            id=uuid4(),
            name="Orphan",
            flow_id=None,
            flow_name="Deleted flow",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.DISABLED,
            cron_expression="0 2 * * *",
            next_run_at=None,
            related_targets_json={},
            params_json={},
        )

        record_trigger_failure(schedule, "Schedule flow has been deleted.")

        assert schedule.next_run_at is None
        assert schedule.last_error == "Schedule flow has been deleted."

    def test_transient_failure_retries_shortly_and_keeps_status(self) -> None:
        """A server-side failure is recorded and retried, never skipped."""
        schedule = ScheduleModel(
            id=uuid4(),
            name="Nightly",
            flow_id=uuid4(),
            flow_name="Backup",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            cron_expression="0 2 * * *",
            next_run_at=None,  # claimed, and the claim already committed
            related_targets_json={},
            params_json={},
        )

        record_transient_failure(schedule, "Failed to start workflow: temporal down")

        assert schedule.last_error == "Failed to start workflow: temporal down"
        assert schedule.status == ScheduleStatus.ACTIVE
        next_run_at = schedule.next_run_at
        assert next_run_at is not None
        now = datetime.now(UTC)
        assert now < _aware(next_run_at) <= now + timedelta(minutes=6)

    def test_long_reason_is_truncated(self) -> None:
        """A long refusal is bounded before it reaches the row and the log."""
        schedule = ScheduleModel(
            id=uuid4(),
            name="Nightly",
            flow_id=uuid4(),
            flow_name="Backup",
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            interval_seconds=3600,
            next_run_at=None,
            related_targets_json={},
            params_json={},
        )

        record_trigger_failure(schedule, "x" * 5000)

        assert schedule.last_error is not None
        assert len(schedule.last_error) == 1000


class TestTriggerEndpointFailureHandling:
    """The internal endpoint's behaviour when run creation is refused."""

    @pytest.mark.asyncio
    async def test_rejected_run_records_reason_and_skips_occurrence(
        self, db_session: AsyncSession, due_schedule: ScheduleModel
    ) -> None:
        """A refused run is recorded and its occurrence is not retried."""
        detail = "Input validation errors: Field 'Change reference': Must match pattern"
        _detach(db_session)

        with (
            patch(
                "apps.api.routers.internal.trigger_schedule_run",
                new=AsyncMock(side_effect=HTTPException(status_code=400, detail=detail)),
            ),
            patch("apps.api.routers.internal.emit_audit_log", new=AsyncMock()),
            pytest.raises(HTTPException) as exc_info,
        ):
            await trigger_schedule_internal(schedule_id=due_schedule.id, db=db_session)

        assert exc_info.value.status_code == 400

        db_session.expire_all()
        stored = await db_session.get(ScheduleModel, due_schedule.id)
        assert stored is not None
        assert stored.last_error == detail
        assert stored.last_error_at is not None
        # The claim is not simply rolled back: the occurrence is skipped, so the
        # scheduler stops re-triggering it on every poll.
        next_run_at = stored.next_run_at
        assert next_run_at is not None
        assert _aware(next_run_at) > datetime.now(UTC)

    @pytest.mark.asyncio
    async def test_deleted_flow_disables_and_records(
        self, db_session: AsyncSession, due_schedule: ScheduleModel
    ) -> None:
        """A schedule whose flow is gone is disabled, with the reason kept."""
        message = "Schedule flow has been deleted. Schedule has been disabled."
        _detach(db_session)

        async def _disable_and_fail(_db, schedule, **_kwargs):
            schedule.status = ScheduleStatus.DISABLED
            raise ValueError(message)

        with (
            patch("apps.api.routers.internal.trigger_schedule_run", new=_disable_and_fail),
            patch("apps.api.routers.internal.emit_audit_log", new=AsyncMock()),
            pytest.raises(HTTPException) as exc_info,
        ):
            await trigger_schedule_internal(schedule_id=due_schedule.id, db=db_session)

        assert exc_info.value.status_code == 400

        db_session.expire_all()
        stored = await db_session.get(ScheduleModel, due_schedule.id)
        assert stored is not None
        assert stored.status == ScheduleStatus.DISABLED
        assert stored.last_error == message
        assert stored.next_run_at is None

    @pytest.mark.asyncio
    async def test_server_error_is_recorded_and_retried_soon(
        self, db_session: AsyncSession, due_schedule: ScheduleModel
    ) -> None:
        """A 5xx keeps the occurrence: recorded, then retried after a short delay.

        Run creation commits before it starts the workflow, so the claim is
        already persisted when a 5xx surfaces; a rollback cannot restore it.
        """
        _detach(db_session)

        with (
            patch(
                "apps.api.routers.internal.trigger_schedule_run",
                new=AsyncMock(
                    side_effect=HTTPException(
                        status_code=500, detail="Failed to start workflow: temporal down"
                    )
                ),
            ),
            patch("apps.api.routers.internal.emit_audit_log", new=AsyncMock()),
            pytest.raises(HTTPException) as exc_info,
        ):
            await trigger_schedule_internal(schedule_id=due_schedule.id, db=db_session)

        assert exc_info.value.status_code == 500

        db_session.expire_all()
        stored = await db_session.get(ScheduleModel, due_schedule.id)
        assert stored is not None
        assert stored.last_error == "Failed to start workflow: temporal down"
        # Not skipped to the next cron slot (tomorrow), and not left unclaimed:
        # due again within minutes.
        next_run_at = stored.next_run_at
        assert next_run_at is not None
        now = datetime.now(UTC)
        assert now < _aware(next_run_at) <= now + timedelta(minutes=6)
