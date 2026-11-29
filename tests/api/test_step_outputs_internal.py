# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for GET /internal/runs/{run_id}/step-outputs endpoint."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

import apps.api.routers.internal as internal_module
from apps.api.models import FlowDefinition, Run, RunArtifact, StepRun
from apps.api.routers.internal import (
    StepOutputsResponse,
    _truncate_metrics,
    get_step_outputs_internal,
)
from packages.core.enums import (
    ArtifactKind,
    RunStatus,
    StepStatus,
)

# ============================================================
# Helpers
# ============================================================


def _make_flow(db: AsyncSession) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name="test-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    return flow


def _make_run(db: AsyncSession, flow: FlowDefinition) -> Run:
    run = Run(
        id=uuid4(),
        name="test-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


def _make_step_run(
    db: AsyncSession,
    run: Run,
    *,
    step_id: str,
    status: StepStatus = StepStatus.SUCCESS,
    sequence: int = 1,
    result_json: dict | None = None,
    error: str | None = None,
    finished_at: datetime | None = None,
) -> StepRun:
    _terminal = {StepStatus.SUCCESS, StepStatus.FAILED, StepStatus.CANCELLED}
    sr = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        name=step_id,
        tags_json={"phase": "PREPARE", "kind": "CHECK"},
        handler="test.handler",
        sequence=sequence,
        status=status,
        result_json=result_json,
        error=error,
        finished_at=finished_at
        if finished_at is not None
        else (datetime.now(UTC) if status in _terminal else None),
    )
    db.add(sr)
    return sr


# ============================================================
# Unit: _truncate_metrics
# ============================================================


def test_truncate_metrics_under_budget():
    metrics = {"latency_ms": 42, "packets": 10}
    result, truncated = _truncate_metrics(metrics, 10_000)
    assert result == metrics
    assert truncated is False


def test_truncate_metrics_over_budget():
    big = {"key_" + str(i): "x" * 500 for i in range(30)}  # ~15 KB
    result, truncated = _truncate_metrics(big, 1_000)
    assert truncated is True
    assert len(result) < len(big)


# ============================================================
# Happy path
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_happy_path(db_session: AsyncSession):
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    _make_step_run(
        db_session,
        run,
        step_id="check_ssh",
        status=StepStatus.SUCCESS,
        result_json={"summary": "SSH ok", "metrics": {"latency_ms": 12}},
    )
    _make_step_run(
        db_session,
        run,
        step_id="apply_config",
        status=StepStatus.FAILED,
        sequence=2,
        result_json={"summary": "Timeout"},
        error="connection timed out",
    )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert isinstance(resp, StepOutputsResponse)
    assert "check_ssh" in resp.step_outputs
    assert "apply_config" in resp.step_outputs

    ssh = resp.step_outputs["check_ssh"]
    assert ssh.success is True
    assert ssh.status == "SUCCESS"
    assert ssh.summary == "SSH ok"
    assert ssh.metrics == {"latency_ms": 12}
    assert ssh.error is None

    cfg = resp.step_outputs["apply_config"]
    assert cfg.success is False
    assert cfg.status == "FAILED"
    assert cfg.error == "connection timed out"


# ============================================================
# Status filter: only SUCCESS/FAILED
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_excludes_pending_and_running(db_session: AsyncSession):
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    _make_step_run(
        db_session,
        run,
        step_id="done_step",
        status=StepStatus.SUCCESS,
        result_json={"summary": "ok"},
    )
    _make_step_run(
        db_session,
        run,
        step_id="pending_step",
        sequence=2,
        status=StepStatus.PENDING,
        finished_at=None,
    )
    _make_step_run(
        db_session,
        run,
        step_id="running_step",
        sequence=3,
        status=StepStatus.RUNNING,
        finished_at=None,
    )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert "done_step" in resp.step_outputs
    assert "pending_step" not in resp.step_outputs
    assert "running_step" not in resp.step_outputs


@pytest.mark.asyncio
async def test_step_outputs_excludes_cancelled(db_session: AsyncSession):
    """Cancelled steps should not appear in step outputs."""
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    _make_step_run(
        db_session,
        run,
        step_id="done_step",
        status=StepStatus.SUCCESS,
        result_json={"summary": "ok"},
    )
    _make_step_run(
        db_session,
        run,
        step_id="cancelled_step",
        sequence=2,
        status=StepStatus.CANCELLED,
        finished_at=None,
    )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert "done_step" in resp.step_outputs
    assert "cancelled_step" not in resp.step_outputs


# ============================================================
# Multi-execution dedup: most recent wins
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_dedup_multi_execution(db_session: AsyncSession):
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    # Two executions of the same step_id
    _make_step_run(
        db_session,
        run,
        step_id="shared_step",
        sequence=1,
        status=StepStatus.SUCCESS,
        result_json={"summary": "first"},
        finished_at=datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC),
    )
    _make_step_run(
        db_session,
        run,
        step_id="shared_step",
        sequence=2,
        status=StepStatus.SUCCESS,
        result_json={"summary": "second"},
        finished_at=datetime(2026, 1, 1, 11, 0, 0, tzinfo=UTC),
    )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert resp.step_outputs["shared_step"].summary == "second"


# ============================================================
# Evidence count
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_includes_evidence_count(db_session: AsyncSession):
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    sr = _make_step_run(
        db_session,
        run,
        step_id="evidence_step",
        status=StepStatus.SUCCESS,
        result_json={"summary": "collected"},
    )
    # Add 3 artifacts
    for i in range(3):
        db_session.add(
            RunArtifact(
                id=uuid4(),
                run_id=run.id,
                step_run_id=sr.id,
                step_id="evidence_step",
                kind=ArtifactKind.CLI_OUTPUT,
                name=f"artifact-{i}",
                content_text=f"output {i}",
            )
        )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert resp.step_outputs["evidence_step"].evidence_count == 3


# ============================================================
# Empty run
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_empty_run(db_session: AsyncSession):
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)
    assert resp.step_outputs == {}


# ============================================================
# GET /internal/runs/{run_id} — artifact ordering
# ============================================================


@pytest.mark.asyncio
async def test_run_internal_artifacts_ordered_with_created_at(db_session: AsyncSession):
    """Duplicate step_id+name artifacts (loop iterations) come back oldest ->
    newest with created_at set, so handlers can pick the latest match."""
    from apps.api.routers.internal import get_run_internal

    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    sr = _make_step_run(
        db_session,
        run,
        step_id="collect_state",
        status=StepStatus.SUCCESS,
        result_json={},
    )
    newer = datetime(2026, 7, 27, 19, 1, 30, tzinfo=UTC)
    older = datetime(2026, 7, 27, 19, 0, 0, tzinfo=UTC)
    # Insert the NEWER artifact first so raw insertion order is wrong.
    for created_at, text in ((newer, "Full/DR"), (older, "% OSPF is not enabled")):
        db_session.add(
            RunArtifact(
                id=uuid4(),
                run_id=run.id,
                step_run_id=sr.id,
                step_id="collect_state",
                kind=ArtifactKind.CLI_OUTPUT,
                name="dc1-core-01:show ip ospf neighbor",
                content_text=text,
                created_at=created_at,
            )
        )
    await db_session.commit()

    resp = await get_run_internal(run.id, db=db_session)
    assert [a.content_text for a in resp.artifacts] == ["% OSPF is not enabled", "Full/DR"]
    assert resp.artifacts[0].created_at is not None
    assert resp.artifacts[-1].created_at is not None
    assert resp.artifacts[0].created_at < resp.artifacts[-1].created_at


@pytest.mark.asyncio
async def test_run_internal_says_when_the_run_ended(db_session: AsyncSession):
    """The worker's container sweep waits a while after a run's end before it acts."""
    from apps.api.routers.internal import get_run_internal

    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    await db_session.commit()
    running = await get_run_internal(run.id, db=db_session)
    assert running.finished_at is None

    run.status = RunStatus.CANCELLED
    run.finished_at = datetime(2026, 9, 28, 22, 0, 0, tzinfo=UTC)
    await db_session.commit()
    resp = await get_run_internal(run.id, db=db_session)
    assert datetime.fromisoformat(resp.finished_at or "") == run.finished_at


# ============================================================
# Response budget
# ============================================================


@pytest.mark.asyncio
async def test_step_outputs_drops_large_outputs_to_fit_budget(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Many steps with large outputs: each step is serialised a bounded number of
    times, and the largest outputs are dropped (flagged) until the response fits."""
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    step_count = 300
    for i in range(step_count):
        _make_step_run(
            db_session,
            run,
            step_id=f"step_{i:03d}",
            sequence=i,
            result_json={"summary": "ok", "output": {"blob": "x" * (20_000 + i)}},
        )
    _make_step_run(
        db_session,
        run,
        step_id="small",
        sequence=step_count,
        result_json={"summary": "ok", "output": {"answer": 42}},
    )
    await db_session.commit()

    dumps_calls = [0]
    original_dumps = internal_module.json.dumps

    def counting_dumps(*args, **kwargs):
        dumps_calls[0] += 1
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(internal_module.json, "dumps", counting_dumps)
    resp = await get_step_outputs_internal(run.id, db=db_session)
    monkeypatch.undo()

    payload = json.dumps(resp.model_dump(mode="json"), default=str)
    assert len(payload.encode()) <= internal_module._MAX_RESPONSE_BYTES
    # Linear in the step count (metrics check + sizing + one re-size per drop).
    assert dumps_calls[0] <= 6 * (step_count + 1)
    assert resp.step_outputs["small"].output == {"answer": 42}
    assert resp.step_outputs["small"].output_truncated is False
    assert resp.step_outputs["step_299"].output == {}
    assert resp.step_outputs["step_299"].output_truncated is True


@pytest.mark.asyncio
async def test_step_outputs_drops_the_largest_output_not_the_largest_entry(
    db_session: AsyncSession,
):
    """A step that is large because of its error keeps its small output; the
    step with the large output loses it."""
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    _make_step_run(
        db_session,
        run,
        step_id="long_error",
        status=StepStatus.FAILED,
        result_json={"summary": "failed", "output": {"code": 7}},
        error="e" * 60_000,
    )
    _make_step_run(
        db_session,
        run,
        step_id="big_output",
        sequence=2,
        result_json={"summary": "ok", "output": {"blob": "x" * 50_000}},
    )
    await db_session.commit()

    resp = await get_step_outputs_internal(run.id, db=db_session)

    assert resp.step_outputs["long_error"].output == {"code": 7}
    assert resp.step_outputs["long_error"].output_truncated is False
    assert resp.step_outputs["big_output"].output == {}
    assert resp.step_outputs["big_output"].output_truncated is True


@pytest.mark.asyncio
async def test_step_outputs_refuses_when_budget_cannot_be_met(db_session: AsyncSession):
    """Fields that are never dropped (summary, error) still over budget: 413."""
    flow = _make_flow(db_session)
    run = _make_run(db_session, flow)
    for i in range(3):
        _make_step_run(
            db_session,
            run,
            step_id=f"step_{i}",
            sequence=i,
            status=StepStatus.FAILED,
            result_json={"summary": "failed"},
            error="e" * 50_000,
        )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await get_step_outputs_internal(run.id, db=db_session)
    assert exc_info.value.status_code == 413
