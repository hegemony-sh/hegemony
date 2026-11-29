# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Legacy imports and stale editors must preserve forms under the canonical key."""

from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition
from apps.api.routers.flow_versions import DraftRequest, save_draft
from apps.api.routers.flows.lifecycle import validate_flow
from apps.api.routers.variable_contexts import (
    VariableContextRequest,
    _merge_definition_override,
)
from apps.api.schemas import FlowDefinitionCreate
from apps.api.services.flow_serializer import deserialize_flow_definition, serialize_flow_definition
from apps.api.services.sync.serialization.layouts.single_yaml import parse
from packages.core.enums import PlatformSyncResourceFamily
from tests.tenancy_helpers import DEFAULT_ORG_CTX

GRAPH = {"nodes": [{"id": "start", "type": "start", "name": "Start"}], "edges": []}
FORM = {
    "nodes": [
        {
            "id": "message",
            "kind": "field",
            "data": {"field_id": "message", "field_type": "core.text", "required": True},
        }
    ],
    "edges": [],
}


@pytest.mark.parametrize("key", ["form", "interface_graph"])
def test_import_export_round_trip_preserves_form_and_execution_graph(key):
    original = {"schema_version": 2, "graph": deepcopy(GRAPH), key: deepcopy(FORM)}
    before = deepcopy(original)
    hydrated = deserialize_flow_definition(original)
    assert original == before
    assert "interface_graph" not in hydrated
    assert "form" in hydrated
    assert hydrated["graph"]["nodes"][0]["id"] == "start"
    exported = serialize_flow_definition(hydrated)
    assert "form" in exported and "interface_graph" not in exported
    assert deserialize_flow_definition(exported)["form"] == hydrated["form"]
    assert serialize_flow_definition(original) == exported


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("key", ["form", "interface_graph"])
def test_bundles_accept_both_form_keys(version, key):
    import yaml

    payloads = parse(
        yaml.safe_dump(
            {
                "schema_version": version,
                "flows": [{"name": "Example", "definition": {"graph": GRAPH, key: FORM}}],
            }
        ).encode()
    )
    definition = payloads[PlatformSyncResourceFamily.FLOW][0]["definition"]
    assert "form" in definition and "interface_graph" not in definition
    assert definition["graph"]["nodes"][0]["id"] == "start"


@pytest.mark.parametrize("key", ["form", "interface_graph"])
def test_authoring_request_normalizes_form_and_tracks_presence(key):
    request = FlowDefinitionCreate.model_validate({"name": "Example", "graph": GRAPH, key: FORM})
    assert request.form == FORM
    assert "form" in request.model_fields_set
    assert "interface_graph" not in request.model_dump()
    assert FlowDefinitionCreate.model_validate({"name": "Example", "graph": GRAPH}).form is None
    assert (
        "form"
        not in FlowDefinitionCreate.model_validate(
            {"name": "Example", "graph": GRAPH}
        ).model_fields_set
    )


@pytest.mark.parametrize("form", [None, {"nodes": [], "edges": []}, FORM])
def test_equal_aliases_collapse_without_changing_input(form):
    original = {"form": deepcopy(form), "interface_graph": deepcopy(form)}
    before = deepcopy(original)
    request = DraftRequest(definition_json=original)
    assert request.definition_json == {"form": form}
    assert original == before


@pytest.mark.parametrize("canonical", [None, {"nodes": [], "edges": []}])
def test_conflicting_aliases_are_rejected_at_every_write_boundary(canonical):
    definition = {"graph": GRAPH, "form": canonical, "interface_graph": FORM}
    for operation in (deserialize_flow_definition, serialize_flow_definition):
        with pytest.raises(ValueError, match="Conflicting.*form.*interface_graph"):
            operation(definition)
    with pytest.raises(ValidationError, match="Conflicting.*form.*interface_graph"):
        FlowDefinitionCreate.model_validate({"name": "Example", **definition})
    with pytest.raises(ValidationError, match="Conflicting.*form.*interface_graph"):
        DraftRequest(definition_json=definition)


@pytest.mark.asyncio
async def test_stale_editor_draft_save_keeps_migrated_form(db_session):
    flow = FlowDefinition(
        id=uuid4(),
        name="Existing flow",
        description="",
        definition_json={"graph": GRAPH, "form": FORM},
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await save_draft(
        flow_id=flow.id,
        request=DraftRequest(definition_json={"graph": GRAPH, "interface_graph": FORM}),
        org=DEFAULT_ORG_CTX,
        principal=Principal(sub="user-1", username="user", realm_roles=["admin"]),
        db=db_session,
    )
    await db_session.refresh(flow)
    assert flow.definition_json == {"graph": GRAPH, "form": FORM}


def test_stale_editor_variable_context_override_beats_the_saved_form():
    """The variable picker must read the unsaved form, whichever key the editor sends.

    The override is merged key by key, so an un-normalized ``interface_graph`` would
    leave the persisted ``form`` in place and the picker would offer the field names
    of the last save instead of the ones on screen.
    """
    edited = {"nodes": [{**FORM["nodes"][0], "id": "edited"}], "edges": []}
    request = VariableContextRequest(
        definition_json={"graph": deepcopy(GRAPH), "interface_graph": deepcopy(edited)}
    )
    override = request.definition_json
    assert override is not None
    assert override == {"graph": GRAPH, "form": edited}

    merged = _merge_definition_override({"graph": GRAPH, "form": FORM}, override)
    assert merged == {"graph": GRAPH, "form": edited}

    with pytest.raises(ValidationError, match="Conflicting.*form.*interface_graph"):
        VariableContextRequest(definition_json={"form": edited, "interface_graph": FORM})


@pytest.mark.asyncio
async def test_legacy_git_flow_import_is_stored_and_exported_canonically(tmp_path, db_session):
    import yaml
    from sqlalchemy import select

    from apps.api.services.sync.serialization.adapters.flow import FlowAdapter
    from apps.api.services.sync.serialization.layouts.exploded import read_flow_at_git_path

    folder = tmp_path / "flows" / "example"
    folder.mkdir(parents=True)
    (folder / "flow.yaml").write_text(
        yaml.safe_dump({"name": "Example", "graph": GRAPH, "interface_graph": FORM})
    )
    bundle, attachments = read_flow_at_git_path(tmp_path, git_path="flows/example")
    assert attachments == []
    adapter = FlowAdapter()
    await adapter.apply_upsert(db_session, "Example", bundle.model_dump(mode="json"))
    await db_session.commit()
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Example"))
    ).scalar_one()
    assert "interface_graph" not in flow.definition_json
    assert flow.definition_json["form"]["nodes"][0]["data"]["required"] is True
    exported = next(
        item for item in await adapter.export_items(db_session) if item.natural_key == "Example"
    )
    assert "form" in exported.payload["definition"]
    assert "interface_graph" not in exported.payload["definition"]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_graph", [True, False])
@pytest.mark.parametrize("legacy_inputs", [{}, {"legacy": {}}, {"message": {}, "legacy": {}}])
async def test_validation_counts_distinct_inputs_from_form_and_legacy_fields(
    db_session, has_graph, legacy_inputs
):
    """Count form fields on both return paths, excluding target fields and duplicates."""
    form = deepcopy(FORM)
    form["nodes"].extend(
        [
            {"id": "duplicate", "kind": "field", "data": deepcopy(FORM["nodes"][0]["data"])},
            {
                "id": "targets",
                "kind": "field",
                "data": {"field_id": "devices", "field_type": "inventory.device"},
            },
        ]
    )
    definition = {"form": form, "inputs": legacy_inputs}
    if has_graph:
        definition["graph"] = {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {"id": "end", "type": "terminal", "name": "End"},
            ],
            "edges": [
                {"id": "edge", "source": "start", "target": "end", "source_outcome": "start"}
            ],
        }
    flow = FlowDefinition(id=uuid4(), name="Input counts", definition_json=definition, version=1)
    db_session.add(flow)
    await db_session.commit()

    result = await validate_flow(flow.id, db_session)

    assert result.valid is has_graph
    assert result.input_count == (2 if legacy_inputs else 1)
    if not has_graph:
        assert "Flow is missing graph definition" in result.errors
