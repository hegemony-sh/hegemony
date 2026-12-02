# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Editing a flow as YAML in the editor's YAML tab: check and apply."""

import copy
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import FlowAttachment, FlowDefinition
from apps.api.routers.flows import (
    apply_flow_yaml,
    check_flow_yaml,
    get_flow_yaml_preview,
    update_flow,
)
from apps.api.schemas import FlowDefinitionCreate, FlowYamlApplyRequest, FlowYamlCheckRequest
from apps.api.services.flow_yaml_edit import FlowYamlError, parse_flow_yaml
from packages.core.enums import SyncMode

DEFINITION: dict[str, Any] = {
    "graph": {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start", "position_x": 0, "position_y": 0},
            {
                "id": "check",
                "type": "step",
                "name": "Check BGP",
                "handler": "probe.connectivity",
                "params": {},
                "position_x": 300,
                "position_y": 0,
            },
            {
                "id": "done",
                "type": "terminal",
                "name": "Done",
                "terminal_status": "success",
                "position_x": 600,
                "position_y": 0,
            },
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "check"},
            {"source": "check", "source_outcome": "success", "target": "done"},
        ],
    },
}


def _principal() -> Principal:
    return Principal(sub="user-1", username="user", realm_roles=["admin"])


async def _saved_flow(db: AsyncSession) -> FlowDefinition:
    """A flow whose draft was saved from the canvas."""
    flow = FlowDefinition(name="Edge check", definition_json={"schema_version": 2}, version=1)
    db.add(flow)
    await db.commit()
    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate(
            {"name": "Edge check", "description": "Checks the edge", **copy.deepcopy(DEFINITION)}
        ),
        principal=_principal(),
        db=db,
    )
    return flow


async def _preview(db: AsyncSession, flow: FlowDefinition) -> str:
    return (await get_flow_yaml_preview(flow_id=flow.id, version=None, db=db)).body.decode()


async def _check(db: AsyncSession, flow: FlowDefinition, text: str):
    return await check_flow_yaml(
        flow_id=flow.id,
        request=FlowYamlCheckRequest(yaml=text),
        principal=_principal(),
        db=db,
    )


async def _apply(db: AsyncSession, flow: FlowDefinition, text: str, base: str):
    return await apply_flow_yaml(
        flow_id=flow.id,
        request=FlowYamlApplyRequest(yaml=text, base_yaml=base),
        principal=_principal(),
        db=db,
    )


def _line_of(text: str, needle: str) -> int:
    for number, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return number
    raise AssertionError(f"{needle!r} not in text")


@pytest.mark.asyncio
async def test_the_preview_as_shown_is_valid_and_changes_nothing(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    saved_at = flow.draft_updated_at

    check = await _check(db_session, flow, text)
    assert check.valid, check.errors
    assert check.changed is False

    await _apply(db_session, flow, text, text)
    await db_session.refresh(flow)
    assert flow.draft_updated_at == saved_at


@pytest.mark.asyncio
async def test_an_edit_is_saved_as_the_draft_and_reads_back_the_same(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    before = await _preview(db_session, flow)
    edited = before.replace("Check BGP", "Check OSPF").replace(
        "description: Checks the edge", "description: Checks the core"
    )
    assert edited != before

    check = await _check(db_session, flow, edited)
    assert check.valid, check.errors
    assert check.changed is True

    await _apply(db_session, flow, edited, before)
    await db_session.refresh(flow)
    names = [node["name"] for node in flow.definition_json["graph"]["nodes"]]
    assert "Check OSPF" in names
    assert flow.description == "Checks the core"
    assert await _preview(db_session, flow) == edited


@pytest.mark.asyncio
async def test_a_syntax_error_names_its_line(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    broken = text.replace("name: Check BGP", "name: [Check BGP")

    check = await _check(db_session, flow, broken)
    assert not check.valid
    assert check.errors[0].message.startswith("YAML syntax error")
    assert check.errors[0].line is not None


@pytest.mark.asyncio
async def test_a_key_written_twice_is_refused_at_the_second_copy(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    line = "    description: Checks the edge\n"
    assert line in text
    doubled = text.replace(line, line + "    description: Again\n")

    check = await _check(db_session, flow, doubled)
    assert not check.valid
    assert "more than once" in check.errors[0].message
    assert check.errors[0].line == _line_of(doubled, "description: Again")


@pytest.mark.asyncio
async def test_an_invalid_field_is_reported_on_its_line(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    broken = text.replace("terminal_status: success", "terminal_status: maybe")

    check = await _check(db_session, flow, broken)
    assert not check.valid
    assert any(
        issue.line == _line_of(broken, "terminal_status: maybe") for issue in check.errors
    ), check.errors


@pytest.mark.asyncio
async def test_an_unknown_definition_key_is_refused(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    broken = text.replace("      graph:\n", "      step_timeout_secnds: 30\n      graph:\n")
    assert broken != text

    check = await _check(db_session, flow, broken)
    assert not check.valid
    assert check.errors[0].message == "Unknown key 'step_timeout_secnds'."
    assert check.errors[0].line == _line_of(broken, "step_timeout_secnds")


@pytest.mark.asyncio
async def test_parts_this_tab_only_shows_cannot_be_changed(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    edited = text.replace("  - name: Edge check\n", "  - name: Edge check\n    pinned: true\n")
    assert edited != text

    check = await _check(db_session, flow, edited)
    assert not check.valid
    assert check.errors[0].message.startswith("'pinned' can't be changed here.")


@pytest.mark.asyncio
async def test_a_draft_saved_meanwhile_is_not_overwritten(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    base = await _preview(db_session, flow)
    # Someone saves from the canvas while the YAML is being edited.
    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate(
            {"name": "Edge check", "description": "Changed meanwhile", **copy.deepcopy(DEFINITION)}
        ),
        principal=_principal(),
        db=db_session,
    )

    with pytest.raises(HTTPException) as raised:
        await _apply(db_session, flow, base.replace("Check BGP", "Check OSPF"), base)
    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_invalid_yaml_is_not_saved(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)

    with pytest.raises(HTTPException) as raised:
        await _apply(db_session, flow, text.replace("type: start", "type: begin"), text)
    assert raised.value.status_code == 422
    detail = raised.value.detail
    assert isinstance(detail, dict)
    assert detail["errors"]


@pytest.mark.asyncio
async def test_a_read_only_synced_flow_cannot_be_edited(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    flow.sync_mode = SyncMode.READONLY
    await db_session.commit()

    with pytest.raises(HTTPException) as raised:
        await _check(db_session, flow, text)
    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_what_would_stop_a_commit_is_a_warning_on_its_node(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    # The terminal node loses its only incoming edge, so it is unreachable.
    edited = text.replace("          - source: check:success\n            target: done\n", "")
    assert edited != text

    check = await _check(db_session, flow, edited)
    assert check.valid, check.errors
    assert check.warnings
    blocking = [issue.message for issue in check.warnings if issue.blocks_commit]
    assert "No reachable terminal node from start" in blocking
    assert all(issue.line == _line_of(edited, "definition:") for issue in check.warnings)


@pytest.mark.asyncio
async def test_a_message_naming_a_node_points_at_that_node(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    parsed = parse_flow_yaml(text, text)

    issue = parsed.locate.issue_for_message("Node 'done': something is off")
    assert issue.line == _line_of(text, "- id: done")


@pytest.mark.asyncio
async def test_renaming_the_flow_does_not_count_as_editing_its_files(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    db_session.add(
        FlowAttachment(
            flow_id=flow.id,
            filename="vars.yml",
            content="a: 1\n",
            content_hash="0" * 64,
            size_bytes=5,
        )
    )
    await db_session.commit()
    text = await _preview(db_session, flow)
    assert "flow_attachments:" in text
    renamed = text.replace("name: Edge check", "name: Core check").replace(
        "flow: Edge check", "flow: Core check"
    )

    await _apply(db_session, flow, renamed, text)
    await db_session.refresh(flow)
    assert flow.name == "Core check"

    # Editing the file's content here is refused.
    text = await _preview(db_session, flow)
    check = await _check(db_session, flow, text.replace("a: 1", "a: 2"))
    assert not check.valid
    assert check.errors[0].message.startswith("'flow_attachments' can't be changed here.")
    assert check.errors[0].line == _line_of(text, "flow_attachments:")


def test_aliases_that_expand_without_bound_are_refused() -> None:
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    for level in range(1, 9):
        refs = ", ".join([f"*a{level - 1}"] * 10)
        lines.append(f"a{level}: &a{level} [{refs}]")
    text = "\n".join(lines) + "\n"

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, text)
    assert "Aliases" in raised.value.issues[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            "        nodes:\n",
            "        nodes: null\n        old_nodes:\n",
            "'nodes' must be a list.",
        ),
        (
            "          - source: start:start\n",
            "          - 42\n          - source: start:start\n",
            "Each entry in 'edges' must be a mapping.",
        ),
    ],
)
async def test_a_wrongly_shaped_graph_is_reported_not_crashed(
    db_session: AsyncSession, old: str, new: str, message: str
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    assert old in text
    broken = text.replace(old, new)

    check = await _check(db_session, flow, broken)
    assert not check.valid
    assert message in [issue.message for issue in check.errors]


@pytest.mark.asyncio
async def test_a_misspelt_field_inside_the_graph_is_refused(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    broken = text.replace(
        "        edges:\n", "        max_paralellism: 1\n        edges:\n"
    ).replace(
        "            name: Check BGP\n", "            name: Check BGP\n            handlr: x\n"
    )

    check = await _check(db_session, flow, broken)
    assert not check.valid
    found = {(issue.message, issue.line) for issue in check.errors}
    assert ("Unknown key 'max_paralellism'.", _line_of(broken, "max_paralellism")) in found
    assert ("Unknown key 'handlr'.", _line_of(broken, "handlr")) in found


@pytest.mark.asyncio
async def test_dates_stay_text_and_unstorable_values_are_reported(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    line = "    description: Checks the edge\n"

    # An impossible date used to raise outside the YAML errors (a 500); a
    # real one would have reached the JSON column as a date.
    dated = text.replace(line, line + "    tags:\n      reviewed: 2026-02-30\n")
    check = await _check(db_session, flow, dated)
    assert check.valid, check.errors
    await _apply(db_session, flow, dated, text)
    await db_session.refresh(flow)
    assert flow.tags == {"reviewed": "2026-02-30"}

    text = await _preview(db_session, flow)
    binary = text.replace("reviewed: '2026-02-30'", "reviewed: !!binary aGk=")
    assert binary != text
    check = await _check(db_session, flow, binary)
    assert not check.valid
    assert check.errors[0].message.startswith("A bytes value can't be stored.")
    assert check.errors[0].line == _line_of(binary, "!!binary")


@pytest.mark.asyncio
async def test_a_file_moved_to_another_flow_is_refused(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    db_session.add(
        FlowAttachment(
            flow_id=flow.id,
            filename="vars.yml",
            content="a: 1\n",
            content_hash="0" * 64,
            size_bytes=5,
        )
    )
    await db_session.commit()
    text = await _preview(db_session, flow)

    check = await _check(db_session, flow, text.replace("flow: Edge check", "flow: Other flow"))
    assert not check.valid
    assert check.errors[0].message.startswith("'flow_attachments' can't be changed here.")


@pytest.mark.asyncio
async def test_a_name_written_inside_the_definition_is_refused(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    edited = text.replace("      graph:\n", "      name: Other\n      graph:\n", 1)

    check = await _check(db_session, flow, edited)
    assert not check.valid
    assert check.errors[0].message == (
        "'name' inside the definition can't be changed here. Set it on the flow, at flows[0].name."
    )
    assert check.errors[0].line == _line_of(edited, "name: Other")


def test_the_size_limit_follows_the_stored_text() -> None:
    from apps.api.services.flow_yaml_edit import MAX_FLOW_YAML_GROWTH_BYTES

    current = "flows: []\n# " + "x" * (MAX_FLOW_YAML_GROWTH_BYTES + 10) + "\n"
    # As large as the stored text: parsed (and fails on content, not size).
    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(current, current)
    assert "grew by more than" not in raised.value.issues[0].message
    # Far larger: refused unparsed.
    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(current * 3, current)
    assert "grew by more than" in raised.value.issues[0].message


def test_a_list_that_holds_itself_many_times_is_refused_quickly() -> None:
    refs = ", ".join(["*a"] * 5000)
    text = f"a: &a [{refs}]\n"

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, text)
    assert "Aliases" in raised.value.issues[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "message"),
    [
        (".nan", "The number nan can't be stored."),
        (".inf", "The number inf can't be stored."),
        ("!!timestamp 2026-02-30", "YAML syntax error: dates can't be stored; quote the value"),
        ("!!timestamp 2026-11-12", "YAML syntax error: dates can't be stored; quote the value"),
    ],
)
async def test_values_json_cannot_hold_are_refused_on_their_line(
    db_session: AsyncSession, value: str, message: str
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    line = "    description: Checks the edge\n"
    edited = text.replace(line, line + f"    tags:\n      score: {value}\n")

    check = await _check(db_session, flow, edited)
    assert not check.valid
    assert check.errors[0].message == message
    assert check.errors[0].line == _line_of(edited, "score:")
    with pytest.raises(HTTPException) as raised:
        await _apply(db_session, flow, edited, text)
    assert raised.value.status_code == 422


@pytest.mark.asyncio
async def test_a_null_name_added_inside_the_definition_is_refused(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    edited = text.replace("      graph:\n", "      name: null\n      graph:\n", 1)

    check = await _check(db_session, flow, edited)
    assert not check.valid
    assert check.errors[0].message.startswith("'name' inside the definition can't be changed")


@pytest.mark.asyncio
async def test_a_malformed_flow_reference_is_reported(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    db_session.add(
        FlowAttachment(
            flow_id=flow.id,
            filename="vars.yml",
            content="a: 1\n",
            content_hash="0" * 64,
            size_bytes=5,
        )
    )
    await db_session.commit()
    text = await _preview(db_session, flow)

    check = await _check(db_session, flow, text.replace("flow: Edge check", "flow: []"))
    assert not check.valid
    assert check.errors[0].message.startswith("'flow_attachments' can't be changed here.")


@pytest.mark.asyncio
async def test_removing_a_stored_null_inside_the_definition_is_refused(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    # As the preview of a definition stored with `name: null` shows it.
    stored = text.replace("      graph:\n", "      name: null\n      graph:\n", 1)

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, stored)
    assert raised.value.issues[0].message.startswith(
        "'name' inside the definition can't be changed"
    )


def test_yaml_nested_too_deeply_is_reported() -> None:
    text = "a: " + "[" * 5000 + "]" * 5000 + "\n"

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, text)
    assert raised.value.issues[0].message == "The YAML is nested too deeply."


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r", "\x85", " ", " "])
def test_a_character_yaml_does_not_allow_is_reported_on_its_line(newline: str) -> None:
    # YAML ends a line at any of these, and at CRLF once.
    text = f"flows:{newline}- name: a\x05b{newline}"

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, text)
    issue = raised.value.issues[0]
    assert issue.message == "YAML syntax error: the character #x0005 is not allowed"
    assert (issue.line, issue.column) == (2, 10)


@pytest.mark.parametrize("value", ["9" * 5000, "!!int abc", "!!float abc", "!!bool abc"])
def test_a_scalar_python_cannot_convert_is_reported_on_its_line(value: str) -> None:
    text = f"flows:\n- name: a\n  score: {value}\n"

    with pytest.raises(FlowYamlError) as raised:
        parse_flow_yaml(text, text)
    issue = raised.value.issues[0]
    assert issue.message.startswith("YAML syntax error: this value can't be read as")
    assert issue.line == 3


def _revision(flow: FlowDefinition) -> str:
    from apps.api.draft_revision import compute_draft_revision

    return compute_draft_revision(
        name=flow.name,
        description=flow.description,
        tags=flow.tags,
        definition_json=flow.definition_json,
    )


@pytest.mark.asyncio
async def test_a_canvas_save_from_before_a_yaml_apply_is_refused(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    loaded_revision = _revision(flow)
    text = await _preview(db_session, flow)
    await _apply(db_session, flow, text.replace("Check BGP", "Check OSPF"), text)

    canvas = FlowDefinitionCreate.model_validate(
        {"name": "Edge check", "description": "From the canvas", **copy.deepcopy(DEFINITION)}
    )
    with pytest.raises(HTTPException) as raised:
        await update_flow(
            flow_id=flow.id,
            request=canvas,
            principal=_principal(),
            db=db_session,
            base_draft_revision=loaded_revision,
        )
    assert raised.value.status_code == 409
    await db_session.refresh(flow)
    assert "Check OSPF" in [n["name"] for n in flow.definition_json["graph"]["nodes"]]

    # Saved from the current revision, the same save goes through.
    await update_flow(
        flow_id=flow.id,
        request=canvas,
        principal=_principal(),
        db=db_session,
        base_draft_revision=_revision(flow),
    )
    await db_session.refresh(flow)
    assert flow.description == "From the canvas"


@pytest.mark.asyncio
async def test_a_canvas_save_without_a_base_revision_is_not_checked(
    db_session: AsyncSession,
) -> None:
    flow = await _saved_flow(db_session)
    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate(
            {"name": "Edge check", "description": "API client", **copy.deepcopy(DEFINITION)}
        ),
        principal=_principal(),
        db=db_session,
    )
    await db_session.refresh(flow)
    assert flow.description == "API client"


@pytest.mark.asyncio
async def test_a_misspelt_key_inside_a_node_setting_is_refused(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    line = "            name: Check BGP\n"
    assert line in text

    misspelt = text.replace(line, line + "            policy:\n              retires: 3\n")
    check = await _check(db_session, flow, misspelt)
    assert not check.valid
    assert check.errors[0].message == "Unknown key 'retires'."
    assert check.errors[0].line == _line_of(misspelt, "retires: 3")

    # Spelt right, the same setting is valid and saved.
    correct = text.replace(line, line + "            policy:\n              retries: 3\n")
    check = await _check(db_session, flow, correct)
    assert check.valid, check.errors
    await _apply(db_session, flow, correct, text)
    await db_session.refresh(flow)
    check_node = next(n for n in flow.definition_json["graph"]["nodes"] if n["id"] == "check")
    assert check_node["policy"]["retries"] == 3


def test_nested_key_checks_ignore_free_form_mappings() -> None:
    from apps.api.services.flow_yaml_edit import nested_definition_unknown_keys

    definition = {
        "graph": {
            "nodes": [
                {
                    "id": "check",
                    "params": {"anything": {"goes": 1}},
                    "config": {"free": True},
                    "tags": {"phase": "VERIFY"},
                    "policy": {"retries": 1, "timout_sec": 5},
                }
            ]
        },
        "run_limits": {"max_concurent_runs": 2},
    }

    assert sorted(nested_definition_unknown_keys(definition), key=str) == sorted(
        [
            ("graph", "nodes", 0, "policy", "timout_sec"),
            ("run_limits", "max_concurent_runs"),
        ],
        key=str,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["collapsed: true", "labels: {}", "ui: {}"])
async def test_a_retired_node_key_is_refused(db_session: AsyncSession, key: str) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    line = "            name: Check BGP\n"
    edited = text.replace(line, line + f"            {key}\n")

    check = await _check(db_session, flow, edited)
    assert not check.valid
    assert check.errors[0].message == f"Unknown key '{key.split(':')[0]}'."


@pytest.mark.asyncio
async def test_outputs_written_as_null_are_cleared(db_session: AsyncSession) -> None:
    flow = await _saved_flow(db_session)
    text = await _preview(db_session, flow)
    with_output = text.replace(
        "      graph:\n",
        "      outputs:\n        result:\n          label: Result\n"
        "          expression: '{{ steps.check.outputs }}'\n      graph:\n",
        1,
    )
    check = await _check(db_session, flow, with_output)
    assert check.valid, check.errors
    await _apply(db_session, flow, with_output, text)
    await db_session.refresh(flow)
    assert flow.definition_json.get("outputs")

    text = await _preview(db_session, flow)
    lines = text.splitlines(keepends=True)
    start = lines.index("      outputs:\n")
    end = start + 1
    while lines[end].startswith("        "):
        end += 1
    cleared = "".join([*lines[:start], "      outputs: null\n", *lines[end:]])
    check = await _check(db_session, flow, cleared)
    assert check.valid, check.errors
    assert check.changed
    await _apply(db_session, flow, cleared, text)
    await db_session.refresh(flow)
    assert not flow.definition_json.get("outputs")


#: A flow as a bundle or Git import stores it: approval and pause nodes
#: written without the handler the canvas would fill in.
_IMPORTED_WITHOUT_HANDLERS: dict[str, Any] = {
    "schema_version": 2,
    "graph": {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {"id": "gate", "type": "approval", "name": "Approve", "params": {"title": "Go?"}},
            {"id": "hold", "type": "pause", "name": "Hold"},
            {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
        ],
        "edges": [
            {"source": "start", "source_outcome": "start", "target": "gate"},
            {"source": "gate", "source_outcome": "approved", "target": "hold"},
            {"source": "gate", "source_outcome": "rejected", "target": "done"},
            {"source": "gate", "source_outcome": "expired", "target": "done"},
            {"source": "hold", "source_outcome": "success", "target": "done"},
        ],
    },
}


@pytest.mark.asyncio
async def test_an_imported_flow_without_node_handlers_opens_clean(
    db_session: AsyncSession,
) -> None:
    """Approval and pause nodes imported without a handler get the one the canvas
    would fill in, so the unchanged text neither warns nor counts as a change,
    and a save stores the handler."""
    flow = FlowDefinition(
        name="Imported", definition_json=copy.deepcopy(_IMPORTED_WITHOUT_HANDLERS), version=1
    )
    db_session.add(flow)
    await db_session.commit()

    text = await _preview(db_session, flow)
    assert "handler: control.approval" in text
    assert "handler: control.pause" in text

    check = await _check(db_session, flow, text)
    assert check.valid, check.errors
    assert check.changed is False
    assert not [w.message for w in check.warnings if w.blocks_commit]

    await _apply(db_session, flow, text.replace("name: Approve\n", "name: Approve it\n"), text)
    await db_session.refresh(flow)
    handlers = {n["id"]: n.get("handler") for n in flow.definition_json["graph"]["nodes"]}
    assert handlers["gate"] == "control.approval"
    assert handlers["hold"] == "control.pause"


@pytest.mark.asyncio
async def test_devices_and_files_read_by_name_and_save_back_as_ids(
    db_session: AsyncSession,
) -> None:
    """The YAML tab names devices and step files as an export does, not by id."""
    from uuid import uuid4

    from apps.api.models import Device, FileRepository, StoredFile

    device = Device(id=uuid4(), name="edge-r1", mgmt_host="192.0.2.1")
    repository = FileRepository(
        id=uuid4(), name="firmware", endpoint_url="http://s3:9000", bucket="files"
    )
    db_session.add_all([device, repository])
    await db_session.flush()
    stored = StoredFile(
        id=uuid4(),
        file_repository_id=repository.id,
        type="file",
        filename="c9300.bin",
        size_bytes=10,
        sha256="ab" * 32,
        object_key=f"files/{uuid4().hex}/c9300.bin",
        source="upload",
        folder_path="ios",
    )
    db_session.add(stored)
    flow = FlowDefinition(name="Upgrade", definition_json={"schema_version": 2}, version=1)
    db_session.add(flow)
    await db_session.commit()

    definition = copy.deepcopy(DEFINITION)
    definition["graph"]["nodes"][1] = {
        "id": "check",
        "type": "step",
        "name": "Push image",
        "handler": "shell.file_download",
        "params": {"file_ids": [str(stored.id)]},
        "position_x": 300,
        "position_y": 0,
    }
    definition["form"] = {
        "nodes": [
            {
                "id": "f_targets",
                "kind": "field",
                "position_x": 0,
                "position_y": 0,
                "data": {
                    "field_id": "targets",
                    "field_type": "inventory.device",
                    "label": "Routers",
                    "config": {"role": "targets", "multiple": True},
                    "default_value": [str(device.id)],
                },
            }
        ],
        "edges": [],
    }
    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate({"name": "Upgrade", **definition}),
        principal=_principal(),
        db=db_session,
    )

    text = await _preview(db_session, flow)
    assert str(stored.id) not in text
    assert str(device.id) not in text
    assert "repository: firmware" in text
    assert "path: ios/c9300.bin" in text
    assert "inventory:" not in text  # A local device names no inventory
    assert "name: edge-r1" in text

    # Shown as is, the text is valid and changes nothing.
    check = await _check(db_session, flow, text)
    assert check.valid, check.errors
    assert check.changed is False
    assert check.warnings == []

    # Pointing the step at a file that is not here is a warning, not a lost edit.
    edited = text.replace("path: ios/c9300.bin", "path: ios/other.bin")
    check = await _check(db_session, flow, edited)
    assert check.valid, check.errors
    assert any("firmware:ios/other.bin" in w.message for w in check.warnings)

    # Saved, the draft holds the ids again.
    renamed = text.replace("Push image", "Push the image")
    await _apply(db_session, flow, renamed, text)
    await db_session.refresh(flow)
    step = next(n for n in flow.definition_json["graph"]["nodes"] if n["id"] == "check")
    assert step["params"]["file_ids"] == [str(stored.id)]
    field = flow.definition_json["form"]["nodes"][0]["data"]
    assert field["default_value"] == [str(device.id)]


@pytest.mark.asyncio
async def test_a_device_default_that_is_gone_stays_as_its_id(db_session: AsyncSession) -> None:
    """Dropping it from the text would read as an edit nobody made."""
    from uuid import uuid4

    gone = str(uuid4())
    flow = FlowDefinition(name="Stale", definition_json={"schema_version": 2}, version=1)
    db_session.add(flow)
    await db_session.commit()
    definition = copy.deepcopy(DEFINITION)
    definition["form"] = {
        "nodes": [
            {
                "id": "f_targets",
                "kind": "field",
                "position_x": 0,
                "position_y": 0,
                "data": {
                    "field_id": "targets",
                    "field_type": "inventory.device",
                    "label": "Routers",
                    "config": {"role": "targets", "multiple": True},
                    "default_value": [gone],
                },
            }
        ],
        "edges": [],
    }
    await update_flow(
        flow_id=flow.id,
        request=FlowDefinitionCreate.model_validate({"name": "Stale", **definition}),
        principal=_principal(),
        db=db_session,
    )

    text = await _preview(db_session, flow)
    assert gone in text
    check = await _check(db_session, flow, text)
    assert check.valid, check.errors
    assert check.changed is False
