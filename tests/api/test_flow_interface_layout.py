# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for row-layout inference in the Flow Interface Builder compiler.

The compiler derives layout from canvas position only — no pixel widths:
- fields sharing a horizontal band form one row (ordered left-to-right)
- a field placed lower starts a new row (rows read top-to-bottom)
- fields on a row split the width equally at render time (the contract just
  lists how many share the row)
- sections sharing a band get the same ``row_index`` (rendered side-by-side);
  a section placed lower gets the next ``row_index``
"""

from __future__ import annotations

from apps.api.schemas import InterfaceGraph, InterfaceNode, InterfaceNodeData
from apps.api.services.flow_interface import compile_interface_graph, get_registry
from packages.core.enums import InterfaceNodeKind


def _field(
    node_id: str,
    field_id: str,
    *,
    x: float,
    y: float,
    parent: str | None = "sec1",
) -> InterfaceNode:
    return InterfaceNode(
        id=node_id,
        kind=InterfaceNodeKind.FIELD,
        parent_id=parent,
        position_x=x,
        position_y=y,
        data=InterfaceNodeData(
            field_id=field_id,
            field_type="core.text",
            label=field_id.title(),
        ),
    )


def _section(node_id: str = "sec1", *, x: float = 0, y: float = 0) -> InterfaceNode:
    return InterfaceNode(
        id=node_id,
        kind=InterfaceNodeKind.SECTION,
        position_x=x,
        position_y=y,
        data=InterfaceNodeData(label="Section"),
    )


def _compile(graph: InterfaceGraph):
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not any(p.severity == "error" for p in problems), [
        p.message for p in problems if p.severity == "error"
    ]
    return contract


def test_fields_on_same_band_share_a_row_left_to_right():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("n2", "right", x=240, y=0),
            _field("n1", "left", x=0, y=0),
        ]
    )
    section = _compile(graph).sections[0]

    assert len(section.rows) == 1
    assert section.rows[0].field_ids == ["left", "right"]


def test_field_placed_lower_starts_new_row():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("n2", "second", x=0, y=200),
            _field("n1", "first", x=0, y=0),
        ]
    )
    section = _compile(graph).sections[0]

    assert [r.field_ids for r in section.rows] == [["first"], ["second"]]


def test_mixed_rows_read_like_a_book():
    # Row 1: a, b  |  Row 2: c (alone)  |  Row 3: d, e
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("na", "a", x=0, y=0),
            _field("nb", "b", x=240, y=0),
            _field("nc", "c", x=0, y=200),
            _field("nd", "d", x=0, y=400),
            _field("ne", "e", x=240, y=400),
        ]
    )
    section = _compile(graph).sections[0]

    assert [r.field_ids for r in section.rows] == [["a", "b"], ["c"], ["d", "e"]]


def test_four_fields_one_row():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("n1", "a", x=0, y=0),
            _field("n2", "b", x=200, y=0),
            _field("n3", "c", x=400, y=0),
            _field("n4", "d", x=600, y=0),
        ]
    )
    section = _compile(graph).sections[0]

    assert len(section.rows) == 1
    assert section.rows[0].field_ids == ["a", "b", "c", "d"]


def test_sections_side_by_side_share_row_index():
    graph = InterfaceGraph(
        nodes=[
            _section("left", x=0, y=0),
            _section("right", x=600, y=0),
            _field("n1", "a", x=0, y=0, parent="left"),
            _field("n2", "b", x=0, y=0, parent="right"),
        ]
    )
    sections = {s.id: s for s in _compile(graph).sections}

    assert sections["left"].row_index == 0
    assert sections["right"].row_index == 0


def test_section_placed_lower_gets_next_row_index():
    graph = InterfaceGraph(
        nodes=[
            _section("top", x=0, y=0),
            _section("bottom", x=0, y=400),
            _field("n1", "a", x=0, y=0, parent="top"),
            _field("n2", "b", x=0, y=0, parent="bottom"),
        ]
    )
    sections = {s.id: s for s in _compile(graph).sections}

    assert sections["top"].row_index == 0
    assert sections["bottom"].row_index == 1


def test_orphan_fields_form_default_section_below():
    graph = InterfaceGraph(
        nodes=[
            _section("top", x=0, y=0),
            _field("n1", "a", x=0, y=0, parent="top"),
            # No parent → orphan, placed in implicit _default section.
            _field("n2", "loose1", x=0, y=0, parent=None),
            _field("n3", "loose2", x=240, y=0, parent=None),
        ]
    )
    sections = {s.id: s for s in _compile(graph).sections}

    assert "_default" in sections
    default = sections["_default"]
    assert default.row_index == 1  # below the single authored section row
    assert default.rows[0].field_ids == ["loose1", "loose2"]


# ── Notes: display-only text blocks ─────────────────────────────────────────


def _note(
    node_id: str,
    *,
    x: float,
    y: float,
    text: str = "Read **this** first.",
    title: str | None = None,
    parent: str | None = "sec1",
) -> InterfaceNode:
    return InterfaceNode(
        id=node_id,
        kind=InterfaceNodeKind.NOTE,
        parent_id=parent,
        position_x=x,
        position_y=y,
        data=InterfaceNodeData(label=title, description=text),
    )


def test_note_gets_its_own_row_above_fields_below_it():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _note("intro", x=0, y=0, title="Before you start"),
            _field("n1", "host", x=0, y=200),
        ]
    )
    contract = _compile(graph)
    section = contract.sections[0]

    assert [(r.note_ids, r.field_ids) for r in section.rows] == [(["intro"], []), ([], ["host"])]
    assert contract.notes["intro"].title == "Before you start"
    assert contract.notes["intro"].text == "Read **this** first."


def test_note_never_shares_a_row_with_fields():
    # The note sits in the same band as the fields: it still gets a row of its
    # own, placed first because its top edge is level with theirs.
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("n1", "a", x=0, y=0),
            _note("tip", x=480, y=0),
            _field("n2", "b", x=240, y=0),
        ]
    )
    section = _compile(graph).sections[0]

    assert [(r.note_ids, r.field_ids) for r in section.rows] == [(["tip"], []), ([], ["a", "b"])]


def test_note_between_field_rows_keeps_its_place():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("n1", "first", x=0, y=0),
            _note("warn", x=0, y=200),
            _field("n2", "second", x=0, y=400),
        ]
    )
    section = _compile(graph).sections[0]

    assert [(r.note_ids, r.field_ids) for r in section.rows] == [
        ([], ["first"]),
        (["warn"], []),
        ([], ["second"]),
    ]


def test_notes_in_one_band_share_a_row_left_to_right():
    graph = InterfaceGraph(nodes=[_section(), _note("right", x=300, y=0), _note("left", x=0, y=0)])
    section = _compile(graph).sections[0]

    assert [r.note_ids for r in section.rows] == [["left", "right"]]


def test_section_with_only_notes_compiles():
    graph = InterfaceGraph(nodes=[_section(), _note("only", x=0, y=0)])
    contract = _compile(graph)

    assert contract.fields == {}
    assert [r.note_ids for r in contract.sections[0].rows] == [["only"]]


def test_orphan_note_joins_the_default_section():
    graph = InterfaceGraph(
        nodes=[
            _section("top"),
            _field("n1", "a", x=0, y=0, parent="top"),
            _note("loose", x=0, y=0, parent=None),
        ]
    )
    sections = {s.id: s for s in _compile(graph).sections}

    assert [r.note_ids for r in sections["_default"].rows] == [["loose"]]
    assert sections["_default"].row_index == 1  # level with the section → after it


def _layout(contract) -> list[tuple[str, int, list[list[str]]]]:
    """(section id, row_index, rows as field or note ids) in page order."""
    return [
        (s.id, s.row_index, [r.note_ids or r.field_ids for r in s.rows]) for s in contract.sections
    ]


def test_loose_note_above_the_sections_comes_first():
    # A note placed above a section, outside it, opens the form instead of
    # dropping to the bottom.
    graph = InterfaceGraph(
        nodes=[
            _note("intro", x=0, y=-200, parent=None),
            _section("dc", y=0),
            _field("n1", "site", x=0, y=40, parent="dc"),
        ]
    )

    assert _layout(_compile(graph)) == [("_default", 0, [["intro"]]), ("dc", 1, [["site"]])]


def test_loose_content_between_and_below_sections_keeps_its_place():
    graph = InterfaceGraph(
        nodes=[
            _section("top", y=0),
            _field("n1", "a", x=0, y=40, parent="top"),
            _note("between", x=0, y=300, parent=None),
            _section("bottom", y=500),
            _field("n2", "b", x=0, y=40, parent="bottom"),
            _field("n3", "loose", x=0, y=900, parent=None),
        ]
    )

    assert _layout(_compile(graph)) == [
        ("top", 0, [["a"]]),
        ("_default", 1, [["between"]]),
        ("bottom", 2, [["b"]]),
        ("_default_2", 3, [["loose"]]),
    ]


def test_loose_rows_between_the_same_sections_share_one_section():
    graph = InterfaceGraph(
        nodes=[
            _note("tip", x=0, y=-400, parent=None),
            _field("n1", "early", x=0, y=-200, parent=None),
            _section("main", y=0),
        ]
    )

    assert _layout(_compile(graph)) == [("_default", 0, [["tip"], ["early"]]), ("main", 1, [])]


def test_loose_section_ids_skip_authored_ones():
    graph = InterfaceGraph(
        nodes=[
            _note("intro", x=0, y=-200, parent=None),
            _section("_default", y=0),
            _field("n1", "a", x=0, y=40, parent="_default"),
        ]
    )

    assert [s.id for s in _compile(graph).sections] == ["_default_2", "_default"]


def test_graph_without_notes_compiles_exactly_as_before():
    graph = InterfaceGraph(
        nodes=[
            _section(),
            _field("na", "a", x=0, y=0),
            _field("nb", "b", x=240, y=0),
            _field("nc", "c", x=0, y=200),
        ]
    )
    contract = _compile(graph)

    assert contract.notes == {}
    assert all(r.note_ids == [] for r in contract.sections[0].rows)
    assert [r.field_ids for r in contract.sections[0].rows] == [["a", "b"], ["c"]]
