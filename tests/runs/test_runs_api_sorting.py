# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for run list ordering: unfinished-first, duration, and tie-breaking."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run as RunModel
from apps.api.routers.runs import list_runs
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

BASE = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _build_run(
    name: str,
    *,
    created_at: datetime,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    status: RunStatus = RunStatus.SUCCESS,
) -> RunModel:
    return RunModel(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name="Flow A",
        workflow_id=str(uuid4()),
        status=status,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=created_at,
        started_at=started_at,
        finished_at=finished_at,
    )


async def _names(db: AsyncSession, **kwargs) -> list[str]:
    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db,
        page=1,
        per_page=50,
        include_deleted=False,
        **kwargs,
    )
    return [item.name for item in runs.items]


@pytest.mark.asyncio
async def test_finished_at_desc_lists_unfinished_runs_first(db_session: AsyncSession) -> None:
    """An old still-running run outranks every recently finished one."""
    db_session.add_all(
        [
            _build_run(
                "Waiting Approval",
                created_at=BASE,
                started_at=BASE,
                status=RunStatus.RUNNING,
            ),
            _build_run(
                "Finished Recently",
                created_at=BASE + timedelta(days=10),
                started_at=BASE + timedelta(days=10),
                finished_at=BASE + timedelta(days=10, minutes=5),
            ),
            _build_run(
                "Finished Earlier",
                created_at=BASE + timedelta(days=5),
                started_at=BASE + timedelta(days=5),
                finished_at=BASE + timedelta(days=5, minutes=5),
            ),
            _build_run(
                "Paused",
                created_at=BASE + timedelta(days=1),
                started_at=BASE + timedelta(days=1),
                status=RunStatus.PAUSED,
            ),
        ]
    )
    await db_session.commit()

    names = await _names(db_session, sort_by="finished_at", sort_dir="desc")

    # Unfinished runs come first, newest-created among them leading, and the
    # finished ones follow ordered by when they finished.
    assert names == ["Paused", "Waiting Approval", "Finished Recently", "Finished Earlier"]

    # Ascending flips the order and puts the unfinished runs last.
    names = await _names(db_session, sort_by="finished_at", sort_dir="asc")
    assert names[-2:] == ["Paused", "Waiting Approval"]
    assert names[:2] == ["Finished Earlier", "Finished Recently"]


@pytest.mark.asyncio
async def test_sort_by_duration(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            _build_run(
                "Short",
                created_at=BASE,
                started_at=BASE,
                finished_at=BASE + timedelta(minutes=1),
            ),
            _build_run(
                "Long",
                created_at=BASE,
                started_at=BASE,
                finished_at=BASE + timedelta(hours=3),
            ),
            _build_run(
                "Medium",
                created_at=BASE,
                started_at=BASE,
                finished_at=BASE + timedelta(minutes=30),
            ),
        ]
    )
    await db_session.commit()

    assert await _names(db_session, sort_by="duration", sort_dir="desc") == [
        "Long",
        "Medium",
        "Short",
    ]
    assert await _names(db_session, sort_by="duration", sort_dir="asc") == [
        "Short",
        "Medium",
        "Long",
    ]


@pytest.mark.asyncio
async def test_never_started_runs_sort_last_by_duration(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            _build_run(
                "Ran",
                created_at=BASE,
                started_at=BASE,
                finished_at=BASE + timedelta(minutes=2),
            ),
            _build_run("Never Started", created_at=BASE, status=RunStatus.PENDING),
        ]
    )
    await db_session.commit()

    for direction in ("asc", "desc"):
        names = await _names(db_session, sort_by="duration", sort_dir=direction)
        assert names[-1] == "Never Started", direction


@pytest.mark.asyncio
async def test_created_at_breaks_ties(db_session: AsyncSession) -> None:
    """Runs sharing a sort value fall back to newest-created first."""
    finished = BASE + timedelta(minutes=5)
    db_session.add_all(
        [
            _build_run("Older", created_at=BASE, started_at=BASE, finished_at=finished),
            _build_run(
                "Newer",
                created_at=BASE + timedelta(hours=2),
                started_at=BASE,
                finished_at=finished,
            ),
        ]
    )
    await db_session.commit()

    assert await _names(db_session, sort_by="finished_at", sort_dir="desc") == ["Newer", "Older"]
