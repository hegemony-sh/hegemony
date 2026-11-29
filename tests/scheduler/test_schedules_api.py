# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Integration tests for schedules API endpoints.

Tests cover:
- List schedules (GET /schedules)
- Get schedule by ID (GET /schedules/{id})
- Create schedule (POST /schedules)
- Update schedule (PATCH /schedules/{id})
- Trigger schedule (POST /schedules/{id}/run)
- Delete schedule (DELETE /schedules/{id})
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base, FlowDefinition, Run as RunModel, Schedule as ScheduleModel
from apps.api.routers.schedules import (
    create_schedule,
    delete_schedule,
    get_schedule,
    list_schedules,
    trigger_schedule,
    update_schedule,
)
from apps.api.schemas import ScheduleCreate, ScheduleUpdate
from apps.api.services.run_events import RunTriggerOrigin
from apps.api.services.schedules import trigger_schedule_run
from packages.core import ScheduleStatus, ScheduleType
from packages.core.enums import RunStatus, RunTriggerSource
from tests.tenancy_helpers import DEFAULT_ORG_CTX


def _normalize_tz(dt: datetime | None) -> datetime | None:
    """Normalize datetime to UTC for comparison (handles SQLite's naive datetimes)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


# ==============================================================================
# Fixtures
# ==============================================================================


@pytest_asyncio.fixture
async def db_session():
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def mock_principal():
    """Create a mock principal for testing."""
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["operator", "viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest_asyncio.fixture
async def sample_flow(db_session: AsyncSession):
    """Create a sample flow for testing."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Test Flow",
        description="Test flow description",
        definition_json={
            "nodes": [],
            "edges": [],
            "target_roles": [],
            "inputs": {},
        },
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


@pytest_asyncio.fixture
async def sample_schedule(db_session: AsyncSession, sample_flow: FlowDefinition):
    """Create a sample active schedule."""
    next_run = datetime.now(UTC) + timedelta(hours=1)
    schedule = ScheduleModel(
        id=uuid4(),
        name="Test Schedule",
        flow_id=sample_flow.id,
        flow_name=sample_flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.ONE_TIME,
        status=ScheduleStatus.ACTIVE,
        run_at=next_run,
        next_run_at=next_run,
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add(schedule)
    await db_session.commit()
    await db_session.refresh(schedule)
    return schedule


# ==============================================================================
# List Schedules Tests
# ==============================================================================


class TestListSchedules:
    """Tests for GET /schedules endpoint."""

    @pytest.mark.asyncio
    async def test_list_empty(self, db_session: AsyncSession):
        """Test listing schedules when none exist."""
        result = await list_schedules(org=DEFAULT_ORG_CTX, db=db_session)
        assert result == []

    @pytest.mark.asyncio
    async def test_list_with_schedules(
        self, db_session: AsyncSession, sample_schedule: ScheduleModel
    ):
        """Test listing schedules returns all schedules."""
        result = await list_schedules(org=DEFAULT_ORG_CTX, db=db_session)
        assert len(result) == 1
        assert result[0].id == sample_schedule.id
        assert result[0].name == sample_schedule.name


# ==============================================================================
# Get Schedule Tests
# ==============================================================================


class TestGetSchedule:
    """Tests for GET /schedules/{id} endpoint."""

    @pytest.mark.asyncio
    async def test_get_existing_schedule(
        self, db_session: AsyncSession, sample_schedule: ScheduleModel
    ):
        """Test getting an existing schedule by ID."""
        result = await get_schedule(
            schedule_id=sample_schedule.id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result.id == sample_schedule.id
        assert result.name == sample_schedule.name
        assert result.schedule_type == ScheduleType.ONE_TIME

    @pytest.mark.asyncio
    async def test_get_nonexistent_schedule(self, db_session: AsyncSession):
        """Test getting a schedule that doesn't exist returns 404."""
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await get_schedule(schedule_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
        assert exc.value.status_code == 404
        assert "not found" in exc.value.detail.lower()


# ==============================================================================
# Create Schedule Tests
# ==============================================================================


class TestCreateSchedule:
    """Tests for POST /schedules endpoint."""

    @pytest.mark.asyncio
    async def test_create_one_time_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a one-time schedule."""
        future_time = datetime.now(UTC) + timedelta(hours=2)
        request = ScheduleCreate(
            name="One-time Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.ONE_TIME,
            run_at=future_time,
            enabled=True,
        )

        result = await create_schedule(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.name == "One-time Test"
        assert result.flow_id == sample_flow.id
        assert result.schedule_type == ScheduleType.ONE_TIME
        assert result.status == ScheduleStatus.ACTIVE
        assert _normalize_tz(result.run_at) == future_time
        assert _normalize_tz(result.next_run_at) == future_time

    @pytest.mark.asyncio
    async def test_create_recurring_interval_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a recurring schedule with interval."""
        request = ScheduleCreate(
            name="Recurring Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.RECURRING,
            interval_seconds=3600,
            enabled=True,
        )

        result = await create_schedule(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.name == "Recurring Test"
        assert result.schedule_type == ScheduleType.RECURRING
        assert result.interval_seconds == 3600
        assert result.status == ScheduleStatus.ACTIVE
        assert result.next_run_at is not None

    @pytest.mark.asyncio
    async def test_create_recurring_cron_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a recurring schedule with cron expression."""
        request = ScheduleCreate(
            name="Cron Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.RECURRING,
            cron_expression="0 * * * *",
            enabled=True,
        )

        result = await create_schedule(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.name == "Cron Test"
        assert result.schedule_type == ScheduleType.RECURRING
        assert result.cron_expression == "0 * * * *"
        assert result.next_run_at is not None

    @pytest.mark.asyncio
    async def test_create_disabled_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a disabled schedule."""
        future_time = datetime.now(UTC) + timedelta(hours=2)
        request = ScheduleCreate(
            name="Disabled Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.ONE_TIME,
            run_at=future_time,
            enabled=False,
        )

        result = await create_schedule(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.status == ScheduleStatus.DISABLED

    @pytest.mark.asyncio
    async def test_create_with_params(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a schedule with flow parameters."""
        future_time = datetime.now(UTC) + timedelta(hours=2)
        request = ScheduleCreate(
            name="Params Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.ONE_TIME,
            run_at=future_time,
            params={"test_param": "value", "count": 5},
            enabled=True,
        )

        result = await create_schedule(
            request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )

        assert result.params_json == {"test_param": "value", "count": 5}

    @pytest.mark.asyncio
    async def test_create_with_nonexistent_flow(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        """Test creating a schedule with a non-existent flow returns 404."""
        from fastapi import HTTPException

        future_time = datetime.now(UTC) + timedelta(hours=2)
        request = ScheduleCreate(
            name="Invalid Flow Test",
            flow_id=uuid4(),
            schedule_type=ScheduleType.ONE_TIME,
            run_at=future_time,
            enabled=True,
        )

        with pytest.raises(HTTPException) as exc:
            await create_schedule(
                request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404
        assert "flow not found" in exc.value.detail.lower()

    @pytest.mark.asyncio
    async def test_create_one_time_in_past_fails(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test creating a one-time schedule in the past fails."""
        from fastapi import HTTPException

        past_time = datetime.now(UTC) - timedelta(hours=1)
        request = ScheduleCreate(
            name="Past Time Test",
            flow_id=sample_flow.id,
            schedule_type=ScheduleType.ONE_TIME,
            run_at=past_time,
            enabled=True,
        )

        with pytest.raises(HTTPException) as exc:
            await create_schedule(
                request=request, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 400
        assert "future" in exc.value.detail.lower()


# ==============================================================================
# Update Schedule Tests
# ==============================================================================


class TestUpdateSchedule:
    """Tests for PATCH /schedules/{id} endpoint."""

    @pytest.mark.asyncio
    async def test_update_schedule_name(
        self, db_session: AsyncSession, sample_schedule: ScheduleModel, mock_principal: Principal
    ):
        """Test updating schedule name."""
        request = ScheduleUpdate(name="Updated Name")
        result = await update_schedule(
            schedule_id=sample_schedule.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.name == "Updated Name"
        assert result.id == sample_schedule.id

    @pytest.mark.asyncio
    async def test_disable_schedule(
        self, db_session: AsyncSession, sample_schedule: ScheduleModel, mock_principal: Principal
    ):
        """Test disabling an active schedule."""
        request = ScheduleUpdate(enabled=False)
        result = await update_schedule(
            schedule_id=sample_schedule.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.status == ScheduleStatus.DISABLED

    @pytest.mark.asyncio
    async def test_enable_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test enabling a disabled schedule."""
        # Create a disabled schedule
        future_time = datetime.now(UTC) + timedelta(hours=1)
        schedule = ScheduleModel(
            id=uuid4(),
            name="Disabled Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.DISABLED,
            run_at=future_time,
            next_run_at=future_time,
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        request = ScheduleUpdate(enabled=True)
        result = await update_schedule(
            schedule_id=schedule.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.status == ScheduleStatus.ACTIVE

    @pytest.mark.asyncio
    async def test_cannot_enable_completed_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test that completed schedules cannot be re-enabled."""
        from fastapi import HTTPException

        # Create a completed schedule
        schedule = ScheduleModel(
            id=uuid4(),
            name="Completed Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.COMPLETED,
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        request = ScheduleUpdate(enabled=True)
        with pytest.raises(HTTPException) as exc:
            await update_schedule(
                schedule_id=schedule.id,
                request=request,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 400
        assert "completed" in exc.value.detail.lower()

    @pytest.mark.asyncio
    async def test_update_interval(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test updating interval for recurring schedule."""
        # Create a recurring schedule
        schedule = ScheduleModel(
            id=uuid4(),
            name="Recurring Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            interval_seconds=3600,
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        request = ScheduleUpdate(interval_seconds=7200)
        result = await update_schedule(
            schedule_id=schedule.id,
            request=request,
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

        assert result.interval_seconds == 7200
        assert result.next_run_at is not None


# ==============================================================================
# Trigger Schedule Tests
# ==============================================================================


class TestTriggerSchedule:
    """Tests for POST /schedules/{id}/run endpoint."""

    @pytest.mark.asyncio
    async def test_trigger_active_schedule(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test triggering an active schedule that is due."""
        # Create a schedule that is due now
        schedule = ScheduleModel(
            id=uuid4(),
            name="Due Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.ACTIVE,
            run_at=datetime.now(UTC) - timedelta(minutes=1),
            next_run_at=datetime.now(UTC) - timedelta(minutes=1),
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        # Mock the trigger_schedule_run function (use AsyncMock for async function)
        with patch(
            "apps.api.routers.schedules.trigger_schedule_run",
            new=AsyncMock(
                return_value=MagicMock(
                    schedule_id=schedule.id,
                    run_id=uuid4(),
                    workflow_id="test-workflow-id",
                )
            ),
        ) as mock_trigger:
            result = await trigger_schedule(
                schedule_id=schedule.id,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

            assert result.schedule_id == schedule.id
            mock_trigger.assert_awaited_once_with(
                db_session,
                schedule,
                is_manual=True,
                created_by=mock_principal.username,
            )

    @pytest.mark.asyncio
    async def test_trigger_inactive_schedule_fails(
        self, db_session: AsyncSession, sample_flow: FlowDefinition, mock_principal: Principal
    ):
        """Test triggering an inactive schedule fails."""
        from fastapi import HTTPException

        # Create a disabled schedule
        schedule = ScheduleModel(
            id=uuid4(),
            name="Disabled Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.ONE_TIME,
            status=ScheduleStatus.DISABLED,
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        with pytest.raises(HTTPException) as exc:
            await trigger_schedule(
                schedule_id=schedule.id,
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )
        assert exc.value.status_code == 400
        assert "not active" in exc.value.detail.lower()

    @pytest.mark.asyncio
    async def test_manual_trigger_keeps_schedule_provenance_without_advancing_timing(
        self, db_session: AsyncSession, sample_flow: FlowDefinition
    ):
        """Manual Run Now should stamp schedule provenance but leave cadence untouched."""
        initial_next_run = datetime.now(UTC) + timedelta(hours=1)
        schedule = ScheduleModel(
            id=uuid4(),
            name="Manual Provenance Schedule",
            flow_id=sample_flow.id,
            flow_name=sample_flow.name,
            flow_definition_version=1,
            schedule_type=ScheduleType.RECURRING,
            status=ScheduleStatus.ACTIVE,
            interval_seconds=3600,
            next_run_at=initial_next_run,
            related_targets_json={},
            params_json={},
            created_at=datetime.now(UTC),
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)

        run_id = uuid4()

        async def fake_create_run_from_request(
            db,
            request,
            created_by=None,
            run_org_id=None,
            trigger_source=None,
            trigger_origin=None,
        ):
            # "Run now" is a person, but it is still the schedule's trigger, so
            # it must not arrive as MANUAL - a flow that refuses hand-started
            # runs still answers to its own schedule.
            assert trigger_source == RunTriggerSource.RUN_NOW
            # The run's started event names the schedule.
            assert trigger_origin == RunTriggerOrigin(id=schedule.id, name=schedule.name)
            run = RunModel(
                id=run_id,
                name="Manual Schedule Run",
                flow_id=sample_flow.id,
                flow_version=1,
                flow_name=sample_flow.name,
                flow_definition_version=1,
                workflow_id="manual-schedule-workflow",
                status=RunStatus.PENDING,
                related_targets_json={},
                display_targets_json={},
                resolved_inputs_json={},
                step_targets_resolved_json={},
                params_json=request.params,
                created_at=datetime.now(UTC),
                created_by=created_by,
            )
            db.add(run)
            await db.commit()
            return MagicMock(run_id=run_id, workflow_id="manual-schedule-workflow")

        with patch(
            "apps.api.services.schedules.create_run_from_request",
            new=AsyncMock(side_effect=fake_create_run_from_request),
        ):
            response = await trigger_schedule_run(
                db_session,
                schedule,
                is_manual=True,
                created_by="test-user-123",
            )

        await db_session.refresh(schedule)
        run = await db_session.get(RunModel, run_id)

        assert response.schedule_id == schedule.id
        assert run is not None
        assert run.schedule_id == schedule.id
        assert run.schedule_name == schedule.name
        assert schedule.last_run_at is None
        assert _normalize_tz(schedule.next_run_at) == initial_next_run


# ==============================================================================
# Delete Schedule Tests
# ==============================================================================


class TestDeleteSchedule:
    """Tests for DELETE /schedules/{id} endpoint."""

    @pytest.mark.asyncio
    async def test_delete_existing_schedule(
        self, db_session: AsyncSession, sample_schedule: ScheduleModel, mock_principal: Principal
    ):
        """Test soft-deleting an existing schedule."""
        schedule_id = sample_schedule.id

        result = await delete_schedule(
            schedule_id=schedule_id, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert result is None

        # Verify schedule is soft-deleted (deleted_at is set)
        await db_session.refresh(sample_schedule)
        assert sample_schedule.deleted_at is not None

    @pytest.mark.asyncio
    async def test_delete_nonexistent_schedule(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        """Test deleting a non-existent schedule returns 404."""
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await delete_schedule(
                schedule_id=uuid4(), principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
            )
        assert exc.value.status_code == 404
        assert "not found" in exc.value.detail.lower()


# ==============================================================================
# Cron Expression Schema Validation Tests
# ==============================================================================


class TestCronExpressionValidation:
    """Tests for cron expression validation in schemas."""

    def test_reboot_rejected_in_create(self):
        """@reboot is rejected in ScheduleCreate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleCreate(
                name="Test",
                flow_id=uuid4(),
                schedule_type=ScheduleType.RECURRING,
                cron_expression="@reboot",
            )
        assert "not supported for scheduled jobs" in str(exc.value)

    def test_reboot_rejected_in_update(self):
        """@reboot is rejected in ScheduleUpdate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleUpdate(cron_expression="@reboot")
        assert "not supported for scheduled jobs" in str(exc.value)

    def test_6_field_rejected_in_create(self):
        """6-field cron expression is rejected in ScheduleCreate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleCreate(
                name="Test",
                flow_id=uuid4(),
                schedule_type=ScheduleType.RECURRING,
                cron_expression="*/10 * * * * *",
            )
        assert "Second-level precision not supported" in str(exc.value)

    def test_6_field_rejected_in_update(self):
        """6-field cron expression is rejected in ScheduleUpdate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleUpdate(cron_expression="30 0 9 * * 1-5")
        assert "5 fields" in str(exc.value)

    def test_valid_cron_accepted_in_create(self):
        """Valid 5-field cron expression is accepted."""
        schedule = ScheduleCreate(
            name="Test",
            flow_id=uuid4(),
            schedule_type=ScheduleType.RECURRING,
            cron_expression="0 9 * * 1-5",
        )
        assert schedule.cron_expression == "0 9 * * 1-5"

    def test_shortcuts_accepted_in_create(self):
        """Extended notation shortcuts are accepted."""
        schedule = ScheduleCreate(
            name="Test",
            flow_id=uuid4(),
            schedule_type=ScheduleType.RECURRING,
            cron_expression="@daily",
        )
        assert schedule.cron_expression == "@daily"

    def test_question_mark_rejected_in_create(self):
        """? character is rejected in ScheduleCreate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleCreate(
                name="Test",
                flow_id=uuid4(),
                schedule_type=ScheduleType.RECURRING,
                cron_expression="0 0 1 * ?",
            )
        assert "'?' is not supported" in str(exc.value)

    def test_question_mark_rejected_in_update(self):
        """? character is rejected in ScheduleUpdate."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            ScheduleUpdate(cron_expression="0 0 ? * 1")
        assert "'?' is not supported" in str(exc.value)
