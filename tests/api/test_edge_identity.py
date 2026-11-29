# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Edge identity: edges carry no ids — the (source, outcome, target, type)
quadruple is their identity. Covers schema tolerance for legacy ids, the
duplicate-edge commit gate, serializer id-stripping, and version-compare keys.
"""

from apps.api import schemas
from apps.api.routers.flow_versions import _edge_identity, _edge_identity_display
from apps.api.routers.flows.lifecycle import (
    _duplicate_edge_commit_errors,
    _duplicate_edge_errors,
)
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)


def _edge(source: str, outcome: str, target: str, **extra) -> dict:
    return {"source": source, "source_outcome": outcome, "target": target, **extra}


class TestEdgeSchemaIdentity:
    def test_edge_validates_without_id(self):
        edge = schemas.FlowGraphEdge.model_validate(_edge("a", "success", "b"))
        assert edge.source == "a"
        assert edge.target == "b"

    def test_legacy_id_is_ignored_and_shed(self):
        edge = schemas.FlowGraphEdge.model_validate(
            _edge("a", "success", "b", id="edge_1730112846_a3f9c2")
        )
        dumped = edge.model_dump(mode="json")
        assert "id" not in dumped

    def test_edge_ref_display(self):
        assert schemas.edge_ref("a", "success", "b") == "a:success->b"
        assert schemas.edge_ref("br", "case:c1", "t") == "br:case:c1->t"
        assert schemas.edge_ref(None, "", "b") == "?:?->b"

    def test_edge_ref_distinguishes_termination(self):
        from packages.core.enums import EdgeType

        assert schemas.edge_ref("mon", "joined", "join", "termination") == (
            "mon:joined->join (termination)"
        )
        assert schemas.edge_ref("mon", "joined", "join", EdgeType.TERMINATION) == (
            "mon:joined->join (termination)"
        )
        assert schemas.edge_ref("mon", "joined", "join", "execution") == "mon:joined->join"


class TestDuplicateEdgeGate:
    def test_no_duplicates(self):
        edges = [
            _edge("start", "start", "s1"),
            _edge("s1", "success", "end"),
            _edge("s1", "failure", "end"),  # same pair, different outcome — fine
        ]
        assert _duplicate_edge_errors(edges) == []

    def test_fanout_is_not_a_duplicate(self):
        edges = [
            _edge("fork", "fork", "a"),
            _edge("fork", "fork", "b"),
        ]
        assert _duplicate_edge_errors(edges) == []

    def test_execution_duplicate_rejected(self):
        edges = [
            _edge("s1", "success", "end"),
            _edge("s1", "success", "end"),
        ]
        errors = _duplicate_edge_errors(edges)
        assert len(errors) == 1
        assert "Duplicate edge from 's1' (success) to 'end'" in errors[0]

    def test_termination_duplicate_rejected(self):
        edges = [
            _edge("mon", "joined", "join", type="termination"),
            _edge("mon", "joined", "join", type="termination"),
        ]
        errors = _duplicate_edge_errors(edges)
        assert len(errors) == 1
        assert "termination" in errors[0]

    def test_same_triple_different_type_is_not_a_duplicate(self):
        edges = [
            _edge("mon", "joined", "join"),
            _edge("mon", "joined", "join", type="termination"),
        ]
        assert _duplicate_edge_errors(edges) == []

    def test_commit_gate_reads_definition_blob(self):
        definition = {
            "graph": {
                "nodes": [],
                "edges": [
                    _edge("s1", "success", "end"),
                    _edge("s1", "success", "end"),
                ],
            }
        }
        errors = _duplicate_edge_commit_errors(definition)
        assert len(errors) == 1
        assert _duplicate_edge_commit_errors(None) == []
        assert _duplicate_edge_commit_errors({"graph": None}) == []


class TestSerializerDropsLegacyIds:
    def test_export_strips_edge_id(self):
        definition = {
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "S"},
                    {"id": "t", "type": "terminal", "name": "T", "terminal_status": "success"},
                ],
                "edges": [_edge("start", "start", "t", id="e1")],
            }
        }
        compact = serialize_flow_definition(definition)
        (edge,) = compact["graph"]["edges"]
        assert "id" not in edge
        assert edge["source"] == "start:start"

    def test_roundtrip_without_ids_is_stable(self):
        definition = {
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "S"},
                    {"id": "t", "type": "terminal", "name": "T", "terminal_status": "success"},
                ],
                "edges": [_edge("start", "start", "t")],
            }
        }
        hydrated = deserialize_flow_definition(serialize_flow_definition(definition))
        (edge,) = hydrated["graph"]["edges"]
        assert edge["source"] == "start"
        assert edge["source_outcome"] == "start"
        assert "id" not in edge

    def test_import_sheds_legacy_edge_ids(self):
        """Legacy bundles carry edge ids; import must drop them like export does."""
        legacy = {
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "name": "S"},
                    {"id": "t", "type": "terminal", "name": "T", "terminal_status": "success"},
                ],
                "edges": [_edge("start", "start", "t", id="e_start_t")],
            }
        }
        hydrated = deserialize_flow_definition(legacy)
        (edge,) = hydrated["graph"]["edges"]
        assert "id" not in edge
        assert edge["source"] == "start"

    def test_legacy_ids_do_not_cause_phantom_diffs(self):
        """The sync planner diffs hydrated desired state against re-parsed live
        exports (both via deserialize_flow_definition). A bundle differing from
        live only by legacy edge ids must hydrate identically, or every
        re-import reports a phantom flow update and bumps the version."""

        def definition(with_ids: bool) -> dict:
            edge = _edge("start", "start", "t")
            if with_ids:
                edge["id"] = "e_start_t"
            return {
                "graph": {
                    "nodes": [
                        {"id": "start", "type": "start", "name": "S"},
                        {"id": "t", "type": "terminal", "name": "T", "terminal_status": "success"},
                    ],
                    "edges": [edge],
                }
            }

        assert deserialize_flow_definition(definition(with_ids=True)) == (
            deserialize_flow_definition(definition(with_ids=False))
        )
        # And the full canonical form agrees too.
        assert normalize_for_comparison(definition(with_ids=True)) == normalize_for_comparison(
            definition(with_ids=False)
        )


class TestVersionCompareEdgeIdentity:
    def test_identity_ignores_legacy_id(self):
        with_id = _edge("a", "success", "b", id="e1")
        without_id = _edge("a", "success", "b")
        assert _edge_identity(with_id) == _edge_identity(without_id)

    def test_identity_distinguishes_type(self):
        execution = _edge("a", "joined", "b")
        termination = _edge("a", "joined", "b", type="termination")
        assert _edge_identity(execution) != _edge_identity(termination)

    def test_display_forms(self):
        assert _edge_identity_display(("a", "success", "b", "execution")) == "a:success->b"
        assert (
            _edge_identity_display(("a", "joined", "b", "termination"))
            == "a:joined->b (termination)"
        )
