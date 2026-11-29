# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Edge waypoints: schema validation, serializer defaults, and persistence.

Waypoints are user-placed routing points (absolute canvas coordinates) that
pin where an edge is drawn. They are purely visual and optional; absent and
``null`` mean automatic routing.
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
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)


def _edge(**overrides) -> dict:
    return {"source": "start", "source_outcome": "start", "target": "end", **overrides}


class TestEdgeWaypointSchema:
    def test_accepts_and_round_trips_waypoints(self):
        edge = FlowGraphEdge.model_validate(
            _edge(waypoints=[{"x": 300, "y": 450.5}, {"x": -15, "y": 0}])
        )
        dumped = edge.model_dump(mode="json")
        assert dumped["waypoints"] == [{"x": 300.0, "y": 450.5}, {"x": -15.0, "y": 0.0}]

    def test_absent_waypoints_default_to_none(self):
        edge = FlowGraphEdge.model_validate(_edge())
        assert edge.waypoints is None

    def test_rejects_more_than_20_waypoints(self):
        with pytest.raises(ValidationError, match="at most 20"):
            FlowGraphEdge.model_validate(_edge(waypoints=[{"x": i, "y": i} for i in range(21)]))

    def test_rejects_out_of_bounds_coordinates(self):
        with pytest.raises(ValidationError):
            FlowGraphEdge.model_validate(_edge(waypoints=[{"x": 100_001, "y": 0}]))
        with pytest.raises(ValidationError):
            FlowGraphEdge.model_validate(_edge(waypoints=[{"x": 0, "y": -100_001}]))

    def test_rejects_non_finite_and_non_numeric(self):
        for bad in ("nan", "inf", "-inf"):
            with pytest.raises(ValidationError):
                FlowGraphEdge.model_validate(_edge(waypoints=[{"x": float(bad), "y": 0}]))
        with pytest.raises(ValidationError):
            FlowGraphEdge.model_validate(_edge(waypoints=[{"x": "left", "y": 0}]))


def _definition(waypoints=None) -> dict:
    edge = _edge()
    if waypoints is not None:
        edge["waypoints"] = waypoints
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                {"id": "end", "type": "terminal", "name": "E", "terminal_status": "success"},
            ],
            "edges": [edge],
        }
    }


class TestWaypointSerialization:
    def test_null_waypoints_stripped_on_export(self):
        definition = _definition()
        definition["graph"]["edges"][0]["waypoints"] = None
        compact = serialize_flow_definition(definition)
        (edge,) = compact["graph"]["edges"]
        assert "waypoints" not in edge

    def test_absent_waypoints_stay_absent_on_export(self):
        compact = serialize_flow_definition(_definition())
        (edge,) = compact["graph"]["edges"]
        assert "waypoints" not in edge

    def test_empty_waypoints_stripped_on_export(self):
        compact = serialize_flow_definition(_definition(waypoints=[]))
        (edge,) = compact["graph"]["edges"]
        assert "waypoints" not in edge

    def test_real_waypoints_survive_export_in_order(self):
        points = [{"x": 700, "y": 300}, {"x": 120, "y": 300}]
        compact = serialize_flow_definition(_definition(waypoints=points))
        (edge,) = compact["graph"]["edges"]
        assert edge["waypoints"] == points

    def test_deserialize_hydrates_absent_waypoints_to_none(self):
        hydrated = deserialize_flow_definition(serialize_flow_definition(_definition()))
        (edge,) = hydrated["graph"]["edges"]
        assert edge["waypoints"] is None

    def test_normalize_is_fixed_point_with_waypoints(self):
        definition = _definition(waypoints=[{"x": 700, "y": 300}])
        once = normalize_for_comparison(definition)
        assert normalize_for_comparison(once) == once

    def test_embedded_legacy_defaults_still_hydrate_waypoints(self):
        """Bundles exported before waypoints carry edge defaults without the
        field; hydration must still supply waypoints: None or old bundles
        diff against live state forever."""
        legacy_bundle = _definition()
        legacy_bundle["flow_defaults"] = {
            "edge": {"type": "execution", "label": None},
        }
        hydrated = deserialize_flow_definition(legacy_bundle)
        (edge,) = hydrated["graph"]["edges"]
        assert edge["waypoints"] is None

    def test_embedded_defaults_waypoints_override_wins(self):
        bundle = _definition()
        bundle["flow_defaults"] = {
            "edge": {"type": "execution", "label": None, "waypoints": []},
        }
        hydrated = deserialize_flow_definition(bundle)
        (edge,) = hydrated["graph"]["edges"]
        assert edge["waypoints"] == []


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["operator"])


def _flow_create(name: str, waypoints=None) -> FlowDefinitionCreate:
    return FlowDefinitionCreate(
        name=name,
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(id="start", type=FlowGraphNodeType.START, name="Start"),
                FlowGraphNode(id="end", type=FlowGraphNodeType.TERMINAL, name="End"),
            ],
            edges=[FlowGraphEdge.model_validate(_edge(waypoints=waypoints))],
        ),
    )


class TestWaypointPersistence:
    @pytest.mark.asyncio
    async def test_waypoints_round_trip_through_create_and_update(
        self, db_session: AsyncSession
    ) -> None:
        created = await create_flow(
            _flow_create("Routed Flow", waypoints=[{"x": 700, "y": 300}]),
            _principal(),
            db_session,
        )
        (edge,) = created.definition_json["graph"]["edges"]
        assert edge["waypoints"] == [{"x": 700.0, "y": 300.0}]

        updated = await update_flow(
            created.id,
            _flow_create("Routed Flow", waypoints=None),
            _principal(),
            db_session,
        )
        (edge,) = updated.definition_json["graph"]["edges"]
        assert edge["waypoints"] is None
