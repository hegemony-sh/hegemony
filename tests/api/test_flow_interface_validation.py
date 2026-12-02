# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for per-field validation in the Flow Interface Builder."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
)
from apps.api.services.flow_interface import get_registry
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.flow_interface.validation import (
    _eval_window,
    is_safe_regex_pattern,
    ops_for_type,
    validate_field_value,
    validate_rule_definitions,
)
from packages.core.time_window import normalize_time_window


def _rule(op, *, value=None, field_id=None, ref=None, operand2_value=None, message=None):
    rule: dict = {"id": "r", "op": op}
    if value is not None or field_id is not None or ref is not None:
        if field_id is not None:
            rule["operand"] = {"kind": "field", "field_id": field_id}
        elif ref is not None:
            rule["operand"] = {"kind": "variable", "ref": ref}
        else:
            rule["operand"] = {"kind": "value", "value": value}
    if operand2_value is not None:
        rule["operand2"] = {"kind": "value", "value": operand2_value}
    if message is not None:
        rule["message"] = message
    return rule


# ── Catalog ───────────────────────────────────────────────────────────────────


def test_ops_for_type_number_and_text():
    assert "gt" in ops_for_type("core.number")
    assert "mod_eq" in ops_for_type("core.number")
    assert "regex" in ops_for_type("core.text")
    assert ops_for_type("core.bool") == {}


# ── Definition validation ─────────────────────────────────────────────────────


def test_validate_rule_definitions_accepts_valid():
    cfg = {"validations": [_rule("gt", value=0), _rule("lte", value=10)]}
    assert validate_rule_definitions("core.number", cfg) == []


def test_validate_rule_definitions_unknown_op():
    cfg = {"validations": [{"id": "r", "op": "nope"}]}
    errs = validate_rule_definitions("core.number", cfg)
    assert any("unknown operator" in e for e in errs)


def test_validate_rule_definitions_bad_regex():
    cfg = {"validations": [_rule("regex", value="(")]}
    errs = validate_rule_definitions("core.text", cfg)
    assert any("invalid regex" in e for e in errs)


def test_validate_rule_definitions_rejects_unsafe_regex():
    cfg = {"validations": [_rule("regex", value="(a+)+$")]}
    errs = validate_rule_definitions("core.text", cfg)
    assert any("unsafe regex" in e for e in errs)


def test_validate_rule_definitions_rejects_secret_ref():
    cfg = {"validations": [_rule("eq", ref="{{ secret('a/b') }}")]}
    errs = validate_rule_definitions("core.text", cfg)
    assert any("secret/env/file" in e for e in errs)


def test_validate_rule_definitions_unary_takes_no_operand():
    cfg = {"validations": [{"id": "r", "op": "is_lower", "operand": {"kind": "value", "value": 1}}]}
    errs = validate_rule_definitions("core.text", cfg)
    assert any("does not take an operand" in e for e in errs)


# ── Number runtime evaluation ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "op,operand,value,ok",
    [
        ("gt", 0, 5, True),
        ("gt", 0, -1, False),
        ("gte", 5, 5, True),
        ("lt", 10, 10, False),
        ("lte", 10, 10, True),
        ("ne", 3, 3, False),
        ("eq", 3, 3, True),
    ],
)
def test_number_comparisons(op, operand, value, ok):
    cfg = {"validations": [_rule(op, value=operand)]}
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=value, values={}, variables={}
    )
    assert (errors == []) is ok


def test_number_mod_eq():
    cfg = {"validations": [_rule("mod_eq", value=2, operand2_value=0)]}
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=4, values={}, variables={})
        == []
    )
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=5, values={}, variables={})
        != []
    )


def test_number_mod_eq_rejects_non_canonical_remainder():
    cfg = {"validations": [_rule("mod_eq", value=2, operand2_value=3)]}
    errors = validate_field_value(
        field_type="core.number",
        config=cfg,
        value=1,
        values={},
        variables={},
    )

    assert errors == ["Must satisfy value % 2 == 3"]


def test_number_field_reference():
    cfg = {"validations": [_rule("lte", field_id="max")]}
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=5, values={"max": 10}, variables={}
        )
        == []
    )
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=15, values={"max": 10}, variables={}
        )
        != []
    )


def test_number_variable_reference():
    cfg = {"validations": [_rule("lte", ref="{{ vars.limit }}")]}
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=5, values={}, variables={"limit": 10}
        )
        == []
    )
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=99, values={}, variables={"limit": 10}
        )
        != []
    )


# ── Text runtime evaluation ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "op,operand,value,ok",
    [
        ("regex", r"^vlan-\d+$", "vlan-10", True),
        ("regex", r"^vlan-\d+$", "x", False),
        ("not_regex", r"\s", "nospace", True),
        ("starts_with", "vl", "vlan", True),
        ("ends_with", "an", "vlan", True),
        ("contains", "la", "vlan", True),
        ("not_contains", "z", "vlan", True),
        ("len_lte", 4, "vlan", True),
        ("len_gt", 4, "vlan", False),
        ("allowed_chars", "abcdefghijklmnopqrstuvwxyz-0123456789", "vlan-1", True),
        ("forbidden_chars", " ", "no space", False),
    ],
)
def test_text_comparisons(op, operand, value, ok):
    cfg = {"validations": [_rule(op, value=operand)]}
    errors = validate_field_value(
        field_type="core.text", config=cfg, value=value, values={}, variables={}
    )
    assert (errors == []) is ok


@pytest.mark.parametrize(
    "op,value,ok",
    [
        ("is_lower", "abc", True),
        ("is_lower", "Abc", False),
        ("is_upper", "ABC", True),
        ("single_line", "one line", True),
        ("single_line", "two\nlines", False),
        ("multi_line", "two\nlines", True),
    ],
)
def test_text_unary(op, value, ok):
    cfg = {"validations": [_rule(op)]}
    errors = validate_field_value(
        field_type="core.text", config=cfg, value=value, values={}, variables={}
    )
    assert (errors == []) is ok


def test_runtime_regex_operand_fails_closed_when_invalid():
    cfg = {"validations": [_rule("regex", ref="{{ vars.pattern }}")]}
    errors = validate_field_value(
        field_type="core.text",
        config=cfg,
        value="abc",
        values={},
        variables={"pattern": "("},
    )

    assert errors == ["Invalid regex pattern /(/"]


@pytest.mark.parametrize(
    "pattern,safe",
    [
        ("^[a-z0-9_-]+$", True),
        ("(abc)+", True),
        ("a{1,3}b", True),
        ("(a+)+$", False),  # nested quantifier — classic catastrophic backtracking
        ("(a|aa)+$", False),  # alternation under a quantified group
        ("(x+x+)+y", False),
        (r"(\w+)\1", False),  # backreference
        ("(?<=foo)bar", False),  # lookbehind
        ("a" * 257, False),  # exceeds length cap
        ("(?:ab)+c", True),  # the ? of (?: opens a group, it repeats nothing
        (r"\\(?:ab)+c", True),  # an escaped backslash, then a real group
        # After an escaped \( the ? repeats it, so these quantify a quantifier.
        (r"^(\(?\(?)+$", False),
        (r"(x\(?)*y", False),
    ],
)
def test_is_safe_regex_pattern(pattern, safe):
    assert is_safe_regex_pattern(pattern) is safe


def test_runtime_fails_closed_for_unsafe_regex_literal():
    # A valid but catastrophic pattern must NOT be executed on the request
    # thread; the rule fails closed instead of hanging or silently passing.
    cfg = {"validations": [_rule("regex", value="(a+)+$")]}
    errors = validate_field_value(
        field_type="core.text",
        config=cfg,
        value="a" * 40 + "!",  # would backtrack catastrophically if executed
        values={},
        variables={},
    )
    assert errors == ["Unsafe regex pattern /(a+)+$/"]


def test_runtime_fails_closed_for_unsafe_regex_variable():
    cfg = {"validations": [_rule("regex", ref="{{ vars.pattern }}")]}
    errors = validate_field_value(
        field_type="core.text",
        config=cfg,
        value="a" * 40 + "!",
        values={},
        variables={"pattern": "(a+)+$"},
    )

    assert errors == ["Unsafe regex pattern /(a+)+$/"]


def test_runtime_enforces_safe_regex():
    cfg = {"validations": [_rule("regex", value="^[a-z]+$")]}
    assert (
        validate_field_value(
            field_type="core.text", config=cfg, value="abc", values={}, variables={}
        )
        == []
    )
    assert validate_field_value(
        field_type="core.text", config=cfg, value="ABC", values={}, variables={}
    ) == ["Must match pattern /^[a-z]+$/"]


def test_custom_message_used():
    cfg = {"validations": [_rule("gt", value=0, message="Positive only!")]}
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=-1, values={}, variables={}
    )
    assert errors == ["Positive only!"]


# ── Grouped AND/OR/NOT logic ──────────────────────────────────────────────────


def _group(combinator, children, *, message=None):
    grp: dict = {"id": "g", "combinator": combinator, "children": children}
    if message is not None:
        grp["message"] = message
    return grp


def test_legacy_flat_list_is_implicit_and():
    # A flat list keeps the legacy behaviour: every rule must pass.
    cfg = {"validations": [_rule("gt", value=0), _rule("lt", value=10)]}
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=5, values={}, variables={})
        == []
    )
    # Two failures collected (AND semantics).
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=20, values={}, variables={}
    )
    assert len(errors) == 1  # only lt fails (gt passes)


def test_and_group_collects_failures():
    cfg = {"validations": _group("AND", [_rule("gt", value=0), _rule("lt", value=10)])}
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=-5, values={}, variables={}
    )
    assert len(errors) == 1  # only gt fails


def test_or_group_passes_if_any_child_passes():
    cfg = {"validations": _group("OR", [_rule("eq", value=100), _rule("eq", value=200)])}
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=200, values={}, variables={}
        )
        == []
    )


def test_or_group_fails_with_composed_message():
    cfg = {"validations": _group("OR", [_rule("eq", value=100), _rule("eq", value=200)])}
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=5, values={}, variables={}
    )
    assert len(errors) == 1
    assert "at least one" in errors[0]


def test_or_group_message_override():
    cfg = {
        "validations": _group(
            "OR", [_rule("eq", value=100), _rule("eq", value=200)], message="Pick 100 or 200"
        )
    }
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=5, values={}, variables={}
    )
    assert errors == ["Pick 100 or 200"]


def test_not_group_single_child():
    # NOT(eq 0): valid for any value != 0, invalid for 0.
    cfg = {"validations": _group("NOT", [_rule("eq", value=0)])}
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=5, values={}, variables={})
        == []
    )
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=0, values={}, variables={}
    )
    assert len(errors) == 1
    assert "not satisfy" in errors[0]


def test_not_group_multi_child_is_negated_and():
    # NOT(gt 0 AND lt 10): fails only when BOTH are true (i.e. 0 < value < 10).
    cfg = {"validations": _group("NOT", [_rule("gt", value=0), _rule("lt", value=10)])}
    assert (
        validate_field_value(
            field_type="core.number", config=cfg, value=50, values={}, variables={}
        )
        == []
    )
    errors = validate_field_value(
        field_type="core.number", config=cfg, value=5, values={}, variables={}
    )
    assert len(errors) == 1
    assert "not satisfy all of" in errors[0]


def test_nested_groups_three_levels():
    # root AND [ gte 1, OR [ NOT[eq 5], eq 7 ] ]
    cfg = {
        "validations": _group(
            "AND",
            [
                _rule("gte", value=1),
                _group("OR", [_group("NOT", [_rule("eq", value=5)]), _rule("eq", value=7)]),
            ],
        )
    }
    # 7 satisfies gte 1 and the OR (eq 7) → valid.
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=7, values={}, variables={})
        == []
    )
    # 5 satisfies gte 1, but NOT[eq 5] fails and eq 7 fails → OR fails → invalid.
    assert (
        validate_field_value(field_type="core.number", config=cfg, value=5, values={}, variables={})
        != []
    )


def test_validate_rule_definitions_accepts_group_tree():
    cfg = {
        "validations": _group("OR", [_rule("gt", value=0), _group("AND", [_rule("lt", value=10)])])
    }
    assert validate_rule_definitions("core.number", cfg) == []


def test_validate_rule_definitions_invalid_combinator():
    cfg = {"validations": _group("XOR", [_rule("gt", value=0)])}
    errs = validate_rule_definitions("core.number", cfg)
    assert any("invalid combinator" in e for e in errs)


def test_validate_rule_definitions_rejects_excessive_nesting():
    # root(1) → AND(2) → AND(3) → AND(4) exceeds the 3-level cap.
    deepest = _group("AND", [_rule("gt", value=0)])
    level3 = _group("AND", [deepest])
    level2 = _group("AND", [level3])
    cfg = {"validations": _group("AND", [level2])}
    errs = validate_rule_definitions("core.number", cfg)
    assert any("nested more than" in e for e in errs)


def test_validate_rule_definitions_allows_three_levels():
    # root(1) → AND(2) → AND(3) is allowed.
    level3 = _group("AND", [_rule("gt", value=0)])
    level2 = _group("AND", [level3])
    cfg = {"validations": _group("AND", [level2])}
    assert validate_rule_definitions("core.number", cfg) == []


# ── Resolver integration (authoritative path) ─────────────────────────────────


def _contract(field_id: str, field: CompiledField) -> CompiledInterfaceContract:
    return CompiledInterfaceContract(
        sections=[CompiledSection(id="s1", title="S", rows=[CompiledRow(field_ids=[field_id])])],
        fields={field_id: field},
    )


@pytest.mark.asyncio
async def test_resolver_runs_validation_and_reports_errors():
    contract = _contract(
        "port",
        CompiledField(
            type="core.number",
            label="Port",
            config={"validations": [_rule("gte", value=1), _rule("lte", value=65535)]},
        ),
    )
    ctx = RequestContext(user_subject="u", db=None)

    resolved, errors, _ = await resolve_contract_inputs(contract, {"port": 80}, ctx, get_registry())
    assert errors == []
    assert resolved["port"] == 80

    _, errors, _ = await resolve_contract_inputs(contract, {"port": 70000}, ctx, get_registry())
    assert any("Port" in e for e in errors)


@pytest.mark.asyncio
async def test_resolver_cross_field_validation():
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(id="s1", title="S", rows=[CompiledRow(field_ids=["min", "max"])])
        ],
        fields={
            "min": CompiledField(type="core.number", label="Min"),
            "max": CompiledField(
                type="core.number",
                label="Max",
                config={"validations": [_rule("gte", field_id="min")]},
            ),
        },
    )
    ctx = RequestContext(user_subject="u", db=None)

    _, errors, _ = await resolve_contract_inputs(
        contract, {"min": 10, "max": 5}, ctx, get_registry()
    )
    assert any("Max" in e for e in errors)

    _, errors, _ = await resolve_contract_inputs(
        contract, {"min": 10, "max": 20}, ctx, get_registry()
    )
    assert errors == []


@pytest.mark.asyncio
async def test_resolver_int_subtype_rejects_float():
    contract = _contract(
        "count",
        CompiledField(type="core.number", label="Count", config={"subtype": "int"}),
    )
    ctx = RequestContext(user_subject="u", db=None)
    _, errors, _ = await resolve_contract_inputs(contract, {"count": 1.5}, ctx, get_registry())
    assert any("integer" in e for e in errors)


@pytest.mark.asyncio
async def test_resolver_rejects_non_finite_number():
    contract = _contract(
        "count",
        CompiledField(type="core.number", label="Count"),
    )
    ctx = RequestContext(user_subject="u", db=None)

    _, errors, _ = await resolve_contract_inputs(contract, {"count": "inf"}, ctx, get_registry())

    assert any("finite number" in e for e in errors)


@pytest.mark.asyncio
async def test_resolver_preserves_scientific_notation_fractional_value():
    contract = _contract(
        "ratio",
        CompiledField(type="core.number", label="Ratio"),
    )
    ctx = RequestContext(user_subject="u", db=None)

    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"ratio": "1e-3"},
        ctx,
        get_registry(),
    )

    assert errors == []
    assert isinstance(resolved["ratio"], float)
    assert resolved["ratio"] == pytest.approx(0.001)


@pytest.mark.asyncio
async def test_resolver_template_value_downgrades_validation_to_warning():
    """A submitted value containing a Jinja template can't be validated at
    submission time, so a failing rule becomes a warning, not an error."""
    contract = _contract(
        "port",
        CompiledField(
            type="core.number",
            label="Port",
            config={"validations": [_rule("lte", value=100)]},
        ),
    )
    ctx = RequestContext(user_subject="u", db=None)

    resolved, errors, warnings = await resolve_contract_inputs(
        contract, {"port": "{{ inputs.dynamic_port }}"}, ctx, get_registry()
    )
    assert errors == []
    assert any("Port" in w for w in warnings)
    # Template passes through unchanged for the worker to render.
    assert resolved["port"] == "{{ inputs.dynamic_port }}"


@pytest.mark.asyncio
async def test_resolver_template_value_downgrades_coercion_to_warning():
    """A non-numeric template in a number field warns instead of erroring."""
    contract = _contract(
        "port",
        CompiledField(type="core.number", label="Port"),
    )
    ctx = RequestContext(user_subject="u", db=None)

    resolved, errors, warnings = await resolve_contract_inputs(
        contract, {"port": "{{ vars.port }}"}, ctx, get_registry()
    )
    assert errors == []
    assert len(warnings) >= 1
    assert resolved["port"] == "{{ vars.port }}"


# ── Enum / multi-select operators ─────────────────────────────────────────────


def test_ops_for_type_enum_and_multi_enum():
    assert set(ops_for_type("core.enum")) == {"eq", "ne"}
    assert set(ops_for_type("core.multi_enum")) == {
        "count_eq",
        "count_gte",
        "count_lte",
        "includes",
        "excludes",
    }


@pytest.mark.parametrize(
    "field_type,op,value",
    [
        ("core.enum", "eq", "prod"),
        ("core.enum", "ne", "prod"),
        ("core.multi_enum", "count_gte", 2),
        ("core.multi_enum", "includes", "a"),
        ("core.multi_enum", "excludes", "a"),
    ],
)
def test_validate_rule_definitions_accepts_new_ops(field_type, op, value):
    assert validate_rule_definitions(field_type, {"validations": [_rule(op, value=value)]}) == []


@pytest.mark.parametrize("field_type", ["core.enum", "core.multi_enum"])
def test_validate_rule_definitions_rejects_unknown_op(field_type):
    errors = validate_rule_definitions(field_type, {"validations": [_rule("regex", value="x")]})
    assert any("unknown operator" in e for e in errors)


def _multi(op, val, selected):
    return validate_field_value(
        field_type="core.multi_enum",
        config={"validations": [_rule(op, value=val)]},
        value=selected,
        values={},
        variables={},
    )


def test_multi_enum_count_ops():
    assert _multi("count_gte", 2, ["a", "b"]) == []
    assert _multi("count_gte", 2, ["a"]) == ["Must select at least 2"]
    assert _multi("count_lte", 2, ["a", "b", "c"]) == ["Must select at most 2"]
    assert _multi("count_eq", 2, ["a", "b"]) == []
    assert _multi("count_eq", 2, ["a"]) == ["Must select exactly 2"]


def test_multi_enum_includes_excludes():
    assert _multi("includes", "a", ["a", "b"]) == []
    assert _multi("includes", "c", ["a", "b"]) == ["Must include 'c'"]
    assert _multi("excludes", "x", ["a", "b"]) == []
    assert _multi("excludes", "a", ["a", "b"]) == ["Must not include 'a'"]


def test_enum_eq_ne_literal_and_cross_field():
    def check(op, *, value, field_value, others):
        return validate_field_value(
            field_type="core.enum",
            config={
                "validations": [
                    _rule(op, **({"field_id": "other"} if others else {"value": value}))
                ]
            },
            value=field_value,
            values={"other": value} if others else {},
            variables={},
        )

    # literal compare
    assert check("eq", value="prod", field_value="prod", others=False) == []
    assert check("ne", value="prod", field_value="prod", others=False) == ["Must not equal 'prod'"]
    # cross-field: must differ from another field's value
    assert check("ne", value="a", field_value="a", others=True) == ["Must not equal 'a'"]
    assert check("ne", value="b", field_value="a", others=True) == []


def test_regex_rule_matches_in_linear_time():
    import time

    cfg = {"validations": [_rule("regex", value="a+" * 12 + "$")]}
    started = time.monotonic()
    errs = validate_field_value(
        field_type="core.text", config=cfg, value="a" * 60_000 + "!", values={}, variables={}
    )
    assert time.monotonic() - started < 1.0
    assert errs and "Must match pattern" in errs[0]
    ok = validate_field_value(
        field_type="core.text", config=cfg, value="a" * 60_000, values={}, variables={}
    )
    assert ok == []


def test_regex_rule_refuses_a_long_value_and_unsupported_syntax():
    long_value = validate_field_value(
        field_type="core.text",
        config={"validations": [_rule("regex", value="a")]},
        value="a" * 70_000,
        values={},
        variables={},
    )
    assert long_value and "too long to check" in long_value[0]
    lookahead = validate_field_value(
        field_type="core.text",
        config={"validations": [_rule("regex", value="a(?=b)")]},
        value="ab",
        values={},
        variables={},
    )
    assert lookahead and "Unsupported regex pattern" in lookahead[0]
    errs = validate_rule_definitions("core.text", {"validations": [_rule("regex", value="a(?=b)")]})
    assert any("unsupported regex" in e for e in errs)


@pytest.mark.parametrize(
    ("pattern", "value", "message"),
    [
        ("a", "a" * 70_000, "too long to check"),
        ("a(?=b)", "ab", "Unsupported regex pattern"),
        ("(a+)+", "a", "Unsafe regex pattern"),
        ("(", "a", "Invalid regex pattern"),
    ],
    ids=["long-value", "unsupported", "unsafe", "invalid"],
)
@pytest.mark.parametrize("combinator", ["NOT", "OR"])
def test_an_unchecked_regex_rule_fails_the_whole_validation(
    pattern: str, value: str, message: str, combinator: str
):
    # A NOT or OR group must not turn a rule that could not run into a pass.
    children = [_rule("regex", value=pattern)]
    if combinator == "OR":
        children.append(_rule("eq", value="no such value"))
    cfg = {"validations": [_group(combinator, children)]}
    errs = validate_field_value(
        field_type="core.text", config=cfg, value=value, values={}, variables={}
    )
    assert len(errs) == 1 and message in errs[0]


def test_not_regex_still_accepts_a_value_that_does_not_match():
    cfg = {"validations": [_group("NOT", [_rule("regex", value="^a")])]}
    assert (
        validate_field_value(field_type="core.text", config=cfg, value="b", values={}, variables={})
        == []
    )
    assert validate_field_value(
        field_type="core.text", config=cfg, value="a", values={}, variables={}
    )


# ── Text formats and maintenance window rules ─────────────────────────────────
#
# The cases live in a file the run form's tests read too
# (apps/ui/e2e/form-rule-parity.spec.ts), so the browser and the server are
# held to the same answers.

_RULE_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "apps/ui/e2e/fixtures/form-rule-cases.json").read_text(
        encoding="utf-8"
    )
)
_FORMAT_CASES = [
    (op, text, expected)
    for op, texts in _RULE_CASES["text_formats"].items()
    for expected, key in ((True, "valid"), (False, "invalid"))
    for text in texts[key]
]


@pytest.mark.parametrize(("op", "text", "expected"), _FORMAT_CASES)
def test_text_format_rules(op, text, expected):
    errors = validate_field_value(
        field_type="core.text",
        config={"validations": [{"id": "r", "op": op}]},
        value=text,
        values={},
        variables={},
    )
    assert (errors == []) is expected
    if not expected:
        assert errors[0].startswith("Must be ")


def test_text_format_rules_are_offered_and_take_no_operand():
    catalog = ops_for_type("core.text")
    assert set(_RULE_CASES["text_formats"]) <= set(catalog)
    assert (
        validate_rule_definitions("core.text", {"validations": [{"id": "r", "op": "is_ip"}]}) == []
    )
    errors = validate_rule_definitions("core.text", {"validations": [_rule("is_ip", value="x")]})
    assert errors == ["validation 'is_ip' does not take an operand"]


def test_text_format_in_a_not_group_names_the_format():
    config = {"validations": {"combinator": "NOT", "children": [{"id": "r", "op": "is_ipv4"}]}}
    errors = validate_field_value(
        field_type="core.text", config=config, value="192.0.2.10", values={}, variables={}
    )
    assert errors == ["Must not satisfy: be an IPv4 address, e.g. 192.0.2.10"]


@pytest.mark.parametrize(
    "case", _RULE_CASES["window_rules"]["cases"], ids=lambda case: case["name"]
)
def test_window_rules(case):
    now = datetime.fromisoformat(_RULE_CASES["window_rules"]["now"].replace("Z", "+00:00"))
    rule = case["rule"]
    # The resolver hands the rules a window it has read (UTC instants).
    window = normalize_time_window(case["value"]).as_value()
    ok, message = _eval_window(rule["op"], window, rule["operand"]["value"], rule, {}, {}, now=now)
    assert ok is case["ok"]  # None: the rule sets no limit and is not checked
    if "message" in case:
        assert message == case["message"]


def test_window_rule_definitions():
    def problems(rule):
        return validate_rule_definitions("core.time_window", {"validations": [rule]})

    assert problems(_rule("duration_gte", value=60)) == []
    assert problems(_rule("weekday_in", value="sat, sun")) == []
    assert problems(_rule("within_hours", value="22:00", operand2_value="06:00")) == []
    assert problems(_rule("lead_gte", field_id="notice")) == []
    assert problems(_rule("duration_gte", value="1_0")) == [
        "validation 'duration_gte' needs a number of minutes of 0 or more"
    ]
    assert problems(_rule("duration_gte", value="90")) == []
    assert problems(_rule("duration_gte", value=-1)) == [
        "validation 'duration_gte' needs a number of minutes of 0 or more"
    ]
    assert problems(_rule("weekday_in", value="someday")) == [
        "validation 'weekday_in' needs at least one day, e.g. sat, sun"
    ]
    assert problems(_rule("within_hours", value="22", operand2_value="6am")) == [
        "validation 'within_hours' needs a start time such as 22:00",
        "validation 'within_hours' needs an end time such as 06:00",
    ]
    assert problems(_rule("regex", value="x")) == ["validation rule has unknown operator 'regex'"]
    # The end time is checked also when the start comes from a field.
    from_field = _rule("within_hours", field_id="opens", operand2_value="6am")
    assert problems(from_field) == ["validation 'within_hours' needs an end time such as 06:00"]


def test_window_rule_with_an_empty_limit_is_not_checked():
    """An empty field as the limit sets none, also inside a NOT group (as in the run form)."""
    window = {"start": "2031-03-04T22:00:00Z", "end": "2031-03-05T02:00:00Z", "timezone": "UTC"}
    for rule in (
        _rule("duration_gte", field_id="min_minutes"),
        _rule("weekday_in", field_id="days"),
        {
            **_rule("within_hours", field_id="opens"),
            "operand2": {"kind": "value", "value": "06:00"},
        },
    ):
        config = {"validations": {"combinator": "NOT", "children": [rule]}}
        errors = validate_field_value(
            field_type="core.time_window", config=config, value=window, values={}, variables={}
        )
        assert errors == [], rule["op"]


@pytest.mark.asyncio
async def test_resolver_checks_a_window_against_its_rules():
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    window = {
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=30)).isoformat(),
        "timezone": "UTC",
    }
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["w"])])],
        fields={
            "w": CompiledField(
                type="core.time_window",
                label="Window",
                config={
                    "validations": [
                        _rule("duration_gte", value=120),
                        _rule("lead_lte", value=60, message="Too far ahead"),
                    ]
                },
            )
        },
    )
    _resolved, errors, _warnings = await resolve_contract_inputs(
        contract, {"w": window}, RequestContext(user_subject="u", db=None), get_registry()
    )
    assert errors == [
        "Field 'Window': Must be at least 2 h long",
        "Field 'Window': Too far ahead",
    ]
