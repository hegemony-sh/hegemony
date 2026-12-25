# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run's event log opens with how it started and closes with how it ended.

The start line says how the run was started and by whom or what: a person by
hand, a person pressing Run now on a schedule, the schedule itself, a webhook,
or a parent flow. The finished line says the final status, and names the
terminal the run reached when that terminal is not the default *Success* or
*Failure*.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition, FlowDefinitionVersion, Run, RunEvent, StepRun
from apps.api.routers.internal import cancel_run_internal, update_run_internal
from apps.api.routers.runs import cancel_run
from apps.api.schemas import RunCreate
from apps.api.services.run_events import (
    RUN_FINISHED_MILESTONE,
    RUN_STARTED_MILESTONE,
    RunTriggerOrigin,
    append_run_finished_event,
    run_finished_message,
)
from apps.api.services.run_status_sync import sync_run_status_from_temporal
from apps.api.services.runs import create_run_from_request
from packages.core.enums import EventKind, RunStatus, RunTriggerSource, StepStatus
from tests.tenancy_helpers import org_ctx

ALICE = Principal(sub="alice-sub", username="alice", realm_roles=["operator"])

_DEFINITION = {
    "graph": {
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "end", "type": "terminal", "name": "Success", "terminal_status": "success"},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "end", "source_outcome": "start"}],
    }
}


@pytest.fixture
def fake_temporal(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stand in for Temporal everywhere a run is started or cancelled."""
    state = SimpleNamespace(start_error=None, cancelled=[], notified=[], notify_error=None)

    async def _cancel() -> None:
        state.cancelled.append(True)

    class _Client:
        async def start_workflow(self, *_args: Any, **_kwargs: Any) -> SimpleNamespace:
            if state.start_error is not None:
                raise state.start_error
            return SimpleNamespace(result_run_id="temporal-run-1")

        def get_workflow_handle(self, _workflow_id: str) -> SimpleNamespace:
            return SimpleNamespace(cancel=_cancel)

    async def _client() -> _Client:
        return _Client()

    async def _notify(**kwargs: Any) -> dict:
        state.notified.append(kwargs["event"])
        if state.notify_error is not None:
            raise state.notify_error
        return {}

    for module in ("apps.api.services.runs", "apps.api.routers.runs", "apps.api.routers.internal"):
        monkeypatch.setattr(f"{module}.get_temporal_client", _client)
    for module in ("apps.api.routers.runs", "apps.api.routers.internal"):
        monkeypatch.setattr(f"{module}.trigger_notification_workflow", _notify)
    return state


async def _committed_flow(
    db: AsyncSession, org_id, name: str = "Backup configs", *, manual_runs_enabled: bool = True
) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json=_DEFINITION,
        version=1,
        committed_version=1,
        org_id=org_id,
        manual_runs_enabled=manual_runs_enabled,
    )
    version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=_DEFINITION,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    db.add_all([flow, version])
    await db.commit()
    return flow


async def _make_run(db: AsyncSession, org, status: RunStatus, **fields: Any) -> Run:
    run = Run(
        id=uuid4(),
        name=fields.pop("name", "run"),
        flow_name=fields.pop("flow_name", "flow"),
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
        org_id=org.id,
        **fields,
    )
    db.add(run)
    await db.commit()
    return run


async def _events(db: AsyncSession, run_id) -> list[RunEvent]:
    result = await db.execute(
        select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
    )
    return list(result.scalars().all())


def _finished(events: list[RunEvent]) -> list[RunEvent]:
    return [e for e in events if e.attrs.get("milestone") == RUN_FINISHED_MILESTONE]


# ── The finished line's wording ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "terminal", "expected"),
    [
        (RunStatus.SUCCESS, None, "Run succeeded"),
        (RunStatus.SUCCESS, "Success", "Run succeeded"),
        (RunStatus.FAILED, "Failure", "Run failed"),
        (RunStatus.FAILED, " failure ", "Run failed"),
        (RunStatus.CANCELLED, "Cancelled", "Run cancelled"),
        (RunStatus.SUCCESS, "Already compliant", "Run succeeded at terminal 'Already compliant'"),
        (RunStatus.FAILED, "Rolled back", "Run failed at terminal 'Rolled back'"),
        # A default name only stands for its own status.
        (RunStatus.FAILED, "Success", "Run failed at terminal 'Success'"),
    ],
)
def test_finished_message_names_only_a_non_default_terminal(status, terminal, expected):
    assert run_finished_message(status, terminal_name=terminal) == expected


def test_finished_message_says_who_and_why():
    assert (
        run_finished_message(RunStatus.CANCELLED, actor="alice", error="no longer needed")
        == "Run cancelled by alice: no longer needed"
    )


# ── The start line, written when the run is created ──────────────────────────


@pytest.mark.asyncio
async def test_a_run_started_by_hand_opens_with_who_started_it(
    db_session: AsyncSession, default_org, fake_temporal
):
    flow = await _committed_flow(db_session, default_org.id)

    response = await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id),
        created_by="alice",
        org=org_ctx(default_org),
        trigger_source=RunTriggerSource.MANUAL,
    )

    first = (await _events(db_session, response.run_id))[0]
    assert (first.seq, first.kind, first.message) == (
        1,
        EventKind.STAGE_CHANGE,
        "Run started manually by alice",
    )
    assert first.attrs == {
        "milestone": RUN_STARTED_MILESTONE,
        "trigger_source": "manual",
        "actor": "alice",
        "flow_name": "Backup configs",
        "flow_version": 1,
    }


@pytest.mark.asyncio
async def test_an_admin_override_of_the_manual_run_block_is_on_the_start_line(
    db_session: AsyncSession, default_org, fake_temporal
):
    blocked = await _committed_flow(db_session, default_org.id, manual_runs_enabled=False)
    allowed = await _committed_flow(db_session, default_org.id, "Open flow")

    messages = []
    for flow in (blocked, allowed):
        response = await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id),
            created_by="alice",
            org=org_ctx(default_org),
            trigger_source=RunTriggerSource.MANUAL,
            force_manual=True,
        )
        messages.append((await _events(db_session, response.run_id))[0].message)

    # Only where there was a block to override.
    assert messages == [
        "Run started manually by alice, overriding the flow's block on manual runs",
        "Run started manually by alice",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "created_by", "expected", "origin_attrs"),
    [
        (
            RunTriggerSource.SCHEDULE,
            None,
            "Run started by schedule 'Nightly backup'",
            ("schedule_id", "schedule_name"),
        ),
        (
            RunTriggerSource.RUN_NOW,
            "alice",
            "Run started by alice with Run now on schedule 'Nightly backup'",
            ("schedule_id", "schedule_name"),
        ),
        (
            RunTriggerSource.WEBHOOK,
            "webhook",
            "Run started by webhook 'Nightly backup'",
            ("webhook_endpoint_id", "webhook_endpoint_name"),
        ),
    ],
    ids=lambda value: value.value if isinstance(value, RunTriggerSource) else None,
)
async def test_a_schedule_or_webhook_start_names_it(
    db_session: AsyncSession, default_org, fake_temporal, source, created_by, expected, origin_attrs
):
    flow = await _committed_flow(db_session, default_org.id)
    origin = RunTriggerOrigin(id=uuid4(), name="Nightly backup")

    response = await create_run_from_request(
        db_session,
        RunCreate(flow_id=flow.id),
        created_by=created_by,
        run_org_id=default_org.id,
        trigger_source=source,
        trigger_origin=origin,
    )

    first = (await _events(db_session, response.run_id))[0]
    assert first.message == expected
    assert first.attrs["trigger_source"] == source.value
    id_key, name_key = origin_attrs
    assert (first.attrs[id_key], first.attrs[name_key]) == (str(origin.id), "Nightly backup")


@pytest.mark.asyncio
async def test_a_child_run_names_its_parent_flow_run_and_step(
    db_session: AsyncSession, default_org, fake_temporal
):
    child_flow = await _committed_flow(db_session, default_org.id, "Upgrade one device")
    parent_flow = await _committed_flow(db_session, default_org.id, "Upgrade fleet")
    parent = await _make_run(
        db_session,
        default_org,
        RunStatus.RUNNING,
        name="brave-otter",
        flow_id=parent_flow.id,
        flow_name=parent_flow.name,
    )
    step = StepRun(
        id=uuid4(),
        run_id=parent.id,
        step_id="child",
        name="Upgrade leaf",
        handler="flow.run",
        sequence=1,
    )
    db_session.add(step)
    await db_session.commit()

    response = await create_run_from_request(
        db_session,
        RunCreate(flow_id=child_flow.id),
        created_by="flow",
        parent_run_id=parent.id,
        parent_step_run_id=step.id,
        trigger_source=RunTriggerSource.FLOW,
    )

    first = (await _events(db_session, response.run_id))[0]
    assert first.message == (
        "Run started by parent flow 'Upgrade fleet' (run 'brave-otter', step 'Upgrade leaf')"
    )
    assert first.attrs["parent_run_id"] == str(parent.id)
    assert first.attrs["parent_step_run_id"] == str(step.id)


@pytest.mark.asyncio
async def test_a_run_whose_workflow_cannot_start_ends_its_log_with_why(
    db_session: AsyncSession, default_org, fake_temporal
):
    from fastapi import HTTPException

    flow = await _committed_flow(db_session, default_org.id)
    fake_temporal.start_error = RuntimeError("Temporal is down")

    with pytest.raises(HTTPException):
        await create_run_from_request(
            db_session,
            RunCreate(flow_id=flow.id),
            created_by="alice",
            org=org_ctx(default_org),
        )

    run = (await db_session.execute(select(Run).where(Run.flow_id == flow.id))).scalar_one()
    assert [e.message for e in await _events(db_session, run.id)] == [
        "Run started manually by alice",
        "Run failed: Failed to start workflow: Temporal is down",
    ]


# ── The finished line, written when the run ends ─────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("update", "expected"),
    [
        (
            {"status": "SUCCESS", "terminal_node_id": "end", "terminal_node_name": "Success"},
            "Run succeeded",
        ),
        (
            {"status": "FAILED", "terminal_node_id": "undo", "terminal_node_name": "Rolled back"},
            "Run failed at terminal 'Rolled back'",
        ),
        (
            {"status": "FAILED", "error_message": "No initial nodes from start"},
            "Run failed: No initial nodes from start",
        ),
    ],
    ids=["default-terminal", "named-terminal", "engine-error"],
)
async def test_the_worker_ending_a_run_writes_the_finished_line(
    db_session: AsyncSession, default_org, update, expected
):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)

    await update_run_internal(run_id=run.id, update=update, db=db_session)

    (finished,) = _finished(await _events(db_session, run.id))
    assert (finished.kind, finished.message) == (EventKind.STAGE_CHANGE, expected)
    assert finished.attrs["status"] == update["status"]
    if "terminal_node_id" in update:
        assert finished.attrs["terminal_node_id"] == update["terminal_node_id"]


@pytest.mark.asyncio
async def test_a_status_change_that_does_not_end_the_run_writes_no_finished_line(
    db_session: AsyncSession, default_org
):
    run = await _make_run(db_session, default_org, RunStatus.PENDING)

    await update_run_internal(run_id=run.id, update={"status": "RUNNING"}, db=db_session)

    assert await _events(db_session, run.id) == []


@pytest.mark.asyncio
async def test_a_run_cancelled_by_a_person_gets_one_finished_line(
    db_session: AsyncSession, default_org, fake_temporal
):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)

    await cancel_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)
    # The workflow then stops and reports the run cancelled; that must not
    # end the log a second time.
    await update_run_internal(run_id=run.id, update={"status": "CANCELLED"}, db=db_session)

    finished = _finished(await _events(db_session, run.id))
    assert [(e.message, e.attrs["actor"]) for e in finished] == [
        ("Run cancelled by alice", "alice")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        {"status": "FAILED", "error_message": "Activity cancelled", "finished_at": "2030-01-01"},
        {"status": "SUCCESS", "terminal_node_id": "end"},
        {"status": "RUNNING", "started_at": "2030-01-01"},
    ],
)
async def test_a_cancelled_run_stays_cancelled_whatever_the_worker_reports(
    db_session: AsyncSession, default_org, fake_temporal, monkeypatch, update
):
    async def _destinations(*_args: Any, **_kwargs: Any) -> tuple[list[dict], list[str]]:
        return [{"id": "d1"}], ["Ops"]

    monkeypatch.setattr(
        "apps.api.routers.internal.get_notification_destinations_for_event", _destinations
    )
    flow = await _committed_flow(db_session, default_org.id)
    run = await _make_run(db_session, default_org, RunStatus.RUNNING, flow_id=flow.id)
    await cancel_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)
    finished_at = run.finished_at

    answer = await update_run_internal(run_id=run.id, update=update, db=db_session)

    await db_session.refresh(run)
    assert answer == {"status": "ok", "notification": None}
    assert (run.status, run.error_message) == (RunStatus.CANCELLED, None)
    assert (run.started_at, run.finished_at) == (None, finished_at)
    assert fake_temporal.notified == ["run.cancelled"]


@pytest.mark.asyncio
async def test_a_second_path_ending_the_run_at_the_same_time_adds_no_second_line(
    db_session: AsyncSession, default_org
):
    """The worker reports the end while the run page reconciles with Temporal.

    Both saw the run still going. The one that writes second finds the first
    one's line under the run lock and leaves it as the only one.
    """
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)
    await update_run_internal(
        run_id=run.id,
        update={"status": "SUCCESS", "terminal_node_name": "Already compliant"},
        db=db_session,
    )

    late = await append_run_finished_event(db_session, run, error="Workflow completed in Temporal")
    await db_session.commit()

    assert late is None
    assert [e.message for e in _finished(await _events(db_session, run.id))] == [
        "Run succeeded at terminal 'Already compliant'"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("notify_error", [None, RuntimeError("no Temporal")])
async def test_a_child_run_cancelled_by_its_parent_says_so(
    db_session: AsyncSession, default_org, fake_temporal, notify_error
):
    fake_temporal.notify_error = notify_error
    parent = await _make_run(db_session, default_org, RunStatus.RUNNING, name="brave-otter")
    child = await _make_run(db_session, default_org, RunStatus.RUNNING, parent_run_id=parent.id)
    running_step = StepRun(
        id=uuid4(),
        run_id=child.id,
        step_id="slow",
        execution_key="slow_1",
        name="Slow",
        handler="general.noop",
        sequence=0,
        status=StepStatus.RUNNING,
    )
    db_session.add(running_step)
    await db_session.commit()

    # Temporal may retry the parent's step: the second call changes nothing.
    for _ in range(2):
        answer = await cancel_run_internal(run_id=child.id, db=db_session)
        assert answer["status"] == "CANCELLED"

    (finished,) = _finished(await _events(db_session, child.id))
    assert finished.message == "Run cancelled by parent run 'brave-otter'"
    await db_session.refresh(running_step)
    assert running_step.status == StepStatus.CANCELLED
    assert fake_temporal.notified == ["run.cancelled"]


@pytest.mark.asyncio
async def test_a_run_reconciled_from_temporal_gets_the_finished_line(
    db_session: AsyncSession, default_org, monkeypatch: pytest.MonkeyPatch
):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)

    async def _describe() -> None:
        raise RuntimeError("workflow not found")

    async def _client() -> SimpleNamespace:
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(describe=_describe))

    monkeypatch.setattr("apps.api.services.run_status_sync.get_temporal_client", _client)

    await sync_run_status_from_temporal(run, db_session)

    (finished,) = _finished(await _events(db_session, run.id))
    assert finished.message == "Run failed: Workflow not found in Temporal"
