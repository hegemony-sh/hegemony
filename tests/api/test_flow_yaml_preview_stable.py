# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The YAML tab's comparison when the committed version was imported, not saved.

A save validates the definition and stores every field's default (and canvas
positions as decimals); an import from a bundle or Git stores the file as
written. Both previews must come out in the same shape, or a flow saved
unchanged shows hundreds of changed lines.
"""

import copy
import difflib
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition
from apps.api.routers.flows import commit_flow, get_flow_yaml_preview, update_flow
from apps.api.schemas import FlowCommitRequest, FlowDefinitionCreate

# As an import stores it: whole-number positions, and only the fields the file
# names. A save adds execution settings, per-node nulls and policy defaults.
IMPORTED_DEFINITION: dict[str, Any] = {
    "schema_version": 2,
    "graph": {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start", "position_x": 0, "position_y": 0},
            {
                "id": "check",
                "type": "step",
                "name": "Check BGP",
                "handler": "probe.connectivity",
                "params": {},
                "policy": {
                    "evidence_required": False,
                    "on_failure": "CONTINUE",
                    "retries": 0,
                    "timeout_sec": 60,
                },
                "tags": {"phase": "VERIFY"},
                "position_x": 3825,
                "position_y": 630,
            },
            {
                "id": "done",
                "type": "terminal",
                "name": "Done",
                "terminal_status": "success",
                "position_x": 4200,
                "position_y": 630,
            },
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "check"},
            {"source": "check", "source_outcome": "success", "target": "done"},
        ],
        "annotations": [
            {
                "id": "note",
                "kind": "text",
                "color": "green",
                "text": "## **PREPARATION**",
                "position_x": 150,
                "position_y": -285,
                "width": 960,
                "height": 520,
            }
        ],
    },
}


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["admin"])


def _save_request(definition: dict) -> FlowDefinitionCreate:
    """What the editor sends to save *definition*."""
    body = {key: value for key, value in definition.items() if key != "schema_version"}
    return FlowDefinitionCreate.model_validate({"name": "Imported flow", **body})


async def _imported_and_committed(db: AsyncSession) -> tuple[FlowDefinition, int]:
    flow = FlowDefinition(
        name="Imported flow",
        definition_json=copy.deepcopy(IMPORTED_DEFINITION),
        version=1,
    )
    db.add(flow)
    await db.commit()
    committed = await commit_flow(
        flow_id=flow.id,
        principal=_principal(),
        request=FlowCommitRequest(message="imported"),
        db=db,
    )
    return flow, committed.version


async def _changed_lines(db: AsyncSession, flow: FlowDefinition, version: int) -> list[str]:
    draft = (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db)).body.decode()
    committed = (await get_flow_yaml_preview(flow_id=flow.id, version=version, db=db)).body
    diff = difflib.unified_diff(
        committed.decode().splitlines(), draft.splitlines(), lineterm="", n=0
    )
    return [line for line in diff if line[:1] in "+-" and not line.startswith(("+++", "---"))]


@pytest.mark.asyncio
async def test_an_imported_version_saved_unchanged_shows_no_changes(
    db_session: AsyncSession,
) -> None:
    flow, version = await _imported_and_committed(db_session)

    # The stored definitions really do differ: the save fills in defaults.
    updated = await update_flow(
        flow.id, _save_request(IMPORTED_DEFINITION), _principal(), db_session
    )
    assert updated.definition_json != IMPORTED_DEFINITION

    assert await _changed_lines(db_session, flow, version) == []


@pytest.mark.asyncio
async def test_resizing_a_note_shows_only_that_note(db_session: AsyncSession) -> None:
    flow, version = await _imported_and_committed(db_session)
    resized = copy.deepcopy(IMPORTED_DEFINITION)
    note = resized["graph"]["annotations"][0]
    note["height"] = 640
    note["position_y"] = -405

    await update_flow(flow.id, _save_request(resized), _principal(), db_session)

    changed = await _changed_lines(db_session, flow, version)
    assert sorted(line[0] + line[1:].strip() for line in changed) == sorted(
        [
            "-height: 520",
            "+height: 640",
            "-position_y: -285",
            "+position_y: -405",
        ]
    )


@pytest.mark.asyncio
async def test_a_definition_a_save_would_reject_is_shown_as_stored(
    db_session: AsyncSession,
) -> None:
    # No start node: not a definition a save accepts, so it is not normalized.
    broken = {"schema_version": 2, "graph": {"nodes": [], "edges": []}, "custom": 1}
    flow = FlowDefinition(name="Legacy flow", definition_json=broken, version=1)
    db_session.add(flow)
    await db_session.commit()

    preview = (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db_session)).body

    assert "custom: 1" in preview.decode()
