# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The tags a step run records.

Tags never steer execution (docs/glossary.md) -- ordering, scheduling and
handler selection never consult them. The worker sends the node's map and the
step run keeps that copy, once it passes the tag contract. ``phase`` and
``kind`` are two keys in it like any other: no enumeration, no column of
their own. The endpoint reads ``payload['tags']`` and nothing else -- a
``phase``, ``kind`` or ``labels`` key at the top level of the payload is not
a tag and is not read.

Run events and artifacts record the step's ``phase`` tag as free text too:
the worker sends the tag's value, blank means none, and a value longer than a
tag value may be is refused rather than truncated.
"""

from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition, Run, RunArtifact, RunEvent, StepRun
from apps.api.routers.internal import (
    create_run_artifact_internal,
    create_run_event_internal,
    create_step_run_internal,
)
from apps.api.schemas import StepRun as StepRunResponse
from packages.core.enums import ArtifactKind, RunStatus
from packages.core.step_tags import MAX_STEP_TAGS, MAX_TAG_VALUE_LENGTH


def _make_run(db: AsyncSession) -> Run:
    flow = FlowDefinition(
        id=uuid4(),
        name="tags-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db.add(flow)
    run = Run(
        id=uuid4(),
        name="tags-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    return run


async def _fetch(db: AsyncSession, step_run_id: str) -> StepRun:
    result = await db.execute(select(StepRun).where(StepRun.id == UUID(step_run_id)))
    return result.scalar_one()


@pytest.mark.asyncio
async def test_tags_are_snapshotted(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {
            "step_id": "step-1",
            "name": "Tagged",
            "handler": "general.noop",
            "tags": {"phase": "VERIFY", "kind": "CHECK", "env": "prod"},
        },
        db=db_session,
    )

    step_run = await _fetch(db_session, created["id"])
    assert step_run.tags_json == {"phase": "VERIFY", "kind": "CHECK", "env": "prod"}


@pytest.mark.asyncio
async def test_phase_is_free_text(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {
            "step_id": "step-1",
            "name": "Tagged",
            "handler": "general.noop",
            "tags": {"phase": "rollout", "kind": "reboot"},
        },
        db=db_session,
    )

    step_run = await _fetch(db_session, created["id"])
    assert step_run.tags_json == {"phase": "rollout", "kind": "reboot"}


@pytest.mark.asyncio
async def test_top_level_phase_kind_and_labels_are_not_read(db_session: AsyncSession):
    """Only ``tags`` is a tag map; the retired top-level keys are not consulted."""
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {
            "step_id": "step-1",
            "name": "Retired shape",
            "handler": "general.noop",
            "phase": "VERIFY",
            "kind": "CHECK",
            "labels": {"env": "prod"},
        },
        db=db_session,
    )

    assert (await _fetch(db_session, created["id"])).tags_json == {}


@pytest.mark.asyncio
async def test_a_retired_key_does_not_compete_with_the_tags_map(db_session: AsyncSession):
    """A top-level ``phase`` is not a second source for the tag; it is simply not read."""
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {
            "step_id": "step-1",
            "name": "Mixed",
            "handler": "general.noop",
            "tags": {"phase": "VERIFY"},
            "phase": "PREPARE",
        },
        db=db_session,
    )

    assert (await _fetch(db_session, created["id"])).tags_json == {"phase": "VERIFY"}


@pytest.mark.asyncio
async def test_a_step_run_without_tags_stores_an_empty_map(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {"step_id": "step-1", "name": "Untagged", "handler": "general.noop"},
        db=db_session,
    )

    assert (await _fetch(db_session, created["id"])).tags_json == {}


@pytest.mark.asyncio
async def test_a_malformed_tag_map_is_rejected(db_session: AsyncSession):
    """The flow schema already validated these, so a bad map here is a bug."""
    run = _make_run(db_session)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_step_run_internal(
            run.id,
            {
                "step_id": "step-1",
                "name": "Bad tags",
                "handler": "general.noop",
                "tags": {"my key": "x"},
            },
            db=db_session,
        )

    assert exc_info.value.status_code == 400
    assert "Invalid tags" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_the_run_records_up_to_the_authors_limit(db_session: AsyncSession):
    """Nothing folds any more, so the run's ceiling is the author's ceiling."""
    run = _make_run(db_session)
    await db_session.commit()
    tags = {f"key{i}": f"value{i}" for i in range(MAX_STEP_TAGS)}

    created = await create_step_run_internal(
        run.id,
        {"step_id": "step-1", "name": "Full", "handler": "general.noop", "tags": tags},
        db=db_session,
    )

    recorded = (await _fetch(db_session, created["id"])).tags_json
    assert len(recorded) == MAX_STEP_TAGS
    assert recorded == tags


@pytest.mark.asyncio
async def test_one_tag_over_the_authors_limit_is_rejected(db_session: AsyncSession):
    """The worker sends what the definition carried, and the definition passed
    the author's limit when it was saved -- an excess has no legal origin."""
    run = _make_run(db_session)
    await db_session.commit()
    tags = {f"key{i}": f"value{i}" for i in range(MAX_STEP_TAGS + 1)}

    with pytest.raises(HTTPException) as exc_info:
        await create_step_run_internal(
            run.id,
            {"step_id": "step-1", "name": "Too many", "handler": "general.noop", "tags": tags},
            db=db_session,
        )

    assert exc_info.value.status_code == 400
    assert "Invalid tags" in str(exc_info.value.detail)
    assert f"at most {MAX_STEP_TAGS} tags" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_a_non_map_is_rejected(db_session: AsyncSession):
    run = _make_run(db_session)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await create_step_run_internal(
            run.id,
            {
                "step_id": "step-1",
                "name": "Bad tags",
                "handler": "general.noop",
                "tags": ["env=prod"],
            },
            db=db_session,
        )

    assert exc_info.value.status_code == 400
    assert "Invalid tags" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_run_detail_answers_with_the_snapshotted_tags(db_session: AsyncSession):
    """The response schema must read the column, not a same-named attribute.

    Run detail builds each step with ``StepRun.model_validate(step_run)``, and
    the ORM calls the column ``tags_json``. A response field that finds no
    match does not fail -- it answers with its default, so every tag would
    vanish from run detail while the row still held them.
    """
    run = _make_run(db_session)
    await db_session.commit()

    created = await create_step_run_internal(
        run.id,
        {
            "step_id": "step-1",
            "name": "Tagged",
            "handler": "general.noop",
            "tags": {"env": "prod", "risk": "high"},
        },
        db=db_session,
    )

    response = StepRunResponse.model_validate(await _fetch(db_session, created["id"]))

    assert response.tags == {"env": "prod", "risk": "high"}
    dumped = response.model_dump()
    assert "phase" not in dumped
    assert "kind" not in dumped


# ============================================================
# Events and artifacts: the phase they record is the step's phase tag
# ============================================================


async def _record_event(db: AsyncSession, run: Run, phase: object) -> str | None:
    """Post a run event carrying ``phase`` and return the phase the row keeps."""
    created = await create_run_event_internal(
        run.id,
        {"kind": "log", "message": "rolling out", "step_id": "step-1", "phase": phase},
        db=db,
    )
    result = await db.execute(select(RunEvent).where(RunEvent.id == UUID(created["event_id"])))
    return result.scalar_one().phase


async def _record_artifact(db: AsyncSession, run: Run, phase: object) -> str | None:
    """Post a JSON artifact carrying ``phase`` and return the phase the row keeps."""
    created = await create_run_artifact_internal(
        run.id,
        {
            "kind": ArtifactKind.FACTS_JSON.value,
            "name": "facts",
            "content_json": {"version": "17.9"},
            "phase": phase,
        },
        db=db,
    )
    result = await db.execute(
        select(RunArtifact).where(RunArtifact.id == UUID(created["artifact_id"]))
    )
    row = result.scalar_one()
    assert row.content_json == {"version": "17.9"}
    return row.phase


_RECORDERS = [
    pytest.param(_record_event, id="event"),
    pytest.param(_record_artifact, id="artifact"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("record", _RECORDERS)
async def test_a_free_text_phase_is_recorded_as_sent(db_session: AsyncSession, record):
    """``phase`` is whatever the step's tag says; no enumeration stands in the way."""
    run = _make_run(db_session)
    await db_session.commit()

    assert await record(db_session, run, "rollout") == "rollout"


@pytest.mark.asyncio
@pytest.mark.parametrize("record", _RECORDERS)
async def test_a_phase_at_the_tag_value_limit_is_recorded_whole(db_session: AsyncSession, record):
    run = _make_run(db_session)
    await db_session.commit()
    phase = "p" * MAX_TAG_VALUE_LENGTH

    assert await record(db_session, run, phase) == phase


@pytest.mark.asyncio
@pytest.mark.parametrize("record", _RECORDERS)
@pytest.mark.parametrize("blank", [None, "", "   "], ids=["absent", "empty", "whitespace"])
async def test_a_blank_phase_is_recorded_as_none(db_session: AsyncSession, record, blank):
    """A step without a ``phase`` tag sends nothing, and nothing is what is kept."""
    run = _make_run(db_session)
    await db_session.commit()

    assert await record(db_session, run, blank) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("record", _RECORDERS)
async def test_a_phase_over_the_tag_value_limit_is_refused(db_session: AsyncSession, record):
    """Longer than a tag value may be: refused, never silently truncated."""
    run = _make_run(db_session)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await record(db_session, run, "p" * (MAX_TAG_VALUE_LENGTH + 1))

    assert exc_info.value.status_code == 400
    assert "Invalid phase" in str(exc_info.value.detail)
    assert f"longer than {MAX_TAG_VALUE_LENGTH} characters" in str(exc_info.value.detail)
