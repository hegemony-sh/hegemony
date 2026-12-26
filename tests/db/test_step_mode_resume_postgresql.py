# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the run's row lock orders writes that meet.

A step-mode pause is not lost to the resume before it.

``POST /runs/{run_id}/resume`` signals the workflow before it commits the run
as RUNNING. In step mode the worker then runs one step and records its next
pause, and that write can come before the resume's commit. The resume holds
the run's row lock from its read to its commit, and the worker's status
update (``PATCH /internal/runs/{run_id}``) takes the same lock, so the pause
lands after the RUNNING instead of being overwritten by it.

SQLite, which the rest of the suite runs on, ignores ``FOR UPDATE``. Like
``tests/db/test_run_events_postgresql.py``, this runs only against the
migrated PostgreSQL database ``HEGEMONY_TEST_DATABASE_URL`` names, and skips
otherwise.

Turning step mode off takes the same lock, so a run that finishes meanwhile
is seen as finished, and the turn-off is refused. Cancelling a run takes it
too, so two cancels at once announce it once.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.auth.principal import Principal
from apps.api.models import Organization, Run, RunEvent
from apps.api.routers import internal as internal_router, runs as runs_router
from apps.api.routers.internal import update_run_internal
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else using the database.
_APPLICATION_NAME = f"hegemony-test-step-mode-resume-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)

SessionFactory = async_sessionmaker[AsyncSession]
ALICE = Principal(sub="alice-sub", username="alice", realm_roles=["operator"])


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[SessionFactory]:
    """A session factory on the migrated PostgreSQL database (which has the default org)."""
    engine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    created: list[UUID] = []
    try:
        async with factory() as session:
            assert await session.get(Organization, DEFAULT_ORG_ID) is not None, (
                "HEGEMONY_TEST_DATABASE_URL must name a migrated database"
            )
        factory.created = created  # type: ignore[attr-defined]
        yield factory
    finally:
        async with factory() as session:
            await session.execute(delete(RunEvent).where(RunEvent.run_id.in_(created)))
            await session.execute(delete(Run).where(Run.id.in_(created)))
            # audit_logs is append-only; the test's resume entries stay, as
            # the other PostgreSQL tests' entries do.
            await session.commit()
        await engine.dispose()


async def _paused_step_mode_run(
    sessions: SessionFactory, status: RunStatus = RunStatus.PAUSED
) -> UUID:
    run_id = uuid4()
    async with sessions() as db:
        db.add(
            Run(
                id=run_id,
                name=f"step-{run_id.hex[:8]}",
                flow_name="flow",
                flow_version=1,
                workflow_id=f"wf-{run_id}",
                status=status,
                is_paused=status == RunStatus.PAUSED,
                step_mode=True,
                org_id=DEFAULT_ORG_ID,
            )
        )
        await db.commit()
    sessions.created.append(run_id)  # type: ignore[attr-defined]
    return run_id


async def _blocked_on_lock(sessions: SessionFactory) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL row lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :app AND wait_event_type = 'Lock'"
                ),
                {"app": _APPLICATION_NAME},
            )
            await observer.rollback()
            if waiting:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


async def _worker_records_pause(sessions: SessionFactory, run_id: UUID) -> None:
    """The worker's next step-mode pause, in a session of its own."""
    async with sessions() as db:
        await update_run_internal(run_id, {"status": RunStatus.PAUSED.value}, db=db)


@pytest.mark.asyncio
async def test_a_pause_recorded_during_the_resume_survives_it(sessions, monkeypatch):
    """The worker records its next pause between the resume's signal and its commit."""
    run_id = await _paused_step_mode_run(sessions)
    worker: dict[str, asyncio.Task[None]] = {}

    async def _signal(name: str, payload: Any = None) -> None:
        assert name == "resume"
        # The worker runs its step and records the next pause while the
        # resume is still between its signal and its commit.
        worker["task"] = asyncio.create_task(_worker_records_pause(sessions, run_id))
        lock_wait = asyncio.create_task(_blocked_on_lock(sessions))
        done, _ = await asyncio.wait(
            {worker["task"], lock_wait},
            timeout=_LOCK_WAIT_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        lock_wait.cancel()
        assert done, "the worker's write neither finished nor waited"

    async def _fake_temporal():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    monkeypatch.setattr(runs_router, "get_temporal_client", _fake_temporal)

    async with sessions() as db:
        result = await runs_router.resume_run(
            run_id=run_id, principal=ALICE, org=DEFAULT_ORG_CTX, db=db
        )
    assert result["status"] == "running"
    await asyncio.wait_for(worker["task"], _LOCK_WAIT_SECONDS)

    async with sessions() as db:
        run = await db.get(Run, run_id)
        assert run is not None
        assert run.status == RunStatus.PAUSED
        assert run.is_paused is True
        # The resume itself was recorded.
        assert await db.scalar(
            text("SELECT count(*) FROM audit_logs WHERE resource_id = :id AND event_type = :e"),
            {"id": str(run_id), "e": "run.resumed"},
        )


@pytest.mark.asyncio
async def test_turn_off_waits_for_a_finishing_run_and_refuses(sessions, monkeypatch):
    """The run finishes while the turn-off waits on its lock: nothing is signalled."""
    run_id = await _paused_step_mode_run(sessions, RunStatus.RUNNING)
    signals: list[str] = []

    async def _signal(name: str, payload: Any = None) -> None:
        signals.append(name)

    async def _fake_temporal():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(signal=_signal))

    monkeypatch.setattr(runs_router, "get_temporal_client", _fake_temporal)

    async def _turn_off() -> None:
        async with sessions() as db:
            await runs_router.turn_off_step_mode(
                run_id=run_id, principal=ALICE, org=DEFAULT_ORG_CTX, db=db
            )

    async with sessions() as finisher:
        # The worker's write that ends the run, holding the row lock.
        await finisher.execute(update(Run).where(Run.id == run_id).values(status=RunStatus.SUCCESS))
        turn_off = asyncio.create_task(_turn_off())
        await _blocked_on_lock(sessions)
        await finisher.commit()

    with pytest.raises(HTTPException) as exc:
        await asyncio.wait_for(turn_off, _LOCK_WAIT_SECONDS)
    assert exc.value.status_code == 409
    assert signals == []


@pytest.mark.asyncio
@pytest.mark.parametrize("by_parent", [False, True], ids=["by-a-person", "by-the-parent-run"])
async def test_two_cancels_at_once_announce_the_run_once(sessions, monkeypatch, by_parent):
    """The second cancel comes while the first is between Temporal and its commit."""
    run_id = await _paused_step_mode_run(sessions, RunStatus.RUNNING)
    announced: list[str] = []
    second: dict[str, asyncio.Task[Any]] = {}

    async def _cancel_run() -> Any:
        async with sessions() as db:
            if by_parent:
                return await internal_router.cancel_run_internal(run_id=run_id, db=db)
            return await runs_router.cancel_run(
                run_id=run_id, principal=ALICE, org=DEFAULT_ORG_CTX, db=db
            )

    async def _cancel_workflow() -> None:
        if second:
            return
        second["task"] = asyncio.create_task(_cancel_run())
        lock_wait = asyncio.create_task(_blocked_on_lock(sessions))
        done, _ = await asyncio.wait(
            {second["task"], lock_wait},
            timeout=_LOCK_WAIT_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        lock_wait.cancel()
        assert done, "the second cancel neither finished nor waited"

    async def _fake_temporal():
        return SimpleNamespace(
            get_workflow_handle=lambda _wf: SimpleNamespace(cancel=_cancel_workflow)
        )

    async def _notify(*, event: str, **_kwargs: Any) -> dict:
        announced.append(event)
        return {}

    for module in (internal_router, runs_router):
        monkeypatch.setattr(module, "get_temporal_client", _fake_temporal)
        monkeypatch.setattr(module, "trigger_notification_workflow", _notify)

    assert (await _cancel_run())["status"].upper() == "CANCELLED"
    # A person is told the run is already over; the parent's step just goes on.
    if by_parent:
        assert (await asyncio.wait_for(second["task"], _LOCK_WAIT_SECONDS))["status"] == "CANCELLED"
    else:
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(second["task"], _LOCK_WAIT_SECONDS)
        assert exc.value.status_code == 400
    assert announced == ["run.cancelled"]
