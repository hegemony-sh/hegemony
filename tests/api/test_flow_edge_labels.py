# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Edge labels: schema limits, the label offset, and serializer defaults.

Labels are optional, may span several lines, and can be moved off the path
midpoint (``label_offset``). Both are purely visual.
"""

import pytest
from pydantic import ValidationError

from apps.api.schemas import FlowGraphEdge
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    serialize_flow_definition,
)


def _edge(**overrides) -> dict:
    return {"source": "start", "source_outcome": "start", "target": "end", **overrides}


def _definition(**edge_fields) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                {"id": "end", "type": "terminal", "name": "E", "terminal_status": "success"},
            ],
            "edges": [_edge(**edge_fields)],
        }
    }


class TestEdgeLabelSchema:
    def test_accepts_multiline_label_and_offset(self):
        edge = FlowGraphEdge.model_validate(
            _edge(label="Nightly\nor on demand", label_offset={"x": -70, "y": 10.5})
        )
        dumped = edge.model_dump()
        assert dumped["label"] == "Nightly\nor on demand"
        assert dumped["label_offset"] == {"x": -70.0, "y": 10.5}

    def test_label_and_offset_default_to_none(self):
        edge = FlowGraphEdge.model_validate(_edge())
        assert edge.label is None
        assert edge.label_offset is None

    def test_long_labels_still_validate(self):
        # Labels were never length-limited; a limit would make every save of a
        # flow that already holds a longer label fail (the editor caps input).
        edge = FlowGraphEdge.model_validate(_edge(label="x" * 2000))
        assert edge.label is not None and len(edge.label) == 2000

    def test_rejects_offset_out_of_range(self):
        with pytest.raises(ValidationError):
            FlowGraphEdge.model_validate(_edge(label_offset={"x": 100_001, "y": 0}))
        with pytest.raises(ValidationError):
            FlowGraphEdge.model_validate(_edge(label_offset={"x": float("nan"), "y": 0}))


class TestEdgeLabelSerialization:
    def test_absent_and_null_offset_are_not_exported(self):
        for definition in (_definition(), _definition(label_offset=None)):
            (edge,) = serialize_flow_definition(definition)["graph"]["edges"]
            assert "label_offset" not in edge
            assert "label" not in edge

    def test_offset_survives_export_with_whole_numbers_as_int(self):
        compact = serialize_flow_definition(
            _definition(label="Skip", label_offset={"x": -70.0, "y": 10.5})
        )
        (edge,) = compact["graph"]["edges"]
        assert edge["label"] == "Skip"
        assert edge["label_offset"] == {"x": -70, "y": 10.5}
        assert isinstance(edge["label_offset"]["x"], int)

    def test_empty_label_is_kept_so_a_cleared_default_stays_cleared(self):
        (edge,) = serialize_flow_definition(_definition(label=""))["graph"]["edges"]
        assert edge["label"] == ""

    def test_deserialize_hydrates_absent_offset_to_none(self):
        hydrated = deserialize_flow_definition(serialize_flow_definition(_definition()))
        (edge,) = hydrated["graph"]["edges"]
        assert edge["label_offset"] is None
