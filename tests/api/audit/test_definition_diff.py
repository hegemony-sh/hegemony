# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The unified diff of a flow definition that an audit entry carries.

An entry stores the definition as a digest, which says only that it changed.
The diff is taken over the canonical YAML — the same form the flow exports as
and git stores — so a reviewer reads one representation everywhere.
"""

from apps.api.services.flow_serializer import (
    DEFINITION_DIFF_MAX_LINES,
    definition_diff,
    definition_diff_details,
    definition_to_yaml,
)


def _definition(step_name: str = "Probe", *, extra_step: bool = False, timeout: int = 30) -> dict:
    nodes = [
        {"id": "start", "type": "start", "name": "Start"},
        {
            "id": "probe",
            "type": "step",
            "name": step_name,
            "handler": "probe.connectivity",
            "params": {"target": "10.0.0.1", "timeout_seconds": timeout},
        },
    ]
    edges = [{"source": "start", "source_outcome": "start", "target": "probe"}]
    if extra_step:
        nodes.append({"id": "notify", "type": "step", "name": "Notify", "handler": "notify.send"})
        edges.append({"source": "probe", "source_outcome": "success", "target": "notify"})
    return {"schema_version": 2, "graph": {"nodes": nodes, "edges": edges}}


class TestCanonicalYaml:
    def test_defaults_are_stripped_so_they_never_show_as_a_change(self):
        """A field left at its default must not appear, or every diff carries noise."""
        plain = _definition()
        with_defaults = _definition()
        with_defaults["graph"]["nodes"][1]["policy"] = None
        with_defaults["graph"]["nodes"][1]["join_mode"] = None
        assert definition_to_yaml(plain) == definition_to_yaml(with_defaults)
        assert definition_diff(plain, with_defaults) is None

    def test_an_empty_definition_yields_no_yaml(self):
        assert definition_to_yaml(None) == ""
        assert definition_to_yaml({}) == ""


class TestDefinitionDiff:
    def test_a_renamed_step_reads_as_one_replaced_line(self):
        diff = definition_diff(_definition(), _definition("Probe v2"))
        assert diff is not None
        assert diff["format"] == "unified-yaml"
        patch = diff["patch"]
        assert "--- before.yaml" in patch and "+++ after.yaml" in patch
        assert "-      name: Probe" in patch
        assert "+      name: Probe v2" in patch
        # Context, not the whole file: the untouched handler is nearby but the
        # 10.0.0.1 target several lines away is not.
        assert "handler: probe.connectivity" in patch

    def test_an_added_step_shows_its_node_and_its_edge(self):
        diff = definition_diff(_definition(), _definition(extra_step=True))
        assert diff is not None
        patch = diff["patch"]
        assert "+    - handler: notify.send" in patch
        assert "+      id: notify" in patch
        assert "+      target: notify" in patch

    def test_a_changed_param_shows_the_old_and_new_value(self):
        diff = definition_diff(_definition(), _definition(timeout=90))
        assert diff is not None
        assert "-        timeout_seconds: 30" in diff["patch"]
        assert "+        timeout_seconds: 90" in diff["patch"]

    def test_an_unchanged_definition_produces_nothing(self):
        definition = _definition()
        assert definition_diff(definition, definition) is None
        assert definition_diff_details(definition, definition) == {}
        assert definition_diff(None, None) is None

    def test_a_new_definition_is_all_additions(self):
        diff = definition_diff(None, _definition())
        assert diff is not None
        assert "+      id: probe" in diff["patch"]

    def test_a_wholesale_rewrite_is_cut_and_marked(self):
        """A flow rebuilt from scratch must not push one entry over its size budget."""
        big = {
            "schema_version": 2,
            "graph": {
                "nodes": [
                    {"id": f"n{i}", "type": "step", "name": f"Step {i}", "handler": "core.noop"}
                    for i in range(300)
                ],
                "edges": [],
            },
        }
        diff = definition_diff(_definition(), big)
        assert diff is not None
        assert diff["truncated"] is True
        assert diff["total_lines"] > DEFINITION_DIFF_MAX_LINES
        assert len(diff["patch"].splitlines()) == DEFINITION_DIFF_MAX_LINES

    def test_details_are_shaped_to_spread_into_an_entry(self):
        details = definition_diff_details(_definition(), _definition("Probe v2"))
        assert set(details) == {"definition_diff"}
        assert details["definition_diff"]["format"] == "unified-yaml"


class TestAMalformedDefinition:
    """``definition_json`` is free-form, so the diff must not be able to fail a write."""

    def test_a_malformed_edge_yields_a_marker_not_an_exception(self):
        details = definition_diff_details(None, {"graph": {"nodes": [], "edges": [0]}})
        assert details == {"definition_diff_unavailable": True}

    def test_a_malformed_node_yields_a_marker_not_an_exception(self):
        details = definition_diff_details(_definition(), {"graph": {"nodes": ["x"], "edges": []}})
        assert details == {"definition_diff_unavailable": True}

    def test_the_marker_is_not_silence(self):
        """An absent key reads as 'the definition did not change', which this is not."""
        assert definition_diff_details(_definition(), _definition()) == {}
        assert definition_diff_details(_definition(), {"graph": {"edges": [0]}}) != {}


class TestKeyOrderIsNotAChange:
    """The canonical form has to be canonical all the way down, or the diff lies."""

    def _with_params(self, params: dict) -> dict:
        return {
            "schema_version": 2,
            "graph": {
                "nodes": [
                    {
                        "id": "n1",
                        "type": "step",
                        "name": "Probe",
                        "handler": "core.http",
                        "params": params,
                    }
                ],
                "edges": [],
            },
        }

    def test_reordering_nested_keys_is_not_a_diff(self):
        before = self._with_params({"url": "https://x.invalid", "method": "GET", "timeout": 30})
        after = self._with_params({"timeout": 30, "method": "GET", "url": "https://x.invalid"})
        assert definition_diff(before, after) is None

    def test_reordering_inside_a_list_of_objects_is_not_a_diff(self):
        before = self._with_params({"headers": [{"name": "A", "value": "1"}]})
        after = self._with_params({"headers": [{"value": "1", "name": "A"}]})
        assert definition_diff(before, after) is None

    def test_a_real_nested_change_still_diffs(self):
        before = self._with_params({"url": "https://x.invalid", "timeout": 30})
        after = self._with_params({"timeout": 30, "url": "https://y.invalid"})
        diff = definition_diff(before, after)
        assert diff is not None
        assert "y.invalid" in diff["patch"]

    def test_the_yaml_itself_is_ordered(self):
        yaml_text = definition_to_yaml(
            self._with_params({"url": "u", "method": "GET", "timeout": 30})
        )
        keys = [line.strip().split(":")[0] for line in yaml_text.splitlines() if "        " in line]
        assert keys == sorted(keys), yaml_text
