# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step mode at the API: starting a run in it, and turning it off.

A run in step mode pauses before each step (the worker side is covered in
tests/worker/graph/test_graph_engine.py). Starting one, and turning it off,
need ``run:debug``. Step mode's own pauses send no run.paused notification,
so a resume that ends one sends no run.resumed either.
"""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, Run, RunEvent
from apps.api.routers import runs as runs_router
from apps.api.schemas import CreateRunResponse, RunCreate
from apps.api.services.run_events import append_run_event
from apps.api.tenancy import OrgContext
from packages.core.enums import EventKind, RunStatus
from tests.tenancy_helpers import (
    DEFAULT_ORG_ID,
    DEFAULT_ORG_NAME,
    DEFAULT_ORG_SLUG,
    org_ctx,
)


def _http_request(auth_method: str = "jwt") -> Request:
    """The HTTP request the route reads the sign-in method from."""
    http_request = Request({"type": "http", "method": "POST", "path": "/runs", "headers": []})
    http_request.state.auth_method = auth_method
    return http_request


_HTTP_REQUEST = _http_request()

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
    denied = _record_denials(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await runs_router.create_run(
            RunCreate(flow_id=uuid4()),
            ALICE,
            _org("operator"),
            force=False,
            http_request=_HTTP_REQUEST,
            step_mode=True,
            db=db_session,
        )
    assert exc.value.status_code == 403
    assert "run:debug" in str(exc.value.detail)
    assert denied == ["run_step_mode"]


def _record_denials(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the access-denied record; return the reasons recorded."""
    reasons: list[str] = []

    async def _record(_request, _rule, **kwargs):
        reasons.append(kwargs["reason"])

    monkeypatch.setattr(runs_router, "record_access_denied", _record)
    return reasons


def _step_up_on_run_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mark run:debug as needing a fresh sign-in, as an administrator can."""
    real_lookup = runs_router.lookup_permission

    def _lookup(method: str, path: str):
        rule = real_lookup(method, path)
        if (method, path) == ("DELETE", "/runs/{run_id}/step-mode") and rule is not None:
            return replace(rule, step_up=True)
        return rule

    monkeypatch.setattr(runs_router, "lookup_permission", _lookup)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status"),
    [("stale", 401), ("token", 403)],
)
async def test_step_mode_applies_run_debug_step_up(
    db_session: AsyncSession, monkeypatch, refusal: str, status: int
):
    """POST /runs is run:trigger; step mode must still meet run:debug's step-up."""

    async def _never(*_a, **_k):
        raise AssertionError("the run must not be created")

    monkeypatch.setattr(runs_router, "create_run_from_request", _never)
    _step_up_on_run_debug(monkeypatch)
    monkeypatch.setattr(runs_router, "step_up_refusal", lambda *_a: refusal)
    denied = _record_denials(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await runs_router.create_run(
            RunCreate(flow_id=uuid4()),
            ALICE,
            _org("operator"),
            force=False,
            http_request=_http_request("pat" if refusal == "token" else "jwt"),
            step_mode=True,
            db=db_session,
        )
    assert exc.value.status_code == status
    if status == 401:
        assert "WWW-Authenticate" in (exc.value.headers or {})
        assert denied == []
    else:
        assert denied == ["step_up_token"]


@pytest.mark.asyncio
async def test_step_mode_with_a_fresh_sign_in_passes_step_up(db_session: AsyncSession, monkeypatch):
    run_id = uuid4()

    async def _fake_create(*_args, **kwargs):
        return CreateRunResponse(run_id=run_id, workflow_id="wf-step-up")

    monkeypatch.setattr(runs_router, "create_run_from_request", _fake_create)
    _step_up_on_run_debug(monkeypatch)
    monkeypatch.setattr(runs_router, "step_up_refusal", lambda *_a: None)

    response = await runs_router.create_run(
        RunCreate(flow_id=uuid4()),
        ALICE,
        _org("operator"),
        force=False,
        http_request=_HTTP_REQUEST,
        step_mode=True,
        db=db_session,
    )
    assert response.run_id == run_id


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
        http_request=_HTTP_REQUEST,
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


@pytest.mark.asyncio
async def test_turn_off_changes_nothing_when_the_signal_fails(db_session, default_org, monkeypatch):
    async def _failing_signal(*_a, **_k):
        raise RuntimeError("temporal down")

    async def _fake_temporal():
        return SimpleNamespace(
            get_workflow_handle=lambda _wf: SimpleNamespace(signal=_failing_signal)
        )

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_temporal)
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)

    with pytest.raises(HTTPException) as exc:
        await runs_router.turn_off_step_mode(
            run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
        )

    assert exc.value.status_code == 502
    await db_session.refresh(run)
    assert run.step_mode is True
    audits = (await db_session.execute(select(AuditLog))).scalars().all()
    assert not [a for a in audits if a.event_type == "run.step_mode_off"]
    events = (
        (await db_session.execute(select(RunEvent).where(RunEvent.run_id == run.id)))
        .scalars()
        .all()
    )
    assert events == []


# ── Resuming in step mode ─────────────────────────────────────────────────────


async def _paused_by_step_mode(db: AsyncSession, run: Run) -> None:
    """Record the event the worker writes when step mode pauses the run."""
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message="Step mode: paused before step 'Back up config'",
        attrs={"milestone": "step_mode_pause", "next_step_id": "backup"},
    )
    await db.commit()


async def _paused_by_a_person(db: AsyncSession, run: Run) -> None:
    """Record the event the pause route writes."""
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message="Run paused by alice",
        attrs={"actor": "alice", "pause_monitors": False},
    )
    await db.commit()


async def _paused_by_a_pause_step(db: AsyncSession, run: Run) -> None:
    """Record the event the worker writes when a Pause step starts to wait."""
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message="Run paused: check the change window",
        attrs={"message": "check the change window", "milestone": "pause_wait"},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_resume_of_a_step_mode_pause_sends_no_notification(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)
    await _paused_by_step_mode(db_session, run)

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert signals == [("resume", None)]


@pytest.mark.asyncio
async def test_continue_to_end_sends_no_notification(db_session, default_org, signals):
    # "Continue to end" turns step mode off, then resumes the pause step
    # mode made. That pause sent no run.paused, so no run.resumed either.
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)
    await _paused_by_step_mode(db_session, run)

    await runs_router.turn_off_step_mode(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )
    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert signals == [("step_mode_off", None), ("resume", None)]


@pytest.mark.asyncio
async def test_resume_of_a_persons_pause_in_step_mode_notifies(db_session, default_org, signals):
    # A person's pause sent run.paused, so its resume sends run.resumed,
    # even in step mode.
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)
    await _paused_by_step_mode(db_session, run)
    await _paused_by_a_person(db_session, run)

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert ("notification", "run.resumed") in signals


@pytest.mark.asyncio
async def test_resume_of_a_pause_step_after_a_step_mode_pause_notifies(
    db_session, default_org, signals
):
    # The Pause step sent run.paused, so its resume sends run.resumed, even
    # though step mode paused the run earlier.
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, step_mode=True, is_paused=True)
    await _paused_by_step_mode(db_session, run)
    await _paused_by_a_pause_step(db_session, run)

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert ("notification", "run.resumed") in signals


@pytest.mark.asyncio
async def test_resume_outside_step_mode_still_notifies(db_session, default_org, signals):
    run = await _make_run(
        db_session, default_org, RunStatus.PAUSED, step_mode=False, is_paused=True
    )

    await runs_router.resume_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert ("notification", "run.resumed") in signals
