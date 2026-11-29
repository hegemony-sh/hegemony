# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for contract-aware input resolution and compiler condition handling.

Covers:
- resolver: visible_when/enabled_when/required_when skip semantics, defaults,
  bool absent-key semantics, unknown-operator fail-open.
- compiler: role-only device fields appear in section layout; duplicate
  condition edges warn deterministically (first edge wins).
"""

from __future__ import annotations

import pytest

from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
    ConditionExpression,
    EdgeRelation,
    InterfaceEdge,
    InterfaceGraph,
    InterfaceNode,
    InterfaceNodeData,
)
from apps.api.services.flow_interface import compile_interface_graph, get_registry
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.resolver import (
    _eval_condition,
    resolve_contract_inputs,
)
from packages.core.enums import (
    InterfaceEdgeSemanticType,
    InterfaceNodeKind,
    InterfaceProblemSeverity,
)


def _contract(fields: dict[str, CompiledField]) -> CompiledInterfaceContract:
    return CompiledInterfaceContract(
        version=1,
        sections=[
            CompiledSection(id="_default", title="", rows=[CompiledRow(field_ids=list(fields))])
        ],
        fields=fields,
    )


def _ctx() -> RequestContext:
    return RequestContext(user_subject="tester", user_roles=["operator"], db=None)


# ── Resolver: condition semantics ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolver_skips_invisible_field_and_drops_its_value():
    contract = _contract(
        {
            "mode": CompiledField(type="core.text", label="Mode"),
            "extra": CompiledField(
                type="core.text",
                label="Extra",
                visible_when=ConditionExpression(field_id="mode", operator="eq", value="advanced"),
            ),
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"mode": "simple", "extra": "injected"},
        _ctx(),
        get_registry(),
    )
    assert errors == []
    # The hidden field is skipped entirely — its submitted value must not
    # appear in resolved inputs.
    assert "extra" not in resolved
    assert resolved["mode"] == "simple"


@pytest.mark.asyncio
async def test_resolver_resolves_visible_conditional_field():
    contract = _contract(
        {
            "mode": CompiledField(type="core.text", label="Mode"),
            "extra": CompiledField(
                type="core.text",
                label="Extra",
                visible_when=ConditionExpression(field_id="mode", operator="eq", value="advanced"),
            ),
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"mode": "advanced", "extra": "tuning"},
        _ctx(),
        get_registry(),
    )
    assert errors == []
    assert resolved["extra"] == "tuning"


@pytest.mark.asyncio
async def test_resolver_skips_disabled_field():
    contract = _contract(
        {
            "locked": CompiledField(type="core.bool", label="Locked"),
            "value": CompiledField(
                type="core.text",
                label="Value",
                enabled_when=ConditionExpression(field_id="locked", operator="falsy"),
            ),
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"locked": True, "value": "should-be-dropped"},
        _ctx(),
        get_registry(),
    )
    assert errors == []
    assert "value" not in resolved


@pytest.mark.asyncio
async def test_resolver_required_when_overrides_static_required():
    contract = _contract(
        {
            "notify": CompiledField(type="core.bool", label="Notify"),
            "email": CompiledField(
                type="core.text",
                label="Email",
                required=False,
                required_when=ConditionExpression(field_id="notify", operator="truthy"),
            ),
        }
    )
    _, errors, _ = await resolve_contract_inputs(contract, {"notify": True}, _ctx(), get_registry())
    assert any("email" in e for e in errors)

    _, errors, _ = await resolve_contract_inputs(
        contract, {"notify": False}, _ctx(), get_registry()
    )
    assert errors == []


@pytest.mark.asyncio
async def test_resolver_applies_default_and_none_for_absent_optional():
    contract = _contract(
        {
            "with_default": CompiledField(
                type="core.text", label="With default", required=False, default_value="dflt"
            ),
            "optional": CompiledField(type="core.text", label="Optional", required=False),
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(contract, {}, _ctx(), get_registry())
    assert errors == []
    assert resolved["with_default"] == "dflt"
    assert resolved["optional"] is None


@pytest.mark.asyncio
async def test_resolver_seeds_conditions_from_defaulted_fields():
    contract = _contract(
        {
            "advanced": CompiledField(
                type="core.bool",
                label="Advanced",
                required=False,
                default_value=True,
            ),
            "details": CompiledField(
                type="core.text",
                label="Details",
                required=True,
                visible_when=ConditionExpression(
                    field_id="advanced", operator="truthy", value=None
                ),
            ),
        }
    )

    _, errors, _ = await resolve_contract_inputs(contract, {}, _ctx(), get_registry())
    assert any("details" in e for e in errors)


@pytest.mark.asyncio
async def test_resolver_bool_absent_key_means_false():
    contract = _contract({"flag": CompiledField(type="core.bool", label="Flag", required=True)})
    resolved, errors, _ = await resolve_contract_inputs(contract, {}, _ctx(), get_registry())
    assert errors == []
    assert resolved["flag"] is False


@pytest.mark.asyncio
async def test_resolver_treats_explicit_null_bool_as_absent_for_conditions():
    contract = _contract(
        {
            "advanced": CompiledField(
                type="core.bool",
                label="Advanced",
                required=False,
                default_value=True,
            ),
            "details": CompiledField(
                type="core.text",
                label="Details",
                required=False,
                required_when=ConditionExpression(
                    field_id="advanced", operator="truthy", value=None
                ),
            ),
        }
    )

    _, errors, _ = await resolve_contract_inputs(
        contract,
        {"advanced": None},
        _ctx(),
        get_registry(),
    )

    assert any("details" in e for e in errors)


def test_eval_condition_unknown_operator_fails_open():
    # Unknown operators must not silently drop a field from resolution: the
    # condition evaluates true (field stays visible/required as authored).
    cond = ConditionExpression(field_id="x", operator="truthy", value=None)
    object.__setattr__(cond, "operator", "someday_op")
    assert _eval_condition(cond, {"x": "anything"}) is True


# ── Compiler: role-only device fields & duplicate condition edges ─────────────


def test_role_only_device_field_appears_in_section_layout():
    graph = InterfaceGraph(
        nodes=[
            InterfaceNode(
                id="sec1",
                kind=InterfaceNodeKind.SECTION,
                position_x=0,
                position_y=0,
                data=InterfaceNodeData(label="Targets"),
            ),
            InterfaceNode(
                id="dev1",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=10,
                position_y=10,
                data=InterfaceNodeData(
                    field_type="inventory.device",
                    label="Switch",
                    config={"role": "switch", "option_source": {"kind": "inventory.devices"}},
                ),
            ),
        ],
        edges=[],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not any(p.severity == InterfaceProblemSeverity.ERROR for p in problems)
    # The field id falls back to the role; it must be listed in the section
    # layout, not just in contract.fields.
    assert "switch" in contract.fields
    section = next(s for s in contract.sections if s.id == "sec1")
    assert any("switch" in row.field_ids for row in section.rows)


def test_invalid_parent_id_warns_and_falls_back_to_default_section():
    graph = InterfaceGraph(
        nodes=[
            InterfaceNode(
                id="f1",
                kind=InterfaceNodeKind.FIELD,
                parent_id="missing-section",
                position_x=10,
                position_y=10,
                data=InterfaceNodeData(
                    field_id="hostname",
                    field_type="core.text",
                    label="Hostname",
                ),
            )
        ],
        edges=[],
    )

    contract, problems = compile_interface_graph(graph, get_registry())

    assert any(p.code == "INVALID_FIELD_PARENT" for p in problems)
    default_section = next(s for s in contract.sections if s.id == "_default")
    assert default_section.rows[0].field_ids == ["hostname"]


def test_several_condition_edges_of_one_kind_are_joined():
    def field_node(node_id: str, fid: str, y: float) -> InterfaceNode:
        return InterfaceNode(
            id=node_id,
            kind=InterfaceNodeKind.FIELD,
            position_x=0,
            position_y=y,
            data=InterfaceNodeData(field_id=fid, field_type="core.text", label=fid),
        )

    graph = InterfaceGraph(
        nodes=[
            field_node("a", "alpha", 0),
            field_node("b", "beta", 100),
            field_node("t", "target", 200),
        ],
        edges=[
            InterfaceEdge(
                id="e1",
                source="a",
                target="t",
                relations=[
                    EdgeRelation(
                        semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN, operator="truthy"
                    )
                ],
            ),
            InterfaceEdge(
                id="e2",
                source="b",
                target="t",
                relations=[
                    EdgeRelation(
                        semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN, operator="truthy"
                    )
                ],
            ),
        ],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert problems == []
    # Both edges count: all must hold unless the field says "any".
    visible_when = contract.fields["target"].visible_when
    assert visible_when is not None
    assert visible_when.combinator == "AND"
    assert [c.field_id for c in visible_when.conditions or []] == ["alpha", "beta"]
    assert _eval_condition(visible_when, {"alpha": "x", "beta": "y"}) is True
    assert _eval_condition(visible_when, {"alpha": "x", "beta": ""}) is False

    graph.nodes[2].data.config = {"condition_logic": {"visible_when": "OR"}}
    contract, problems = compile_interface_graph(graph, get_registry())
    assert problems == []
    any_of = contract.fields["target"].visible_when
    assert any_of is not None and any_of.combinator == "OR"
    assert _eval_condition(any_of, {"alpha": "x", "beta": ""}) is True
    assert _eval_condition(any_of, {"alpha": "", "beta": ""}) is False

    graph.nodes[2].data.config = {"condition_logic": {"visible_when": "XOR"}}
    _, problems = compile_interface_graph(graph, get_registry())
    assert [p.code for p in problems] == ["INVALID_FIELD_DEFINITION"]


@pytest.mark.asyncio
async def test_a_field_hidden_by_one_of_two_conditions_is_dropped():
    def node(node_id: str, fid: str) -> InterfaceNode:
        return InterfaceNode(
            id=node_id,
            kind=InterfaceNodeKind.FIELD,
            position_x=0,
            position_y=0,
            data=InterfaceNodeData(field_id=fid, field_type="core.text", label=fid),
        )

    def edge(edge_id: str, source: str, value: str) -> InterfaceEdge:
        return InterfaceEdge(
            id=edge_id,
            source=source,
            target="t",
            relations=[
                EdgeRelation(
                    semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN,
                    operator="eq",
                    value=value,
                )
            ],
        )

    graph = InterfaceGraph(
        nodes=[node("p", "platform"), node("m", "mode"), node("t", "image")],
        edges=[edge("e1", "p", "cat9k"), edge("e2", "m", "upgrade")],
    )
    contract, _ = compile_interface_graph(graph, get_registry())
    ctx = RequestContext(user_subject="tester")

    both, errors, _ = await resolve_contract_inputs(
        contract, {"platform": "cat9k", "mode": "upgrade", "image": "a.bin"}, ctx, get_registry()
    )
    one, _, _ = await resolve_contract_inputs(
        contract, {"platform": "cat9k", "mode": "audit", "image": "a.bin"}, ctx, get_registry()
    )

    assert errors == []
    assert both["image"] == "a.bin"
    assert "image" not in one


def test_unsupported_edge_relation_loads_and_warns():
    """Stored graphs with retired relation types still load; the compiler
    skips the relation with a warning instead of rejecting the graph."""
    graph = InterfaceGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "a",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"field_id": "alpha", "field_type": "core.text", "label": "Alpha"},
                },
                {
                    "id": "b",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 100,
                    "data": {"field_id": "beta", "field_type": "core.text", "label": "Beta"},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "a",
                    "target": "b",
                    "relations": [{"semantic_type": "computed_value"}],
                }
            ],
        }
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    unsupported = [p for p in problems if p.code == "UNSUPPORTED_EDGE_RELATION"]
    assert len(unsupported) == 1
    assert unsupported[0].severity == InterfaceProblemSeverity.WARNING
    assert not any(p.severity == InterfaceProblemSeverity.ERROR for p in problems)
    # The relation has no runtime effect.
    assert contract.fields["beta"].visible_when is None


@pytest.mark.asyncio
async def test_condition_edge_from_device_target_field_uses_selections():
    """A condition edge sourced from a device-target field is honoured.

    Device-target fields route to ``related_targets`` and are never resolved as
    inputs, but their selection still drives conditions (e.g. "enable this field
    once a device is selected"). The resolver evaluates such conditions against
    ``target_selections`` so the behaviour matches the UI form renderer.
    """
    graph = InterfaceGraph.model_validate(
        {
            "nodes": [
                {
                    "id": "dev",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {
                        "field_type": "inventory.device",
                        "label": "Default role",
                        "config": {
                            "role": "default",
                            "option_source": {"kind": "inventory.devices"},
                        },
                    },
                },
                {
                    "id": "vlan",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 100,
                    "data": {
                        "field_id": "vlan_id",
                        "field_type": "core.number",
                        "label": "VLAN ID",
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "dev",
                    "target": "vlan",
                    "relations": [{"semantic_type": "enabled_when"}],
                }
            ],
        }
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not any(p.severity == InterfaceProblemSeverity.ERROR for p in problems)
    # The condition compiles normally, keyed off the device field id.
    assert contract.fields["vlan_id"].enabled_when is not None
    assert contract.fields["vlan_id"].enabled_when.field_id == "default"

    # With a device selected, the enabled_when condition is satisfied and the
    # field resolves, even though the device field itself is not an input.
    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"vlan_id": 79},
        _ctx(),
        get_registry(),
        target_selections={"default": ["00000000-0000-0000-0000-000000000001"]},
    )
    assert errors == []
    assert resolved["vlan_id"] == 79

    # With no device selected, the field is disabled and its value is dropped.
    resolved_empty, errors_empty, _ = await resolve_contract_inputs(
        contract,
        {"vlan_id": 79},
        _ctx(),
        get_registry(),
        target_selections={"default": []},
    )
    assert errors_empty == []
    assert "vlan_id" not in resolved_empty


# ── Enum membership (core.static) ─────────────────────────────────────────────


def _static_enum(field_type: str, values: list[str], *, required: bool = False) -> CompiledField:
    return CompiledField(
        type=field_type,
        label="Choice",
        required=required,
        config={
            "option_source": {
                "kind": "core.static",
                "static_options": [{"value": v, "label": v.title()} for v in values],
            }
        },
    )


@pytest.mark.asyncio
async def test_enum_rejects_value_outside_static_options():
    contract = _contract({"env": _static_enum("core.enum", ["dev", "prod"])})

    _, errors, _ = await resolve_contract_inputs(
        contract, {"env": "staging"}, _ctx(), get_registry()
    )
    assert any("env" in e for e in errors)

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"env": "prod"}, _ctx(), get_registry()
    )
    assert errors == []
    assert resolved["env"] == "prod"


@pytest.mark.asyncio
async def test_multi_enum_rejects_any_value_outside_static_options():
    contract = _contract({"tags": _static_enum("core.multi_enum", ["a", "b", "c"])})

    _, errors, _ = await resolve_contract_inputs(
        contract, {"tags": ["a", "z"]}, _ctx(), get_registry()
    )
    assert any("tags" in e for e in errors)

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"tags": ["a", "b"]}, _ctx(), get_registry()
    )
    assert errors == []
    assert resolved["tags"] == ["a", "b"]


@pytest.mark.asyncio
async def test_enum_with_dynamic_source_is_not_membership_checked():
    # Dynamic sources (e.g. inventory.devices) cannot be validated cheaply, so
    # any value passes through — documented behaviour, asserted here.
    contract = _contract(
        {
            "device": CompiledField(
                type="core.enum",
                label="Device",
                config={"option_source": {"kind": "inventory.devices"}},
            )
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"device": "anything"}, _ctx(), get_registry()
    )
    assert errors == []
    assert resolved["device"] == "anything"


# ── Condition semantics aligned with the client ───────────────────────────────


def test_eval_condition_in_uses_set_overlap_for_array_sources():
    cond = ConditionExpression(field_id="roles", operator="in", value=["admin", "ops"])
    # A multi-select source value is a list — overlap, not list-membership.
    assert _eval_condition(cond, {"roles": ["ops"]}) is True
    assert _eval_condition(cond, {"roles": ["viewer"]}) is False
    # Scalar source still works.
    assert _eval_condition(cond, {"roles": "admin"}) is True


def test_eval_condition_not_in_is_negated_overlap():
    cond = ConditionExpression(field_id="roles", operator="not_in", value=["admin"])
    assert _eval_condition(cond, {"roles": ["ops"]}) is True
    assert _eval_condition(cond, {"roles": ["admin"]}) is False


@pytest.mark.parametrize("op", ["gt", "lt", "gte", "lte"])
def test_eval_condition_numeric_missing_value_is_false_not_zero(op):
    # Previously empty/missing coerced to 0, so e.g. `lt 5` was spuriously true.
    cond = ConditionExpression(field_id="n", operator=op, value=5)
    assert _eval_condition(cond, {"n": ""}) is False
    assert _eval_condition(cond, {}) is False


def test_eval_condition_numeric_still_compares_real_numbers():
    assert (
        _eval_condition(ConditionExpression(field_id="n", operator="gt", value=5), {"n": 7}) is True
    )
    assert (
        _eval_condition(ConditionExpression(field_id="n", operator="lte", value=5), {"n": "5"})
        is True
    )


# ── Compiler hardening (field-id format, condition cycles) ────────────────────


def _text_field(node_id: str, fid: str) -> InterfaceNode:
    return InterfaceNode(
        id=node_id,
        kind=InterfaceNodeKind.FIELD,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(field_id=fid, field_type="core.text", label=fid),
    )


def test_invalid_field_id_format_warns_without_error():
    graph = InterfaceGraph(nodes=[_text_field("f1", "bad id")], edges=[])
    contract, problems = compile_interface_graph(graph, get_registry())
    # Non-breaking: warns but still compiles.
    assert not any(p.severity == InterfaceProblemSeverity.ERROR for p in problems)
    assert any(p.code == "INVALID_FIELD_ID_FORMAT" for p in problems)
    assert "bad id" in contract.fields


def test_circular_condition_dependency_warns():
    visible = EdgeRelation(semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN, operator="truthy")
    graph = InterfaceGraph(
        nodes=[_text_field("na", "a"), _text_field("nb", "b")],
        edges=[
            InterfaceEdge(id="e1", source="na", target="nb", relations=[visible]),
            InterfaceEdge(id="e2", source="nb", target="na", relations=[visible]),
        ],
    )
    _, problems = compile_interface_graph(graph, get_registry())
    assert any(p.code == "CIRCULAR_CONDITION_DEPENDENCY" for p in problems)


@pytest.mark.asyncio
async def test_resolver_hidden_field_value_still_seeds_downstream_conditions():
    # Pinned, client-mirrored behaviour: 'a' is hidden (so dropped from the
    # resolved inputs), but its submitted value still drives 'b'’s visibility.
    # Changing this must be done symmetrically on the client (see
    # build_condition_base docstring).
    contract = _contract(
        {
            "mode": CompiledField(type="core.text", label="Mode"),
            "a": CompiledField(
                type="core.text",
                label="A",
                visible_when=ConditionExpression(field_id="mode", operator="eq", value="advanced"),
            ),
            "b": CompiledField(
                type="core.text",
                label="B",
                visible_when=ConditionExpression(field_id="a", operator="eq", value="yes"),
            ),
        }
    )
    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"mode": "basic", "a": "yes", "b": "kept"}, _ctx(), get_registry()
    )
    assert errors == []
    assert "a" not in resolved  # hidden → dropped from inputs
    assert resolved["b"] == "kept"  # but a’s value still made b visible


@pytest.mark.asyncio
async def test_multi_enum_count_rule_via_resolver():
    contract = _contract(
        {
            "tags": CompiledField(
                type="core.multi_enum",
                label="Tags",
                config={
                    "validations": [
                        {"id": "r", "op": "count_gte", "operand": {"kind": "value", "value": 2}}
                    ]
                },
            )
        }
    )

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"tags": ["a", "b"]}, _ctx(), get_registry()
    )
    assert errors == []
    assert resolved["tags"] == ["a", "b"]

    _, errors, _ = await resolve_contract_inputs(contract, {"tags": ["a"]}, _ctx(), get_registry())
    assert any("at least 2" in e for e in errors)

    # An absent optional multi-select is skipped (parity with the client, which
    # submits undefined for an empty selection rather than []).
    resolved, errors, _ = await resolve_contract_inputs(contract, {}, _ctx(), get_registry())
    assert errors == []
    assert resolved["tags"] is None


# ── Notes: display-only, never values ────────────────────────────────────────


def _note_graph(*, text: str = "Check the window first.", edges=None) -> InterfaceGraph:
    return InterfaceGraph(
        nodes=[
            InterfaceNode(
                id="host_node",
                kind=InterfaceNodeKind.FIELD,
                data=InterfaceNodeData(field_id="host", field_type="core.text", label="Host"),
            ),
            InterfaceNode(
                id="tip",
                kind=InterfaceNodeKind.NOTE,
                position_y=-100,
                data=InterfaceNodeData(description=text),
            ),
        ],
        edges=edges or [],
    )


@pytest.mark.asyncio
async def test_notes_never_become_resolved_inputs():
    contract, problems = compile_interface_graph(_note_graph(), get_registry())
    assert not [p for p in problems if p.severity == InterfaceProblemSeverity.ERROR]
    assert set(contract.notes) == {"tip"}

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"host": "r1", "tip": "smuggled"}, _ctx(), get_registry()
    )
    assert errors == []
    assert resolved == {"host": "r1"}


def test_empty_note_warns():
    _, problems = compile_interface_graph(_note_graph(text="   "), get_registry())
    (problem,) = [p for p in problems if p.code == "EMPTY_NOTE"]
    assert problem.severity == InterfaceProblemSeverity.WARNING
    assert problem.node_id == "tip"


def test_edge_to_a_note_warns_and_is_ignored():
    edge = InterfaceEdge(
        id="e1",
        source="host_node",
        target="tip",
        relations=[
            EdgeRelation(semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN, operator="truthy")
        ],
    )
    contract, problems = compile_interface_graph(_note_graph(edges=[edge]), get_registry())
    (problem,) = [p for p in problems if p.code == "NOTE_EDGE_IGNORED"]
    assert problem.severity == InterfaceProblemSeverity.WARNING
    assert problem.edge_id == "e1"
    assert contract.fields["host"].visible_when is None
