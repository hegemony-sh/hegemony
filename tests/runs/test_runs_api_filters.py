# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for run list multi-value filters and the filter-options facets."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Run as RunModel
from apps.api.routers.runs import get_run_filter_options, list_runs
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX


def _build_run(
    name: str,
    *,
    flow_name: str = "Flow A",
    status: RunStatus = RunStatus.SUCCESS,
    created_by: str | None = "tester",
    schedule_name: str | None = None,
    parent_run_id=None,
    deleted_at: datetime | None = None,
) -> RunModel:
    return RunModel(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name=flow_name,
        workflow_id=str(uuid4()),
        status=status,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by=created_by,
        schedule_name=schedule_name,
        parent_run_id=parent_run_id,
        deleted_at=deleted_at,
    )


@pytest.mark.asyncio
async def test_list_runs_statuses_exact_match(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            _build_run("Run Success", status=RunStatus.SUCCESS),
            _build_run("Run Failed", status=RunStatus.FAILED),
            _build_run("Run Running", status=RunStatus.RUNNING),
        ]
    )
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=False,
        statuses=["SUCCESS", "FAILED"],
    )

    assert runs.total == 2
    assert {item.name for item in runs.items} == {"Run Success", "Run Failed"}

    # Values are matched case-insensitively.
    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=False,
        statuses=["running"],
    )

    assert runs.total == 1
    assert runs.items[0].name == "Run Running"

    # Unrecognized tokens match nothing instead of raising.
    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=False,
        statuses=["not-a-status"],
    )

    assert runs.total == 0
    assert runs.items == []


@pytest.mark.asyncio
async def test_list_runs_flow_names_exact_match(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            _build_run("Run 1", flow_name="deploy"),
            _build_run("Run 2", flow_name="deploy-prod"),
            _build_run("Run 3", flow_name="upgrade"),
        ]
    )
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=False,
        flow_names=["deploy"],
    )

    # Exact match: "deploy" must not match "deploy-prod".
    assert runs.total == 1
    assert runs.items[0].name == "Run 1"

    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=False,
        flow_names=["deploy", "upgrade"],
    )

    assert runs.total == 2
    assert {item.name for item in runs.items} == {"Run 1", "Run 3"}


@pytest.mark.asyncio
async def test_list_runs_triggered_by_kinds(db_session: AsyncSession) -> None:
    parent = _build_run("Parent Run", created_by="tester")
    db_session.add(parent)
    await db_session.commit()

    db_session.add_all(
        [
            _build_run("Manual Run", created_by="alice"),
            _build_run("Anonymous Run", created_by=None),
            _build_run("Scheduled Run", created_by="alice", schedule_name="nightly"),
            _build_run("Webhook Run", created_by="webhook"),
            _build_run("Subflow Run", created_by="flow", parent_run_id=parent.id),
        ]
    )
    await db_session.commit()

    async def names_for(kinds: list[str]) -> set[str]:
        runs = await list_runs(
            org=DEFAULT_ORG_CTX,
            db=db_session,
            page=1,
            per_page=50,
            include_deleted=False,
            triggered_by=kinds,
        )
        return {item.name for item in runs.items}

    # The parent run itself is a manual run.
    assert await names_for(["manual"]) == {"Manual Run", "Anonymous Run", "Parent Run"}
    assert await names_for(["schedule"]) == {"Scheduled Run"}
    assert await names_for(["webhook"]) == {"Webhook Run"}
    assert await names_for(["subflow"]) == {"Subflow Run"}
    assert await names_for(["schedule", "webhook"]) == {"Scheduled Run", "Webhook Run"}


@pytest.mark.asyncio
async def test_run_filter_options_facets(db_session: AsyncSession) -> None:
    parent = _build_run("Parent Run", flow_name="Flow B", status=RunStatus.FAILED)
    db_session.add(parent)
    await db_session.commit()

    db_session.add_all(
        [
            _build_run("Scheduled Run", flow_name="Flow A", schedule_name="nightly"),
            _build_run("Subflow Run", flow_name="Flow C", parent_run_id=parent.id),
            _build_run(
                "Deleted Run",
                flow_name="Flow Deleted",
                status=RunStatus.CANCELLED,
                deleted_at=datetime.now(UTC),
            ),
        ]
    )
    await db_session.commit()

    options = await get_run_filter_options(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False, deleted_only=False
    )

    # Statuses come back in enum (lifecycle) order, without deleted-run values.
    assert options.statuses == [RunStatus.SUCCESS.value, RunStatus.FAILED.value]
    assert options.flow_names == ["Flow A", "Flow B", "Flow C"]
    assert options.triggered_by == ["manual", "schedule", "subflow"]

    deleted_options = await get_run_filter_options(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=False, deleted_only=True
    )

    assert deleted_options.statuses == [RunStatus.CANCELLED.value]
    assert deleted_options.flow_names == ["Flow Deleted"]
    assert deleted_options.triggered_by == ["manual"]

    # include_deleted means active and deleted together, as on every other list.
    all_options = await get_run_filter_options(
        org=DEFAULT_ORG_CTX, db=db_session, include_deleted=True, deleted_only=False
    )

    assert set(all_options.statuses) == {
        RunStatus.SUCCESS.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    }
    assert all_options.flow_names == ["Flow A", "Flow B", "Flow C", "Flow Deleted"]


@pytest.mark.asyncio
async def test_list_runs_with_deleted_says_which_runs_are_deleted(db_session: AsyncSession) -> None:
    """include_deleted lists active and deleted runs together, so each item carries deleted_at."""
    deleted_at = datetime.now(UTC)
    db_session.add_all([_build_run("Active Run"), _build_run("Deleted Run", deleted_at=deleted_at)])
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        include_deleted=True,
        deleted_only=False,
    )

    by_name = {item.name: item for item in runs.items}
    assert by_name["Active Run"].deleted_at is None
    assert by_name["Deleted Run"].deleted_at is not None
