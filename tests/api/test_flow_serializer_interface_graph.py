# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Round-trip tests for form canonicalization in the flow serializer."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from apps.api.schemas import FlowDefinitionCreate, FlowGraphDefinition, InterfaceGraph
from apps.api.services.flow_interface import compile_interface_graph, get_registry
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    serialize_flow_definition,
)


def _definition_with_form() -> dict:
    """A definition holding an editor-saved (fully expanded) interface graph."""
    graph = InterfaceGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": "section",
                    "position_x": 40.0,
                    "position_y": 40.0,
                    "data": {"label": "Main", "runtime_layout": "card"},
                },
                {
                    "id": "f_b",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 300.0,
                    "position_y": 80.0,
                    "data": {"field_id": "beta", "field_type": "core.text", "label": "Beta"},
                },
                {
                    "id": "f_a",
                    "kind": "field",
                    "parent_id": "sec1",
                    "position_x": 60.0,
                    "position_y": 80.0,
                    "data": {
                        "field_id": "alpha",
                        "field_type": "core.bool",
                        "label": "Alpha",
                        "required": True,
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "f_a",
                    "target": "f_b",
                    "relations": [{"semantic_type": "visible_when", "operator": "truthy"}],
                }
            ],
        }
    ).model_dump(mode="json")
    return {
        "graph": {"nodes": [], "edges": []},
        "form": graph,
    }


def test_serialize_strips_defaults_and_orders_nodes():
    definition = _definition_with_form()
    compact = serialize_flow_definition(definition)

    graph = compact["form"]
    node_ids = [n["id"] for n in graph["nodes"]]
    assert node_ids == sorted(node_ids)

    field_a = next(n for n in graph["nodes"] if n["id"] == "f_a")
    # Snapped float positions export as ints; default-valued fields are gone.
    assert field_a["position_x"] == 60
    assert isinstance(field_a["position_x"], int)
    assert "width" not in field_a
    assert "config" not in field_a["data"]
    assert "collapsible" not in field_a["data"]
    # Non-default values survive.
    assert field_a["data"]["required"] is True

    edge = graph["edges"][0]
    assert "semantic_type" not in edge  # legacy null stripped
    assert edge["relations"][0] == {"semantic_type": "visible_when", "operator": "truthy"}


def test_serialize_drops_empty_interface_graph():
    compact = serialize_flow_definition(
        {"graph": {"nodes": [], "edges": []}, "form": {"nodes": [], "edges": []}}
    )
    assert "form" not in compact


def test_serialize_drops_legacy_definition_level_inputs_and_target_roles():
    compact = serialize_flow_definition(
        {
            "inputs": {
                "hostname": {
                    "type": "string",
                    "required": True,
                    "description": None,
                }
            },
            "target_roles": [
                {
                    "role": "default",
                    "required": True,
                    "multiple": False,
                    "description": None,
                }
            ],
            "form": _definition_with_form()["form"],
        }
    )

    assert "inputs" not in compact
    assert "target_roles" not in compact
    assert (
        compact["form"]
        == serialize_flow_definition({"form": _definition_with_form()["form"]})["form"]
    )


def test_round_trip_restores_expanded_db_form():
    definition = _definition_with_form()
    original = definition["form"]

    compact = serialize_flow_definition(definition)
    hydrated = deserialize_flow_definition(compact)

    restored = InterfaceGraph.model_validate(hydrated["form"])
    expected = InterfaceGraph.model_validate(original)
    # Same logical graph regardless of export ordering.
    assert {n.id: n for n in restored.nodes}.keys() == {n.id: n for n in expected.nodes}.keys()
    for node in expected.nodes:
        restored_node = next(n for n in restored.nodes if n.id == node.id)
        assert restored_node.data == node.data
        assert restored_node.parent_id == node.parent_id


def test_round_trip_preserves_compiled_contract():
    definition = _definition_with_form()
    registry = get_registry()
    before, _ = compile_interface_graph(InterfaceGraph.model_validate(definition["form"]), registry)

    hydrated = deserialize_flow_definition(serialize_flow_definition(definition))
    after, _ = compile_interface_graph(InterfaceGraph.model_validate(hydrated["form"]), registry)

    assert after.model_dump(mode="json") == before.model_dump(mode="json")


def test_round_trip_preserves_a_form_note():
    definition = _definition_with_form()
    definition["form"]["nodes"].append(
        InterfaceGraph.model_validate(
            {
                "nodes": [
                    {
                        "id": "note_intro",
                        "kind": "note",
                        "parent_id": "sec1",
                        "position_x": 60.0,
                        "position_y": 0.0,
                        "width": 320,
                        "height": 140,
                        "data": {"label": "Heads up", "description": "Run in the **window**."},
                    }
                ]
            }
        ).model_dump(mode="json")["nodes"][0]
    )
    registry = get_registry()
    before, _ = compile_interface_graph(InterfaceGraph.model_validate(definition["form"]), registry)
    assert before.notes["note_intro"].text == "Run in the **window**."

    hydrated = deserialize_flow_definition(serialize_flow_definition(definition))
    after, _ = compile_interface_graph(InterfaceGraph.model_validate(hydrated["form"]), registry)

    assert after.model_dump(mode="json") == before.model_dump(mode="json")


def test_serialize_is_idempotent():
    definition = _definition_with_form()
    once = serialize_flow_definition(definition)
    again = serialize_flow_definition(deserialize_flow_definition(once))
    assert again == once


def test_deserialize_rejects_invalid_interface_graph_shape():
    with pytest.raises(ValueError, match="Invalid form"):
        deserialize_flow_definition({"form": {"nodes": "bad"}})


def test_deserialize_strips_viewport_from_imported_interface_graph():
    compact = serialize_flow_definition(_definition_with_form())
    compact["form"]["viewport"] = {"x": 10, "y": 20, "zoom": 1.25}

    hydrated = deserialize_flow_definition(compact)

    assert "viewport" not in hydrated["form"]


def test_flow_definition_create_validates_interface_graph():
    with pytest.raises(ValidationError):
        FlowDefinitionCreate(
            name="Bad form",
            graph=FlowGraphDefinition.model_validate(
                {
                    "nodes": [{"id": "start", "type": "start", "name": "Start"}],
                    "edges": [],
                }
            ),
            form={"nodes": "bad"},
        )
