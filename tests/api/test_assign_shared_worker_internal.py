# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the shared-worker assignment internal endpoint."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run, WorkerHeartbeat
from apps.api.routers.internal import (
    AssignSharedWorkerPayload,
    AssignSharedWorkerResponse,
    WorkerHeartbeatPayload,
    assign_shared_worker_internal,
    worker_heartbeat_internal,
)
from packages.core.enums import RunStatus


def _make_run(db: AsyncSession) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name="aff-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="aff-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


def _make_worker(
    db: AsyncSession,
    *,
    worker_id: str,
    capabilities: list[str],
    assigned_runs: int = 0,
    age_seconds: int = 0,
) -> WorkerHeartbeat:
    hb = WorkerHeartbeat(
        worker_id=worker_id,
        host_task_queue=f"hegemony-host-{worker_id}",
        capabilities_json=capabilities,
        assigned_runs=assigned_runs,
        last_seen_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )
    db.add(hb)
    return hb


@pytest.mark.asyncio
async def test_assigns_least_loaded_worker(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-busy", capabilities=["containers"], assigned_runs=5)
    _make_worker(db_session, worker_id="w-free", capabilities=["containers"], assigned_runs=0)
    await db_session.commit()

    resp = await assign_shared_worker_internal(
        run.id,
        AssignSharedWorkerPayload(required_capability="containers"),
        db=db_session,
    )
    assert isinstance(resp, AssignSharedWorkerResponse)
    assert resp.shared_worker_id == "w-free"
    assert resp.shared_task_queue == "hegemony-host-w-free"


@pytest.mark.asyncio
async def test_auto_assignment_skips_workers_without_required_capability(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-net", capabilities=["network"], assigned_runs=0)
    _make_worker(db_session, worker_id="w-container", capabilities=["containers"], assigned_runs=5)
    await db_session.commit()

    resp = await assign_shared_worker_internal(
        run.id,
        AssignSharedWorkerPayload(required_capability="containers"),
        db=db_session,
    )

    assert resp.shared_worker_id == "w-container"
    assert resp.shared_task_queue == "hegemony-host-w-container"


@pytest.mark.asyncio
async def test_assignment_is_idempotent(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-1", capabilities=["containers"])
    await db_session.commit()

    first = await assign_shared_worker_internal(
        run.id, AssignSharedWorkerPayload(required_capability="containers"), db=db_session
    )
    second = await assign_shared_worker_internal(
        run.id, AssignSharedWorkerPayload(required_capability="containers"), db=db_session
    )
    assert first.shared_worker_id == second.shared_worker_id
    assert first.shared_task_queue == second.shared_task_queue

    worker = await db_session.get(WorkerHeartbeat, "w-1")
    assert worker is not None
    # assigned_runs only incremented once despite two calls.
    assert worker.assigned_runs == 1


@pytest.mark.asyncio
async def test_explicit_worker_is_honored(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-a", capabilities=["containers"])
    _make_worker(db_session, worker_id="w-b", capabilities=["containers"])
    await db_session.commit()

    resp = await assign_shared_worker_internal(
        run.id,
        AssignSharedWorkerPayload(requested_worker="w-b", required_capability="containers"),
        db=db_session,
    )
    assert resp.shared_worker_id == "w-b"


@pytest.mark.asyncio
async def test_explicit_worker_without_required_capability_returns_409(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-net", capabilities=["network"])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await assign_shared_worker_internal(
            run.id,
            AssignSharedWorkerPayload(requested_worker="w-net", required_capability="containers"),
            db=db_session,
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_no_eligible_worker_returns_409(db_session: AsyncSession):
    run = _make_run(db_session)
    # Only worker lacks the required capability.
    _make_worker(db_session, worker_id="w-net", capabilities=["network"])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await assign_shared_worker_internal(
            run.id,
            AssignSharedWorkerPayload(required_capability="containers"),
            db=db_session,
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_a_heartbeat_without_the_capability_withdraws_it(db_session: AsyncSession):
    """A worker whose sandbox is not attested sends no capabilities, and loses them.

    The heartbeat replaces the stored list rather than merging into it, so
    the ``containers`` a previous process under the same worker id left in
    the row stops attracting runs as soon as the first heartbeat of one that
    started degraded lands. The worker stays online; it just matches nothing
    that needs containers, and the 409 says which capability was missing.
    """
    run = _make_run(db_session)
    _make_worker(db_session, worker_id="w-1", capabilities=["containers"])
    await db_session.commit()

    await worker_heartbeat_internal(
        WorkerHeartbeatPayload(
            worker_id="w-1", host_task_queue="hegemony-host-w-1", capabilities=[]
        ),
        db=db_session,
    )

    with pytest.raises(HTTPException) as automatic:
        await assign_shared_worker_internal(
            run.id, AssignSharedWorkerPayload(required_capability="containers"), db=db_session
        )
    assert automatic.value.status_code == 409
    assert automatic.value.detail == (
        "No eligible (non-stale) worker advertising capability 'containers' is available "
        "for shared assignment"
    )

    with pytest.raises(HTTPException) as explicit:
        await assign_shared_worker_internal(
            run.id,
            AssignSharedWorkerPayload(requested_worker="w-1", required_capability="containers"),
            db=db_session,
        )
    assert explicit.value.status_code == 409
    assert explicit.value.detail == "Requested worker 'w-1' lacks required capability 'containers'"


@pytest.mark.asyncio
async def test_explicit_stale_worker_returns_409(db_session: AsyncSession):
    run = _make_run(db_session)
    _make_worker(
        db_session,
        worker_id="w-stale",
        capabilities=["containers"],
        age_seconds=3600,
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await assign_shared_worker_internal(
            run.id,
            AssignSharedWorkerPayload(requested_worker="w-stale"),
            db=db_session,
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_run_returns_404(db_session: AsyncSession):
    with pytest.raises(HTTPException) as exc_info:
        await assign_shared_worker_internal(
            uuid4(),
            AssignSharedWorkerPayload(required_capability="containers"),
            db=db_session,
        )
    assert exc_info.value.status_code == 404
