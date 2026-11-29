# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for maintenance windows on the API side.

Covers the ``core.time_window`` form field, flow validation of the
``wait_window`` node, the endpoints that move a waiting run's window or start
it at once, and how ``WAITING_WINDOW`` counts for run limits and notifications.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import AuditLog, FlowDefinition, Run, StepRun as StepRunModel
from apps.api.routers.flows.lifecycle import validate_flow
from apps.api.routers.internal import _map_run_status_to_event
from apps.api.routers.runs import move_run_window, start_run_window_now
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
    RunWindowUpdateRequest,
)
from apps.api.services.flow_interface import get_registry
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.run_limits import ACTIVE_RUN_STATUSES, IN_FLIGHT_RUN_STATUSES
from apps.api.services.run_windows import settle_window_wait
from packages.core.enums import NotificationEvent, RunStatus, StepStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# ============================================================
# Helpers
# ============================================================


def _future(hours: float) -> str:
    """A wall-clock time in UTC, ``hours`` from now, as a datetime-local input gives it."""
    return (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M")


def _window_contract() -> CompiledInterfaceContract:
    fields = {
        "mw": CompiledField(type="core.time_window", label="Maintenance window", required=True)
    }
    return CompiledInterfaceContract(
        version=1,
        sections=[CompiledSection(id="_default", title="", rows=[CompiledRow(field_ids=["mw"])])],
        fields=fields,
    )


def _ctx() -> RequestContext:
    return RequestContext(user_subject="tester", user_roles=["operator"], db=None)


def _form(field_type: str = "core.time_window", field_id: str = "mw") -> dict:
    return {
        "nodes": [
            {
                "id": "f1",
                "kind": "field",
                "data": {"field_id": field_id, "field_type": field_type, "label": "Window"},
            }
        ]
    }


def _graph(params: dict | None) -> dict:
    node = {
        "id": "wait-1",
        "type": "wait_window",
        "name": "Wait for window",
        "handler": "control.wait_window",
    }
    if params is not None:
        node["params"] = params
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            node,
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            {"id": "missed", "type": "terminal", "name": "Missed", "terminal_status": "failure"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "wait-1"},
            {"id": "e2", "source": "wait-1", "source_outcome": "success", "target": "end"},
            {"id": "e3", "source": "wait-1", "source_outcome": "failure", "target": "missed"},
        ],
        "start_node_id": "start",
    }


def _make_flow(db: AsyncSession, graph: dict, form: dict | None) -> FlowDefinition:
    definition: dict = {"version": "2.0", "inputs": {}, "graph": graph}
    if form is not None:
        definition["form"] = form
    flow = FlowDefinition(
        id=uuid4(), name=f"mw-flow-{uuid4().hex[:8]}", definition_json=definition, version=1
    )
    db.add(flow)
    return flow


def _make_run(db: AsyncSession, status: RunStatus) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"flow-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="test-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
    )
    db.add(run)
    return run


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    sent: list[tuple] = []

    class _FakeHandle:
        async def signal(self, name, *args):
            sent.append((name, *args))

    class _FakeClient:
        def get_workflow_handle(self, workflow_id):
            return _FakeHandle()

    async def _fake_get_temporal_client():
        return _FakeClient()

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_get_temporal_client)
    return sent


# ============================================================
# core.time_window form field
# ============================================================


@pytest.mark.asyncio
async def test_time_window_field_stores_utc_instants():
    resolved, errors, _ = await resolve_contract_inputs(
        _window_contract(),
        {"mw": {"start": _future(24), "end": _future(26), "timezone": "UTC"}},
        _ctx(),
        get_registry(),
    )

    assert errors == []
    assert resolved["mw"]["timezone"] == "UTC"
    assert resolved["mw"]["start"].endswith("Z")
    assert resolved["mw"]["end"].endswith("Z")


@pytest.mark.asyncio
async def test_time_window_field_refuses_a_window_that_has_ended():
    _, errors, _ = await resolve_contract_inputs(
        _window_contract(),
        {"mw": {"start": _future(-3), "end": _future(-1), "timezone": "UTC"}},
        _ctx(),
        get_registry(),
    )

    assert any("already ended" in error for error in errors)


@pytest.mark.asyncio
async def test_time_window_field_refuses_end_before_start():
    _, errors, _ = await resolve_contract_inputs(
        _window_contract(),
        {"mw": {"start": _future(5), "end": _future(4), "timezone": "UTC"}},
        _ctx(),
        get_registry(),
    )

    assert any("end after it starts" in error for error in errors)


def test_time_window_field_is_registered_without_a_default():
    manifests = {m.type: m for m in get_registry().list_field_types()}

    manifest = manifests["core.time_window"]
    assert manifest.label == "Maintenance window"
    assert manifest.capabilities.supports_default is False


# ============================================================
# Flow validation of the wait_window node
# ============================================================


@pytest.mark.asyncio
async def test_validate_flow_accepts_wait_window_node(db_session: AsyncSession):
    flow = _make_flow(db_session, _graph({"window_input": "mw"}), _form())
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.errors == []
    assert validation.valid is True


@pytest.mark.asyncio
async def test_validate_flow_requires_a_window_input(db_session: AsyncSession):
    flow = _make_flow(db_session, _graph(None), _form())
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any("choose the maintenance-window input" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_refuses_an_input_that_is_not_a_window(db_session: AsyncSession):
    flow = _make_flow(db_session, _graph({"window_input": "mw"}), _form(field_type="core.text"))
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any("is not a maintenance-window field" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_refuses_unsupported_wait_window_outcome(db_session: AsyncSession):
    graph = _graph({"window_input": "mw"})
    graph["edges"].append(
        {"id": "e4", "source": "wait-1", "source_outcome": "cancelled", "target": "end"}
    )
    flow = _make_flow(db_session, graph, _form())
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any(
        "wait_window nodes do not support the 'cancelled' outcome" in e for e in validation.errors
    )


@pytest.mark.asyncio
async def test_validate_flow_warns_when_the_window_field_is_optional(db_session: AsyncSession):
    optional = _make_flow(db_session, _graph({"window_input": "mw"}), _form())
    form = _form()
    form["nodes"][0]["data"]["required"] = True
    required = _make_flow(db_session, _graph({"window_input": "mw"}), form)
    await db_session.commit()

    optional_result = await validate_flow(optional.id, db_session)
    required_result = await validate_flow(required.id, db_session)

    assert optional_result.valid is True
    assert any("is optional" in w and "wait-1" in w for w in optional_result.warnings)
    assert not any("is optional" in w for w in required_result.warnings)


@pytest.mark.asyncio
async def test_validate_flow_refuses_the_wait_handler_on_a_step_node(db_session: AsyncSession):
    """The engine runs the handler as a wait whatever the node type: no way round the checks."""
    graph = _graph({"window_input": "mw"})
    graph["nodes"][1]["type"] = "step"
    flow = _make_flow(db_session, graph, _form())
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any("belongs to a 'Wait for window' node" in e for e in validation.errors)


def test_a_child_flow_that_waits_for_a_window_is_recognised():
    from apps.api.routers.flows.lifecycle import _has_wait_window_node

    assert _has_wait_window_node({"graph": _graph({"window_input": "mw"})}) is True
    assert _has_wait_window_node({"graph": {"nodes": [{"id": "a", "type": "step"}]}}) is False
    assert _has_wait_window_node({}) is False


# ============================================================
# Moving the window / starting now
# ============================================================

_W1 = {"start": "2099-11-15T01:00:00Z", "end": "2099-11-15T03:00:00Z", "timezone": "UTC"}
_IN_W1 = datetime(2099, 11, 15, 2, 0, tzinfo=UTC)
_AFTER_W1 = datetime(2099, 11, 15, 3, 0, tzinfo=UTC)


def _waiting_step(
    db: AsyncSession, run: Run, *, input_name: str = "mw", window: dict | None = None
) -> StepRunModel:
    """A wait_window step run that waits, as the worker records it."""
    step_run = StepRunModel(
        id=uuid4(),
        run_id=run.id,
        step_id=f"wait-{input_name}",
        name="Wait for window",
        handler="control.wait_window",
        sequence=1,
        status=StepStatus.RUNNING,
        result_json={
            "window_wait": {
                "input": input_name,
                "window": dict(window or _W1),
                "message": "CHG-1",
            }
        },
    )
    db.add(step_run)
    return step_run


def _result(step_run: StepRunModel) -> dict:
    assert step_run.result_json is not None
    return step_run.result_json


def _waiting_run(db: AsyncSession, status: RunStatus = RunStatus.WAITING_WINDOW) -> Run:
    run = _make_run(db, status)
    run.resolved_inputs_json = {"mw": dict(_W1), "other": 1}
    run.params_json = {"mw": {"start": "2099-11-15T01:00", "end": "2099-11-15T03:00"}}
    return run


@pytest.mark.asyncio
async def test_move_window_records_the_window_and_signals_it(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()

    body = RunWindowUpdateRequest(start=_future(48), end=_future(50), timezone="UTC")
    result = await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert result.status == "window_moved"
    assert result.window is not None
    assert result.previous_window == _W1
    assert signals == [("window_update", {"input": "mw", "window": result.window})]
    await db_session.refresh(run)
    await db_session.refresh(step_run)
    # Later steps, a re-run and the run page read the window from here.
    assert run.resolved_inputs_json == {"mw": result.window, "other": 1}
    assert run.params_json == {"mw": result.window}
    assert _result(step_run)["window_wait"]["window"] == result.window
    assert _result(step_run)["window_wait"]["message"] == "CHG-1"
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.event_type == "run.window_moved"))
    ).scalar_one()
    assert audit.resource_id == str(run.id)
    # The entry says what the window was and what it is now.
    details = audit.details_json
    assert details["previous_window"] == _W1
    assert details["window"] == result.window
    assert "maintenance_window" in json.dumps(details)


@pytest.mark.asyncio
async def test_move_window_works_while_another_branch_keeps_the_run_running(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session, RunStatus.RUNNING)
    _waiting_step(db_session, run)
    await db_session.commit()

    body = RunWindowUpdateRequest(start=_future(48), end=_future(50), timezone="UTC")
    result = await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert result.status == "window_moved"
    assert len(signals) == 1


@pytest.mark.asyncio
async def test_move_window_refuses_a_window_that_has_ended(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session)
    _waiting_step(db_session, run)
    await db_session.commit()

    body = RunWindowUpdateRequest(start=_future(-3), end=_future(-1), timezone="UTC")
    with pytest.raises(HTTPException) as exc:
        await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 400
    assert "already ended" in exc.value.detail
    assert signals == []


@pytest.mark.asyncio
async def test_move_window_refuses_a_run_with_no_pending_wait(
    db_session: AsyncSession, signals: list[tuple]
):
    """Once the worker settled the wait, a move is refused, not accepted and dropped."""
    run = _waiting_run(db_session, RunStatus.RUNNING)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()
    settled = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_IN_W1)
    await db_session.commit()
    assert settled["settled"] is True

    body = RunWindowUpdateRequest(start=_future(1), end=_future(2), timezone="UTC")
    with pytest.raises(HTTPException) as exc:
        await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert signals == []


@pytest.mark.asyncio
async def test_move_window_asks_which_input_when_the_run_waits_for_two(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session, RunStatus.RUNNING)
    _waiting_step(db_session, run, input_name="mw")
    other = _waiting_step(db_session, run, input_name="mw2")
    await db_session.commit()

    body = RunWindowUpdateRequest(start=_future(1), end=_future(2), timezone="UTC")
    with pytest.raises(HTTPException) as exc:
        await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)
    assert exc.value.status_code == 400
    assert "name the input" in exc.value.detail

    named = RunWindowUpdateRequest(start=_future(1), end=_future(2), timezone="UTC", input="mw2")
    result = await move_run_window(
        run.id, named, principal=None, org=DEFAULT_ORG_CTX, db=db_session
    )
    await db_session.refresh(other)
    assert _result(other)["window_wait"]["window"] == result.window
    assert signals == [("window_update", {"input": "mw2", "window": result.window})]


@pytest.mark.asyncio
async def test_a_failed_signal_records_nothing(db_session: AsyncSession, monkeypatch):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()
    step_run_id = step_run.id

    async def _no_temporal():
        raise RuntimeError("temporal is down")

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _no_temporal)
    body = RunWindowUpdateRequest(start=_future(48), end=_future(50), timezone="UTC")
    with pytest.raises(HTTPException) as exc:
        await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 500
    kept = await db_session.get(StepRunModel, step_run_id)
    assert kept is not None
    await db_session.refresh(kept)
    assert _result(kept)["window_wait"]["window"] == _W1


@pytest.mark.asyncio
async def test_start_now_is_recorded_on_the_wait_and_signalled(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()

    result = await start_run_window_now(run.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert result.status == "starting"
    assert signals == [("window_start_now",)]
    await db_session.refresh(step_run)
    assert _result(step_run)["window_wait"]["start_now"] is True
    audit = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.event_type == "run.window_started_early")
        )
    ).scalar_one()
    assert audit.details_json["skipped_windows"][0]["start"] == _W1["start"]


@pytest.mark.asyncio
async def test_start_now_refuses_a_run_that_is_not_waiting(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _make_run(db_session, RunStatus.PAUSED)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc:
        await start_run_window_now(run.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert exc.value.status_code == 409
    assert signals == []


# ============================================================
# Settling a wait (the worker, before the run continues)
# ============================================================


@pytest.mark.asyncio
async def test_settle_ends_the_wait_and_is_safe_to_repeat(db_session: AsyncSession):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()

    first = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_IN_W1)
    await db_session.commit()
    again = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_IN_W1)

    assert first["settled"] is True and first["outcome"] == "open"
    assert again == {"settled": True, "outcome": "open"}
    await db_session.refresh(step_run)
    assert step_run.status == StepStatus.SUCCESS
    assert step_run.finished_at is not None
    assert _result(step_run)["output"] == {
        "window": _W1,
        "started_early": False,
        "message": "CHG-1",
    }


@pytest.mark.asyncio
async def test_settle_with_a_stale_window_returns_the_moved_one(
    db_session: AsyncSession, signals: list[tuple]
):
    """The window opens for the worker just as someone postpones it: the move wins."""
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()
    body = RunWindowUpdateRequest(start=_future(48), end=_future(50), timezone="UTC")
    moved = await move_run_window(run.id, body, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    result = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_IN_W1)

    assert result == {"settled": False, "window": moved.window}
    await db_session.refresh(step_run)
    assert step_run.status == StepStatus.RUNNING


@pytest.mark.asyncio
async def test_settle_as_missed_fails_the_step(db_session: AsyncSession):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()

    result = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_AFTER_W1)
    await db_session.commit()

    assert result["outcome"] == "missed"
    await db_session.refresh(step_run)
    assert step_run.status == StepStatus.FAILED
    assert step_run.error == "Maintenance window missed"


@pytest.mark.asyncio
async def test_start_now_wins_over_a_window_that_just_ended(
    db_session: AsyncSession, signals: list[tuple]
):
    run = _waiting_run(db_session)
    step_run = _waiting_step(db_session, run)
    await db_session.commit()
    await start_run_window_now(run.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    result = await settle_window_wait(db_session, step_run.id, seen_window=_W1, now=_AFTER_W1)
    await db_session.commit()

    assert result["outcome"] == "early"
    await db_session.refresh(step_run)
    assert step_run.status == StepStatus.SUCCESS
    assert _result(step_run)["output"]["started_early"] is True


# ============================================================
# Run limits and notifications
# ============================================================


def test_waiting_window_holds_no_concurrency_slot_but_is_in_flight():
    assert RunStatus.WAITING_WINDOW not in ACTIVE_RUN_STATUSES
    assert RunStatus.WAITING_WINDOW in IN_FLIGHT_RUN_STATUSES


def test_window_opening_notifies_as_resumed_and_waiting_does_not_notify():
    assert (
        _map_run_status_to_event(RunStatus.WAITING_WINDOW, RunStatus.RUNNING)
        == NotificationEvent.RUN_RESUMED.value
    )
    assert _map_run_status_to_event(RunStatus.RUNNING, RunStatus.WAITING_WINDOW) is None


# ============================================================
# Run list and run page: the window a run waits for
# ============================================================


@pytest.mark.asyncio
async def test_run_list_and_detail_carry_the_window_of_a_waiting_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    from apps.api.routers.runs import get_run, list_runs

    waiting = _waiting_run(db_session)
    _waiting_step(db_session, waiting)
    # Another branch still works: the run is RUNNING, and waits all the same.
    branch = _waiting_run(db_session, RunStatus.RUNNING)
    _waiting_step(db_session, branch)
    moved_on = _waiting_run(db_session, RunStatus.RUNNING)
    done = _waiting_step(db_session, moved_on)
    await db_session.commit()
    await settle_window_wait(db_session, done.id, seen_window=_W1, now=_IN_W1)
    await db_session.commit()

    response = await list_runs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50)
    by_id = {item.id: item for item in response.items}

    window = by_id[waiting.id].maintenance_window
    assert window is not None
    assert (window.start, window.end, window.timezone, window.message, window.input) == (
        _W1["start"],
        _W1["end"],
        "UTC",
        "CHG-1",
        "mw",
    )
    assert by_id[branch.id].maintenance_window is not None
    # A run that waited once and moved on carries none.
    assert by_id[moved_on.id].maintenance_window is None

    async def _unchanged(run, _db):
        return run

    monkeypatch.setattr("apps.api.routers.runs.sync_run_status_from_temporal", _unchanged)
    detail = await get_run(waiting.id, org=DEFAULT_ORG_CTX, db=db_session)
    assert [w.start for w in detail.maintenance_windows] == [_W1["start"]]
