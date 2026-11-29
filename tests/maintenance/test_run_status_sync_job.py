# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The run-status sync job reaches every unfinished run, however many wait."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run
from apps.api.services.maintenance.jobs import run_status_sync
from packages.core.enums import RunStatus


def _run(db: AsyncSession, name: str, created: datetime, status: RunStatus) -> Run:
    run = Run(
        id=uuid4(),
        name=name,
        flow_version=1,
        flow_name="F",
        workflow_id=f"wf-{uuid4().hex[:10]}",
        status=status,
        created_at=created,
    )
    db.add(run)
    return run


@pytest.mark.asyncio
async def test_runs_waiting_for_days_do_not_starve_newer_ones(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    # Five runs that wait for their window, older than the two that follow.
    for index in range(5):
        _run(
            db_session,
            f"waiting-{index}",
            now - timedelta(days=9 - index),
            RunStatus.WAITING_WINDOW,
        )
    _run(db_session, "newer-1", now - timedelta(hours=2), RunStatus.RUNNING)
    _run(db_session, "newer-2", now - timedelta(hours=1), RunStatus.RUNNING)
    await db_session.commit()

    seen: set[str] = set()

    async def _record(run_model, _db, commit=False):
        seen.add(run_model.name)
        return run_model

    monkeypatch.setattr(run_status_sync, "sync_run_status_from_temporal", _record)
    monkeypatch.setattr(
        run_status_sync,
        "get_settings",
        lambda: SimpleNamespace(maintenance_run_status_sync_batch_size=2),
    )

    for tick in range(40):
        result = await run_status_sync.run(db_session, now + timedelta(milliseconds=7919 * tick))
        assert result.scanned == 2

    assert seen == {f"waiting-{i}" for i in range(5)} | {"newer-1", "newer-2"}


@pytest.mark.asyncio
async def test_a_single_batch_takes_every_stale_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    _run(db_session, "a", now - timedelta(hours=3), RunStatus.WAITING_WINDOW)
    _run(db_session, "b", now - timedelta(hours=2), RunStatus.RUNNING)
    _run(db_session, "done", now - timedelta(hours=2), RunStatus.SUCCESS)
    await db_session.commit()
    seen: list[str] = []

    async def _record(run_model, _db, commit=False):
        seen.append(run_model.name)
        return run_model

    monkeypatch.setattr(run_status_sync, "sync_run_status_from_temporal", _record)

    result = await run_status_sync.run(db_session, now)

    assert result.scanned == 2
    assert seen == ["a", "b"]
