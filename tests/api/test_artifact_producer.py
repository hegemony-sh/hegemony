# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An artifact's step comes from its step run, so one step cannot label evidence as another's."""

from __future__ import annotations

import io
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select

from apps.api.models import FlowDefinition, Run, RunArtifact, StepRun
from apps.api.routers.internal import (
    create_run_artifact_internal,
    upload_run_artifact_internal,
)
from packages.core import get_settings
from packages.core.enums import RunStatus


def _run(db) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name="evidence-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="evidence-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


def _step_run(db, run: Run, step_id: str, sequence: int) -> StepRun:
    step_run = StepRun(
        id=uuid4(),
        run_id=run.id,
        step_id=step_id,
        name=step_id,
        handler="evidence.collect",
        sequence=sequence,
        status="running",
    )
    db.add(step_run)
    return step_run


def _artifact(**fields) -> dict:
    return {"kind": "facts_json", "name": "facts", "content_json": {"ok": True}, **fields}


@pytest.fixture
async def two_steps(db_session):
    run = _run(db_session)
    a = _step_run(db_session, run, "step-a", 1)
    b = _step_run(db_session, run, "step-b", 2)
    await db_session.commit()
    return run, a, b


@pytest.mark.asyncio
async def test_the_step_id_comes_from_the_step_run(db_session, two_steps):
    run, a, _ = two_steps
    created = await create_run_artifact_internal(
        run.id, _artifact(step_run_id=str(a.id)), db=db_session
    )
    row = await db_session.scalar(
        select(RunArtifact).where(RunArtifact.id == UUID(created["artifact_id"]))
    )
    assert (row.step_run_id, row.step_id) == (a.id, "step-a")


@pytest.mark.asyncio
async def test_a_step_cannot_label_its_artifact_as_another_step(db_session, two_steps):
    """Step A's step run with B's step_id is refused, so B's evidence stays B's."""
    run, a, _ = two_steps
    with pytest.raises(HTTPException) as exc:
        await create_run_artifact_internal(
            run.id, _artifact(step_run_id=str(a.id), step_id="step-b"), db=db_session
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_a_step_id_without_a_step_run_is_refused(db_session, two_steps):
    run, _, _ = two_steps
    with pytest.raises(HTTPException) as exc:
        await create_run_artifact_internal(run.id, _artifact(step_id="step-b"), db=db_session)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_a_step_run_of_another_run_is_refused(db_session, two_steps):
    _, a, _ = two_steps
    other = _run(db_session)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await create_run_artifact_internal(
            other.id, _artifact(step_run_id=str(a.id)), db=db_session
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_a_run_level_artifact_has_no_step(db_session, two_steps):
    run, _, _ = two_steps
    created = await create_run_artifact_internal(run.id, _artifact(), db=db_session)
    row = await db_session.scalar(
        select(RunArtifact).where(RunArtifact.id == UUID(created["artifact_id"]))
    )
    assert (row.step_run_id, row.step_id) == (None, None)


@pytest.mark.asyncio
async def test_an_upload_cannot_label_itself_as_another_step(db_session, two_steps, monkeypatch):
    run, a, _ = two_steps
    settings = get_settings()
    monkeypatch.setattr(settings, "s3_access_key_id", "k", raising=False)
    monkeypatch.setattr(settings, "s3_secret_access_key", "s", raising=False)
    with pytest.raises(HTTPException) as exc:
        await upload_run_artifact_internal(
            run_id=run.id,
            file=UploadFile(filename="r.txt", file=io.BytesIO(b"x")),
            name="r.txt",
            kind="downloadable_file",
            step_run_id=str(a.id),
            step_id="step-b",
            phase=None,
            target_role=None,
            device_id=None,
            content_type=None,
            idempotency_key=None,
            db=db_session,
        )
    assert exc.value.status_code == 422
