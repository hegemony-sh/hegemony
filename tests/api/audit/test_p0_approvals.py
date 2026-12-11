# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Approvals are audited on every path, and scheduler entries carry the schedule's org."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select

from apps.api.audit_coverage import get_route_policy
from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, AuditLog, Run, Schedule, StepRun
from apps.api.routers import approvals as approvals_router, runs as runs_router
from apps.api.routers.internal import (
    create_approval_request_internal,
    trigger_schedule_internal,
    update_approval_request_internal,
)
from apps.api.schemas import ApprovalDecisionRequest, CreateApprovalPayload, UpdateApprovalPayload
from apps.api.services.maintenance.jobs import approval_timeouts
from packages.core.enums import (
    ApprovalStatus,
    RunStatus,
    ScheduleStatus,
    ScheduleType,
    StepStatus,
)
from tests.tenancy_helpers import org_ctx


def _run(org_id, status=RunStatus.RUNNING) -> Run:
    return Run(
        id=uuid4(),
        name="gated",
        flow_name="gated",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
        org_id=org_id,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
    )


def _approval(run, **overrides) -> ApprovalRequest:
    values = {
        "id": uuid4(),
        "run_id": run.id,
        "step_id": "gate",
        "title": "Approve change",
        "status": ApprovalStatus.PENDING,
        "org_id": run.org_id,
        "meta_json": {},
    }
    values.update(overrides)
    return ApprovalRequest(**values)


def _principal(sub="alice", roles=("approver", "operator")) -> Principal:
    return Principal(sub=sub, username=sub, realm_roles=list(roles))


async def _rows(db, resource_id) -> list[AuditLog]:
    result = await db.execute(
        select(AuditLog).where(AuditLog.resource_id == str(resource_id)).order_by(AuditLog.ts)
    )
    return list(result.scalars().all())


def _fake_temporal():
    async def _signal(*_args, **_kwargs):
        return None

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    return _client


@pytest.mark.asyncio
async def test_worker_update_records_the_decision_with_a_real_before_state(db_session, default_org):
    run = _run(default_org.id)
    approval = _approval(run)
    db_session.add_all([run, approval])
    await db_session.commit()

    await update_approval_request_internal(
        approval_id=approval.id,
        payload=UpdateApprovalPayload(
            status=ApprovalStatus.EXPIRED, decided_by="worker", decision_comment="timed out"
        ),
        background_tasks=BackgroundTasks(),
        db=db_session,
    )

    rows = await _rows(db_session, approval.id)
    assert [(r.event_type, r.action, r.outcome) for r in rows] == [
        ("approval.expired", "expire", "success")
    ]
    row = rows[0]
    assert row.org_id == default_org.id
    assert row.resource_type == "approval"
    assert row.resource_name == "Approve change"
    assert row.actor_sub == "system:worker"
    assert row.details_json["before"]["status"] == "PENDING"
    assert row.details_json["after"]["status"] == "EXPIRED"
    assert row.details_json["changes"]["decided_by"] == {"from": None, "to": "worker"}


_SAVED_DECISIONS = {
    ApprovalStatus.APPROVED: ({}, {"decision": "approve"}),
    ApprovalStatus.REJECTED: ({}, {"decision": "reject"}),
    ApprovalStatus.DECIDED: (
        {
            "kind": "decision",
            "meta_json": {
                "options": [{"id": "go", "label": "Go"}, {"id": "stop", "label": "Stop"}]
            },
            "chosen_option": "stop",
        },
        {"decision": "choose", "option": "stop", "option_label": "Stop"},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("decided", list(_SAVED_DECISIONS))
@pytest.mark.parametrize("change", [ApprovalStatus.EXPIRED, ApprovalStatus.CANCELLED])
async def test_worker_update_never_replaces_a_decision(db_session, default_org, decided, change):
    """The workflow timed out on a decision whose signal it never received.

    The decision was saved, so its Expired (or Cancelled) must not replace it:
    the request is refused and the row, and the audit log, stay as they were.
    The answer carries the saved decision as its signal, for the workflow to
    act on instead.
    """
    columns, signal = _SAVED_DECISIONS[decided]
    run = _run(default_org.id)
    approval = _approval(run, status=decided, decided_by="alice", decision_comment="ok", **columns)
    db_session.add_all([run, approval])
    await db_session.commit()

    tasks = BackgroundTasks()
    response = await update_approval_request_internal(
        approval_id=approval.id,
        payload=UpdateApprovalPayload(
            status=change,
            decided_at=datetime.now(UTC),
            decided_by="system",
            decision_comment="Timed out",
        ),
        background_tasks=tasks,
        db=db_session,
    )

    assert isinstance(response, JSONResponse)
    assert response.status_code == 409
    assert json.loads(response.body) == {
        "detail": f"Approval is already decided (current status: {decided.value})",
        "decision": {
            "approval_id": str(approval.id),
            "actor": "alice",
            "comment": "ok",
            **signal,
        },
    }
    assert tasks.tasks == []
    await db_session.refresh(approval)
    assert (approval.status, approval.decided_by, approval.decision_comment) == (
        decided,
        "alice",
        "ok",
    )
    assert await _rows(db_session, approval.id) == []


@pytest.mark.asyncio
async def test_worker_update_without_a_status_change_is_an_update(db_session, default_org):
    run = _run(default_org.id)
    approval = _approval(run)
    db_session.add_all([run, approval])
    await db_session.commit()

    await update_approval_request_internal(
        approval_id=approval.id,
        payload=UpdateApprovalPayload(decision_comment="note"),
        background_tasks=BackgroundTasks(),
        db=db_session,
    )
    rows = await _rows(db_session, approval.id)
    assert [(r.event_type, r.action) for r in rows] == [("approval.updated", "update")]

    with pytest.raises(HTTPException) as excinfo:
        await update_approval_request_internal(
            approval_id=uuid4(),
            payload=UpdateApprovalPayload(decision_comment="note"),
            background_tasks=BackgroundTasks(),
            db=db_session,
        )
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_worker_created_request_is_recorded_under_the_runs_org(db_session, second_org):
    run = _run(second_org.id)
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id="gate",
        name="gate",
        tags_json={"phase": "PREPARE", "kind": "CHECK"},
        handler="approval.gate",
        sequence=1,
        status=StepStatus.RUNNING,
    )
    db_session.add_all([run, step_run])
    await db_session.commit()

    approval = await create_approval_request_internal(
        run_id=run.id,
        payload=CreateApprovalPayload(step_run_id=step_run.id, step_id="gate", title="Ship it?"),
        background_tasks=BackgroundTasks(),
        db=db_session,
    )
    rows = await _rows(db_session, approval.id)
    assert [(r.event_type, r.action) for r in rows] == [("approval.requested", "request")]
    assert rows[0].org_id == second_org.id
    assert rows[0].resource_name == "Ship it?"
    assert rows[0].details_json["after"]["status"] == "PENDING"
    assert "before" not in rows[0].details_json


@pytest.mark.asyncio
async def test_timeout_job_records_the_expiry(db_session, default_org, monkeypatch):
    now = datetime(2026, 4, 27, 12, tzinfo=UTC)
    run = _run(default_org.id, status=RunStatus.WAITING_APPROVAL)
    approval = _approval(
        run, requested_at=now - timedelta(minutes=10), timeout_seconds=60, title="Late"
    )
    db_session.add_all([run, approval])
    await db_session.commit()

    async def _notify(**_kwargs):
        return {}

    monkeypatch.setattr(approval_timeouts, "trigger_notification_workflow", _notify)
    result = await approval_timeouts.run(db_session, now)
    await db_session.commit()
    assert result.affected == 1

    rows = await _rows(db_session, approval.id)
    assert [(r.event_type, r.action, r.outcome) for r in rows] == [
        ("approval.expired", "expire", "success")
    ]
    details = rows[0].details_json
    assert details["before"]["status"] == "PENDING"
    assert details["after"]["status"] == "EXPIRED"
    assert details["after"]["decided_by"] == "system"
    assert details["maintenance_job"] == "approval_timeouts"
    assert rows[0].org_id == default_org.id


@pytest.mark.asyncio
async def test_both_decision_routes_record_the_same_shape(db_session, default_org, monkeypatch):
    run_a, run_b = _run(default_org.id), _run(default_org.id)
    approval_a, approval_b = _approval(run_a), _approval(run_b)
    db_session.add_all([run_a, run_b, approval_a, approval_b])
    await db_session.commit()

    monkeypatch.setattr(
        "apps.api.services.approval_decisions.get_temporal_client", _fake_temporal()
    )

    await runs_router.submit_approval_decision(
        run_id=run_a.id,
        approval_id=approval_a.id,
        request=ApprovalDecisionRequest(decision="approve"),
        principal=_principal(),
        org=org_ctx(default_org),
        background_tasks=BackgroundTasks(),
        db=db_session,
    )
    await approvals_router.submit_approval_decision(
        approval_id=approval_b.id,
        request=ApprovalDecisionRequest(decision="reject", comment="no"),
        principal=_principal(),
        org=org_ctx(default_org),
        background_tasks=BackgroundTasks(),
        db=db_session,
    )

    (row_a,) = await _rows(db_session, approval_a.id)
    (row_b,) = await _rows(db_session, approval_b.id)
    assert (row_a.event_type, row_a.action) == ("approval.approved", "approve")
    assert (row_b.event_type, row_b.action) == ("approval.rejected", "reject")
    for row in (row_a, row_b):
        assert row.actor_sub == "alice"
        assert row.org_id == default_org.id
        assert set(row.details_json["before"]) == set(row.details_json["after"])
        assert row.details_json["before"]["status"] == "PENDING"
        assert "status" in row.details_json["changes"]
    assert row_b.details_json["after"]["decision_comment"] == "no"


def _schedule(org_id, *, flow_id, next_run_at) -> Schedule:
    return Schedule(
        id=uuid4(),
        name="nightly",
        flow_id=flow_id,
        flow_name="nightly-flow",
        flow_definition_version=1,
        schedule_type=ScheduleType.ONE_TIME,
        status=ScheduleStatus.ACTIVE,
        run_at=next_run_at,
        next_run_at=next_run_at,
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
        org_id=org_id,
    )


@pytest.mark.asyncio
async def test_scheduler_start_is_filed_under_the_schedules_org(
    db_session, second_org, sample_flow, monkeypatch
):
    schedule = _schedule(
        second_org.id, flow_id=sample_flow.id, next_run_at=datetime.now(UTC) - timedelta(minutes=1)
    )
    db_session.add(schedule)
    await db_session.commit()
    run_id = uuid4()

    async def _fake_trigger(db, sched, **_kwargs):
        return SimpleNamespace(run_id=run_id, workflow_id="wf-nightly")

    monkeypatch.setattr("apps.api.routers.internal.trigger_schedule_run", _fake_trigger)
    response = await trigger_schedule_internal(schedule_id=schedule.id, db=db_session)
    assert response.run_id == run_id

    (row,) = await _rows(db_session, run_id)
    assert row.event_type == "run.started"
    assert row.org_id == second_org.id
    assert row.actor_sub == "system:scheduler"
    assert row.details_json["trigger_source"] == "schedule"
    # The run entry carries an after-state; a skipped occurrence's entry has none.
    policy = get_route_policy("POST", "/internal/schedules/{schedule_id}/trigger")
    assert policy is not None
    assert policy.snapshot == "mixed"
    assert row.resource_type == policy.resource_type
    assert "after" in row.details_json
    assert "before" not in row.details_json


@pytest.mark.asyncio
async def test_skipped_occurrence_is_recorded(db_session, second_org):
    # The flow is gone: trigger_schedule_run disables the schedule and raises.
    schedule = _schedule(
        second_org.id, flow_id=None, next_run_at=datetime.now(UTC) - timedelta(minutes=1)
    )
    db_session.add(schedule)
    await db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await trigger_schedule_internal(schedule_id=schedule.id, db=db_session)
    assert excinfo.value.status_code == 400

    await db_session.refresh(schedule)
    assert schedule.status == ScheduleStatus.DISABLED
    (row,) = await _rows(db_session, schedule.id)
    assert (row.event_type, row.action, row.outcome) == ("schedule.skipped", "start", "failure")
    assert row.org_id == second_org.id
    assert row.resource_name == "nightly"
    assert row.details_json["reason"] == "flow_deleted"
    policy = get_route_policy("POST", "/internal/schedules/{schedule_id}/trigger")
    assert policy is not None
    assert row.resource_type in policy.also_records
    assert "before" not in row.details_json
    assert "after" not in row.details_json

    with pytest.raises(HTTPException) as not_due:
        await trigger_schedule_internal(schedule_id=uuid4(), db=db_session)
    assert not_due.value.status_code == 404
