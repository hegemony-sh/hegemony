# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-flow live signals on the flow list: schedule count and last run.

The list is where someone decides which flow to open, and "does anything
trigger this?" and "did it work last time?" are the two questions a name and
a description cannot answer. Both are loaded with one grouped query each, not
one per row.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import Run, Schedule
from apps.api.routers.flows import create_flow, list_flows
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
)
from packages.core.enums import RunStatus, ScheduleStatus, ScheduleType


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


def _flow_create(name: str) -> FlowDefinitionCreate:
    return FlowDefinitionCreate(
        name=name,
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
                FlowGraphNode(id="end", type=FlowGraphNodeType.TERMINAL, name="End"),
            ],
            edges=[
                FlowGraphEdge.model_validate(
                    {"source": "start", "source_outcome": "start", "target": "end"}
                )
            ],
        ),
    )


def _add_run(
    db: AsyncSession,
    *,
    flow_id,
    status: RunStatus,
    created_at: datetime,
    finished_at: datetime | None = None,
    started_at: datetime | None = None,
    deleted: bool = False,
) -> Run:
    run = Run(
        id=uuid4(),
        name=f"run-{uuid4().hex[:8]}",
        flow_id=flow_id,
        flow_version=1,
        flow_name="Test Flow",
        workflow_id=f"wf-{uuid4().hex[:12]}",
        status=status,
        created_at=created_at,
        started_at=started_at,
        finished_at=finished_at,
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    db.add(run)
    return run


def _add_schedule(db: AsyncSession, *, flow_id, name: str, deleted: bool = False) -> Schedule:
    schedule = Schedule(
        name=name,
        flow_id=flow_id,
        flow_name="Test Flow",
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        cron_expression="0 * * * *",
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    db.add(schedule)
    return schedule


async def _list_one(db: AsyncSession, name: str):
    listed = await list_flows(db)
    return next(item for item in listed if item.name == name)


@pytest.mark.asyncio
async def test_a_flow_with_no_runs_or_schedules_reports_neither(db_session: AsyncSession) -> None:
    await create_flow(_flow_create("Quiet Flow"), _principal(), db_session)

    item = await _list_one(db_session, "Quiet Flow")
    assert item.schedule_count == 0
    assert item.last_run_id is None
    assert item.last_run_status is None
    assert item.last_run_at is None


@pytest.mark.asyncio
async def test_schedule_count_ignores_deleted_schedules(db_session: AsyncSession) -> None:
    flow = await create_flow(_flow_create("Scheduled Flow"), _principal(), db_session)
    _add_schedule(db_session, flow_id=flow.id, name="nightly")
    _add_schedule(db_session, flow_id=flow.id, name="weekly")
    _add_schedule(db_session, flow_id=flow.id, name="retired", deleted=True)
    await db_session.commit()

    item = await _list_one(db_session, "Scheduled Flow")
    assert item.schedule_count == 2


@pytest.mark.asyncio
async def test_last_run_is_the_most_recent_one(db_session: AsyncSession) -> None:
    flow = await create_flow(_flow_create("Busy Flow"), _principal(), db_session)
    now = datetime.now(UTC)
    _add_run(
        db_session,
        flow_id=flow.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(hours=2),
        finished_at=now - timedelta(hours=2) + timedelta(minutes=1),
    )
    newest = _add_run(
        db_session,
        flow_id=flow.id,
        status=RunStatus.FAILED,
        created_at=now - timedelta(minutes=10),
        finished_at=now - timedelta(minutes=9),
    )
    await db_session.commit()

    item = await _list_one(db_session, "Busy Flow")
    assert item.last_run_id == newest.id
    assert item.last_run_status == RunStatus.FAILED
    assert item.last_run_at is not None


@pytest.mark.asyncio
async def test_a_running_run_reports_when_it_started(db_session: AsyncSession) -> None:
    """An unfinished run has no finished_at; falling back to started_at keeps
    the row from reading as "never run" while the run is in flight."""
    flow = await create_flow(_flow_create("Running Flow"), _principal(), db_session)
    now = datetime.now(UTC)
    started = now - timedelta(minutes=3)
    _add_run(
        db_session,
        flow_id=flow.id,
        status=RunStatus.RUNNING,
        created_at=now - timedelta(minutes=4),
        started_at=started,
    )
    await db_session.commit()

    item = await _list_one(db_session, "Running Flow")
    assert item.last_run_status == RunStatus.RUNNING
    assert item.last_run_at is not None
    assert item.last_run_at.replace(tzinfo=UTC) == started.replace(tzinfo=UTC)


@pytest.mark.asyncio
async def test_deleted_runs_do_not_count_as_the_last_run(db_session: AsyncSession) -> None:
    flow = await create_flow(_flow_create("Pruned Flow"), _principal(), db_session)
    now = datetime.now(UTC)
    kept = _add_run(
        db_session,
        flow_id=flow.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(hours=1),
        finished_at=now - timedelta(minutes=59),
    )
    _add_run(
        db_session,
        flow_id=flow.id,
        status=RunStatus.FAILED,
        created_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=4),
        deleted=True,
    )
    await db_session.commit()

    item = await _list_one(db_session, "Pruned Flow")
    assert item.last_run_id == kept.id
    assert item.last_run_status == RunStatus.SUCCESS


@pytest.mark.asyncio
async def test_stats_are_per_flow(db_session: AsyncSession) -> None:
    """One grouped query serves every row, so the mapping back to each flow is
    the part worth pinning down."""
    first = await create_flow(_flow_create("Flow One"), _principal(), db_session)
    second = await create_flow(_flow_create("Flow Two"), _principal(), db_session)
    now = datetime.now(UTC)
    _add_schedule(db_session, flow_id=first.id, name="only-on-first")
    _add_run(
        db_session,
        flow_id=second.id,
        status=RunStatus.SUCCESS,
        created_at=now - timedelta(minutes=1),
        finished_at=now,
    )
    await db_session.commit()

    one = await _list_one(db_session, "Flow One")
    two = await _list_one(db_session, "Flow Two")
    assert (one.schedule_count, one.last_run_status) == (1, None)
    assert (two.schedule_count, two.last_run_status) == (0, RunStatus.SUCCESS)
