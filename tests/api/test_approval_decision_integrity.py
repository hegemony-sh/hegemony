# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An approval decision belongs to the signed-in user and to their organization.

Both decision routes record the authenticated principal as the decider and
send it to the workflow. The body names no decider: an ``actor`` key an old
client still sends is ignored. The
``/approvals`` route only reaches approvals in the caller's own organization,
even when the shared-org read fallback is active, and the workflow hears a
decision only after the database has accepted it.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, Organization, Run
from apps.api.routers import approvals as approvals_router, runs as runs_router
from apps.api.schemas import ApprovalDecisionRequest
from packages.core.enums import ApprovalStatus, RunStatus
from tests.tenancy_helpers import org_context_vars, org_ctx


def _run(org_id) -> Run:
    return Run(
        id=uuid4(),
        name="gated",
        flow_name="gated",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        org_id=org_id,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
    )


def _approval(run) -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="gate",
        title="Approve change",
        status=ApprovalStatus.PENDING,
        org_id=run.org_id,
        meta_json={},
    )


def _alice() -> Principal:
    return Principal(sub="alice-sub", username="alice", realm_roles=["approver"])


def _recording_temporal(signals: list[dict], order: list[str] | None = None):
    async def _signal(_name, payload):
        if order is not None:
            order.append("signal")
        signals.append(payload)

    async def _client():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    return _client


async def _seed(db, org_id) -> tuple[Run, ApprovalRequest]:
    run = _run(org_id)
    approval = _approval(run)
    db.add_all([run, approval])
    await db.commit()
    return run, approval


async def _status(db, approval_id) -> tuple[ApprovalStatus, str | None]:
    db.expire_all()
    row = (
        await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
    ).scalar_one()
    return row.status, row.decided_by


@pytest.mark.parametrize("route", ["approvals", "runs"])
async def test_decision_is_attributed_to_the_signed_in_user(
    db_session, default_org, monkeypatch, route
):
    run, approval = await _seed(db_session, default_org.id)
    signals: list[dict] = []
    monkeypatch.setattr(approvals_router, "get_temporal_client", _recording_temporal(signals))
    monkeypatch.setattr(runs_router, "get_temporal_client", _recording_temporal(signals))
    # As an old client would send it: the key no longer exists and is ignored.
    request = ApprovalDecisionRequest.model_validate({"decision": "approve", "actor": "mallory"})
    assert "actor" not in request.model_dump()

    with org_context_vars(default_org.id):
        if route == "approvals":
            await approvals_router.submit_approval_decision(
                approval_id=approval.id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )
        else:
            await runs_router.submit_approval_decision(
                run_id=run.id,
                approval_id=approval.id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )

    assert await _status(db_session, approval.id) == (ApprovalStatus.APPROVED, "alice")
    assert [signal["actor"] for signal in signals] == ["alice"]


async def test_shared_org_approval_cannot_be_decided_from_another_org(
    db_session, default_org, monkeypatch
):
    shared = Organization(
        id=uuid4(), name="Shared Co", slug="sharedco", is_active=True, is_shared=True
    )
    db_session.add(shared)
    await db_session.commit()
    _run_row, approval = await _seed(db_session, shared.id)
    signals: list[dict] = []
    monkeypatch.setattr(approvals_router, "get_temporal_client", _recording_temporal(signals))

    with org_context_vars(default_org.id, shared_id=shared.id), pytest.raises(HTTPException) as exc:
        await approvals_router.submit_approval_decision(
            approval_id=approval.id,
            request=ApprovalDecisionRequest(decision="approve"),
            principal=_alice(),
            org=org_ctx(default_org),
            background_tasks=BackgroundTasks(),
            db=db_session,
        )

    assert exc.value.status_code == 404
    assert signals == []
    assert await _status(db_session, approval.id) == (ApprovalStatus.PENDING, None)


async def test_workflow_hears_the_decision_only_after_it_is_committed(
    db_session, default_org, monkeypatch
):
    _run_row, approval = await _seed(db_session, default_org.id)
    order: list[str] = []
    signals: list[dict] = []
    real_commit = db_session.commit

    async def _commit():
        order.append("commit")
        await real_commit()

    monkeypatch.setattr(db_session, "commit", _commit)
    monkeypatch.setattr(
        approvals_router, "get_temporal_client", _recording_temporal(signals, order)
    )

    with org_context_vars(default_org.id):
        await approvals_router.submit_approval_decision(
            approval_id=approval.id,
            request=ApprovalDecisionRequest(decision="reject", comment="no"),
            principal=_alice(),
            org=org_ctx(default_org),
            background_tasks=BackgroundTasks(),
            db=db_session,
        )

    assert order == ["commit", "signal"]
    assert signals[0]["decision"] == "reject"


@pytest.mark.parametrize("route", ["approvals", "runs"])
async def test_workflow_hears_nothing_when_the_decision_is_not_committed(
    db_session, default_org, monkeypatch, route
):
    run, approval = await _seed(db_session, default_org.id)
    approval_id = approval.id
    signals: list[dict] = []

    async def _refused_commit():
        raise RuntimeError("database refused the write")

    monkeypatch.setattr(db_session, "commit", _refused_commit)
    monkeypatch.setattr(approvals_router, "get_temporal_client", _recording_temporal(signals))
    monkeypatch.setattr(runs_router, "get_temporal_client", _recording_temporal(signals))
    request = ApprovalDecisionRequest(decision="approve")

    with org_context_vars(default_org.id), pytest.raises(RuntimeError):
        if route == "approvals":
            await approvals_router.submit_approval_decision(
                approval_id=approval.id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )
        else:
            await runs_router.submit_approval_decision(
                run_id=run.id,
                approval_id=approval.id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )

    assert signals == []
    await db_session.rollback()
    assert await _status(db_session, approval_id) == (ApprovalStatus.PENDING, None)


@pytest.mark.parametrize("route", ["approvals", "runs"])
async def test_workflow_hears_the_decision_even_if_reloading_it_fails(
    db_session, default_org, monkeypatch, route
):
    run, approval = await _seed(db_session, default_org.id)
    approval_id = approval.id
    signals: list[dict] = []

    async def _failed_refresh(*_args, **_kwargs):
        raise RuntimeError("connection lost after commit")

    monkeypatch.setattr(db_session, "refresh", _failed_refresh)
    monkeypatch.setattr(approvals_router, "get_temporal_client", _recording_temporal(signals))
    monkeypatch.setattr(runs_router, "get_temporal_client", _recording_temporal(signals))
    request = ApprovalDecisionRequest(decision="approve")

    with org_context_vars(default_org.id), pytest.raises(RuntimeError):
        if route == "approvals":
            await approvals_router.submit_approval_decision(
                approval_id=approval_id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )
        else:
            await runs_router.submit_approval_decision(
                run_id=run.id,
                approval_id=approval_id,
                request=request,
                principal=_alice(),
                org=org_ctx(default_org),
                background_tasks=BackgroundTasks(),
                db=db_session,
            )

    assert [(s["approval_id"], s["actor"]) for s in signals] == [(str(approval_id), "alice")]
