# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pausing and resuming a run by hand writes run events.

The worker only writes events for pause steps, so without these a pause from
the Pause button, its follow-up monitor pause, and a resume left nothing in
the run's Events tab.
"""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import Run, RunEvent
from apps.api.routers.runs import pause_run, resume_run
from apps.api.schemas import PauseRunRequest
from packages.core.enums import EventKind, RunStatus
from tests.tenancy_helpers import org_ctx

ALICE = Principal(sub="alice-sub", username="alice", realm_roles=["operator"])


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Stub Temporal and notifications; record the signals sent."""
    sent: list[tuple[str, Any]] = []

    async def _signal(name: str, payload: Any = None) -> None:
        sent.append((name, payload))

    async def _fake_temporal():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    async def _notify(**_kwargs):
        return {}

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_temporal)
    monkeypatch.setattr("apps.api.routers.runs.trigger_notification_workflow", _notify)
    return sent


async def _make_run(db: AsyncSession, org, status: RunStatus, *, is_paused: bool = False) -> Run:
    run = Run(
        id=uuid4(),
        name="run",
        flow_name="flow",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
        is_paused=is_paused,
        org_id=org.id,
    )
    db.add(run)
    await db.commit()
    return run


async def _events(db: AsyncSession, run: Run) -> list[RunEvent]:
    result = await db.execute(
        select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_pause_writes_a_run_event_naming_who_paused(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)

    await pause_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)

    events = await _events(db_session, run)
    assert [(e.seq, e.kind, e.message) for e in events] == [
        (1, EventKind.LOG, "Run paused by alice"),
    ]
    assert events[0].attrs == {"actor": "alice", "pause_monitors": False}
    assert events[0].step_run_id is None


@pytest.mark.asyncio
async def test_pause_with_monitors_says_so(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)

    await pause_run(
        run_id=run.id,
        principal=ALICE,
        org=org_ctx(default_org),
        body=PauseRunRequest(pause_monitors=True),
        db=db_session,
    )

    events = await _events(db_session, run)
    assert [e.message for e in events] == ["Run paused by alice (monitors paused too)"]
    assert events[0].attrs["pause_monitors"] is True


@pytest.mark.asyncio
async def test_pausing_monitors_of_a_paused_run_writes_its_own_event(
    db_session, default_org, signals
):
    # The UI pauses the run first, then (after its dialog) pauses the monitors.
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)
    await pause_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)

    result = await pause_run(
        run_id=run.id,
        principal=ALICE,
        org=org_ctx(default_org),
        body=PauseRunRequest(pause_monitors=True),
        db=db_session,
    )

    assert result["status"] == "paused"
    assert signals[-1] == ("pause", {"pause_monitors": True})
    events = await _events(db_session, run)
    assert [(e.seq, e.message) for e in events] == [
        (1, "Run paused by alice"),
        (2, "Monitors paused by alice"),
    ]


@pytest.mark.asyncio
async def test_pausing_an_already_paused_run_writes_nothing(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, is_paused=True)

    result = await pause_run(
        run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session
    )

    assert result["status"] == "already_paused"
    assert signals == []
    assert await _events(db_session, run) == []


@pytest.mark.asyncio
async def test_resume_writes_a_run_event_after_the_pause(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.RUNNING)
    await pause_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)

    await resume_run(run_id=run.id, principal=ALICE, org=org_ctx(default_org), db=db_session)

    await db_session.refresh(run)
    assert run.status == RunStatus.RUNNING
    events = await _events(db_session, run)
    assert [(e.seq, e.kind, e.message) for e in events] == [
        (1, EventKind.LOG, "Run paused by alice"),
        (2, EventKind.LOG, "Run resumed by alice"),
    ]
    assert events[1].attrs == {"actor": "alice"}


@pytest.mark.asyncio
async def test_actor_falls_back_to_the_subject_without_a_username(db_session, default_org, signals):
    run = await _make_run(db_session, default_org, RunStatus.PAUSED, is_paused=True)
    service = Principal(sub="svc-deployer", username="", realm_roles=["operator"])

    await resume_run(run_id=run.id, principal=service, org=org_ctx(default_org), db=db_session)

    events = await _events(db_session, run)
    assert [e.message for e in events] == ["Run resumed by svc-deployer"]
