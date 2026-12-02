# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the branch node: flow graph validation and YAML serializer
round-trip of branch fields."""

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition
from apps.api.routers.flows.lifecycle import _control_flow_commit_errors, validate_flow
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    serialize_flow_definition,
)

# ============================================================
# Helpers
# ============================================================


def _branch_graph(
    branch_overrides: dict | None = None,
    extra_edges: list[dict] | None = None,
    drop_edge_ids: set[str] | None = None,
) -> dict:
    branch = {
        "id": "br",
        "type": "branch",
        "name": "Branch",
        "branch_mode": "rules",
        "cases": [
            {"id": "c1", "label": "low disk", "when": "steps.check.output.free_gb | int < 10"},
            {"id": "c2", "label": "no backup", "when": "not steps.backup.output.ok"},
        ],
    }
    if branch_overrides:
        branch.update(branch_overrides)

    edges = [
        {"id": "e1", "source": "start", "source_outcome": "start", "target": "br"},
        {"id": "e2", "source": "br", "source_outcome": "case:c1", "target": "end-fail"},
        {"id": "e3", "source": "br", "source_outcome": "case:c2", "target": "end-fail"},
        {"id": "e4", "source": "br", "source_outcome": "else", "target": "end"},
    ]
    if drop_edge_ids:
        edges = [e for e in edges if e["id"] not in drop_edge_ids]
    if extra_edges:
        edges.extend(extra_edges)

    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            branch,
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            {
                "id": "end-fail",
                "type": "terminal",
                "name": "End Fail",
                "terminal_status": "failure",
            },
        ],
        "edges": edges,
        "start_node_id": "start",
    }


def _make_flow(db: AsyncSession, graph: dict) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"branch-flow-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db.add(flow)
    return flow


# ============================================================
# validate_flow
# ============================================================


@pytest.mark.asyncio
async def test_validate_flow_accepts_branch_node(db_session: AsyncSession):
    flow = _make_flow(db_session, _branch_graph())
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid, validation.errors
    assert validation.errors == []


@pytest.mark.asyncio
async def test_validate_flow_accepts_unwired_error_outcome(db_session: AsyncSession):
    """The error outcome is optional — unwired means the run fails on error.

    The baseline graph wires every case and else but NOT error; validation
    must stay clean with no diagnostic about the error outcome."""
    graph = _branch_graph()
    assert not any(e.get("source_outcome") == "error" for e in graph["edges"])
    flow = _make_flow(db_session, graph)
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid
    assert not any("'error'" in msg for msg in validation.errors + validation.warnings)


@pytest.mark.asyncio
async def test_validate_flow_accepts_wired_error_outcome(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            extra_edges=[
                {"id": "e5", "source": "br", "source_outcome": "error", "target": "end-fail"}
            ]
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_flow_rejects_branch_without_cases(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={"cases": []},
            drop_edge_ids={"e2", "e3"},
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("at least one case" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_duplicate_case_ids(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "cases": [
                    {"id": "c1", "label": "one", "when": "true"},
                    {"id": "c1", "label": "two", "when": "false"},
                ]
            },
            drop_edge_ids={"e3"},
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("duplicate case id 'c1'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_unwired_else(db_session: AsyncSession):
    flow = _make_flow(db_session, _branch_graph(drop_edge_ids={"e4"}))
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("outcomes without an outgoing edge" in e and "else" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_unwired_case(db_session: AsyncSession):
    flow = _make_flow(db_session, _branch_graph(drop_edge_ids={"e3"}))
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("case:c2" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_unknown_branch_outcome_edge(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            extra_edges=[
                {"id": "e9", "source": "br", "source_outcome": "case:ghost", "target": "end"}
            ]
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("has no outcome 'case:ghost'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_missing_when_in_rules_mode(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "cases": [
                    {"id": "c1", "label": "one", "when": "true"},
                    {"id": "c2", "label": "two"},
                ]
            }
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("missing a 'when' condition" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_rejects_bad_expression_syntax(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "cases": [
                    {"id": "c1", "label": "bad", "when": "1 +* 2"},
                    {"id": "c2", "label": "ok", "when": "true"},
                ]
            }
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("invalid expression syntax" in e for e in validation.errors)


@pytest.mark.parametrize(
    "expr",
    [
        "inputs.name | regex_replace('^v', '') == '17'",
        "(inputs.text | regex_search('[0-9]+')) != ''",
        "inputs.flag | bool",
        "inputs.flag | ternary('a', 'b') == 'a'",
        "inputs.word | quote",
        "inputs.word | mandatory",
    ],
)
def test_expression_check_knows_the_project_filters(expr: str) -> None:
    """The worker evaluates expressions with the project's filters, so saving
    must not call them unknown (Jinja refuses an unknown filter on compile)."""
    from apps.api.routers.flows.lifecycle import _branch_expression_error

    assert _branch_expression_error(expr) is None


def test_expression_check_still_refuses_an_unknown_filter() -> None:
    from apps.api.routers.flows.lifecycle import _branch_expression_error

    error = _branch_expression_error("inputs.name | no_such_filter")
    assert error is not None
    assert "No filter named 'no_such_filter'" in error


def test_expression_check_reports_a_tuple_slice_as_invalid_syntax() -> None:
    """Jinja parses ``x[1, :]`` but cannot compile it; saving reports it as a syntax error."""
    from apps.api.routers.flows.lifecycle import _branch_expression_error

    error = _branch_expression_error("x[1, :]")
    assert error is not None
    assert error.startswith("invalid expression syntax")


def test_quote_refuses_a_result_longer_than_the_template_limit() -> None:
    from packages.core.templates.filters import CUSTOM_FILTERS
    from packages.core.templates.sandbox import MAX_TEMPLATE_VALUE_LENGTH

    quote = CUSTOM_FILTERS["quote"]
    assert quote("it's") == "'it'\"'\"'s'"
    with pytest.raises(ValueError, match="longer than"):
        quote("'" * (MAX_TEMPLATE_VALUE_LENGTH // 4))


def test_checking_chained_quotes_over_a_constant_stays_small() -> None:
    """Jinja folds a filter chain over a constant while compiling. Each quote
    roughly triples a string of quotes, so the save-time check must stop at the
    template limit instead of building gigabytes."""
    import tracemalloc

    from apps.api.routers.flows.lifecycle import _branch_expression_error

    tracemalloc.start()
    try:
        assert _branch_expression_error('"\'"' + " | quote" * 30) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 100 * 1024 * 1024


def test_expression_check_covers_every_project_filter() -> None:
    """A filter added for the worker is known to the save-time check too."""
    from apps.api.routers.flows.lifecycle import _branch_expression_error
    from packages.core.templates.filters import CUSTOM_FILTERS

    for name in CUSTOM_FILTERS:
        assert _branch_expression_error(f"x | {name}") is None, name


@pytest.mark.asyncio
async def test_validate_flow_rejects_secret_helper_in_condition(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "cases": [
                    {"id": "c1", "label": "sneaky", "when": "secret('vault://a/b')"},
                    {"id": "c2", "label": "ok", "when": "true"},
                ]
            }
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("secret()" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_value_mode_requires_value_expr(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "branch_mode": "value",
                "cases": [
                    {"id": "c1", "label": "one", "equals": "a"},
                    {"id": "c2", "label": "two", "equals": "b"},
                ],
            }
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("value mode requires 'value_expr'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_value_mode_requires_equals_per_case(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _branch_graph(
            branch_overrides={
                "branch_mode": "value",
                "value_expr": "steps.detect.output.platform",
                "cases": [
                    {"id": "c1", "label": "one", "equals": "a"},
                    {"id": "c2", "label": "two"},
                ],
            }
        ),
    )
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("missing an 'equals' value" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_flow_accepts_trigger_limit_zero_on_branch(db_session: AsyncSession):
    flow = _make_flow(db_session, _branch_graph(branch_overrides={"trigger_limit": 0}))
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_flow_rejects_invalid_trigger_limit_on_branch(db_session: AsyncSession):
    flow = _make_flow(db_session, _branch_graph(branch_overrides={"trigger_limit": -1}))
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("trigger_limit must be a non-negative integer" in e for e in validation.errors)


# ============================================================
# Serializer round-trip
# ============================================================


def test_serializer_roundtrips_branch_fields():
    definition = {"version": "2.0", "inputs": {}, "graph": _branch_graph()}

    compact = serialize_flow_definition(definition)
    hydrated = deserialize_flow_definition(compact)

    nodes_by_id = {n["id"]: n for n in hydrated["graph"]["nodes"]}
    branch = nodes_by_id["br"]
    assert branch["branch_mode"] == "rules"
    assert [c["id"] for c in branch["cases"]] == ["c1", "c2"]
    assert branch["cases"][0]["when"] == "steps.check.output.free_gb | int < 10"
    # Non-branch nodes hydrate the defaults as None
    assert nodes_by_id["start"].get("cases") is None


def test_serializer_strips_default_branch_fields_from_non_branch_nodes():
    definition = {"version": "2.0", "inputs": {}, "graph": _branch_graph()}

    compact = serialize_flow_definition(definition)

    start = next(n for n in compact["graph"]["nodes"] if n["id"] == "start")
    assert "cases" not in start
    assert "branch_mode" not in start
    assert "value_expr" not in start


def test_serializer_roundtrip_preserves_case_outcome_edges():
    # Regression: compact edge notation is "node:outcome" and branch outcomes
    # themselves contain a colon ("case:c1"), so "br:case:c1" must split on
    # the FIRST colon — rsplit corrupted it to node "br:case" + outcome "c1".
    defn = {
        "version": "2.0",
        "inputs": {},
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "S", "position_x": 0, "position_y": 0},
                {
                    "id": "br",
                    "type": "branch",
                    "name": "B",
                    "branch_mode": "rules",
                    "cases": [{"id": "c1", "label": "x", "when": "1 < 2"}],
                    "position_x": 1,
                    "position_y": 0,
                },
                {
                    "id": "t",
                    "type": "terminal",
                    "name": "T",
                    "terminal_status": "success",
                    "position_x": 2,
                    "position_y": 0,
                },
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "br"},
                {"id": "e2", "source": "br", "source_outcome": "case:c1", "target": "t"},
                {"id": "e3", "source": "br", "source_outcome": "else", "target": "t"},
            ],
        },
    }
    hydrated = deserialize_flow_definition(serialize_flow_definition(defn))
    # Edges have no ids after the round-trip; key them by their outcome.
    by_outcome = {e["source_outcome"]: e for e in hydrated["graph"]["edges"]}
    assert by_outcome["case:c1"]["source"] == "br"
    assert by_outcome["case:c1"]["target"] == "t"
    assert by_outcome["else"]["source"] == "br"
    assert by_outcome["else"]["target"] == "t"


def test_branch_expression_check_does_not_build_an_oversized_constant():
    """Saving checks the expression's syntax without folding ``'a' * 10**10``."""
    import time
    import tracemalloc

    from apps.api.routers.flows.lifecycle import _branch_expression_error

    tracemalloc.start()
    started = time.monotonic()
    assert _branch_expression_error("'a' * 10**10 == 'a'") is None
    assert _branch_expression_error("[0] * 10**10") is None
    elapsed = time.monotonic() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 2.0
    assert peak < 64 * 1024 * 1024
    assert _branch_expression_error("steps.x.output ==") is not None


# ============================================================
# Edges to missing nodes
# ============================================================


def _graph_with_case_c2_to_missing_node() -> dict:
    """The branch graph with case c2's only edge pointing at a node that does not exist."""
    graph = _branch_graph(drop_edge_ids={"e3"})
    graph["edges"].append(
        {"id": "e9", "source": "br", "source_outcome": "case:c2", "target": "missing"}
    )
    return graph


@pytest.mark.asyncio
async def test_validate_flow_rejects_case_edge_to_missing_node(db_session: AsyncSession):
    flow = _make_flow(db_session, _graph_with_case_c2_to_missing_node())
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)

    assert not validation.valid
    assert any("outcomes without an outgoing edge: case:c2" in e for e in validation.errors)


def test_commit_gate_rejects_case_edge_to_missing_node():
    errors = _control_flow_commit_errors({"graph": _graph_with_case_c2_to_missing_node()})
    assert any("outcomes without an outgoing edge: case:c2" in e for e in errors)


def test_commit_gate_rejects_else_edge_to_missing_node():
    graph = _branch_graph(drop_edge_ids={"e4"})
    graph["edges"].append(
        {"id": "e9", "source": "br", "source_outcome": "else", "target": "missing"}
    )
    errors = _control_flow_commit_errors({"graph": graph})
    assert any("outcomes without an outgoing edge: else" in e for e in errors)


def test_commit_gate_accepts_branch_wired_to_existing_nodes():
    assert _control_flow_commit_errors({"graph": _branch_graph()}) == []
