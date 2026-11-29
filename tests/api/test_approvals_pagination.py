# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for approvals pagination endpoints."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import ApprovalRequest as ApprovalRequestModel, Run as RunModel
from apps.api.routers.approvals import list_approvals, list_pending_approvals
from packages.core.enums import ApprovalStatus, RunStatus


def _build_run(name: str) -> RunModel:
    return RunModel(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name="Flow Approvals",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )


@pytest.mark.asyncio
async def test_list_approvals_returns_paginated_response(db_session: AsyncSession) -> None:
    run = _build_run("Approvals Run")
    base_time = datetime.now(UTC)
    approvals = [
        ApprovalRequestModel(
            id=uuid4(),
            run_id=run.id,
            step_run_id=None,
            step_id=f"step-{idx}",
            title=f"Approval {idx}",
            message="Check",
            status=ApprovalStatus.PENDING,
            requested_at=base_time + timedelta(minutes=idx),
            timeout_seconds=300,
            meta_json={},
        )
        for idx in range(3)
    ]

    db_session.add(run)
    db_session.add_all(approvals)
    await db_session.commit()

    response = await list_approvals(
        db=db_session,
        status=None,
        pending_only=False,
        page=1,
        per_page=2,
    )

    assert response.total == 3
    assert response.page == 1
    assert response.per_page == 2
    assert response.total_pages == 2
    assert len(response.items) == 2


@pytest.mark.asyncio
async def test_list_pending_approvals_filters_and_orders_oldest_first(
    db_session: AsyncSession,
) -> None:
    run = _build_run("Pending Approvals Run")
    now = datetime.now(UTC)

    oldest_pending = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-old",
        title="Old Pending",
        message="Old",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(minutes=10),
        timeout_seconds=300,
        meta_json={},
    )
    newest_pending = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-new",
        title="New Pending",
        message="New",
        status=ApprovalStatus.PENDING,
        requested_at=now - timedelta(minutes=1),
        timeout_seconds=300,
        meta_json={},
    )
    decided_approval = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-done",
        title="Approved",
        message="Done",
        status=ApprovalStatus.APPROVED,
        requested_at=now - timedelta(minutes=5),
        timeout_seconds=300,
        meta_json={},
    )

    db_session.add(run)
    db_session.add_all([oldest_pending, newest_pending, decided_approval])
    await db_session.commit()

    response = await list_pending_approvals(
        db=db_session,
        page=1,
        per_page=10,
    )

    assert response.total == 2
    assert response.page == 1
    assert response.per_page == 10
    assert response.total_pages == 1
    assert len(response.items) == 2
    assert all(item.status == ApprovalStatus.PENDING for item in response.items)
    assert response.items[0].id == oldest_pending.id
    assert response.items[1].id == newest_pending.id


@pytest.mark.asyncio
async def test_list_approvals_filters_by_title_contains(db_session: AsyncSession) -> None:
    run = _build_run("Approvals Filter Run")
    match = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-match",
        title="Needs Maintenance Approval",
        message="match",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    other = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-other",
        title="Unrelated",
        message="other",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    db_session.add(run)
    db_session.add_all([match, other])
    await db_session.commit()

    response = await list_approvals(
        db=db_session,
        title="maintenance",
        page=1,
        per_page=50,
    )

    assert response.total == 1
    assert len(response.items) == 1
    assert response.items[0].id == match.id


@pytest.mark.asyncio
async def test_list_approvals_sorts_by_title_ascending(db_session: AsyncSession) -> None:
    run = _build_run("Approvals Sort Run")
    zulu = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-z",
        title="Zulu",
        message="z",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    alpha = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-a",
        title="Alpha",
        message="a",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    db_session.add(run)
    db_session.add_all([zulu, alpha])
    await db_session.commit()

    response = await list_approvals(
        db=db_session,
        page=1,
        per_page=50,
        sort_by="title",
        sort_dir="asc",
    )

    assert response.total == 2
    assert [item.title for item in response.items] == ["Alpha", "Zulu"]


@pytest.mark.asyncio
async def test_list_approvals_filters_by_status_text(db_session: AsyncSession) -> None:
    run = _build_run("Approvals Status Filter Run")
    pending = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-pending",
        title="Pending Approval",
        message="pending",
        status=ApprovalStatus.PENDING,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    approved = ApprovalRequestModel(
        id=uuid4(),
        run_id=run.id,
        step_run_id=None,
        step_id="step-approved",
        title="Approved Approval",
        message="approved",
        status=ApprovalStatus.APPROVED,
        requested_at=datetime.now(UTC),
        timeout_seconds=300,
        meta_json={},
    )
    db_session.add(run)
    db_session.add_all([pending, approved])
    await db_session.commit()

    response = await list_approvals(
        db=db_session,
        status_text="pend",
        page=1,
        per_page=50,
    )

    assert response.total == 1
    assert len(response.items) == 1
    assert response.items[0].id == pending.id


@pytest.mark.asyncio
async def test_list_approvals_filters_by_statuses_exact_match(db_session: AsyncSession) -> None:
    run = _build_run("Approvals Statuses Filter Run")
    approvals = {
        status: ApprovalRequestModel(
            id=uuid4(),
            run_id=run.id,
            step_run_id=None,
            step_id=f"step-{status.value.lower()}",
            title=f"{status.value.title()} Approval",
            message=status.value,
            status=status,
            requested_at=datetime.now(UTC),
            timeout_seconds=300,
            meta_json={},
        )
        for status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED, ApprovalStatus.REJECTED)
    }
    db_session.add(run)
    db_session.add_all(approvals.values())
    await db_session.commit()

    response = await list_approvals(
        db=db_session,
        status=None,
        pending_only=False,
        statuses=[ApprovalStatus.APPROVED, ApprovalStatus.REJECTED],
        page=1,
        per_page=50,
    )

    assert response.total == 2
    assert {item.id for item in response.items} == {
        approvals[ApprovalStatus.APPROVED].id,
        approvals[ApprovalStatus.REJECTED].id,
    }
