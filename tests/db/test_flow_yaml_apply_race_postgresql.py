# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Draft writes that overlap: two YAML applies, or a YAML apply and a canvas save.

``PUT /flows/{flow_id}/yaml`` compares the stored draft with the text the edit
started from (``base_yaml``) and then saves. Two editors who started from the
same draft must not both pass that comparison: the apply locks the flow's row
from the comparison to the commit, so the second waits, then finds the draft
changed and gets 409 instead of overwriting the first editor's work.

SQLite, the suite's database, has no row locks, so this runs only on
PostgreSQL, when ``HEGEMONY_TEST_DATABASE_URL`` names a migrated database
(CI's PostgreSQL job).
"""

from __future__ import annotations

import asyncio
import copy
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.auth.principal import Principal
from apps.api.draft_revision import compute_draft_revision
from apps.api.models import FlowDefinition
from apps.api.routers.flows import apply_flow_yaml, get_flow_yaml_preview, lifecycle, update_flow
from apps.api.schemas import FlowDefinitionCreate, FlowYamlApplyRequest
from apps.api.tenancy import DEFAULT_ORG_ID

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every connection these tests open, so ``pg_stat_activity`` can
#: tell their sessions from anything else.
_APPLICATION_NAME = f"hegemony-test-flow-yaml-race-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0

_DEFINITION: dict[str, Any] = {
    "graph": {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start", "position_x": 0, "position_y": 0},
            {
                "id": "check",
                "type": "step",
                "name": "Check BGP",
                "handler": "probe.connectivity",
                "params": {},
                "position_x": 300,
                "position_y": 0,
            },
            {
                "id": "done",
                "type": "terminal",
                "name": "Done",
                "terminal_status": "success",
                "position_x": 600,
                "position_y": 0,
            },
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "check"},
            {"source": "check", "source_outcome": "success", "target": "done"},
        ],
    },
}


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["admin"])


@dataclass
class _Database:
    """Sessions on the test database, and the flows a test created in it."""

    sessions: async_sessionmaker[AsyncSession]
    flows: list[UUID] = field(default_factory=list)


@pytest_asyncio.fixture
async def database() -> AsyncIterator[_Database]:
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run")
    engine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    database = _Database(async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession))
    try:
        yield database
    finally:
        async with database.sessions() as db:
            if database.flows:
                await db.execute(
                    delete(FlowDefinition).where(FlowDefinition.id.in_(database.flows))
                )
                await db.commit()
        await engine.dispose()


async def _blocked_on_lock(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :app AND wait_event_type = 'Lock'"
                ),
                {"app": _APPLICATION_NAME},
            )
            await observer.rollback()
            if waiting:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


async def _seed(database: _Database) -> tuple[FlowDefinition, str, str]:
    """A flow saved from the canvas: the flow, its YAML preview and its draft revision."""
    name = f"YAML race {uuid4().hex[:8]}"
    async with database.sessions() as db:
        flow = FlowDefinition(
            name=name, org_id=DEFAULT_ORG_ID, definition_json={"schema_version": 2}, version=1
        )
        db.add(flow)
        await db.commit()
        database.flows.append(flow.id)
        await update_flow(
            flow_id=flow.id,
            request=FlowDefinitionCreate.model_validate(
                {"name": name, **copy.deepcopy(_DEFINITION)}
            ),
            principal=_principal(),
            db=db,
        )
        await db.refresh(flow)
        base = (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db)).body.decode()
        revision = compute_draft_revision(
            name=flow.name,
            description=flow.description,
            tags=flow.tags,
            definition_json=flow.definition_json,
        )
    return flow, base, revision


async def _node_names(database: _Database, flow: FlowDefinition) -> list[str]:
    async with database.sessions() as db:
        saved = await db.get(FlowDefinition, flow.id)
        assert saved is not None
        return [node["name"] for node in saved.definition_json["graph"]["nodes"]]


def _canvas_save(name: str, node_name: str) -> FlowDefinitionCreate:
    definition = copy.deepcopy(_DEFINITION)
    definition["graph"]["nodes"][1]["name"] = node_name
    return FlowDefinitionCreate.model_validate({"name": name, **definition})


@pytest.mark.asyncio
async def test_the_second_of_two_overlapping_applies_is_refused(database, monkeypatch):
    sessions = database.sessions
    flow, base, _revision = await _seed(database)
    alice_text = base.replace("Check BGP", "Check OSPF")
    bob_text = base.replace("Check BGP", "Check IS-IS")
    assert alice_text != base and bob_text != base

    # Stop Alice's apply after it has read and compared the draft, before it
    # saves; Bob starts from the same draft meanwhile.
    alice_read = asyncio.Event()
    alice_may_save = asyncio.Event()
    real_check = lifecycle._check_yaml_edit

    async def _check(db, flow, text_, principal):
        edit = await real_check(db, flow, text_, principal)
        if text_ == alice_text:
            alice_read.set()
            await alice_may_save.wait()
        return edit

    monkeypatch.setattr(lifecycle, "_check_yaml_edit", _check)

    async with sessions() as alice_db, sessions() as bob_db:

        async def _apply(db: AsyncSession, yaml_text: str):
            return await apply_flow_yaml(
                flow_id=flow.id,
                request=FlowYamlApplyRequest(yaml=yaml_text, base_yaml=base),
                principal=_principal(),
                db=db,
            )

        alice = asyncio.create_task(_apply(alice_db, alice_text))
        await asyncio.wait_for(alice_read.wait(), _LOCK_WAIT_SECONDS)
        bob = asyncio.create_task(_apply(bob_db, bob_text))
        await _blocked_on_lock(sessions)
        alice_may_save.set()

        await asyncio.wait_for(alice, _LOCK_WAIT_SECONDS)
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(bob, _LOCK_WAIT_SECONDS)

    assert refused.value.status_code == 409
    async with sessions() as db:
        saved = await db.get(FlowDefinition, flow.id)
        assert saved is not None
        names = [node["name"] for node in saved.definition_json["graph"]["nodes"]]
    assert "Check OSPF" in names
    assert "Check IS-IS" not in names


@pytest.mark.asyncio
async def test_a_canvas_save_waiting_on_an_apply_is_refused_after_it(database, monkeypatch):
    """A canvas save that starts while an apply holds the row waits, then finds
    the draft changed under the revision it loaded and gets 409."""
    sessions = database.sessions
    flow, base, revision = await _seed(database)
    yaml_text = base.replace("Check BGP", "Check OSPF")

    applied_read = asyncio.Event()
    apply_may_save = asyncio.Event()
    real_check = lifecycle._check_yaml_edit

    async def _check(db, flow_, text_, principal):
        edit = await real_check(db, flow_, text_, principal)
        applied_read.set()
        await apply_may_save.wait()
        return edit

    monkeypatch.setattr(lifecycle, "_check_yaml_edit", _check)

    async with sessions() as yaml_db, sessions() as canvas_db:
        apply = asyncio.create_task(
            apply_flow_yaml(
                flow_id=flow.id,
                request=FlowYamlApplyRequest(yaml=yaml_text, base_yaml=base),
                principal=_principal(),
                db=yaml_db,
            )
        )
        await asyncio.wait_for(applied_read.wait(), _LOCK_WAIT_SECONDS)
        canvas = asyncio.create_task(
            update_flow(
                flow_id=flow.id,
                request=_canvas_save(flow.name, "Check IS-IS"),
                principal=_principal(),
                db=canvas_db,
                base_draft_revision=revision,
            )
        )
        await _blocked_on_lock(sessions)
        apply_may_save.set()

        await asyncio.wait_for(apply, _LOCK_WAIT_SECONDS)
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(canvas, _LOCK_WAIT_SECONDS)

    assert refused.value.status_code == 409
    names = await _node_names(database, flow)
    assert "Check OSPF" in names
    assert "Check IS-IS" not in names


@pytest.mark.asyncio
async def test_an_apply_waiting_on_a_canvas_save_is_refused_after_it(database, monkeypatch):
    """The other order: an apply that starts while a canvas save holds the row
    waits, then finds the draft changed under its base text and gets 409."""
    sessions = database.sessions
    flow, base, revision = await _seed(database)
    yaml_text = base.replace("Check BGP", "Check OSPF")

    canvas_read = asyncio.Event()
    canvas_may_save = asyncio.Event()
    real_definition = lifecycle._draft_definition_for_update

    def _definition(flow_, request, principal):
        definition = real_definition(flow_, request, principal)
        canvas_read.set()
        return definition

    monkeypatch.setattr(lifecycle, "_draft_definition_for_update", _definition)
    real_store = lifecycle._store_draft

    async def _store(db, flow_, request, definition_json, principal, **kwargs):
        if request.graph.nodes[1].name == "Check IS-IS":
            await canvas_may_save.wait()
        return await real_store(db, flow_, request, definition_json, principal, **kwargs)

    monkeypatch.setattr(lifecycle, "_store_draft", _store)

    async with sessions() as yaml_db, sessions() as canvas_db:
        canvas = asyncio.create_task(
            update_flow(
                flow_id=flow.id,
                request=_canvas_save(flow.name, "Check IS-IS"),
                principal=_principal(),
                db=canvas_db,
                base_draft_revision=revision,
            )
        )
        await asyncio.wait_for(canvas_read.wait(), _LOCK_WAIT_SECONDS)
        apply = asyncio.create_task(
            apply_flow_yaml(
                flow_id=flow.id,
                request=FlowYamlApplyRequest(yaml=yaml_text, base_yaml=base),
                principal=_principal(),
                db=yaml_db,
            )
        )
        await _blocked_on_lock(sessions)
        canvas_may_save.set()

        await asyncio.wait_for(canvas, _LOCK_WAIT_SECONDS)
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(apply, _LOCK_WAIT_SECONDS)

    assert refused.value.status_code == 409
    names = await _node_names(database, flow)
    assert "Check IS-IS" in names
    assert "Check OSPF" not in names


@pytest.mark.asyncio
async def test_a_save_returns_the_draft_it_wrote_even_if_another_save_follows_at_once(
    database, monkeypatch
):
    """The response, and the draft_revision the editor bases its next save on,
    describe this save's draft, even when another session saves right after
    the commit releases the row."""
    sessions = database.sessions
    flow, _base, _revision = await _seed(database)
    request = _canvas_save(flow.name, "Check IS-IS")

    async with sessions() as canvas_db:
        real_commit = canvas_db.commit

        async def _commit_then_another_save() -> None:
            await real_commit()
            async with sessions() as other_db:
                await other_db.execute(
                    update(FlowDefinition)
                    .where(FlowDefinition.id == flow.id)
                    .values(name="Changed elsewhere")
                )
                await other_db.commit()

        monkeypatch.setattr(canvas_db, "commit", _commit_then_another_save)
        response = await update_flow(
            flow_id=flow.id, request=request, principal=_principal(), db=canvas_db
        )

    assert response.name == flow.name
    assert response.definition_json["graph"]["nodes"][1]["name"] == "Check IS-IS"
    async with sessions() as db:
        saved = await db.get(FlowDefinition, flow.id)
        assert saved is not None
        assert saved.name == "Changed elsewhere"
        # Our save's revision differs from the stored one, so the editor's
        # next save gets 409 instead of replacing the other session's change.
        assert response.draft_revision != compute_draft_revision(
            name=saved.name,
            description=saved.description,
            tags=saved.tags,
            definition_json=saved.definition_json,
        )
