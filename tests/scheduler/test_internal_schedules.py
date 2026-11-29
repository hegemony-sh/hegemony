# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for internal due-schedules endpoint payload shape."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from apps.api.models import FlowDefinition, Schedule as ScheduleModel
from apps.api.routers.internal import list_due_schedules
from packages.core import ScheduleStatus, ScheduleType

pytest_plugins = ["tests.conftest_db"]


@pytest.mark.asyncio
async def test_internal_due_schedules_response_has_required_item_shape(db_session):
    """Returns top-level schedules array with required due schedule fields."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Core Upgrade",
        description="Flow used by due schedule test",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.flush()

    due_schedule = ScheduleModel(
        id=uuid4(),
        name="Nightly backup",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 * * * *",
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    future_schedule = ScheduleModel(
        id=uuid4(),
        name="Future schedule",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 * * * *",
        next_run_at=datetime.now(UTC) + timedelta(hours=1),
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add_all([due_schedule, future_schedule])
    await db_session.commit()

    response = await list_due_schedules(limit=25, db=db_session)
    payload = response.model_dump(mode="json")

    assert set(payload.keys()) == {"schedules"}
    assert isinstance(payload["schedules"], list)
    assert len(payload["schedules"]) == 1

    item = payload["schedules"][0]
    assert set(item.keys()) == {"schedule_id", "schedule_name", "flow_name"}
    assert isinstance(item["schedule_id"], str)
    UUID(item["schedule_id"])  # validates uuid format
    assert item["schedule_name"] == "Nightly backup"
    assert item["flow_name"] == "Core Upgrade"


@pytest.mark.asyncio
async def test_internal_due_schedules_response_keeps_schedules_array_when_empty(db_session):
    """No due schedules still returns object with required schedules array."""
    response = await list_due_schedules(limit=25, db=db_session)
    payload = response.model_dump(mode="json")

    assert payload == {"schedules": []}
