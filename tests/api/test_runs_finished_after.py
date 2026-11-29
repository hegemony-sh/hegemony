# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the runs list finished_after window filter."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run
from apps.api.routers.runs import list_runs
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX


def _run(db: AsyncSession, *, name: str, status: RunStatus, finished_ago=None) -> Run:
    now = datetime.now(UTC)
    run = Run(
        id=uuid4(),
        name=name,
        flow_version=1,
        flow_name="F",
        workflow_id=f"wf-{uuid4().hex[:10]}",
        status=status,
        created_at=now,
        finished_at=(now - finished_ago) if finished_ago is not None else None,
    )
    db.add(run)
    return run


@pytest.mark.asyncio
async def test_finished_after_windows_the_list(db_session: AsyncSession):
    _run(db_session, name="recent", status=RunStatus.FAILED, finished_ago=timedelta(hours=2))
    _run(db_session, name="old", status=RunStatus.FAILED, finished_ago=timedelta(days=3))
    _run(db_session, name="still-running", status=RunStatus.RUNNING)
    await db_session.commit()

    cutoff = datetime.now(UTC) - timedelta(hours=24)
    response = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, finished_after=cutoff
    )

    # Unfinished runs have no outcome inside the window, so they are excluded.
    assert [item.name for item in response.items] == ["recent"]
    assert response.total == 1

    unfiltered = await list_runs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50)
    assert unfiltered.total == 3


@pytest.mark.asyncio
async def test_created_by_filters_to_one_actor(db_session: AsyncSession):
    """Lets the dashboard's "my failures" tile link to exactly what it counted."""
    mine = _run(db_session, name="mine", status=RunStatus.FAILED, finished_ago=timedelta(hours=1))
    mine.created_by = "alice"
    by_sub = _run(
        db_session, name="by-sub", status=RunStatus.FAILED, finished_ago=timedelta(hours=1)
    )
    by_sub.created_by = "sub-alice"
    theirs = _run(db_session, name="bob", status=RunStatus.FAILED, finished_ago=timedelta(hours=1))
    theirs.created_by = "bob"
    automated = _run(
        db_session, name="hook", status=RunStatus.FAILED, finished_ago=timedelta(hours=1)
    )
    automated.created_by = "webhook"
    await db_session.commit()

    response = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        created_by=["alice", "sub-alice"],
    )

    assert {item.name for item in response.items} == {"mine", "by-sub"}
    assert response.total == 2
