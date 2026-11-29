# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step-tag contract as the API models apply it.

Tags are free-typed, so the schema's job is narrow — keep the map small, keep
keys usable as identifiers, keep values printable — and refuse the retired
shapes: a node that still carries ``labels``, ``phase`` or ``kind`` as a field
of its own is rejected with a message that names the tag to write instead. No
key is reserved and no value is enforced; ``phase`` and ``kind`` are ordinary
tags.
"""

import inspect
from typing import Any

import pytest
from pydantic import ValidationError

from apps.api.schemas import FlowGraphNode, StepDefinition
from packages.core.step_tags import (
    MAX_STEP_TAGS,
    MAX_TAG_KEY_LENGTH,
    MAX_TAG_VALUE_LENGTH,
    StepTagError,
    node_tags,
    parse_step_tags,
    validate_step_tags,
)


def _node(**overrides: Any) -> FlowGraphNode:
    """Build a step node, validating the way the API does.

    ``model_validate`` rather than the constructor: splatting an untyped dict
    into the constructor leaves every other argument matched against Unknown,
    which the strict type check reports on the literals here.
    """
    return FlowGraphNode.model_validate({"id": "s1", "type": "step", "name": "Step", **overrides})


class TestRetiredFieldsAreRejected:
    """A node's phase and kind are keys of its tags map and nothing else.

    Stored definitions were rewritten by migration 053 and bundle import
    upgrades the old shapes on the way in, so nothing that reaches the model
    may still carry them; a client that does is told what to write.
    """

    def test_a_top_level_phase_is_rejected(self):
        with pytest.raises(ValidationError, match="phase is not a step field any more"):
            _node(phase="PREPARE")

    def test_a_top_level_kind_is_rejected(self):
        with pytest.raises(ValidationError, match="kind is not a step field any more"):
            _node(kind="CHECK")

    def test_a_labels_map_is_rejected(self):
        with pytest.raises(ValidationError, match="labels is not a step field any more"):
            _node(labels={"env": "prod"})

    def test_the_message_names_the_tag_to_write(self):
        with pytest.raises(ValidationError, match=r"write it as the tag phase=\.\.\."):
            _node(phase="PREPARE")
        with pytest.raises(ValidationError, match=r"write it as the tag kind=\.\.\."):
            _node(kind="CHECK")
        with pytest.raises(ValidationError, match="write the map as tags"):
            _node(labels={})

    def test_a_null_retired_field_is_still_rejected(self):
        """The key is the problem, not the value.

        An old bundle's ``phase: None`` is upgraded on import and never reaches
        the model; a client sending it is using a shape that no longer exists.
        """
        with pytest.raises(ValidationError, match="not a step field any more"):
            _node(phase=None)
        with pytest.raises(ValidationError, match="not a step field any more"):
            _node(kind=None, labels={})

    def test_an_explicit_tags_map_does_not_excuse_a_retired_field(self):
        with pytest.raises(ValidationError, match="kind is not a step field any more"):
            _node(tags={"phase": "VERIFY"}, kind="CHECK")

    def test_step_definition_rejects_the_same_way(self):
        with pytest.raises(ValidationError, match="phase is not a step field any more"):
            StepDefinition.model_validate(
                {"step_id": "s1", "name": "Step", "handler": "general.noop", "phase": "VERIFY"}
            )

    def test_phase_and_kind_live_only_in_tags(self):
        node = _node(tags={"phase": "PREPARE", "kind": "CHECK"})

        assert node.tags == {"phase": "PREPARE", "kind": "CHECK"}
        dumped = node.model_dump()
        assert "phase" not in dumped
        assert "kind" not in dumped
        assert "labels" not in dumped


class TestNoVocabulary:
    """Phase and kind are conventional keys, not an enumeration."""

    def test_phase_accepts_any_value(self):
        node = _node(tags={"phase": "rollout"})

        assert node.tags == {"phase": "rollout"}

    def test_kind_accepts_any_value(self):
        node = _node(tags={"kind": "reboot"})

        assert node.tags == {"kind": "reboot"}

    def test_the_cap_counts_every_key(self):
        """Twelve tags plus phase and kind would be fourteen on the node."""
        with pytest.raises(ValidationError, match="at most"):
            _node(tags={"phase": "VERIFY", "kind": "CHECK", **{f"k{i}": "v" for i in range(11)}})

    def test_the_cap_is_reachable(self):
        node = _node(tags={f"k{i}": "v" for i in range(MAX_STEP_TAGS)})

        assert len(node.tags) == MAX_STEP_TAGS


class TestNodeTagsReadPath:
    """``node_tags`` reads ``node['tags']`` and nothing else, leniently."""

    def test_only_the_tags_map_is_read(self):
        node = {
            "tags": {"env": "prod"},
            "labels": {"team": "net"},
            "phase": "VERIFY",
            "kind": "CHECK",
        }

        assert node_tags(node) == {"env": "prod"}

    def test_no_map_is_an_empty_map(self):
        assert node_tags({}) == {}
        assert node_tags({"tags": None}) == {}
        assert node_tags({"tags": ["env=prod"]}) == {}
        assert node_tags({"phase": "VERIFY", "kind": "CHECK"}) == {}

    def test_values_are_rendered_not_validated(self):
        """The read path never fails a stored definition; None is absence."""
        node = {"tags": {"retries": 3, "canary": True, "gone": None, 1: "x"}}

        assert node_tags(node) == {"retries": "3", "canary": "true", "1": "x"}

    def test_the_cap_is_the_authors_limit_everywhere(self):
        """One ceiling: nothing folds, so nothing needs room above the author's limit."""
        tags = {f"k{i}": "v" for i in range(MAX_STEP_TAGS + 1)}
        with pytest.raises(StepTagError, match=f"at most {MAX_STEP_TAGS} tags"):
            parse_step_tags(tags)
        for reader in (parse_step_tags, validate_step_tags):
            assert "max_tags" not in inspect.signature(reader).parameters


class TestTagShape:
    """What a tag may be."""

    def test_scalars_become_strings(self):
        assert parse_step_tags({"retries": 3, "canary": True, "ratio": 1.5}) == {
            "retries": "3",
            "canary": "true",
            "ratio": "1.5",
        }

    def test_the_node_coerces_scalars_the_same_way(self):
        """One contract both ways in: the model must not be stricter than the parser."""
        node = _node(tags={"retries": 3, "canary": True, "ratio": 1.5})

        assert node.tags == {"retries": "3", "canary": "true", "ratio": "1.5"}

    def test_keys_that_stringify_alike_are_rejected(self):
        """YAML allows `1` and `"1"` side by side; one must not swallow the other."""
        with pytest.raises(StepTagError, match="given twice"):
            parse_step_tags({1: "first", "1": "second"})

    def test_the_node_rejects_the_same_collision(self):
        with pytest.raises(ValidationError, match="given twice"):
            _node(tags={1: "first", "1": "second"})

    def test_a_scalar_key_is_still_accepted_on_its_own(self):
        assert parse_step_tags({1: "first"}) == {"1": "first"}

    def test_nested_values_are_rejected(self):
        with pytest.raises(StepTagError, match="flat key=value map"):
            parse_step_tags({"env": {"name": "prod"}})

    def test_the_node_rejects_nested_values(self):
        with pytest.raises(ValidationError, match="flat key=value map"):
            _node(tags={"env": {"name": "prod"}})

    def test_a_non_map_is_rejected_by_the_node(self):
        with pytest.raises(ValidationError):
            _node(tags=["env=prod"])

    def test_a_key_must_look_like_an_identifier(self):
        with pytest.raises(StepTagError, match="must start with a letter or digit"):
            parse_step_tags({"my key": "x"})

    @pytest.mark.parametrize(
        "tags,match",
        [
            ({f"k{i}": "v" for i in range(MAX_STEP_TAGS + 1)}, "at most"),
            ({"k" * (MAX_TAG_KEY_LENGTH + 1): "v"}, "longer than"),
            ({"env": "v" * (MAX_TAG_VALUE_LENGTH + 1)}, "longer than"),
            ({"env": "pro\x07d"}, "control characters"),
        ],
    )
    def test_oversized_or_unprintable_tags_are_rejected(self, tags, match):
        with pytest.raises(StepTagError, match=match):
            parse_step_tags(tags)
        with pytest.raises(ValidationError, match=match):
            _node(tags=tags)

    def test_an_empty_value_is_kept(self):
        """`key=` round-trips through the chip editor as an empty-string tag."""
        assert parse_step_tags({"draft": ""}) == {"draft": ""}
        assert _node(tags={"draft": ""}).tags == {"draft": ""}

    def test_no_tags_is_an_empty_map(self):
        assert parse_step_tags(None) == {}
        assert _node().tags == {}
        assert _node(tags=None).tags == {}
