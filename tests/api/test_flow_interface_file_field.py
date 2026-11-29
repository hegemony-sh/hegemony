# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Repository file form field: rules, limits, links and authoring checks.

The reference itself (parsing, lookup, restrictions) is covered in
``test_file_refs.py``; this covers what an author adds on top of it.
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.api.routers.flow_interface import _repository_file_problems
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    EdgeRelation,
    InterfaceEdge,
    InterfaceGraph,
    InterfaceNode,
    InterfaceNodeData,
)
from apps.api.services.flow_interface.compiler import compile_interface_graph
from apps.api.services.flow_interface.field_types.files import RepositoryFileField
from apps.api.services.flow_interface.registry import get_registry
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from packages.core.enums import InterfaceEdgeSemanticType, InterfaceNodeKind
from tests.api.test_file_refs import REPO, _ctx, _file, _repo

FIELD = "files.repository_file"
MB = 1024 * 1024


def _looked_up(filename: str, **details: Any) -> dict[str, Any]:
    """A file value as the API gives it after looking the file up."""
    value: dict[str, Any] = {
        "repository": REPO,
        "path": f"iosxe/{filename}",
        "folder": "iosxe",
        "filename": filename,
        "file_id": "f-" + filename,
        "repository_id": "r-1",
        "size_bytes": 10 * MB,
        "sha256": "ab" * 32,
        "md5": "cd" * 16,
        "sha512": None,
        "content_type": "application/octet-stream",
        "metadata": {"platform": "cat9k"},
    }
    value.update(details)
    return value


def _rule(op: str, value: Any = None, value2: Any = None, **operand2: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {"id": op, "op": op}
    if value is not None:
        rule["operand"] = {"kind": "value", "value": value}
    if value2 is not None:
        rule["operand2"] = {"kind": "value", "value": value2}
    if operand2:
        rule["operand2"] = operand2
    return rule


def _check(value: Any, *rules: dict[str, Any], values: dict[str, Any] | None = None) -> list[str]:
    return RepositoryFileField().validate_value(
        value, {"validations": list(rules)}, values or {}, {}
    )


def test_the_field_offers_file_rules_in_the_designer():
    manifest = RepositoryFileField().manifest()
    ops = {spec.op: spec for spec in manifest.capabilities.validation_ops}

    assert manifest.capabilities.supports_validation
    assert set(ops) == {
        "count_eq",
        "count_gte",
        "count_lte",
        "name_regex",
        "ext_in",
        "size_lte",
        "size_gte",
        "content_type_eq",
        "metadata_eq",
        "has_md5",
        "has_sha512",
    }
    # The metadata rule asks for a key and a text value, not a divisor.
    assert ops["metadata_eq"].arity == "ternary"
    assert ops["metadata_eq"].operand_label == "Attribute"
    assert ops["metadata_eq"].operand2_label == "Value"
    assert ops["metadata_eq"].operand2_kind == "text"


@pytest.mark.parametrize(
    ("rule", "files", "ok"),
    [
        (_rule("ext_in", "bin, .PKG"), ["a.bin", "b.pkg"], True),
        (_rule("ext_in", "bin"), ["a.bin", "notes.txt"], False),
        (_rule("ext_in", "tar.gz"), ["image.tar.gz"], True),
        (_rule("name_regex", "^cat9k_"), ["cat9k_17.9.bin"], True),
        (_rule("name_regex", "^cat9k_"), ["isr_17.9.bin"], False),
        (_rule("count_lte", 1), ["a.bin", "b.bin"], False),
        (_rule("count_gte", 2), ["a.bin", "b.bin"], True),
        (_rule("count_eq", 1), ["a.bin"], True),
    ],
)
def test_name_extension_and_count_rules(rule, files, ok):
    value = [_looked_up(name) for name in files]

    assert (_check(value, rule) == []) is ok


def test_a_failing_rule_names_the_files_that_fail_it():
    value = [_looked_up("a.bin"), _looked_up("b.txt"), _looked_up("c.txt")]

    assert _check(value, _rule("ext_in", "bin")) == [
        "Must have the extension .bin (not met by b.txt, c.txt)"
    ]


@pytest.mark.parametrize(
    ("rule", "details", "ok"),
    [
        (_rule("size_lte", 20), {}, True),
        (_rule("size_lte", 2.5), {}, False),
        (_rule("size_gte", 10), {}, True),
        (_rule("size_gte", 11), {}, False),
        (_rule("content_type_eq", "application/octet-stream"), {}, True),
        (_rule("content_type_eq", "text/plain"), {}, False),
        (
            _rule("content_type_eq", "text/plain"),
            {"content_type": "Text/Plain; charset=utf-8"},
            True,
        ),
        (_rule("metadata_eq", "platform", "cat9k"), {}, True),
        (_rule("metadata_eq", "platform", "isr4k"), {}, False),
        (_rule("metadata_eq", "version", "17.9"), {}, False),
        (_rule("has_md5"), {}, True),
        (_rule("has_sha512"), {}, False),
    ],
)
def test_rules_on_the_file_details(rule, details, ok):
    assert (_check(_looked_up("a.bin", **details), rule) == []) is ok


def test_metadata_can_be_compared_with_another_field():
    rule = _rule("metadata_eq", "platform", kind="field", field_id="platform")
    value = _looked_up("a.bin")

    assert _check(value, rule, values={"platform": "cat9k"}) == []
    assert _check(value, rule, values={"platform": "isr4k"}) == [
        "Must have attribute platform = 'isr4k' (not met by a.bin)"
    ]


def test_a_pattern_from_an_empty_field_checks_nothing():
    rule = {"id": "r", "op": "name_regex", "operand": {"kind": "field", "field_id": "pattern"}}

    assert _check(_looked_up("a.bin"), rule, values={"pattern": ""}) == []
    assert _check(_looked_up("a.bin"), rule, values={"pattern": "^b"}) == [
        "Must have a file name matching /^b/ (not met by a.bin)"
    ]


def test_a_file_named_by_a_template_is_not_checked_per_file():
    templated = {"repository": "{{ vars.FW_REPO }}", "path": "iosxe/{{ vars.IMAGE }}"}

    # Its name and details are only known when the worker renders it.
    assert _check(templated, _rule("ext_in", "bin"), _rule("size_lte", 1), _rule("has_md5")) == []
    # It still counts as a picked file.
    assert _check([templated, _looked_up("a.bin")], _rule("count_lte", 1)) == [
        "Must pick at most 1 file"
    ]


def test_an_unchecked_rule_is_not_bypassed_by_a_not_group():
    # The pattern cannot be run safely, so the whole validation fails.
    rules = {
        "combinator": "NOT",
        "children": [_rule("name_regex", "(a+)+$")],
    }

    errors = RepositoryFileField().validate_value(
        _looked_up("aaaa.bin"), {"validations": rules}, {}, {}
    )

    assert errors == ["Unsafe regex pattern /(a+)+$/"]


@pytest.mark.parametrize(
    ("rule", "problem"),
    [
        (_rule("ext_in", " , "), "needs at least one extension"),
        (_rule("size_lte", -1), "needs a size in MB of 0 or more"),
        (_rule("metadata_eq", " ", "x"), "needs an attribute name"),
        (_rule("name_regex", "(a+)+"), "unsafe regex"),
        (_rule("name_regex", "["), "invalid regex"),
        (_rule("has_md5", "yes"), "does not take an operand"),
        ({"op": "regex", "operand": {"kind": "value", "value": "x"}}, "unknown operator"),
    ],
)
def test_a_bad_rule_is_reported_when_the_form_is_compiled(rule, problem):
    errors = RepositoryFileField().validate_definition({"validations": [rule]})

    assert any(problem in error for error in errors), errors


@pytest.mark.asyncio
async def test_run_creation_checks_the_rules_on_the_files_details(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "cat9k.bin", folder="iosxe", metadata={"platform": "cat9k"})
    contract = CompiledInterfaceContract(
        fields={
            "platform": CompiledField(type="core.text", label="Platform"),
            "firmware": CompiledField(
                type=FIELD,
                label="Firmware",
                config={
                    "validations": [
                        _rule("ext_in", "bin"),
                        _rule("size_lte", 1),
                        _rule("metadata_eq", "platform", kind="field", field_id="platform"),
                    ]
                },
            ),
        }
    )
    submitted = {
        "platform": "isr4k",
        "firmware": {"repository": REPO, "path": "iosxe/cat9k.bin"},
    }

    _, errors, _ = await resolve_contract_inputs(
        contract, submitted, _ctx(db_session, default_org.id), get_registry()
    )

    # The stored file is 1234 bytes, so only the metadata rule fails.
    assert errors == [
        "Field 'Firmware': Must have attribute platform = 'isr4k' (not met by cat9k.bin)"
    ]


# ── Folder limit: subfolders ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_folder_limit_can_leave_out_the_folders_below_it(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "top.bin", folder="iosxe")
    await _file(db_session, repo, "deep.bin", folder="iosxe/17.9")
    field = RepositoryFileField()
    ctx = _ctx(db_session, default_org.id)
    only_this = {"folder": "iosxe", "include_subfolders": False}

    assert await field.resolve_value({"repository": REPO, "path": "iosxe/top.bin"}, only_this, ctx)
    with pytest.raises(ValueError, match="is not in folder 'iosxe'"):
        await field.resolve_value(
            {"repository": REPO, "path": "iosxe/17.9/deep.bin"}, only_this, ctx
        )
    # By default the folders below count.
    assert await field.resolve_value(
        {"repository": REPO, "path": "iosxe/17.9/deep.bin"}, {"folder": "iosxe"}, ctx
    )


def test_include_subfolders_must_be_true_or_false():
    assert RepositoryFileField().validate_definition({"include_subfolders": "no"}) == [
        "include_subfolders must be true or false"
    ]


# ── Folder or repository from another field ───────────────────────────────────


def _node(node_id: str, field_id: str, field_type: str, **data: Any) -> InterfaceNode:
    return InterfaceNode(
        id=node_id,
        kind=InterfaceNodeKind.FIELD,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(field_id=field_id, field_type=field_type, label=field_id, **data),
    )


def _filter_edge(source: str, key: str | None, edge_id: str = "e1") -> InterfaceEdge:
    return InterfaceEdge(
        id=edge_id,
        source=source,
        target="nf",
        relations=[EdgeRelation(semantic_type=InterfaceEdgeSemanticType.OPTIONS_FILTER, value=key)],
    )


def _file_graph(*edges: InterfaceEdge, config: dict | None = None, **data: Any) -> InterfaceGraph:
    return InterfaceGraph(
        nodes=[
            _node("np", "platform", "core.enum"),
            _node("nr", "repo", "core.text"),
            _node("nm", "many", "core.multi_enum"),
            _node("nf", "firmware", FIELD, config=config or {"folder": "images"}, **data),
        ],
        edges=list(edges),
    )


def test_a_filter_edge_sets_the_folder_or_the_repository():
    contract, problems = compile_interface_graph(
        _file_graph(_filter_edge("np", None), _filter_edge("nr", "repository", "e2")),
        get_registry(),
    )

    assert [p.code for p in problems] == []
    config = contract.fields["firmware"].config
    assert config["folder_from"] == "platform"
    assert config["repository_from"] == "repo"


def test_links_written_into_the_config_by_hand_are_dropped():
    contract, _ = compile_interface_graph(
        _file_graph(config={"folder_from": "platform"}), get_registry()
    )

    assert "folder_from" not in contract.fields["firmware"].config


@pytest.mark.parametrize(
    ("edge", "code"),
    [
        (_filter_edge("np", "platform"), "FILE_LINK_UNKNOWN_KEY"),
        (_filter_edge("nm", "folder"), "FILE_LINK_MULTIPLE_SOURCE"),
    ],
)
def test_a_filter_edge_the_file_field_cannot_use_is_reported(edge, code):
    _, problems = compile_interface_graph(_file_graph(edge), get_registry())

    assert [p.code for p in problems] == [code]


def test_the_linked_folder_is_below_the_fields_folder():
    field = RepositoryFileField()
    config = {"folder": "images", "folder_from": "platform", "repository_from": "repo"}

    linked = field.link_definition(config, {"platform": "/cat9k/", "repo": "Firmware"})

    assert linked["folder"] == "images/cat9k"
    assert linked["repository"] == "Firmware"
    # An empty value adds no limit; a template is left to the run.
    assert field.link_definition(config, {"platform": ""})["folder"] == "images"
    assert field.link_definition(config, {"platform": "{{ vars.P }}"})["folder"] == "images"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (["a", "b"], "must hold one value, not several"),
        ("../etc", "is not a folder path"),
        ({"x": 1}, "must hold text"),
    ],
)
def test_a_linked_value_that_is_no_folder_is_refused(value, message):
    with pytest.raises(ValueError, match=message):
        RepositoryFileField().link_definition({"folder_from": "platform"}, {"platform": value})


@pytest.mark.asyncio
async def test_run_creation_keeps_the_file_in_the_folder_the_select_names(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "cat9k.bin", folder="images/cat9k")
    contract, _ = compile_interface_graph(_file_graph(_filter_edge("np", None)), get_registry())
    ctx = _ctx(db_session, default_org.id)
    picked = {"repository": REPO, "path": "images/cat9k/cat9k.bin"}

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"platform": "cat9k", "firmware": picked}, ctx, get_registry()
    )
    assert errors == []
    assert resolved["firmware"]["filename"] == "cat9k.bin"

    _, errors, _ = await resolve_contract_inputs(
        contract, {"platform": "isr4k", "firmware": picked}, ctx, get_registry()
    )
    assert errors == [
        f"Field 'firmware': {REPO}: images/cat9k/cat9k.bin is not in folder 'images/isr4k'"
    ]


# ── Authoring checks on the default ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("config", "default", "message"),
    [
        ({"repository": "Other"}, {"repository": REPO, "path": "a.bin"}, "not in file repository"),
        ({"folder": "iosxe"}, {"repository": REPO, "path": "nxos/a.bin"}, "not in folder"),
        (
            {"folder": "iosxe", "include_subfolders": False},
            {"repository": REPO, "path": "iosxe/17.9/a.bin"},
            "not in folder",
        ),
        (
            {},
            [{"repository": REPO, "path": "a.bin"}, {"repository": REPO, "path": "b.bin"}],
            "takes one",
        ),
        ({}, {"repository": REPO}, "not a file reference"),
        (
            {"validations": [_rule("ext_in", "bin")]},
            {"repository": REPO, "path": "a.txt"},
            "breaks a validation rule: Must have the extension .bin",
        ),
    ],
)
def test_a_default_the_run_would_refuse_is_a_compile_warning(config, default, message):
    _, problems = compile_interface_graph(
        _file_graph(config=config, default_value=default), get_registry()
    )

    assert [p.code for p in problems] == ["INVALID_FIELD_DEFAULT"]
    assert message in problems[0].message
    assert problems[0].severity == "warning"


def test_a_default_inside_the_limits_or_with_a_template_is_fine():
    for default in (
        {"repository": REPO, "path": "images/a.bin"},
        {"repository": "{{ vars.FW_REPO }}", "path": "x/a.bin"},
    ):
        _, problems = compile_interface_graph(
            _file_graph(config={"folder": "images"}, default_value=default), get_registry()
        )
        assert problems == []


@pytest.mark.asyncio
async def test_validate_warns_about_a_missing_repository_or_default_file(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", folder="images")
    graph = InterfaceGraph(
        nodes=[
            _node("n1", "ok", FIELD, config={"repository": REPO}),
            _node("n2", "typo", FIELD, config={"repository": "Old images"}),
            _node(
                "n3",
                "gone",
                FIELD,
                default_value={"repository": REPO, "path": "images/missing.bin"},
            ),
            _node(
                "n4",
                "fine",
                FIELD,
                default_value={"repository": REPO, "path": "images/a.bin"},
            ),
        ],
        edges=[],
    )

    problems = await _repository_file_problems(db_session, default_org.id, graph)

    assert [(p.code, p.node_id) for p in problems] == [
        ("FILE_REPOSITORY_NOT_FOUND", "n2"),
        ("FILE_DEFAULT_NOT_FOUND", "n3"),
    ]


# ── Conditions on a file field: file name and extension ───────────────────────


@pytest.mark.parametrize(
    ("operator", "value", "source", "holds"),
    [
        ("ext_in", ["bin", ".PKG"], {"repository": REPO, "path": "iosxe/a.pkg"}, True),
        ("ext_in", ["bin"], {"repository": REPO, "path": "iosxe/a.txt"}, False),
        ("ext_in", "bin, pkg", [{"repository": REPO, "path": "a.txt"}, _looked_up("b.bin")], True),
        ("name_matches", "^cat9k_", {"repository": REPO, "path": "x/cat9k_17.bin"}, True),
        ("name_matches", "^cat9k_", {"repository": REPO, "path": "cat9k_dir/isr.bin"}, False),
        # Nothing picked, a template, an unsafe pattern: no match.
        ("ext_in", ["bin"], None, False),
        ("ext_in", ["bin"], {"repository": REPO, "path": "{{ vars.IMAGE }}"}, False),
        ("name_matches", "(a+)+$", {"repository": REPO, "path": "aaaa"}, False),
        # Plain text is read as a file name.
        ("ext_in", ["bin"], "images/a.bin", True),
    ],
)
def test_a_file_name_condition(operator, value, source, holds):
    from apps.api.schemas import ConditionExpression
    from apps.api.services.flow_interface.resolver import _eval_condition

    condition = ConditionExpression(field_id="firmware", operator=operator, value=value)

    assert _eval_condition(condition, {"firmware": source}) is holds


def _condition_edge(operator: str, value: Any) -> InterfaceEdge:
    return InterfaceEdge(
        id="c1",
        source="nf",
        target="np",
        relations=[
            EdgeRelation(
                semantic_type=InterfaceEdgeSemanticType.VISIBLE_WHEN,
                operator=operator,
                value=value,
            )
        ],
    )


@pytest.mark.parametrize(
    ("operator", "value", "problem"),
    [
        ("name_matches", "(a+)+", "unsafe regex"),
        ("name_matches", "[", "invalid regex"),
        ("name_matches", None, "needs a pattern"),
        ("ext_in", [" "], "needs at least one extension"),
    ],
)
def test_a_file_name_condition_that_can_never_hold_is_an_error(operator, value, problem):
    _, problems = compile_interface_graph(
        _file_graph(_condition_edge(operator, value)), get_registry()
    )

    assert [p.code for p in problems] == ["INVALID_CONDITION"]
    assert problem in problems[0].message


@pytest.mark.asyncio
async def test_a_field_shown_for_a_bin_file_only(db_session, default_org):
    contract, problems = compile_interface_graph(
        _file_graph(_condition_edge("ext_in", ["bin"])), get_registry()
    )
    assert problems == []
    ctx = _ctx(db_session, default_org.id)
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", folder="images")
    await _file(db_session, repo, "a.txt", folder="images")

    shown, errors, _ = await resolve_contract_inputs(
        contract,
        {"firmware": {"repository": REPO, "path": "images/a.bin"}, "platform": "cat9k"},
        ctx,
        get_registry(),
    )
    hidden, _, _ = await resolve_contract_inputs(
        contract,
        {"firmware": {"repository": REPO, "path": "images/a.txt"}, "platform": "cat9k"},
        ctx,
        get_registry(),
    )

    assert errors == []
    assert shown["platform"] == "cat9k"
    assert "platform" not in hidden


@pytest.mark.asyncio
async def test_a_list_with_a_template_still_checks_the_picked_files_details(
    db_session, default_org
):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "big.bin", folder="images")  # 1234 bytes
    contract = CompiledInterfaceContract(
        fields={
            "firmware": CompiledField(
                type=FIELD,
                label="Firmware",
                multiple=True,
                config={"multiple": True, "validations": [_rule("size_lte", 0.001)]},
            )
        }
    )
    templated = {"repository": "{{ vars.FW_REPO }}", "path": "x.bin"}

    resolved, errors, _ = await resolve_contract_inputs(
        contract,
        {"firmware": [{"repository": REPO, "path": "images/big.bin"}, templated]},
        _ctx(db_session, default_org.id),
        get_registry(),
    )

    # 0.001 MB is about 1048 bytes: the picked file fails, though a template
    # shares its list.
    assert errors == ["Field 'Firmware': Must be at most 0.001 MB (not met by big.bin)"]
    # The list the worker renders still keeps only the reference.
    assert "size_bytes" not in resolved["firmware"][0]


def test_a_condition_reads_the_name_from_the_path_not_a_submitted_filename():
    from apps.api.schemas import ConditionExpression
    from apps.api.services.flow_interface.resolver import _eval_condition

    condition = ConditionExpression(field_id="firmware", operator="ext_in", value=["bin"])
    submitted = {"repository": REPO, "path": "image.bin", "filename": "image.txt"}

    assert _eval_condition(condition, {"firmware": submitted}) is True


@pytest.mark.parametrize(
    "rule",
    [_rule("has_md5"), _rule("ext_in", "bin"), _rule("size_lte", 1)],
)
def test_a_not_group_around_a_rule_a_template_skips_does_not_fail(rule):
    templated = {"repository": "{{ vars.FW_REPO }}", "path": "{{ vars.IMAGE }}"}

    errors = RepositoryFileField().validate_value(
        templated, {"validations": {"combinator": "NOT", "children": [rule]}}, {}, {}
    )

    assert errors == []


def test_a_not_group_still_fails_on_a_checked_file():
    errors = RepositoryFileField().validate_value(
        _looked_up("a.bin"),
        {"validations": {"combinator": "NOT", "children": [_rule("ext_in", "bin")]}},
        {},
        {},
    )

    assert errors == ["Must not satisfy: have the extension .bin"]


def test_a_looked_up_file_with_braces_in_its_name_is_still_checked():
    # A webhook's literal value can name a stored file called like a template.
    value = _looked_up("{{ x }}.txt", path="iosxe/{{ x }}.txt")

    assert _check(value, _rule("ext_in", "bin")) == [
        "Must have the extension .bin (not met by {{ x }}.txt)"
    ]


@pytest.mark.parametrize("pattern", ["(?i)^cat9k", "(?P<v>\\d+)", "\\Acat9k", "cat9k\\Z"])
def test_a_pattern_the_run_form_cannot_run_is_refused(pattern):
    rule_errors = RepositoryFileField().validate_definition(
        {"validations": [_rule("name_regex", pattern)]}
    )
    _, problems = compile_interface_graph(
        _file_graph(_condition_edge("name_matches", pattern)), get_registry()
    )

    assert any("run form cannot run" in error for error in rule_errors), rule_errors
    assert [p.code for p in problems] == ["INVALID_CONDITION"]


@pytest.mark.parametrize("pattern", ["^(?:cat9k|isr)_", "\\(?x\\)?", "[(?i)]"])
def test_patterns_both_sides_run_are_accepted(pattern):
    assert (
        RepositoryFileField().validate_definition({"validations": [_rule("name_regex", pattern)]})
        == []
    )


def test_a_multi_select_holding_one_value_or_none_can_set_the_folder():
    field = RepositoryFileField()
    config = {"folder": "images", "folder_from": "platform"}

    assert field.link_definition(config, {"platform": ["cat9k"]})["folder"] == "images/cat9k"
    assert field.link_definition(config, {"platform": []})["folder"] == "images"


@pytest.mark.asyncio
async def test_without_subfolders_and_folder_only_the_root_is_allowed(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "top.bin")
    await _file(db_session, repo, "deep.bin", folder="nested")
    field = RepositoryFileField()
    ctx = _ctx(db_session, default_org.id)
    root_only = {"include_subfolders": False}

    assert await field.resolve_value({"repository": REPO, "path": "top.bin"}, root_only, ctx)
    with pytest.raises(ValueError, match="is not in the repository root"):
        await field.resolve_value({"repository": REPO, "path": "nested/deep.bin"}, root_only, ctx)
    assert await field.resolve_value({"repository": REPO, "path": "nested/deep.bin"}, {}, ctx)


def test_an_extension_rule_takes_a_list_too():
    rule = {"id": "r", "op": "ext_in", "operand": {"kind": "value", "value": ["bin", ".pkg"]}}

    assert _check(_looked_up("a.bin"), rule) == []
    assert _check(_looked_up("a.txt"), rule) == [
        "Must have the extension .bin or .pkg (not met by a.txt)"
    ]


@pytest.mark.parametrize("pattern", ["^((a){1,})+$", "((a)*)+", "^((ab)?)*$"])
def test_a_quantified_group_inside_a_quantified_group_is_unsafe(pattern):
    from apps.api.services.flow_interface.validation import is_safe_regex_pattern

    assert is_safe_regex_pattern(pattern) is False


@pytest.mark.asyncio
async def test_a_rule_compares_with_another_fields_default(db_session, default_org):
    repo = await _repo(db_session, default_org.id)
    await _file(db_session, repo, "a.bin", metadata={"platform": "cat9k"})
    contract = CompiledInterfaceContract(
        fields={
            # The file field resolves first; the platform is left at its default.
            "firmware": CompiledField(
                type=FIELD,
                label="Firmware",
                config={
                    "validations": [
                        _rule("metadata_eq", "platform", kind="field", field_id="platform")
                    ]
                },
            ),
            "platform": CompiledField(type="core.text", label="Platform", default_value="cat9k"),
        }
    )

    _, errors, _ = await resolve_contract_inputs(
        contract,
        {"firmware": {"repository": REPO, "path": "a.bin"}},
        _ctx(db_session, default_org.id),
        get_registry(),
    )

    assert errors == []


@pytest.mark.asyncio
async def test_a_bad_linked_value_is_an_error_even_for_a_templated_file(db_session, default_org):
    contract, _ = compile_interface_graph(_file_graph(_filter_edge("nm", "folder")), get_registry())

    _, errors, warnings = await resolve_contract_inputs(
        contract,
        {"many": ["a", "b"], "firmware": "{{ inputs.fw }}"},
        _ctx(db_session, default_org.id),
        get_registry(),
    )

    assert errors == [
        "Field 'firmware': The folder comes from field 'many', which must hold one value, "
        "not several"
    ]
    assert warnings == []


@pytest.mark.asyncio
async def test_an_empty_optional_selection_skips_the_rules(db_session, default_org):
    contract = CompiledInterfaceContract(
        fields={
            "firmware": CompiledField(
                type=FIELD,
                label="Firmware",
                multiple=True,
                config={"multiple": True, "validations": [_rule("count_gte", 1)]},
            )
        }
    )
    ctx = _ctx(db_session, default_org.id)

    for submitted in ({"firmware": []}, {}):
        _, errors, _ = await resolve_contract_inputs(contract, submitted, ctx, get_registry())
        assert errors == []
