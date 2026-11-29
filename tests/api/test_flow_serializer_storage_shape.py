# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A flow exports the same YAML whether it was imported or saved unchanged.

An import (bundle, Git pull, YAML import) stores the file as written. A save
from the editor stores every field of the schema, unset ones as null, and
canvas positions as decimals. Both mean the same, and must serialize the same:
otherwise the first save of an imported flow is a Git commit full of nulls, its
audit entry shows them as changes, and the next Git pull reads the repository
file as a change and writes the short shape back.
"""

import copy
from typing import Any

import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition
from apps.api.routers.flows import update_flow
from apps.api.schemas import FlowDefinitionCreate
from apps.api.services.flow_serializer import (
    FLOW_DEFAULTS,
    definition_to_yaml,
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)

# As an import stores it: only what the file names, whole-number positions.
# Every kind of field a save fills in is here: step policy, branch cases, edge
# waypoints, canvas notes, graph limits, run limits, flow execution settings.
IMPORTED: dict[str, Any] = {
    "schema_version": 2,
    "run_limits": {"max_concurrent_runs": 1},
    "graph": {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start", "position_x": 0, "position_y": 0},
            {
                "id": "check",
                "type": "step",
                "name": "Check",
                "handler": "probe.connectivity",
                "policy": {"evidence_required": False, "on_failure": "CONTINUE", "timeout_sec": 60},
                "tags": {"phase": "VERIFY"},
                "position_x": 300,
                "position_y": 30,
            },
            {
                "id": "br",
                "type": "branch",
                "name": "Branch",
                "branch_mode": "rules",
                "cases": [{"id": "c1", "label": "slow", "when": "1 < 2"}],
                "position_x": 600,
                "position_y": -90,
            },
            {
                "id": "done",
                "type": "terminal",
                "name": "Done",
                "terminal_status": "success",
                "position_x": 900,
                "position_y": 30,
            },
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "check"},
            {
                "source": "check",
                "source_outcome": "success",
                "target": "br",
                "waypoints": [{"x": 450, "y": -30}],
            },
            {"source": "br", "source_outcome": "case:c1", "target": "done"},
            {"source": "br", "source_outcome": "default", "target": "done"},
        ],
        "annotations": [
            {
                "id": "note",
                "kind": "text",
                "color": "green",
                "text": "## Preparation",
                "position_x": 150,
                "position_y": -285,
                "width": 960,
                "height": 520,
            }
        ],
    },
}


def _ordered(graph: dict[str, Any]) -> dict[str, Any]:
    """*graph* with nodes, edges and notes in a fixed order."""
    return {
        **graph,
        "nodes": sorted(graph["nodes"], key=lambda node: node["id"]),
        "edges": sorted(graph["edges"], key=lambda edge: (edge["source"], edge["source_outcome"])),
        "annotations": sorted(graph.get("annotations", []), key=lambda note: note["id"]),
    }


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["admin"])


async def _imported_then_saved_unchanged(
    db: AsyncSession, imported: dict[str, Any]
) -> dict[str, Any]:
    """Store *imported* as an import would, save it back unchanged, return what the save stored."""
    flow = FlowDefinition(name="Imported", definition_json=copy.deepcopy(imported), version=1)
    db.add(flow)
    await db.commit()
    body = {key: value for key, value in imported.items() if key != "schema_version"}
    request = FlowDefinitionCreate.model_validate({"name": "Imported", **body})
    saved = await update_flow(flow.id, request, _principal(), db)
    return saved.definition_json


@pytest.mark.asyncio
async def test_a_save_stores_a_different_shape(db_session: AsyncSession) -> None:
    """The premise: without the serializer evening it out, these would export differently."""
    saved = await _imported_then_saved_unchanged(db_session, IMPORTED)

    check = next(node for node in saved["graph"]["nodes"] if node["id"] == "check")
    assert check["execution_affinity"] is None
    assert check["policy"]["required_artifacts"] == []
    assert check["position_x"] == 300.0
    assert saved["execution_affinity"] == "distributed"


@pytest.mark.asyncio
async def test_imported_and_saved_unchanged_export_the_same_yaml(
    db_session: AsyncSession,
) -> None:
    saved = await _imported_then_saved_unchanged(db_session, IMPORTED)

    assert definition_to_yaml(saved) == definition_to_yaml(IMPORTED)


@pytest.mark.asyncio
async def test_a_git_pull_of_the_unchanged_file_is_not_a_change(
    db_session: AsyncSession,
) -> None:
    saved = await _imported_then_saved_unchanged(db_session, IMPORTED)

    # A pull compares the repository file, normalized, with the export of what
    # is stored. The file was written from the import, before the save.
    file_definition = yaml.safe_load(yaml.safe_dump(serialize_flow_definition(IMPORTED)))
    assert normalize_for_comparison(file_definition) == serialize_flow_definition(saved)


@pytest.mark.asyncio
async def test_values_that_are_not_defaults_are_kept(db_session: AsyncSession) -> None:
    custom = copy.deepcopy(IMPORTED)
    custom["execution_affinity"] = "shared"
    check = custom["graph"]["nodes"][1]
    check["execution_affinity"] = "explicit"
    check["execution_worker"] = "worker-1"
    check["policy"]["retries"] = 2
    check["position_x"] = 300.5

    saved = await _imported_then_saved_unchanged(db_session, custom)
    exported = yaml.safe_load(definition_to_yaml(saved))

    assert exported["execution_affinity"] == "shared"
    assert exported["run_limits"] == {"max_concurrent_runs": 1}
    node = next(node for node in exported["graph"]["nodes"] if node["id"] == "check")
    assert node["execution_affinity"] == "explicit"
    assert node["execution_worker"] == "worker-1"
    assert node["policy"] == {
        "evidence_required": False,
        "on_failure": "CONTINUE",
        "retries": 2,
        "timeout_sec": 60,
    }
    assert node["position_x"] == 300.5


@pytest.mark.asyncio
async def test_importing_the_export_restores_what_was_saved(db_session: AsyncSession) -> None:
    """Dropping defaults loses nothing: saving the re-imported export stores the same."""
    saved = await _imported_then_saved_unchanged(db_session, IMPORTED)

    reimported = deserialize_flow_definition(
        yaml.safe_load(definition_to_yaml(saved)), flow_defaults=FLOW_DEFAULTS
    )
    reimported["schema_version"] = 2
    saved_again = await _imported_then_saved_unchanged(db_session, reimported)

    # The export sorts nodes and edges; their order carries no meaning.
    assert _ordered(saved_again["graph"]) == _ordered(saved["graph"])
    assert saved_again["execution_affinity"] == saved["execution_affinity"]
    assert saved_again.get("run_limits") == saved.get("run_limits")
