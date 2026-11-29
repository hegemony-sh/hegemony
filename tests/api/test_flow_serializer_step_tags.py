# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bundle import is the one reader of the retired step-tag shapes.

Flow files committed to git by earlier versions carry ``labels`` maps or
``phase``/``kind`` fields on nodes. ``deserialize_flow_definition`` upgrades
them into ``tags`` like it upgrades the ``ui`` sub-dict and legacy edge ids;
export does not fold, and the API model refuses the old keys outright.
"""

from typing import Any

import pytest

from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    normalize_for_comparison,
    serialize_flow_definition,
)
from packages.core.step_tags import MAX_STEP_TAGS


def _bundle(node: dict[str, Any]) -> dict[str, Any]:
    return {"graph": {"nodes": [{"id": "start", "type": "start", "name": "S"}, node], "edges": []}}


def _step(**extra: Any) -> dict[str, Any]:
    return {"id": "s", "type": "step", "name": "Step", "handler": "general.noop", **extra}


def _node(definition: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Export canonicalizes node order, so nodes are found by id, never by position."""
    return next(node for node in definition["graph"]["nodes"] if node["id"] == node_id)


class TestImportUpgradesRetiredShapes:
    def test_labels_become_tags(self):
        hydrated = deserialize_flow_definition(_bundle(_step(labels={"env": "prod"})))

        node = _node(hydrated, "s")
        assert node["tags"] == {"env": "prod"}
        assert "labels" not in node

    def test_phase_and_kind_fields_become_tags(self):
        hydrated = deserialize_flow_definition(_bundle(_step(phase="PREPARE", kind="CHECK")))

        node = _node(hydrated, "s")
        assert node["tags"] == {"phase": "PREPARE", "kind": "CHECK"}
        assert "phase" not in node
        assert "kind" not in node

    def test_precedence_is_tags_then_labels_then_fields(self):
        hydrated = deserialize_flow_definition(
            _bundle(
                _step(
                    tags={"phase": "VERIFY", "env": "prod"},
                    labels={"phase": "CLEANUP", "team": "net"},
                    phase="PREPARE",
                    kind="CHECK",
                )
            )
        )

        node = _node(hydrated, "s")
        assert node["tags"] == {"phase": "VERIFY", "env": "prod", "team": "net", "kind": "CHECK"}
        assert not {"labels", "phase", "kind"} & node.keys()

    def test_null_fields_and_empty_labels_leave_no_tag(self):
        """Old flow_defaults hand every node phase: None / kind: None / labels: {}."""
        bundle = _bundle(_step(phase=None, kind=None, labels={}))
        bundle["graph"]["nodes"][0].update(phase=None, kind=None, labels={})

        for node in deserialize_flow_definition(bundle)["graph"]["nodes"]:
            assert node.get("tags", {}) == {}
            assert not {"labels", "phase", "kind"} & node.keys()

    def test_a_current_bundle_hydrates_the_same_as_its_legacy_twin(self):
        """No phantom diff between a git file written before and after the rename."""
        legacy = _bundle(_step(labels={"env": "prod"}, phase="VERIFY"))
        current = _bundle(_step(tags={"env": "prod", "phase": "VERIFY"}))

        assert deserialize_flow_definition(legacy) == deserialize_flow_definition(current)

    def test_import_then_export_is_a_fixed_point(self):
        """What the sync planner diffs: the canonical form of a re-imported export."""
        once = deserialize_flow_definition(_bundle(_step(labels={"env": "prod"})))
        again = deserialize_flow_definition(serialize_flow_definition(once))

        assert normalize_for_comparison(again) == normalize_for_comparison(once)
        assert _node(again, "s")["tags"] == {"env": "prod"}


class TestImportHoldsTagsToTheContract:
    """Import is a write like a save: a map the editor would refuse is refused here.

    Otherwise the flow would import, and every run of it would fail at the
    step's first step-run creation instead.
    """

    def test_too_many_tags_are_refused_naming_the_node(self):
        too_many = {f"k{i}": "v" for i in range(MAX_STEP_TAGS + 1)}

        with pytest.raises(ValueError, match="Invalid tags on node 's': .*at most"):
            deserialize_flow_definition(_bundle(_step(tags=too_many)))

    def test_a_malformed_key_is_refused_even_when_folded_from_a_retired_field(self):
        with pytest.raises(ValueError, match="Invalid tags on node 's': .*letter or digit"):
            deserialize_flow_definition(_bundle(_step(labels={"my key": "x"})))

    def test_keys_that_stringify_alike_are_refused(self):
        """YAML allows `1` and `"1"` side by side; import must not keep one silently."""
        with pytest.raises(ValueError, match="Invalid tags on node 's': .*given twice"):
            deserialize_flow_definition(_bundle(_step(tags={1: "first", "1": "second"})))

    def test_a_list_where_the_map_should_be_is_refused(self):
        with pytest.raises(ValueError, match="Invalid tags on node 's': .*key=value map"):
            deserialize_flow_definition(_bundle(_step(tags=["env=prod"])))

    def test_a_malformed_retired_labels_map_is_refused_the_same_way(self):
        with pytest.raises(ValueError, match="Invalid tags on node 's': .*key=value map"):
            deserialize_flow_definition(_bundle(_step(labels="env=prod")))

    def test_a_map_within_the_contract_imports(self):
        hydrated = deserialize_flow_definition(_bundle(_step(tags={"env": "prod", "retries": 3})))

        assert _node(hydrated, "s")["tags"] == {"env": "prod", "retries": "3"}


class TestExportDoesNotFold:
    def test_export_writes_tags_only(self):
        compact = serialize_flow_definition(_bundle(_step(tags={"phase": "VERIFY"})))

        node = _node(compact, "s")
        assert node["tags"] == {"phase": "VERIFY"}
        assert not {"labels", "phase", "kind"} & node.keys()

    def test_an_empty_tags_map_is_stripped_like_any_other_default(self):
        compact = serialize_flow_definition(_bundle(_step(tags={})))

        assert all("tags" not in node for node in compact["graph"]["nodes"])

    def test_export_leaves_a_stray_retired_key_alone(self):
        """Export is not an upgrade path.

        Nothing stored carries the retired keys after migration 053, so export
        has no reason to know them; a stray one passes through untouched
        instead of being silently rewritten.
        """
        compact = serialize_flow_definition(_bundle(_step(tags={"env": "prod"}, phase="VERIFY")))

        node = _node(compact, "s")
        assert node["tags"] == {"env": "prod"}
        assert node["phase"] == "VERIFY"


class TestComparisonUsesTheExportShape:
    """A file written the old way compares equal to the live export of the flow it describes.

    Git pull and platform-sync plans decide "did this change?" on
    ``normalize_for_comparison``. Compared as written, a file that still
    carries the retired keys differs textually from the tags-shaped live export
    of the very same flow, and would read as an update on every pull and every
    plan.
    """

    def test_old_shape_file_equals_the_live_export_of_the_same_flow(self):
        stored = deserialize_flow_definition(
            _bundle(_step(tags={"phase": "PREPARE", "kind": "CHECK"}))
        )
        live_export = serialize_flow_definition(stored, flow_name="Flow", flow_description="D")
        old_file = _bundle(_step(phase="PREPARE", kind="CHECK"))

        assert old_file != live_export  # the raw text does differ ...
        canonical = normalize_for_comparison(old_file, flow_name="Flow", flow_description="D")
        assert canonical == live_export  # ... the upgraded shape does not
        assert _node(canonical, "s")["tags"] == {"phase": "PREPARE", "kind": "CHECK"}

    def test_null_phase_and_kind_on_an_untagged_step_match_too(self):
        # Every node the old API wrote carried ``phase: null`` / ``kind: null``.
        stored = deserialize_flow_definition(_bundle(_step()))
        old_file = _bundle(_step(phase=None, kind=None))

        canonical = normalize_for_comparison(old_file)
        assert canonical == serialize_flow_definition(stored)
        assert "tags" not in _node(canonical, "s")

    def test_name_and_description_are_deduplicated_like_the_live_export(self):
        definition = {**_bundle(_step()), "name": "Flow", "description": "D"}

        deduplicated = normalize_for_comparison(definition, flow_name="Flow", flow_description="D")
        assert "name" not in deduplicated
        assert "description" not in deduplicated
        assert normalize_for_comparison(definition)["name"] == "Flow"

    def test_a_file_the_importer_refuses_raises_its_error(self):
        with pytest.raises(ValueError, match="Invalid tags on node 's'"):
            normalize_for_comparison(_bundle(_step(tags=["not", "a", "map"])))
