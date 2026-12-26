# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for loop and set_vars node validation and serializer round-trip."""

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FlowDefinition
from apps.api.routers.flows.lifecycle import validate_flow
from apps.api.services.flow_serializer import (
    deserialize_flow_definition,
    serialize_flow_definition,
)
from packages.core.flow_definition import MAX_GRAPH_NODES


def _loop_graph(loop_overrides=None, extra_edges=None, drop_edge_ids=None, body_extra=None):
    loop = {
        "id": "loop",
        "type": "loop",
        "name": "Loop",
        "loop_mode": "count",
        "count": 3,
        "max_iterations": 10,
    }
    if loop_overrides:
        loop.update(loop_overrides)
    nodes = [
        {"id": "start", "type": "start", "name": "Start"},
        loop,
        # Use a set_vars body node so the test does not depend on any handler
        # plugin being installed (handler validation is exercised elsewhere).
        {
            "id": "s1",
            "type": "set_vars",
            "name": "Body",
            "assignments": [{"name": "n", "expr": "(run.vars.n | default(0) | int) + 1"}],
        },
        {"id": "le", "type": "loop_end", "name": "End", "loop_ref": "loop"},
        {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
    ]
    if body_extra:
        nodes.extend(body_extra)
    edges = [
        {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
        {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
        {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
        {"id": "e4", "source": "loop", "source_outcome": "done", "target": "done"},
    ]
    if drop_edge_ids:
        edges = [e for e in edges if e["id"] not in drop_edge_ids]
    if extra_edges:
        edges.extend(extra_edges)
    return {"nodes": nodes, "edges": edges, "start_node_id": "start"}


def _make_flow(db: AsyncSession, graph: dict) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name=f"loop-flow-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db.add(flow)
    return flow


# ============================================================
# Loop validation
# ============================================================


@pytest.mark.asyncio
async def test_validate_accepts_count_loop(db_session: AsyncSession):
    flow = _make_flow(db_session, _loop_graph())
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_accepts_while_loop(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _loop_graph(
            loop_overrides={"loop_mode": "while", "condition": "run.vars.n < 3", "count": None}
        ),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_missing_condition(db_session: AsyncSession):
    flow = _make_flow(db_session, _loop_graph(loop_overrides={"loop_mode": "while", "count": None}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("requires a 'condition'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_secret_in_condition(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _loop_graph(
            loop_overrides={
                "loop_mode": "while",
                "condition": "secret('vault://a/b')",
                "count": None,
            }
        ),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("secret()" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_unwired_iterate(db_session: AsyncSession):
    # Removing the iterate edge leaves the body empty / iterate unwired.
    flow = _make_flow(db_session, _loop_graph(drop_edge_ids={"e2"}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("iterate" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_missing_loop_end(db_session: AsyncSession):
    graph = _loop_graph()
    # Drop the loop_end node and its edge; wire body straight back is impossible,
    # so remove the loop_end reference entirely.
    graph["nodes"] = [n for n in graph["nodes"] if n["id"] != "le"]
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e3"]
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("no matching loop_end" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_loop_end_with_bad_ref(db_session: AsyncSession):
    graph = _loop_graph()
    for n in graph["nodes"]:
        if n["id"] == "le":
            n["loop_ref"] = "ghost"
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("does not exist" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_accepts_break_edge_leaving_body(db_session: AsyncSession):
    # A body node routing outside the loop body is a break: it exits the loop
    # early and is legal as long as the body has no fork.
    flow = _make_flow(
        db_session,
        _loop_graph(
            extra_edges=[{"id": "e9", "source": "s1", "source_outcome": "error", "target": "done"}]
        ),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_break_from_fork_body(db_session: AsyncSession):
    # With a fork inside the body a sibling branch could still be running when
    # the breaking token leaves, so break is disallowed there.
    graph = _loop_graph()
    graph["nodes"].extend(
        [
            {"id": "fork", "type": "fork", "name": "F"},
            {
                "id": "b2",
                "type": "set_vars",
                "name": "B2",
                "assignments": [{"name": "m", "expr": "1"}],
            },
            {"id": "join", "type": "join", "name": "J"},
        ]
    )
    graph["edges"] = [e for e in graph["edges"] if e["id"] not in {"e2", "e3"}]
    graph["edges"].extend(
        [
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "fork"},
            {"id": "f1", "source": "fork", "source_outcome": "fork", "target": "s1"},
            {"id": "f2", "source": "fork", "source_outcome": "fork", "target": "b2"},
            {"id": "j1", "source": "s1", "source_outcome": "success", "target": "join"},
            {"id": "j2", "source": "b2", "source_outcome": "success", "target": "join"},
            {"id": "j3", "source": "join", "source_outcome": "joined", "target": "le"},
            # The break edge under test: s1 leaves the body mid-fork.
            {"id": "e9", "source": "s1", "source_outcome": "error", "target": "done"},
        ]
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("contains a fork" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_body_edge_back_to_head(db_session: AsyncSession):
    # Continue must go through the loop end; a direct body -> head edge would
    # re-run the current iteration without advancing the index.
    flow = _make_flow(
        db_session,
        _loop_graph(
            extra_edges=[{"id": "e9", "source": "s1", "source_outcome": "error", "target": "loop"}]
        ),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("back to the loop head" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_entry_into_body(db_session: AsyncSession):
    # The only way into a loop body is through its head.
    graph = _loop_graph()
    graph["nodes"].append(
        {
            "id": "sv0",
            "type": "set_vars",
            "name": "Outside",
            "assignments": [{"name": "x", "expr": "1"}],
        }
    )
    # Re-route entry through sv0 and sneak its error outcome into the body.
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e1"]
    graph["edges"].extend(
        [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "sv0"},
            {"id": "e1b", "source": "sv0", "source_outcome": "success", "target": "loop"},
            {"id": "e9", "source": "sv0", "source_outcome": "error", "target": "s1"},
        ]
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("enters the loop body" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_overlapping_loops(db_session: AsyncSession):
    # Two loops iterating over the same body node without nesting.
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "la",
                "type": "loop",
                "name": "A",
                "loop_mode": "count",
                "count": 2,
                "max_iterations": 2,
            },
            {
                "id": "lb",
                "type": "loop",
                "name": "B",
                "loop_mode": "count",
                "count": 2,
                "max_iterations": 2,
            },
            {
                "id": "shared",
                "type": "set_vars",
                "name": "Shared",
                "assignments": [{"name": "n", "expr": "1"}],
            },
            {"id": "ea", "type": "loop_end", "name": "EA", "loop_ref": "la"},
            {"id": "eb", "type": "loop_end", "name": "EB", "loop_ref": "lb"},
            {"id": "done", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "la"},
            {"id": "e2", "source": "la", "source_outcome": "iterate", "target": "shared"},
            {"id": "e3", "source": "la", "source_outcome": "done", "target": "lb"},
            {"id": "e4", "source": "lb", "source_outcome": "iterate", "target": "shared"},
            {"id": "e5", "source": "shared", "source_outcome": "success", "target": "ea"},
            {"id": "e6", "source": "shared", "source_outcome": "error", "target": "eb"},
            {"id": "e7", "source": "lb", "source_outcome": "done", "target": "done"},
        ],
        "start_node_id": "start",
    }
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("overlap" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_concurrent_fork_entry(db_session: AsyncSession):
    # Two parallel fork branches must not both lead into the same loop head.
    graph = _loop_graph()
    graph["nodes"].extend(
        [
            {"id": "fork", "type": "fork", "name": "F"},
            {
                "id": "ga",
                "type": "set_vars",
                "name": "GA",
                "assignments": [{"name": "a", "expr": "1"}],
            },
            {
                "id": "gb",
                "type": "set_vars",
                "name": "GB",
                "assignments": [{"name": "b", "expr": "1"}],
            },
        ]
    )
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e1"]
    graph["edges"].extend(
        [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "fork"},
            {"id": "f1", "source": "fork", "source_outcome": "fork", "target": "ga"},
            {"id": "f2", "source": "fork", "source_outcome": "fork", "target": "gb"},
            {"id": "g1", "source": "ga", "source_outcome": "success", "target": "loop"},
            {"id": "g2", "source": "gb", "source_outcome": "success", "target": "loop"},
        ]
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("entered concurrently" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_any_join_in_body(db_session: AsyncSession):
    graph = _loop_graph()
    # Rewire body to include a fork/join with mode 'any'.
    graph["nodes"].extend(
        [
            {"id": "fork", "type": "fork", "name": "F"},
            {
                "id": "b2",
                "type": "set_vars",
                "name": "B2",
                "assignments": [{"name": "m", "expr": "1"}],
            },
            {"id": "join", "type": "join", "name": "J", "join_mode": "any"},
        ]
    )
    graph["edges"] = [e for e in graph["edges"] if e["id"] not in {"e2", "e3"}]
    graph["edges"].extend(
        [
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "fork"},
            {"id": "f1", "source": "fork", "source_outcome": "fork", "target": "s1"},
            {"id": "f2", "source": "fork", "source_outcome": "fork", "target": "b2"},
            {"id": "j1", "source": "s1", "source_outcome": "success", "target": "join"},
            {"id": "j2", "source": "b2", "source_outcome": "success", "target": "join"},
            {"id": "j3", "source": "join", "source_outcome": "joined", "target": "le"},
        ]
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("join_mode='all'" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_excessive_budget(db_session: AsyncSession):
    flow = _make_flow(db_session, _loop_graph(loop_overrides={"max_iterations": 100000}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("execution budget too large" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_nested_loops_budget_is_multiplicative(db_session: AsyncSession):
    # outer(50) x inner(50) x body ~ well over the 750 default cap; a naive
    # additive estimate (~100) would wrongly pass this.
    graph = {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "outer",
                "type": "loop",
                "name": "O",
                "loop_mode": "count",
                "count": 50,
                "max_iterations": 50,
            },
            {
                "id": "inner",
                "type": "loop",
                "name": "I",
                "loop_mode": "count",
                "count": 50,
                "max_iterations": 50,
            },
            {
                "id": "b",
                "type": "set_vars",
                "name": "B",
                "assignments": [{"name": "n", "expr": "1"}],
            },
            {"id": "ie", "type": "loop_end", "name": "IE", "loop_ref": "inner"},
            {"id": "oe", "type": "loop_end", "name": "OE", "loop_ref": "outer"},
            {"id": "done", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "outer"},
            {"id": "e2", "source": "outer", "source_outcome": "iterate", "target": "inner"},
            {"id": "e3", "source": "inner", "source_outcome": "iterate", "target": "b"},
            {"id": "e4", "source": "b", "source_outcome": "success", "target": "ie"},
            {"id": "e5", "source": "inner", "source_outcome": "done", "target": "oe"},
            {"id": "e6", "source": "outer", "source_outcome": "done", "target": "done"},
        ],
        "start_node_id": "start",
    }
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("execution budget too large" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_allows_raised_budget(db_session: AsyncSession):
    # A larger single loop that exceeds the 750 default but fits a raised cap.
    graph = _loop_graph(
        loop_overrides={"max_iterations": 400},
        body_extra=[
            {
                "id": "b2",
                "type": "set_vars",
                "name": "B2",
                "assignments": [{"name": "m", "expr": "1"}],
            },
        ],
    )
    # Route the extra body node into the loop body: s1 -> b2 -> le.
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e3"]
    graph["edges"].extend(
        [
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "b2"},
            {"id": "e3b", "source": "b2", "source_outcome": "success", "target": "le"},
        ]
    )
    graph["max_total_node_executions"] = 2000
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_iterate_target_escaping_body(db_session: AsyncSession):
    # iterate points at a node that cannot reach loop_end -> the loop never returns.
    graph = _loop_graph()
    # Redirect iterate to the terminal (which cannot reach loop_end).
    for e in graph["edges"]:
        if e["id"] == "e2":
            e["target"] = "done"
    graph["edges"] = [e for e in graph["edges"] if e["id"] != "e3"]
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("cannot reach the" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_unsupported_on_body_failure(db_session: AsyncSession):
    flow = _make_flow(db_session, _loop_graph(loop_overrides={"on_body_failure": "continue"}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("on_body_failure" in e for e in validation.errors)


# ============================================================
# set_vars validation
# ============================================================


def _set_vars_graph(assignments):
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {"id": "sv", "type": "set_vars", "name": "Vars", "assignments": assignments},
            {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "sv"},
            {"id": "e2", "source": "sv", "source_outcome": "success", "target": "done"},
        ],
        "start_node_id": "start",
    }


@pytest.mark.asyncio
async def test_validate_accepts_set_vars(db_session: AsyncSession):
    flow = _make_flow(db_session, _set_vars_graph([{"name": "counter", "expr": "1"}]))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_set_vars_bad_name(db_session: AsyncSession):
    flow = _make_flow(db_session, _set_vars_graph([{"name": "1bad", "expr": "1"}]))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("invalid variable name" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_set_vars_duplicate(db_session: AsyncSession):
    flow = _make_flow(
        db_session,
        _set_vars_graph([{"name": "a", "expr": "1"}, {"name": "a", "expr": "2"}]),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("duplicate variable" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_set_vars_empty(db_session: AsyncSession):
    flow = _make_flow(db_session, _set_vars_graph([]))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("at least one assignment" in e for e in validation.errors)


# ============================================================
# Serializer round-trip
# ============================================================


def test_serializer_roundtrips_loop_and_set_vars():
    graph = _loop_graph()
    graph["nodes"].append(
        {"id": "sv", "type": "set_vars", "name": "V", "assignments": [{"name": "n", "expr": "1"}]}
    )
    definition = {"version": "2.0", "inputs": {}, "graph": graph}

    compact = serialize_flow_definition(definition)
    hydrated = deserialize_flow_definition(compact)

    nodes = {n["id"]: n for n in hydrated["graph"]["nodes"]}
    assert nodes["loop"]["loop_mode"] == "count"
    assert nodes["loop"]["count"] == 3
    assert nodes["le"]["loop_ref"] == "loop"
    assert nodes["sv"]["assignments"] == [{"name": "n", "expr": "1"}]
    # Defaults stripped from non-loop nodes
    start_compact = next(n for n in compact["graph"]["nodes"] if n["id"] == "start")
    assert "loop_mode" not in start_compact
    assert "assignments" not in start_compact


# ============================================================
# Commit gating + count/max consistency
# ============================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["params", "config"])
async def test_validate_rejects_until_join_monitor_in_body(db_session: AsyncSession, key: str):
    """Wherever the setting sits, the worker runs the monitor until_join: it cannot loop."""
    monitor = {
        "id": "mon",
        "type": "step",
        "name": "Watch",
        "handler": "monitor.connectivity",
        key: {"schedule_mode": "until_join"},
    }
    flow = _make_flow(
        db_session,
        _loop_graph(
            body_extra=[monitor],
            drop_edge_ids=["e3"],
            extra_edges=[
                {"id": "e5", "source": "s1", "source_outcome": "success", "target": "mon"},
                {"id": "e6", "source": "mon", "source_outcome": "success", "target": "le"},
            ],
        ),
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert any("until_join monitor 'mon'" in e for e in validation.errors), validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_count_exceeding_max_iterations(db_session: AsyncSession):
    # count mode with an explicit max below count would silently truncate the
    # loop; validation must surface the contradiction.
    flow = _make_flow(db_session, _loop_graph({"count": 50, "max_iterations": 10}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("exceeds max_iterations" in e for e in validation.errors)


def test_control_flow_commit_errors_gate():
    from apps.api.routers.flows.lifecycle import _control_flow_commit_errors

    valid = {"version": "2.0", "inputs": {}, "graph": _loop_graph()}
    assert _control_flow_commit_errors(valid) == []

    # Unwired 'done' outcome must block the commit.
    broken = {"version": "2.0", "inputs": {}, "graph": _loop_graph(drop_edge_ids={"e4"})}
    errors = _control_flow_commit_errors(broken)
    assert any("'done' outcome must be wired" in e for e in errors)

    # Graphs without control-flow nodes are never gated.
    plain = {
        "version": "2.0",
        "inputs": {},
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                {"id": "t", "type": "terminal", "name": "T", "terminal_status": "success"},
            ],
            "edges": [{"id": "e1", "source": "start", "source_outcome": "start", "target": "t"}],
            "start_node_id": "start",
        },
    }
    assert _control_flow_commit_errors(plain) == []


@pytest.mark.asyncio
async def test_validate_iteration_delay_bounds(db_session: AsyncSession):
    # In range passes; negative, oversized, and non-integer values are rejected.
    ok = _make_flow(db_session, _loop_graph({"iteration_delay_sec": 30}))
    await db_session.flush()
    validation = await validate_flow(ok.id, db_session)
    assert validation.valid, validation.errors
    assert not any("iteration_delay_sec" in e for e in validation.errors)

    for bad in (-1, 3601, "10", 2.5, True):
        flow = _make_flow(db_session, _loop_graph({"iteration_delay_sec": bad}))
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert not validation.valid, bad
        assert any(
            "iteration_delay_sec must be an integer between 0 and 3600" in e
            for e in validation.errors
        ), bad


# ============================================================
# Parallel iterations (max_parallel_iterations)
# ============================================================


def _parallel_loop_graph(
    loop_overrides=None, extra_edges=None, drop_edge_ids=None, body_extra=None
):
    """A loop graph whose body is a pause node.

    The shared ``_loop_graph`` body is a set_vars node, which a parallel loop
    rejects (concurrent iterations race on run variables) — and a pause node
    keeps the graph free of any handler-plugin dependency.
    """
    graph = _loop_graph(
        loop_overrides=loop_overrides,
        extra_edges=extra_edges,
        drop_edge_ids=drop_edge_ids,
        body_extra=body_extra,
    )
    for node in graph["nodes"]:
        if node["id"] == "s1":
            node.clear()
            node.update(
                {
                    "id": "s1",
                    "type": "pause",
                    "name": "Body",
                    "handler": "control.pause",
                    "config": {"message": "hold"},
                }
            )
    return graph


@pytest.mark.asyncio
async def test_validate_max_parallel_iterations_bounds(db_session: AsyncSession):
    # In range passes; zero, negative, oversized and non-integer values are rejected.
    for good in (1, 4, 100000):
        ok = _make_flow(db_session, _parallel_loop_graph({"max_parallel_iterations": good}))
        await db_session.flush()
        validation = await validate_flow(ok.id, db_session)
        assert validation.valid, (good, validation.errors)

    for bad in (0, -1, "4", 2.5, True):
        flow = _make_flow(db_session, _parallel_loop_graph({"max_parallel_iterations": bad}))
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert not validation.valid, bad
        assert any(
            "max_parallel_iterations must be an integer >= 1" in e for e in validation.errors
        ), bad

    over = _make_flow(db_session, _parallel_loop_graph({"max_parallel_iterations": 100001}))
    await db_session.flush()
    validation = await validate_flow(over.id, db_session)
    assert not validation.valid
    assert any("must be an integer <= 100000" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_parallel_iterations_only_for_count_and_for_each(
    db_session: AsyncSession,
):
    for mode, extra in (
        ("count", {"count": 3}),
        ("for_each", {"items_expr": "run.vars.hosts", "count": None}),
    ):
        flow = _make_flow(
            db_session,
            _parallel_loop_graph({"loop_mode": mode, "max_parallel_iterations": 3, **extra}),
        )
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert validation.valid, (mode, validation.errors)

    for mode in ("while", "until"):
        flow = _make_flow(
            db_session,
            _parallel_loop_graph(
                {"loop_mode": mode, "condition": "true", "max_parallel_iterations": 3}
            ),
        )
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert not validation.valid, mode
        assert any("only supported for count and for_each modes" in e for e in validation.errors), (
            mode
        )


@pytest.mark.asyncio
async def test_validate_rejects_iteration_delay_with_parallel_iterations(
    db_session: AsyncSession,
):
    flow = _make_flow(
        db_session, _parallel_loop_graph({"max_parallel_iterations": 3, "iteration_delay_sec": 5})
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("cannot be combined with max_parallel_iterations" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_parallel_failure_policy(db_session: AsyncSession):
    for policy in ("drain", "cancel", "continue"):
        flow = _make_flow(
            db_session,
            _parallel_loop_graph({"max_parallel_iterations": 2, "parallel_failure_policy": policy}),
        )
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert validation.valid, (policy, validation.errors)

    unknown = _make_flow(
        db_session,
        _parallel_loop_graph({"max_parallel_iterations": 2, "parallel_failure_policy": "retry"}),
    )
    await db_session.flush()
    validation = await validate_flow(unknown.id, db_session)
    assert not validation.valid
    assert any("invalid parallel_failure_policy" in e for e in validation.errors)

    # The policy is meaningless without concurrency.
    lonely = _make_flow(db_session, _parallel_loop_graph({"parallel_failure_policy": "drain"}))
    await db_session.flush()
    validation = await validate_flow(lonely.id, db_session)
    assert not validation.valid
    assert any(
        "parallel_failure_policy requires max_parallel_iterations > 1" in e
        for e in validation.errors
    )


@pytest.mark.asyncio
async def test_validate_rejects_unsupported_body_nodes_when_parallel(db_session: AsyncSession):
    """v1 rejects body topologies whose state cannot be scoped per iteration."""
    # The default body node is a set_vars, which races on run variables.
    flow = _make_flow(db_session, _loop_graph({"max_parallel_iterations": 3}))
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("set_vars 's1' is not supported inside the body" in e for e in validation.errors), (
        validation.errors
    )

    # ... and the same graph is fine while the loop stays sequential.
    sequential = _make_flow(db_session, _loop_graph())
    await db_session.flush()
    validation = await validate_flow(sequential.id, db_session)
    assert validation.valid, validation.errors


def _tf_plan_body(graph):
    """Replace the body node with a tf.plan step (state keyed by its node id)."""
    for node in graph["nodes"]:
        if node["id"] == "s1":
            node.clear()
            node.update(
                {
                    "id": "s1",
                    "type": "step",
                    "name": "Plan",
                    "handler": "tf.plan",
                    "params": {"source_dir": "tf", "state": "ephemeral"},
                }
            )
    return graph


@pytest.mark.asyncio
async def test_validate_rejects_node_scoped_steps_inside_parallel_body(db_session: AsyncSession):
    """tf.plan keeps its working directory per node: parallel iterations would share it."""
    flow = _make_flow(
        db_session, _tf_plan_body(_parallel_loop_graph({"max_parallel_iterations": 2}))
    )
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert any(
        "step 's1' (tf.plan) keeps its run state per step" in e for e in validation.errors
    ), validation.errors

    sequential = _make_flow(db_session, _tf_plan_body(_parallel_loop_graph()))
    await db_session.flush()
    validation = await validate_flow(sequential.id, db_session)
    assert not any("keeps its run state per step" in e for e in validation.errors)


@pytest.mark.asyncio
async def test_validate_rejects_nested_loop_inside_parallel_body(db_session: AsyncSession):
    graph = _parallel_loop_graph(
        {"max_parallel_iterations": 2},
        body_extra=[
            {
                "id": "inner",
                "type": "loop",
                "name": "Inner",
                "loop_mode": "count",
                "count": 2,
            },
            {"id": "ie", "type": "loop_end", "name": "InnerEnd", "loop_ref": "inner"},
        ],
        extra_edges=[
            {"id": "e5", "source": "inner", "source_outcome": "iterate", "target": "ie"},
            {"id": "e6", "source": "inner", "source_outcome": "done", "target": "le"},
        ],
        drop_edge_ids={"e3"},
    )
    # Route the body through the nested loop: s1 -> inner -> ... -> le
    graph["edges"].append(
        {"id": "e7", "source": "s1", "source_outcome": "success", "target": "inner"}
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any("nested loop" in e for e in validation.errors), validation.errors


@pytest.mark.asyncio
async def test_validate_rejects_break_edge_when_parallel(db_session: AsyncSession):
    graph = _parallel_loop_graph(
        {"max_parallel_iterations": 2},
        extra_edges=[{"id": "e5", "source": "s1", "source_outcome": "failure", "target": "done"}],
    )
    flow = _make_flow(db_session, graph)
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert any(
        "is not supported with max_parallel_iterations > 1" in e for e in validation.errors
    ), validation.errors


def test_serializer_roundtrips_parallel_loop_fields():
    graph = _parallel_loop_graph(
        {"max_parallel_iterations": 4, "parallel_failure_policy": "cancel"}
    )
    definition = {"version": "2.0", "inputs": {}, "graph": graph}

    compact = serialize_flow_definition(definition)
    hydrated = deserialize_flow_definition(compact)

    loop = next(n for n in hydrated["graph"]["nodes"] if n["id"] == "loop")
    assert loop["max_parallel_iterations"] == 4
    assert loop["parallel_failure_policy"] == "cancel"
    # Unset on other nodes, so they are stripped from the compact form.
    start_compact = next(n for n in compact["graph"]["nodes"] if n["id"] == "start")
    assert "max_parallel_iterations" not in start_compact
    assert "parallel_failure_policy" not in start_compact


# ============================================================
# Graph-level engine concurrency (max_parallelism)
# ============================================================


@pytest.mark.asyncio
async def test_validate_accepts_graph_max_parallelism(db_session: AsyncSession):
    graph = _loop_graph()
    graph["max_parallelism"] = 40
    flow = _make_flow(db_session, graph)
    await db_session.flush()

    validation = await validate_flow(flow.id, db_session)
    assert validation.valid, validation.errors


def test_graph_max_parallelism_reaches_the_compiled_runtime():
    """The API and the engine must read the setting from the same place."""
    from apps.worker.flow_graph_runtime import (
        DEFAULT_MAX_PARALLELISM,
        MAX_PARALLELISM_CEILING,
        GraphRuntime,
    )

    graph = _loop_graph()
    assert GraphRuntime.compile(graph).max_parallelism == DEFAULT_MAX_PARALLELISM

    graph["max_parallelism"] = 40
    assert GraphRuntime.compile(graph).max_parallelism == 40

    graph["max_parallelism"] = MAX_PARALLELISM_CEILING + 1
    assert GraphRuntime.compile(graph).max_parallelism == MAX_PARALLELISM_CEILING


def test_serializer_preserves_graph_max_parallelism():
    """Graph-level settings must survive the YAML export/import round-trip."""
    graph = _loop_graph()
    graph["max_parallelism"] = 40
    definition = {"version": "2.0", "inputs": {}, "graph": graph}

    hydrated = deserialize_flow_definition(serialize_flow_definition(definition))

    assert hydrated["graph"]["max_parallelism"] == 40


@pytest.mark.asyncio
async def test_validate_rejects_malformed_parallel_failure_policy(db_session: AsyncSession):
    """A non-string policy must report an error, not raise from validation.

    Stored definitions are raw JSON: a list or object here would be unhashable
    in the enum membership test and fail the whole validation request.
    """
    for malformed in (["drain"], {"policy": "drain"}, 7):
        flow = _make_flow(
            db_session,
            _parallel_loop_graph(
                {"max_parallel_iterations": 2, "parallel_failure_policy": malformed}
            ),
        )
        await db_session.flush()
        validation = await validate_flow(flow.id, db_session)
        assert not validation.valid, malformed
        assert any("invalid parallel_failure_policy" in e for e in validation.errors), malformed


def _oversized_graph() -> dict:
    nodes = [{"id": "start", "type": "start", "name": "Start"}]
    nodes += [
        {"id": f"s{i}", "type": "set_vars", "name": f"S{i}", "assignments": []}
        for i in range(MAX_GRAPH_NODES)
    ]
    return {"nodes": nodes, "edges": []}


@pytest.mark.asyncio
async def test_validate_rejects_graph_over_node_limit(db_session: AsyncSession):
    flow = _make_flow(db_session, _oversized_graph())
    await db_session.flush()
    validation = await validate_flow(flow.id, db_session)
    assert not validation.valid
    assert validation.errors == [
        f"Flow graph has {MAX_GRAPH_NODES + 1} nodes; the limit is {MAX_GRAPH_NODES}"
    ]


def test_control_flow_commit_errors_refuse_graph_over_node_limit():
    from apps.api.routers.flows.lifecycle import _control_flow_commit_errors

    errors = _control_flow_commit_errors({"graph": _oversized_graph()})
    assert errors == [f"Flow graph has {MAX_GRAPH_NODES + 1} nodes; the limit is {MAX_GRAPH_NODES}"]
