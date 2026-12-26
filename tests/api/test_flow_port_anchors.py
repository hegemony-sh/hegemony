# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Moved ports: schema validation, serializer defaults, and persistence.

A node's ports (its input and its outputs) can each move to one of the 32
compass points on the node's outline. ``port_anchors`` maps a port to its
point; a port that is not listed stays in its usual place. Purely visual.
"""

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.routers.flows import create_flow, update_flow
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
)
from apps.api.services.flow_serializer import (
    FLOW_DEFAULTS,
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)
from packages.core.enums import PortAnchor

COMPASS_32 = [
    "N", "NbE", "NNE", "NEbN", "NE", "NEbE", "ENE", "EbN",
    "E", "EbS", "ESE", "SEbE", "SE", "SEbS", "SSE", "SbE",
    "S", "SbW", "SSW", "SWbS", "SW", "SWbW", "WSW", "WbS",
    "W", "WbN", "WNW", "NWbW", "NW", "NWbN", "NNW", "NbW",
]  # fmt: skip


def _step(**overrides) -> dict:
    return {"id": "deploy", "type": "step", "name": "Deploy", "handler": "cli.run", **overrides}


class TestPortAnchorSchema:
    def test_enum_is_the_32_point_compass_clockwise_from_north(self):
        assert [member.value for member in PortAnchor] == COMPASS_32

    @pytest.mark.parametrize("anchor", COMPASS_32)
    def test_accepts_every_compass_point(self, anchor: str):
        node = FlowGraphNode.model_validate(_step(port_anchors={"failure": anchor}))
        assert node.model_dump(mode="json")["port_anchors"] == {"failure": anchor}

    def test_absent_port_anchors_default_to_none(self):
        assert FlowGraphNode.model_validate(_step()).port_anchors is None

    @pytest.mark.parametrize(
        "port", ["in", "success", "failure", "termination", "case:needs_reboot", "max_iterations"]
    )
    def test_accepts_input_output_and_case_ports(self, port: str):
        node = FlowGraphNode.model_validate(_step(port_anchors={port: "S"}))
        assert node.port_anchors == {port: PortAnchor.S}

    @pytest.mark.parametrize("bad", ["n", "nbe", "NBE", "top", "N:2", "", "NorthEast", 3])
    def test_rejects_anything_but_the_exact_spelling(self, bad):
        with pytest.raises(ValidationError):
            FlowGraphNode.model_validate(_step(port_anchors={"in": bad}))

    @pytest.mark.parametrize("bad_port", ["", "1st", "has space", "a/b", "x" * 65])
    def test_rejects_malformed_port_names(self, bad_port: str):
        with pytest.raises(ValidationError):
            FlowGraphNode.model_validate(_step(port_anchors={bad_port: "N"}))

    def test_edges_no_longer_take_anchors(self):
        edge = FlowGraphEdge.model_validate(
            {"source": "a", "source_outcome": "success", "target": "b", "source_anchor": "S"}
        )
        assert "source_anchor" not in edge.model_dump()


def _definition(**node_fields) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                _step(**node_fields),
                {"id": "end", "type": "terminal", "name": "E", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "deploy"},
                {"source": "deploy", "source_outcome": "success", "target": "end"},
            ],
        }
    }


def _deploy(definition: dict) -> dict:
    return next(n for n in definition["graph"]["nodes"] if n["id"] == "deploy")


class TestPortAnchorSerialization:
    @pytest.mark.parametrize("unset", [None, {}])
    def test_unset_port_anchors_stripped_on_export(self, unset):
        compact = serialize_flow_definition(_definition(port_anchors=unset))
        assert "port_anchors" not in _deploy(compact)

    def test_moved_ports_survive_export(self):
        compact = serialize_flow_definition(_definition(port_anchors={"failure": "S", "in": "NW"}))
        assert _deploy(compact)["port_anchors"] == {"failure": "S", "in": "NW"}

    def test_deserialize_hydrates_absent_port_anchors_to_none(self):
        hydrated = deserialize_flow_definition(serialize_flow_definition(_definition()))
        assert _deploy(hydrated)["port_anchors"] is None

    def test_moved_ports_round_trip(self):
        compact = serialize_flow_definition(_definition(port_anchors={"success": "SSE"}))
        assert _deploy(deserialize_flow_definition(compact))["port_anchors"] == {"success": "SSE"}

    def test_normalize_is_fixed_point_with_moved_ports(self):
        once = normalize_for_comparison(_definition(port_anchors={"failure": "S"}))
        assert normalize_for_comparison(once) == once

    @pytest.mark.parametrize("field", ["port_anchors", "transport"])
    def test_embedded_legacy_defaults_still_hydrate_later_node_fields(self, field: str):
        """Bundles exported before a node had the field carry node defaults without
        it; hydration must still supply None or old bundles diff against
        live state forever."""
        legacy_bundle = _definition()
        legacy_bundle["flow_defaults"] = {
            "node": {k: v for k, v in FLOW_DEFAULTS["node"].items() if k != field},
        }
        hydrated = deserialize_flow_definition(legacy_bundle)
        assert _deploy(hydrated)[field] is None


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


def _flow_create(name: str, port_anchors: dict[str, str] | None = None) -> FlowDefinitionCreate:
    return FlowDefinitionCreate(
        name=name,
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
                FlowGraphNode.model_validate(
                    {"id": "end", "type": "terminal", "name": "End", "port_anchors": port_anchors}
                ),
            ],
            edges=[FlowGraphEdge(source="start", source_outcome="start", target="end")],
        ),
    )


class TestPortAnchorPersistence:
    @pytest.mark.asyncio
    async def test_moved_ports_round_trip_through_create_and_update(
        self, db_session: AsyncSession
    ) -> None:
        created = await create_flow(
            _flow_create("Moved Ports", {"in": "N"}), _principal(), db_session
        )
        end = next(n for n in created.definition_json["graph"]["nodes"] if n["id"] == "end")
        assert end["port_anchors"] == {"in": "N"}

        updated = await update_flow(
            created.id, _flow_create("Moved Ports"), _principal(), db_session
        )
        end = next(n for n in updated.definition_json["graph"]["nodes"] if n["id"] == "end")
        assert end.get("port_anchors") is None
