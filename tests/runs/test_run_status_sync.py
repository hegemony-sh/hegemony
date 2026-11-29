# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for run status reconciliation with Temporal."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import ApprovalRequest, Run as RunModel, StepRun
from apps.api.services.run_status_sync import sync_run_status_from_temporal
from packages.core.enums import ApprovalStatus, RunStatus, StepStatus


@pytest.mark.asyncio
async def test_sync_uses_run_workflow_id_not_run_id(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run reconciliation must query Temporal using run.workflow_id.

    Regression: using run.id causes false "workflow not found" failures when
    workflow IDs differ from run UUIDs (legacy/imported runs).
    """

    run = RunModel(
        id=uuid4(),
        name="Legacy Imported Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Legacy",
        workflow_id="wf-legacy-custom-id",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    class _Status:
        name = "RUNNING"

    class _Description:
        status = _Status()

    class _Handle:
        async def describe(self) -> _Description:
            return _Description()

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            if workflow_id != "wf-legacy-custom-id":
                raise RuntimeError("workflow not found")
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)

    assert synced.status == RunStatus.PENDING
    assert synced.error_message is None


@pytest.mark.asyncio
async def test_sync_includes_paused_runs(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = RunModel(
        id=uuid4(),
        name="Paused Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Paused",
        workflow_id="wf-paused",
        status=RunStatus.PAUSED,
        is_paused=True,
        paused_at=datetime.now(UTC),
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    class _Status:
        name = "TERMINATED"

    class _Description:
        status = _Status()

    class _Handle:
        async def describe(self) -> _Description:
            return _Description()

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            assert workflow_id == "wf-paused"
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)

    assert synced.status == RunStatus.CANCELLED
    assert synced.finished_at is not None
    assert synced.is_paused is False
    assert synced.paused_at is None


@pytest.mark.asyncio
async def test_sync_marks_sql_no_rows_temporal_lookup_as_failed(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = RunModel(
        id=uuid4(),
        name="Missing Temporal Workflow",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Missing",
        workflow_id="wf-missing",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    class _Handle:
        async def describe(self) -> None:
            raise RuntimeError("sql: no rows in result set")

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            assert workflow_id == "wf-missing"
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)

    assert synced.status == RunStatus.FAILED
    assert synced.error_message == "Workflow not found in Temporal"
    assert synced.finished_at is not None


@pytest.mark.asyncio
async def test_sync_marks_completed_result_fetch_failure_as_failed(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = RunModel(
        id=uuid4(),
        name="Completed Workflow Missing Result",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Completed",
        workflow_id="wf-completed",
        status=RunStatus.RUNNING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    class _Status:
        name = "COMPLETED"

    class _Description:
        status = _Status()

    class _Handle:
        async def describe(self) -> _Description:
            return _Description()

        async def result(self) -> dict:
            raise RuntimeError("result payload unavailable")

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            assert workflow_id == "wf-completed"
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)

    assert synced.status == RunStatus.FAILED
    assert synced.error_message is not None
    assert "Could not read completed workflow result" in synced.error_message
    assert synced.finished_at is not None


@pytest.mark.asyncio
async def test_sync_reraises_transient_temporal_errors(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = RunModel(
        id=uuid4(),
        name="Transient Temporal Failure",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Transient",
        workflow_id="wf-transient",
        status=RunStatus.PENDING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    class _Handle:
        async def describe(self) -> None:
            raise RuntimeError("Temporal unavailable")

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            assert workflow_id == "wf-transient"
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    with pytest.raises(RuntimeError, match="Temporal unavailable"):
        await sync_run_status_from_temporal(run, db_session)

    assert run.status == RunStatus.PENDING


def _make_run(name: str, workflow_id: str, status: RunStatus = RunStatus.RUNNING) -> RunModel:
    return RunModel(
        id=uuid4(),
        name=name,
        flow_id=None,
        flow_version=1,
        flow_name=f"Flow {name}",
        workflow_id=workflow_id,
        status=status,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )


def _make_client_class(temporal_status: str) -> type:
    class _Status:
        name = temporal_status

    class _Description:
        status = _Status()

    class _Handle:
        async def describe(self) -> _Description:
            return _Description()

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            return _Handle()

    return _Client


async def _add_step_run(
    db_session: AsyncSession,
    run: RunModel,
    *,
    step_id: str,
    sequence: int,
    status: StepStatus,
) -> StepRun:
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        name=step_id,
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="test.handler",
        sequence=sequence,
        status=status,
    )
    db_session.add(step_run)
    await db_session.commit()
    return step_run


async def _add_approval(
    db_session: AsyncSession,
    run: RunModel,
    *,
    step_id: str,
    status: ApprovalStatus,
    decided_by: str | None = None,
) -> ApprovalRequest:
    approval = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        title=f"Approve {step_id}?",
        status=status,
        decided_by=decided_by,
        org_id=run.org_id,
    )
    db_session.add(approval)
    await db_session.commit()
    return approval


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("temporal_status", "expected_run_status", "expected_comment"),
    [
        ("TERMINATED", RunStatus.CANCELLED, "Run ended: workflow terminated in Temporal"),
        ("FAILED", RunStatus.FAILED, "Run ended: workflow failed in Temporal"),
    ],
)
async def test_sync_cancels_dangling_pending_approvals_on_terminal_status(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    temporal_status: str,
    expected_run_status: RunStatus,
    expected_comment: str,
) -> None:
    """PENDING approvals must be closed when the workflow ended in Temporal.

    Regression: runs force-terminated by Temporal (e.g. over history limits
    while parked at an approval gate) left their approval requests PENDING
    forever — dead gates that still looked actionable in the UI.
    """
    run = _make_run(f"Run {temporal_status}", f"wf-{temporal_status.lower()}")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    pending = await _add_approval(
        db_session, run, step_id="gate-pending", status=ApprovalStatus.PENDING
    )
    decided = await _add_approval(
        db_session,
        run,
        step_id="gate-decided",
        status=ApprovalStatus.APPROVED,
        decided_by="alice",
    )
    running_step = await _add_step_run(
        db_session, run, step_id="gate-pending", sequence=1, status=StepStatus.RUNNING
    )
    pending_step = await _add_step_run(
        db_session, run, step_id="later-step", sequence=2, status=StepStatus.PENDING
    )
    done_step = await _add_step_run(
        db_session, run, step_id="earlier-step", sequence=0, status=StepStatus.SUCCESS
    )

    client_cls = _make_client_class(temporal_status)

    async def _fake_get_temporal_client():
        return client_cls()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)
    assert synced.status == expected_run_status

    await db_session.refresh(pending)
    assert pending.status == ApprovalStatus.CANCELLED
    assert pending.decided_by == "system"
    assert pending.decided_at is not None
    assert pending.decision_comment == expected_comment

    # Already-decided approvals stay untouched.
    await db_session.refresh(decided)
    assert decided.status == ApprovalStatus.APPROVED
    assert decided.decided_by == "alice"
    assert decided.decision_comment is None

    # In-flight step runs are closed too — a CANCELLED run must not show a
    # permanently RUNNING approval step in the run graph.
    await db_session.refresh(running_step)
    assert running_step.status == StepStatus.CANCELLED
    assert running_step.finished_at is not None
    await db_session.refresh(pending_step)
    assert pending_step.status == StepStatus.SKIPPED
    await db_session.refresh(done_step)
    assert done_step.status == StepStatus.SUCCESS


@pytest.mark.asyncio
async def test_sync_cancels_dangling_approvals_when_workflow_not_found(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _make_run("Run Missing WF", "wf-gone")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    pending = await _add_approval(
        db_session, run, step_id="gate-pending", status=ApprovalStatus.PENDING
    )

    class _Handle:
        async def describe(self) -> None:
            raise RuntimeError("sql: no rows in result set")

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            return _Handle()

    async def _fake_get_temporal_client() -> _Client:
        return _Client()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    synced = await sync_run_status_from_temporal(run, db_session)
    assert synced.status == RunStatus.FAILED

    await db_session.refresh(pending)
    assert pending.status == ApprovalStatus.CANCELLED
    assert pending.decided_by == "system"
    assert pending.decision_comment == "Run ended: workflow not found in Temporal"


@pytest.mark.asyncio
async def test_sync_approval_cleanup_rides_transaction_with_commit_false(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The maintenance job path (commit=False) must flush, not commit."""
    run = _make_run("Run NoCommit", "wf-nocommit")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    pending = await _add_approval(
        db_session, run, step_id="gate-pending", status=ApprovalStatus.PENDING
    )

    client_cls = _make_client_class("TERMINATED")

    async def _fake_get_temporal_client():
        return client_cls()

    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client",
        _fake_get_temporal_client,
    )

    commits: list[int] = []
    real_commit = db_session.commit

    async def _spy_commit() -> None:
        commits.append(1)
        await real_commit()

    monkeypatch.setattr(db_session, "commit", _spy_commit)

    synced = await sync_run_status_from_temporal(run, db_session, commit=False)
    assert synced.status == RunStatus.CANCELLED
    # Nothing was committed — the update rides the caller's transaction.
    assert commits == []

    await db_session.refresh(pending)
    assert pending.status == ApprovalStatus.CANCELLED
    assert pending.decided_by == "system"
