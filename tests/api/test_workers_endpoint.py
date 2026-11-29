# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the read-only worker registry endpoint."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import WorkerHeartbeat
from apps.api.routers.workers import list_workers
from apps.api.services.worker_build import api_handler_ids
from packages.core.settings import get_settings
from packages.core.version import get_build_info


def _make_worker(
    db: AsyncSession,
    *,
    worker_id: str,
    age_seconds: int = 0,
) -> WorkerHeartbeat:
    hb = WorkerHeartbeat(
        worker_id=worker_id,
        host_task_queue=f"hegemony-host-{worker_id}",
        capabilities_json=["containers"],
        assigned_runs=0,
        last_seen_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )
    db.add(hb)
    return hb


@pytest.mark.asyncio
async def test_lists_workers_with_stale_flag(db_session: AsyncSession):
    stale_after = get_settings().worker_heartbeat_stale_seconds
    _make_worker(db_session, worker_id="w-live", age_seconds=0)
    _make_worker(db_session, worker_id="w-old", age_seconds=stale_after + 60)
    await db_session.commit()

    workers = await list_workers(_principal=None, db=db_session)

    by_id = {w.worker_id: w for w in workers}
    assert by_id["w-live"].stale is False
    assert by_id["w-live"].host_task_queue == "hegemony-host-w-live"
    assert by_id["w-old"].stale is True


@pytest.mark.asyncio
async def test_excludes_stale_when_requested(db_session: AsyncSession):
    stale_after = get_settings().worker_heartbeat_stale_seconds
    _make_worker(db_session, worker_id="w-live", age_seconds=0)
    _make_worker(db_session, worker_id="w-old", age_seconds=stale_after + 60)
    await db_session.commit()

    workers = await list_workers(_principal=None, db=db_session, include_stale=False)

    ids = {w.worker_id for w in workers}
    assert ids == {"w-live"}


@pytest.mark.asyncio
async def test_says_whether_each_worker_is_in_step_with_the_api(db_session: AsyncSession):
    build = get_build_info()
    offered = sorted(api_handler_ids())
    lacking = offered[0]

    same = _make_worker(db_session, worker_id="w-same")
    same.version, same.build_commit, same.handlers_json = build.version, build.commit, offered
    older = _make_worker(db_session, worker_id="w-older")
    older.version, older.build_commit, older.handlers_json = "0.0.0-older", build.commit, offered
    thin = _make_worker(db_session, worker_id="w-thin")
    thin.version, thin.build_commit, thin.handlers_json = build.version, build.commit, offered[1:]
    # A worker from before it could report: nothing stored.
    _make_worker(db_session, worker_id="w-silent")
    await db_session.commit()

    by_id = {w.worker_id: w for w in await list_workers(_principal=None, db=db_session)}

    assert by_id["w-same"].in_step is True
    assert by_id["w-same"].build_matches is True
    assert by_id["w-same"].missing_handlers == []
    assert by_id["w-same"].version == build.version

    assert by_id["w-older"].in_step is False
    assert by_id["w-older"].build_matches is False
    assert by_id["w-older"].version == "0.0.0-older"

    assert by_id["w-thin"].in_step is False
    assert by_id["w-thin"].build_matches is True
    assert by_id["w-thin"].missing_handlers == [lacking]

    assert by_id["w-silent"].in_step is False
    assert by_id["w-silent"].build_matches is None
    assert by_id["w-silent"].missing_handlers is None
    assert by_id["w-silent"].version is None
