# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Monitor rows per step run: the worker's status route and the read API.

A monitor step in a loop starts one monitor per pass under the same
``monitor_id``; each row records the step run that started it. A monitor runs
on the worker that started it, and a stop, pause or resume asked for on
another worker reaches it through its row: the internal route moves only the
rows the change applies to, and only those the filters name.
"""

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Monitor, Run, StepRun
from apps.api.routers.monitors import get_monitor, list_run_monitors
from apps.api.routers.monitors_internal import set_run_monitors_status
from apps.api.schemas import SetRunMonitorsStatusPayload
from packages.core.enums import MonitorCheckId, MonitorStatus, RunStatus
from tests.tenancy_helpers import org_ctx


def _make_run(db: AsyncSession) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name="mon-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="mon-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


def _make_step_run(db: AsyncSession, run: Run, sequence: int) -> StepRun:
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id="mon",
        name=f"Monitor pass {sequence}",
        handler="monitor.connectivity",
        sequence=sequence,
    )
    db.add(step_run)
    return step_run


def _make_monitor(
    db: AsyncSession,
    run: Run,
    status: MonitorStatus,
    *,
    step_run: StepRun | None = None,
    monitor_id: str = "mon",
) -> Monitor:
    monitor = Monitor(
        id=uuid4(),
        run_id=run.id,
        step_id="mon",
        step_run_id=step_run.id if step_run else None,
        monitor_id=monitor_id,
        check_id=MonitorCheckId.TCP_CONNECT,
        status=status,
        config_json={},
        resolved_targets_json=[],
        labels={},
    )
    db.add(monitor)
    return monitor


async def _statuses(db: AsyncSession, run: Run) -> dict[UUID, MonitorStatus]:
    query = select(Monitor).where(Monitor.run_id == run.id)
    rows = (await db.execute(query.execution_options(populate_existing=True))).scalars()
    return {row.id: row.status for row in rows}


@pytest.mark.asyncio
async def test_stop_by_step_run_reaches_only_that_passes_monitor(db_session: AsyncSession):
    run = _make_run(db_session)
    first, second = _make_step_run(db_session, run, 1), _make_step_run(db_session, run, 2)
    await db_session.flush()
    first_monitor = _make_monitor(db_session, run, MonitorStatus.RUNNING, step_run=first)
    second_monitor = _make_monitor(db_session, run, MonitorStatus.RUNNING, step_run=second)
    await db_session.commit()

    resp = await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(status=MonitorStatus.STOPPED, step_run_id=first.id),
        db=db_session,
    )

    assert resp.updated == 1
    statuses = await _statuses(db_session, run)
    assert statuses[first_monitor.id] == MonitorStatus.STOPPED
    assert statuses[second_monitor.id] == MonitorStatus.RUNNING
    stopped = await db_session.get(Monitor, first_monitor.id, populate_existing=True)
    assert stopped is not None and stopped.stopped_at is not None


@pytest.mark.asyncio
async def test_stop_by_monitor_id_leaves_ended_and_other_monitors_alone(
    db_session: AsyncSession,
):
    run = _make_run(db_session)
    other_run = _make_run(db_session)
    await db_session.flush()
    running = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    paused = _make_monitor(db_session, run, MonitorStatus.PAUSED)
    completed = _make_monitor(db_session, run, MonitorStatus.COMPLETED)
    other_id = _make_monitor(db_session, run, MonitorStatus.RUNNING, monitor_id="other")
    other_run_monitor = _make_monitor(db_session, other_run, MonitorStatus.RUNNING)
    await db_session.commit()

    resp = await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(status=MonitorStatus.STOPPED, monitor_id="mon"),
        db=db_session,
    )

    assert resp.updated == 2
    statuses = await _statuses(db_session, run)
    assert statuses[running.id] == MonitorStatus.STOPPED
    assert statuses[paused.id] == MonitorStatus.STOPPED
    assert statuses[completed.id] == MonitorStatus.COMPLETED
    assert statuses[other_id.id] == MonitorStatus.RUNNING
    assert (await _statuses(db_session, other_run))[other_run_monitor.id] == MonitorStatus.RUNNING


@pytest.mark.asyncio
async def test_pause_and_resume_move_only_running_and_paused_rows(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.flush()
    running = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    stopped = _make_monitor(db_session, run, MonitorStatus.STOPPED)
    await db_session.commit()

    paused = await set_run_monitors_status(
        run.id, SetRunMonitorsStatusPayload(status=MonitorStatus.PAUSED), db=db_session
    )
    assert paused.updated == 1
    statuses = await _statuses(db_session, run)
    assert statuses[running.id] == MonitorStatus.PAUSED
    assert statuses[stopped.id] == MonitorStatus.STOPPED

    resumed = await set_run_monitors_status(
        run.id, SetRunMonitorsStatusPayload(status=MonitorStatus.RUNNING), db=db_session
    )
    assert resumed.updated == 1
    statuses = await _statuses(db_session, run)
    assert statuses[running.id] == MonitorStatus.RUNNING
    assert statuses[stopped.id] == MonitorStatus.STOPPED


def test_only_stop_pause_and_resume_are_accepted():
    with pytest.raises(ValidationError):
        SetRunMonitorsStatusPayload.model_validate({"status": "completed"})


@pytest.mark.asyncio
async def test_the_read_api_tells_the_passes_of_a_loop_apart(db_session: AsyncSession, default_org):
    from datetime import UTC, datetime, timedelta

    run = _make_run(db_session)
    first, second = _make_step_run(db_session, run, 1), _make_step_run(db_session, run, 2)
    await db_session.flush()
    older = _make_monitor(db_session, run, MonitorStatus.STOPPED, step_run=first)
    newer = _make_monitor(db_session, run, MonitorStatus.RUNNING, step_run=second)
    older.created_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()
    org = org_ctx(default_org)

    listed = await list_run_monitors(run_id=run.id, org=org, db=db_session)
    assert {m.step_run_id for m in listed.monitors} == {first.id, second.id}

    # Both passes share the node's monitor_id: the single read is the latest
    # pass, not a server error.
    latest = await get_monitor(run_id=run.id, monitor_id="mon", org=org, db=db_session)
    assert latest.id == newer.id


# ==============================================================================
# PATCH /api/v1/monitors/{id}: an ended monitor stays ended
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("revive", [MonitorStatus.RUNNING, MonitorStatus.PAUSED])
async def test_an_update_never_revives_an_ended_monitor(db_session: AsyncSession, revive):
    """A stop written by another worker stands against a late resume or pause."""
    from datetime import UTC, datetime

    from apps.api.routers.monitors_internal import update_monitor
    from apps.api.schemas import UpdateMonitorPayload

    run = _make_run(db_session)
    await db_session.flush()
    stopped = _make_monitor(db_session, run, MonitorStatus.STOPPED)
    await db_session.commit()

    resp = await update_monitor(
        stopped.id,
        UpdateMonitorPayload(status=revive, started_at=datetime.now(UTC)),
        db=db_session,
    )

    # The response says what the monitor is, so the worker can stop it.
    assert resp.status == MonitorStatus.STOPPED
    assert (await _statuses(db_session, run))[stopped.id] == MonitorStatus.STOPPED


@pytest.mark.asyncio
async def test_an_update_applies_only_from_the_statuses_it_names(db_session: AsyncSession):
    from apps.api.routers.monitors_internal import update_monitor
    from apps.api.schemas import UpdateMonitorPayload

    run = _make_run(db_session)
    await db_session.flush()
    paused = _make_monitor(db_session, run, MonitorStatus.PAUSED)
    pending = _make_monitor(db_session, run, MonitorStatus.PENDING)
    await db_session.commit()
    start = UpdateMonitorPayload(status=MonitorStatus.RUNNING, if_status_in=[MonitorStatus.PENDING])

    assert (await update_monitor(paused.id, start, db=db_session)).status == MonitorStatus.PAUSED
    assert (await update_monitor(pending.id, start, db=db_session)).status == MonitorStatus.RUNNING


@pytest.mark.asyncio
async def test_finalizing_an_ended_monitor_still_records_its_totals(db_session: AsyncSession):
    from apps.api.routers.monitors_internal import update_monitor
    from apps.api.schemas import UpdateMonitorPayload

    run = _make_run(db_session)
    await db_session.flush()
    stopped = _make_monitor(db_session, run, MonitorStatus.STOPPED)
    await db_session.commit()

    resp = await update_monitor(
        stopped.id,
        UpdateMonitorPayload(status=MonitorStatus.STOPPED, total_ticks=7, total_samples=14),
        db=db_session,
    )

    assert resp.status == MonitorStatus.STOPPED
    row = await db_session.get(Monitor, stopped.id, populate_existing=True)
    assert row is not None and (row.total_ticks, row.total_samples) == (7, 14)


# ==============================================================================
# Live stream: terminal status per monitor, not per monitor_id
# ==============================================================================


@pytest.mark.asyncio
async def test_the_stream_reports_each_pass_ending(db_session: AsyncSession, monkeypatch):
    """Two passes share a monitor_id; each one's end is streamed, by its id."""
    import asyncio
    import json
    from contextlib import asynccontextmanager

    import apps.api.routers.monitors as monitors_router
    from apps.api.auth.principal import Principal
    from apps.api.models import OrgMembership, User
    from apps.api.tenancy import DEFAULT_ORG_ID

    @asynccontextmanager
    async def session_factory():
        yield db_session

    monkeypatch.setattr(monitors_router, "async_session_factory", session_factory)
    user = User(sub="kc-mon", username="mon", is_active=True)
    db_session.add(user)
    await db_session.flush()
    db_session.add(OrgMembership(user_id=user.id, org_id=DEFAULT_ORG_ID, role="viewer"))
    run = _make_run(db_session)
    await db_session.flush()
    first = _make_monitor(db_session, run, MonitorStatus.STOPPED)
    second = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    await db_session.commit()

    resp = await monitors_router.stream_monitor_samples(
        run_id=run.id,
        principal=Principal(
            sub="kc-mon",
            username="mon",
            email=None,
            realm_roles=[],
            client_roles=[],
            groups=[],
            is_service_account=False,
        ),
        poll_interval=0.5,
    )
    events = resp.body_iterator

    async def next_status() -> dict:
        while True:
            # Generous: a pass takes poll_interval plus two queries, but a CI
            # runner busy with the rest of the suite under coverage has taken
            # longer than 5 s for one. A timeout cancels the generator, which
            # ends quietly on cancellation, so it shows as the stream ending.
            try:
                chunk = await asyncio.wait_for(anext(events), timeout=30)
            except StopAsyncIteration:
                pytest.fail("the stream sent no monitor status within 30 s")
            text = chunk.decode() if isinstance(chunk, bytes) else str(chunk)
            if text.startswith("event: monitor_status"):
                return json.loads(text.split("data: ", 1)[1])

    try:
        assert (await next_status())["id"] == str(first.id)
        second.status = MonitorStatus.COMPLETED
        await db_session.commit()
        ended = await next_status()
        assert ended["id"] == str(second.id) and ended["status"] == "completed"
    finally:
        await events.aclose()


# ==============================================================================
# Legacy rows, and pause/resume ordered by when they were asked for
# ==============================================================================


@pytest.mark.asyncio
async def test_a_stop_can_target_the_rows_without_a_step_run(db_session: AsyncSession):
    """Rows from before step runs were recorded, without touching newer passes."""
    run = _make_run(db_session)
    step_run = _make_step_run(db_session, run, 1)
    await db_session.flush()
    legacy = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    recorded = _make_monitor(db_session, run, MonitorStatus.RUNNING, step_run=step_run)
    await db_session.commit()

    resp = await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(
            status=MonitorStatus.STOPPED, monitor_id="mon", without_step_run=True
        ),
        db=db_session,
    )

    assert resp.updated == 1
    statuses = await _statuses(db_session, run)
    assert statuses[legacy.id] == MonitorStatus.STOPPED
    assert statuses[recorded.id] == MonitorStatus.RUNNING


@pytest.mark.asyncio
async def test_a_resume_is_recorded_even_where_it_changes_nothing(db_session: AsyncSession):
    """A pause a worker writes late, for an earlier request, then cannot apply."""
    from datetime import UTC, datetime, timedelta

    from apps.api.routers.monitors_internal import update_monitor
    from apps.api.schemas import UpdateMonitorPayload

    run = _make_run(db_session)
    await db_session.flush()
    # Its pause could not be written then: the row still says running.
    monitor = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    await db_session.commit()
    paused_at = datetime.now(UTC)

    resumed = await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(
            status=MonitorStatus.RUNNING, requested_at=paused_at + timedelta(seconds=30)
        ),
        db=db_session,
    )
    assert resumed.updated == 0

    late_pause = await update_monitor(
        monitor.id,
        UpdateMonitorPayload(
            status=MonitorStatus.PAUSED,
            if_status_in=[MonitorStatus.RUNNING],
            control_requested_at=paused_at,
        ),
        db=db_session,
    )

    assert late_pause.status == MonitorStatus.RUNNING
    assert (await _statuses(db_session, run))[monitor.id] == MonitorStatus.RUNNING


@pytest.mark.asyncio
async def test_a_later_request_applies_and_an_older_one_moves_nothing(db_session: AsyncSession):
    from datetime import UTC, datetime, timedelta

    from apps.api.routers.monitors_internal import update_monitor
    from apps.api.schemas import UpdateMonitorPayload

    run = _make_run(db_session)
    await db_session.flush()
    monitor = _make_monitor(db_session, run, MonitorStatus.RUNNING)
    await db_session.commit()
    paused_at = datetime.now(UTC)

    await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(status=MonitorStatus.PAUSED, requested_at=paused_at),
        db=db_session,
    )
    # A resume that could not be written at the time is still the later request.
    late_resume = await update_monitor(
        monitor.id,
        UpdateMonitorPayload(
            status=MonitorStatus.RUNNING,
            if_status_in=[MonitorStatus.PAUSED],
            control_requested_at=paused_at + timedelta(seconds=30),
        ),
        db=db_session,
    )
    assert late_resume.status == MonitorStatus.RUNNING

    # A pause asked for before that resume (a stale retry) moves nothing.
    stale = await set_run_monitors_status(
        run.id,
        SetRunMonitorsStatusPayload(
            status=MonitorStatus.PAUSED, requested_at=paused_at + timedelta(seconds=10)
        ),
        db=db_session,
    )
    assert stale.updated == 0
    assert (await _statuses(db_session, run))[monitor.id] == MonitorStatus.RUNNING


# ==============================================================================
# PATCH /internal/step-runs/{id}: a monitor's start never lands over its end
# ==============================================================================


def _start_record() -> dict:
    """The engine's record of a monitor's start, as the worker sends it."""
    from datetime import UTC, datetime

    return {
        "status": "SUCCESS",
        "error": None,
        "result_json": {"summary": "Monitor started", "metrics": {"background_monitor": True}},
        "finished_at": datetime.now(UTC).isoformat(),
        "if_status_in": ["PENDING", "RUNNING"],
    }


@pytest.mark.asyncio
async def test_a_monitors_start_is_recorded_on_a_running_step(db_session: AsyncSession):
    from apps.api.routers.internal import update_step_run_internal
    from packages.core.enums import StepStatus

    run = _make_run(db_session)
    step_run = _make_step_run(db_session, run, 1)
    step_run.status = StepStatus.RUNNING
    await db_session.commit()

    resp = await update_step_run_internal(step_run.id, _start_record(), db=db_session)

    assert resp == {"status": "ok"}
    row = await db_session.get(StepRun, step_run.id, populate_existing=True)
    assert row is not None and row.status == StepStatus.SUCCESS
    assert row.result_json == {
        "summary": "Monitor started",
        "metrics": {"background_monitor": True},
    }


@pytest.mark.asyncio
async def test_a_monitors_start_recorded_late_keeps_the_end_it_recorded(
    db_session: AsyncSession,
):
    """The monitor failed before the engine recorded its start: the failure stands."""
    from datetime import datetime

    from apps.api.routers.internal import update_step_run_internal
    from packages.core.enums import StepStatus

    run = _make_run(db_session)
    step_run = _make_step_run(db_session, run, 1)
    step_run.status = StepStatus.FAILED
    step_run.error = "Monitor failed: its sampling loop raised RuntimeError: boom"
    step_run.result_json = {"summary": "Monitor failed after 0 samples in 0s"}
    step_run.finished_at = datetime(2026, 1, 1)
    await db_session.commit()

    resp = await update_step_run_internal(step_run.id, _start_record(), db=db_session)

    assert resp == {"status": "unchanged", "step_status": "FAILED"}
    row = await db_session.get(StepRun, step_run.id, populate_existing=True)
    assert row is not None and row.status == StepStatus.FAILED
    assert row.error == "Monitor failed: its sampling loop raised RuntimeError: boom"
    assert row.result_json == {"summary": "Monitor failed after 0 samples in 0s"}
    assert row.finished_at == datetime(2026, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("if_status_in", ["RUNNING", ["RUNNING", "DONE"], [None]])
async def test_a_malformed_status_condition_is_refused(db_session: AsyncSession, if_status_in):
    from fastapi import HTTPException

    from apps.api.routers.internal import update_step_run_internal

    run = _make_run(db_session)
    step_run = _make_step_run(db_session, run, 1)
    await db_session.commit()

    with pytest.raises(HTTPException) as refused:
        await update_step_run_internal(
            step_run.id, {"status": "SUCCESS", "if_status_in": if_status_in}, db=db_session
        )

    assert refused.value.status_code == 422
