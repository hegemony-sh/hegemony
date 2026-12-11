# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step mode at the API: starting a run in it, and turning it off.

A run in step mode pauses before each step (the worker side is covered in
tests/worker/graph/test_graph_engine.py). Starting one, and turning it off,
need ``run:debug``; a resume of such a run sends no run.resumed notification,
since each resume runs only one step.
"""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, Run, RunEvent
from apps.api.routers import runs as runs_router
from apps.api.schemas import CreateRunResponse, RunCreate
from apps.api.tenancy import OrgContext
from packages.core.enums import RunStatus
from tests.tenancy_helpers import (
    DEFAULT_ORG_ID,
    DEFAULT_ORG_NAME,
    DEFAULT_ORG_SLUG,
    org_ctx,
)

ALICE = Principal(sub="alice-sub", username="alice", realm_roles=["operator"])


def _org(role: str) -> OrgContext:
    return OrgContext(
        org_id=DEFAULT_ORG_ID,
        org_slug=DEFAULT_ORG_SLUG,
        org_name=DEFAULT_ORG_NAME,
        role=role,
        is_platform_admin=False,
    )


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Stub Temporal and notifications; record the signals and notifications."""
    sent: list[tuple[str, Any]] = []

    async def _signal(name: str, payload: Any = None) -> None:
        sent.append((name, payload))

    async def _fake_temporal():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    async def _notify(**kwargs):
        sent.append(("notification", kwargs["event"]))
        return {}

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_temporal)
    monkeypatch.setattr("apps.api.routers.runs.trigger_notification_workflow", _notify)
    return sent


async def _make_run(
    db: AsyncSession, org, status: RunStatus, *, step_mode: bool, is_paused: bool = False
) -> Run:
    run = Run(
        id=uuid4(),
        name="run",
        flow_name="flow",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
        is_paused=is_paused,
        step_mode=step_mode,
        org_id=org.id,
    )
    db.add(run)
    await db.commit()
    return run


# ── Starting a run in step mode ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("admin", True), ("editor", True), ("operator", True), ("viewer", False)],
)
def test_run_debug_follows_the_registry(role: str, allowed: bool):
    member = Principal(sub=f"{role}-1", username=role, realm_roles=[])
    assert runs_router.may_debug_runs(member, _org(role)) is allowed


@pytest.mark.asyncio
async def test_step_mode_is_refused_without_run_debug(db_session: AsyncSession, monkeypatch):
    async def _never(*_a, **_k):
        raise AssertionError("the run must not be created")

    monkeypatch.setattr(runs_router, "create_run_from_request", _never)
    monkeypatch.setattr(runs_router, "may_debug_runs", lambda *_a: False)

    with pytest.raises(HTTPException) as exc:
        await runs_router.create_run(
            RunCreate(flow_id=uuid4()),
            ALICE,
            _org("operator"),
            force=False,
            step_mode=True,
            db=db_session,
        )
    assert exc.value.status_code == 403
    assert "run:debug" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_step_mode_reaches_the_service_and_the_audit_entry(
    db_session: AsyncSession, monkeypatch
):
    run_id = uuid4()

    async def _fake_create(*_args, **kwargs):
        assert kwargs["step_mode"] is True
        return CreateRunResponse(run_id=run_id, workflow_id="wf-step")

    monkeypatch.setattr(runs_router, "create_run_from_request", _fake_create)

    await runs_router.create_run(
        RunCreate(flow_id=uuid4()),
        ALICE,
        _org("operator"),
        force=False,
        step_mode=True,
        db=db_session,
    )

    row = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_id == str(run_id)))
    ).scalar_one()
    assert row.details_json["step_mode"] is True


# ── Turning step mode off ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_turning_off_signals_the_workflow_and_records_it(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)

    result = await runs_router.turn_off_step_mode(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert result["status"] == "step_mode_off"
    assert signals == [("step_mode_off", None)]
    await db_session.refresh(run)
    assert run.step_mode is False
    # The pause step mode made stays until a resume.
    assert run.status == RunStatus.PAUSED
    events = (
        (await db_session.execute(select(RunEvent).where(RunEvent.run_id == run.id)))
        .scalars()
        .all()
    )
    assert [e.message for e in events] == ["Step mode turned off by alice"]
    audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_id == str(run.id),
                AuditLog.event_type == "run.step_mode_off",
            )
        )
    ).scalar_one()
    assert audit.details_json["before"]["step_mode"] is True
    assert audit.details_json["after"]["step_mode"] is False


@pytest.mark.asyncio
async def test_turning_off_a_run_not_in_step_mode_is_a_conflict(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING, step_mode=False)

    with pytest.raises(HTTPException) as exc:
        await runs_router.turn_off_step_mode(
            run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
        )
    assert exc.value.status_code == 409
    assert signals == []


@pytest.mark.asyncio
async def test_turning_off_a_finished_run_is_a_conflict(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.SUCCESS, step_mode=True)

    with pytest.raises(HTTPException) as exc:
        await runs_router.turn_off_step_mode(
            run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
        )
    assert exc.value.status_code == 409
    assert signals == []


# ── Resuming in step mode ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resume_in_step_mode_sends_no_notification(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert signals == [("resume", None)]


@pytest.mark.asyncio
async def test_resume_outside_step_mode_still_notifies(db_session, default_org, signals):
    run = await _make_run(
        db_session, default_org, RunStatus.PAUSED, step_mode=False, is_paused=True
    )

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert ("notification", "run.resumed") in signals
