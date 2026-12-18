# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the pause node (control.pause): internal run-status sync,
resume endpoint interaction, and flow graph validation."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run
from apps.api.routers.flows.lifecycle import validate_flow
from apps.api.routers.internal import update_run_internal
from apps.api.routers.runs import resume_run
from packages.core.enums import RunStatus
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# ============================================================
# Helpers
# ============================================================


def _make_run(db: AsyncSession, status: RunStatus = RunStatus.RUNNING) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"flow-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="test-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=status,
    )
    db.add(run)
    return run


def _pause_graph(pause_overrides: dict | None = None) -> dict:
    pause = {
        "id": "pause-1",
        "type": "pause",
        "name": "Pause",
        "handler": "control.pause",
        "config": {"message": "Resume when ready"},
    }
    if pause_overrides:
        pause.update(pause_overrides)
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            pause,
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            {
                "id": "end-fail",
                "type": "terminal",
                "name": "End Fail",
                "terminal_status": "failure",
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "pause-1"},
            {"id": "e2", "source": "pause-1", "source_outcome": "success", "target": "end"},
            {"id": "e3", "source": "pause-1", "source_outcome": "failure", "target": "end-fail"},
        ],
        "start_node_id": "start",
    }


def _make_flow(db: AsyncSession, graph: dict) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name="pause-flow",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db.add(flow)
    return flow


# ============================================================
# Internal run-status sync (is_paused/paused_at bookkeeping)
# ============================================================


@pytest.mark.asyncio
async def test_internal_patch_to_paused_sets_pause_bookkeeping(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    await update_run_internal(run.id, {"status": "PAUSED"}, db_session)
    await db_session.refresh(run)

    assert run.status == RunStatus.PAUSED
    assert run.is_paused is True
    assert run.paused_at is not None


@pytest.mark.asyncio
async def test_internal_patch_to_paused_restores_missing_pause_timestamp(
    db_session: AsyncSession,
):
    run = _make_run(db_session, RunStatus.PAUSED)
    run.is_paused = True
    await db_session.commit()

    await update_run_internal(run.id, {"status": "PAUSED"}, db_session)
    await db_session.refresh(run)

    assert run.is_paused is True
    assert run.paused_at is not None


@pytest.mark.asyncio
async def test_internal_patch_to_non_paused_status_clears_stale_pause_metadata(
    db_session: AsyncSession,
):
    run = _make_run(db_session)
    run.paused_at = datetime.now(UTC)
    await db_session.commit()

    await update_run_internal(run.id, {"status": "RUNNING"}, db_session)
    await db_session.refresh(run)

    assert run.is_paused is False
    assert run.paused_at is None


@pytest.mark.asyncio
async def test_internal_patch_away_from_paused_clears_pause_bookkeeping(
    db_session: AsyncSession,
):
    run = _make_run(db_session)
    await db_session.commit()

    await update_run_internal(run.id, {"status": "PAUSED"}, db_session)
    await update_run_internal(run.id, {"status": "RUNNING"}, db_session)
    await db_session.refresh(run)

    assert run.status == RunStatus.RUNNING
    assert run.is_paused is False
    assert run.paused_at is None


@pytest.mark.asyncio
async def test_internal_patch_to_failed_clears_pause_bookkeeping(db_session: AsyncSession):
    """Pause-step timeout transitions PAUSED -> FAILED and must not leave stale state."""
    run = _make_run(db_session)
    await db_session.commit()

    await update_run_internal(run.id, {"status": "PAUSED"}, db_session)
    await update_run_internal(
        run.id, {"status": "FAILED", "error_message": "Pause timed out"}, db_session
    )
    await db_session.refresh(run)

    assert run.status == RunStatus.FAILED
    assert run.is_paused is False
    assert run.paused_at is None


@pytest.mark.asyncio
async def test_resume_endpoint_works_for_workflow_origin_pause(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A run paused by a pause step (via the internal PATCH) must be resumable
    through the regular resume endpoint."""
    run = _make_run(db_session)
    await db_session.commit()

    await update_run_internal(run.id, {"status": "PAUSED"}, db_session)

    signals: list[str] = []

    class _FakeHandle:
        async def signal(self, name, *args):
            signals.append(name)

    class _FakeClient:
        def get_workflow_handle(self, workflow_id):
            return _FakeHandle()

    async def _fake_get_temporal_client():
        return _FakeClient()

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_get_temporal_client)

    result = await resume_run(run.id, principal=None, org=DEFAULT_ORG_CTX, db=db_session)

    assert result == {"status": "running", "run_id": str(run.id)}
    assert signals == ["resume"]
    await db_session.refresh(run)
    assert run.status == RunStatus.RUNNING
    assert run.is_paused is False
    assert run.paused_at is None


# ============================================================
# Flow graph validation
# ============================================================


@pytest.mark.asyncio
async def test_validate_flow_accepts_pause_node(db_session: AsyncSession):
    flow = _make_flow(db_session, _pause_graph())
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.errors == []
    assert validation.valid is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancelled", "approved", "typo"])
async def test_validate_flow_rejects_unsupported_pause_outcome(
    db_session: AsyncSession,
    outcome: str,
):
    graph = _pause_graph()
    graph["edges"].append(
        {"id": "e4", "source": "pause-1", "source_outcome": outcome, "target": "end"}
    )
    flow = _make_flow(db_session, graph)
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any(
        f"pause nodes do not support the '{outcome}' outcome" in error
        for error in validation.errors
    )


@pytest.mark.asyncio
async def test_validate_flow_rejects_trigger_limit_on_pause_node(db_session: AsyncSession):
    flow = _make_flow(db_session, _pause_graph({"trigger_limit": 2}))
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any(
        "trigger_limit is not supported" in error and "pause-1" in error
        for error in validation.errors
    )


@pytest.mark.asyncio
async def test_validate_flow_rejects_pause_node_without_handler(db_session: AsyncSession):
    flow = _make_flow(db_session, _pause_graph({"handler": None}))
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any("Invalid handler format" in error for error in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_transport_on_pause_node(db_session: AsyncSession):
    """A transport override only applies where a handler opens device connections."""
    flow = _make_flow(db_session, _pause_graph({"transport": "asyncssh"}))
    await db_session.commit()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid is False
    assert any(
        "transport is only supported on step nodes" in error and "pause-1" in error
        for error in validation.errors
    )
