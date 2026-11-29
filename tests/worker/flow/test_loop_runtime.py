# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for loop/set_vars support in the graph runtime, the loop-body
computation, and the evaluate_loop / evaluate_set_vars activities."""

import pytest

from apps.worker.flow_activities import (
    LoopEvalInput,
    SetVarsInput,
    evaluate_loop,
    evaluate_set_vars,
)
from apps.worker.flow_graph_runtime import (
    LOOP_EXECUTION_CEILING,
    GraphRuntime,
    Token,
)


def _frame(token: Token | None, loop_id: str):
    """Fetch a loop frame, asserting the token and frame exist.

    Keeps the strict type checker happy on chained access to the Optional
    return of ``loop_frame_for`` in assertions.
    """
    assert token is not None
    frame = token.loop_frame_for(loop_id)
    assert frame is not None
    return frame


def _while_loop_graph() -> dict:
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "S"},
            {
                "id": "loop",
                "type": "loop",
                "name": "L",
                "loop_mode": "while",
                "condition": "run.vars.n < 3",
            },
            {"id": "s1", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
            {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
            {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "s1"},
            {"id": "e3", "source": "s1", "source_outcome": "success", "target": "le"},
            {"id": "e4", "source": "loop", "source_outcome": "done", "target": "end"},
        ],
    }


class TestLoopRuntime:
    def test_loop_outcomes(self):
        rt = GraphRuntime.compile(_while_loop_graph())
        node = rt.get_node("loop")
        assert node is not None
        assert rt.node_outcomes(node) == ["iterate", "done", "max_iterations"]
        le = rt.get_node("le")
        assert le is not None
        assert rt.node_outcomes(le) == []

    def test_body_and_pairing(self):
        rt = GraphRuntime.compile(_while_loop_graph())
        assert rt.get_loop_body("loop") == {"s1", "le"}
        assert rt.get_loop_end("loop") == "le"
        assert rt.get_loop_head("le") == "loop"
        assert rt.enclosing_loop("s1") == "loop"

    def test_no_false_cycle(self):
        # The implicit loop_end -> head back-edge is engine-routed, not stored,
        # so it must not be flagged as a cycle.
        rt = GraphRuntime.compile(_while_loop_graph())
        assert rt.has_cycle is False

    def test_reachability_through_loop(self):
        rt = GraphRuntime.compile(_while_loop_graph())
        reachable = rt._reachable_nodes_from_start()
        assert {"loop", "s1", "le", "end"} <= reachable

    def test_set_vars_outcomes_and_trigger_limit(self):
        graph = {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                {
                    "id": "sv",
                    "type": "set_vars",
                    "name": "V",
                    "assignments": [{"name": "n", "expr": "1"}],
                },
                {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "sv"},
                {"id": "e2", "source": "sv", "source_outcome": "success", "target": "end"},
            ],
        }
        rt = GraphRuntime.compile(graph)
        sv = rt.get_node("sv")
        assert sv is not None
        assert rt.node_outcomes(sv) == ["success", "error"]
        assert rt.get_trigger_limit("sv") == 1  # default single-fire

    def test_join_expected_count_with_fork_join_in_body(self):
        graph = {
            "nodes": [
                {"id": "start", "type": "start", "name": "S"},
                {"id": "loop", "type": "loop", "name": "L", "loop_mode": "count", "count": 2},
                {"id": "fork", "type": "fork", "name": "F"},
                {"id": "a", "type": "step", "name": "A", "handler": "x.y"},
                {"id": "b", "type": "step", "name": "B", "handler": "x.y"},
                {"id": "join", "type": "join", "name": "J", "join_mode": "all"},
                {"id": "le", "type": "loop_end", "name": "E", "loop_ref": "loop"},
                {"id": "end", "type": "terminal", "name": "T", "terminal_status": "success"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "loop"},
                {"id": "e2", "source": "loop", "source_outcome": "iterate", "target": "fork"},
                {"id": "e3", "source": "fork", "source_outcome": "fork", "target": "a"},
                {"id": "e4", "source": "fork", "source_outcome": "fork", "target": "b"},
                {"id": "e5", "source": "a", "source_outcome": "success", "target": "join"},
                {"id": "e6", "source": "b", "source_outcome": "success", "target": "join"},
                {"id": "e7", "source": "join", "source_outcome": "joined", "target": "le"},
                {"id": "e8", "source": "loop", "source_outcome": "done", "target": "end"},
            ],
        }
        rt = GraphRuntime.compile(graph)
        # The in-body join sees exactly the two fork branches.
        assert rt.join_expected_counts["join"] == 2
        assert rt.get_loop_body("loop") == {"fork", "a", "b", "join", "le"}

    def test_execution_cap_override_clamped(self):
        graph = _while_loop_graph()
        graph["max_total_node_executions"] = 999999
        rt = GraphRuntime.compile(graph)
        assert rt.max_total_node_executions == LOOP_EXECUTION_CEILING

    def test_execution_cap_default(self):
        rt = GraphRuntime.compile(_while_loop_graph())
        assert rt.max_total_node_executions == 750


class TestTokenLoopFrames:
    def test_set_get_pop_frame(self):
        t = Token.create(None, "n")
        t.set_loop_frame("loop", 0, "a")
        assert _frame(t, "loop").index == 0
        assert _frame(t, "loop").item == "a"
        t.set_loop_frame("loop", 1, "b")
        assert _frame(t, "loop").index == 1
        t.pop_loop_frame("loop")
        assert t.loop_frame_for("loop") is None

    def test_nested_frames_independent(self):
        t = Token.create(None, "n")
        t.set_loop_frame("outer", 2, None)
        t.set_loop_frame("inner", 0, "z")
        assert t.loop_frames[-1].loop_id == "inner"  # innermost
        t.pop_loop_frame("inner")
        assert [f.loop_id for f in t.loop_frames] == ["outer"]
        assert _frame(t, "outer").index == 2

    def test_fork_copies_frames(self):
        graph = {
            "nodes": [
                {"id": "fork", "type": "fork", "name": "F"},
                {"id": "a", "type": "step", "name": "A", "handler": "x.y"},
                {"id": "b", "type": "step", "name": "B", "handler": "x.y"},
            ],
            "edges": [
                {"id": "e1", "source": "fork", "source_outcome": "fork", "target": "a"},
                {"id": "e2", "source": "fork", "source_outcome": "fork", "target": "b"},
            ],
        }
        rt = GraphRuntime.compile(graph)
        parent = Token.create(None, "fork")
        parent.set_loop_frame("loop", 1, "x")
        children = rt.get_next_nodes_with_tokens("fork", "fork", parent)
        assert len(children) == 2
        for _tid, tok in children:
            assert tok is not None
            assert tok is not parent
            assert _frame(tok, "loop").index == 1
            assert _frame(tok, "loop").item == "x"
            # Independent copies (mutating one must not touch the other/parent)
            tok.set_loop_frame("loop", 99, "y")
        assert _frame(parent, "loop").index == 1


@pytest.fixture
def loop_env(monkeypatch):
    step_outputs = {"scan": {"success": True, "output": {"devices": ["d1", "d2", "d3"]}}}

    async def fake_fetch(run_id: str):
        return step_outputs

    async def fake_vars(org_id, *, allow_default_fallback=False):
        return {}

    monkeypatch.setattr("apps.worker.flow_activities._fetch_step_outputs", fake_fetch)
    monkeypatch.setattr("apps.worker.template_resolver._get_org_variables", fake_vars)


@pytest.mark.asyncio
class TestEvaluateLoop:
    async def test_condition_true(self, loop_env):
        res = await evaluate_loop(LoopEvalInput(run_id="r", kind="condition", expression="1 < 2"))
        assert res.ok and res.value is True

    async def test_condition_uses_run_vars(self, loop_env):
        res = await evaluate_loop(
            LoopEvalInput(
                run_id="r",
                kind="condition",
                expression="run.vars.n < 3",
                run_vars={"n": 5},
            )
        )
        assert res.ok and res.value is False

    async def test_items_returns_list(self, loop_env):
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="steps.scan.output.devices")
        )
        assert res.ok and res.value == ["d1", "d2", "d3"]

    async def test_items_non_iterable_errors(self, loop_env):
        res = await evaluate_loop(LoopEvalInput(run_id="r", kind="items", expression="42"))
        assert not res.ok and "iterable" in (res.error or "")

    async def test_items_over_bound_target_role(self, loop_env):
        # A for_each over a launch form's device selection: the bound devices
        # are exposed as {{ targets.<role> }} (device-picker fields never land
        # in `inputs`).
        res = await evaluate_loop(
            LoopEvalInput(
                run_id="r",
                kind="items",
                expression="targets.baseline_targets | map(attribute='name') | list",
                targets={
                    "baseline_targets": [
                        {"id": "1", "name": "dc1-srv-01", "mgmt_host": "172.20.30.14"},
                        {"id": "2", "name": "dc2-srv-01", "mgmt_host": "172.20.30.44"},
                    ]
                },
            )
        )
        assert res.ok and res.value == ["dc1-srv-01", "dc2-srv-01"]

    async def test_unbound_target_role_is_strict_undefined(self, loop_env):
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="targets.missing_role")
        )
        assert not res.ok

    async def test_condition_error(self, loop_env):
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="condition", expression="steps.nope.x")
        )
        assert not res.ok and res.error

    async def test_items_rejects_scalar_string(self, loop_env):
        # A string is iterable char-by-char — an easy authoring mistake that
        # must fail loudly instead of looping over characters.
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="'dc1-core-01'")
        )
        assert not res.ok
        assert res.error is not None and "produced a string" in res.error

    async def test_collect_returns_value(self, loop_env):
        res = await evaluate_loop(
            LoopEvalInput(
                run_id="r",
                kind="collect",
                expression="loop.item",
                loop_frames=[{"loop_id": "loop", "index": 1, "item": "d2"}],
            )
        )
        assert res.ok and res.value == "d2"


@pytest.mark.asyncio
class TestEvaluateSetVars:
    async def test_ordered_assignments_see_earlier(self, loop_env):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[
                    {"name": "a", "expr": "2"},
                    {"name": "b", "expr": "(run.vars.a | int) + 3"},
                ],
                current_run_vars={},
            )
        )
        assert res.ok
        assert res.run_vars == {"a": 2, "b": 5}
        assert res.changed == {"a": 2, "b": 5}

    async def test_increment_existing(self, loop_env):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "n", "expr": "(run.vars.n | default(0) | int) + 1"}],
                current_run_vars={"n": 4},
            )
        )
        assert res.ok and res.run_vars["n"] == 5

    async def test_error_preserves_prior_vars(self, loop_env):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "n", "expr": "steps.nope.x"}],
                current_run_vars={"keep": 1},
            )
        )
        assert not res.ok and res.error
        assert res.run_vars == {"keep": 1}

    async def test_secret_helper_unavailable(self, loop_env):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "n", "expr": "secret('vault://a/b')"}],
                current_run_vars={},
            )
        )
        assert not res.ok

    async def test_large_collection_keeps_type(self, loop_env):
        # Regression: values used to pass through the 500-char display
        # truncation, turning a big list into a mangled string.
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "hosts", "expr": "range(200) | list"}],
                current_run_vars={},
            )
        )
        assert res.ok
        assert isinstance(res.run_vars["hosts"], list)
        assert len(res.run_vars["hosts"]) == 200

    async def test_oversize_value_errors(self, loop_env):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "blob", "expr": "'x' * 60000"}],
                current_run_vars={"keep": 1},
            )
        )
        assert not res.ok
        assert res.error is not None and "storage cap" in res.error
        assert res.run_vars == {"keep": 1}


def test_stored_value_preserves_types_and_errors_on_oversize():
    """Stored run-var / collect values keep their type; oversize errors
    instead of silently truncating (a truncated list is no longer a list)."""
    from apps.worker.flow_activities import _STORED_VALUE_MAX_CHARS, _stored_value

    big_list = ["x" * 50] * 100  # >500 chars encoded: display would truncate
    value, err = _stored_value(big_list)
    assert err is None
    assert value == big_list  # type intact

    huge = ["x" * 1000] * (_STORED_VALUE_MAX_CHARS // 1000 + 2)
    value, err = _stored_value(huge)
    assert value is None
    assert err is not None and "storage cap" in err


@pytest.mark.asyncio
@pytest.mark.usefixtures("loop_env")
class TestExpressionSizeLimit:
    """Loop and set_vars expressions refuse oversized values before building them."""

    async def test_items_expression_refuses_an_oversized_list(self):
        import tracemalloc

        tracemalloc.start()
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="[0] * 10**10")
        )
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert not res.ok
        assert res.error is not None and "template size limit" in res.error
        assert peak < 64 * 1024 * 1024

    async def test_items_expression_reads_one_item_past_the_cap(self):
        from apps.worker.flow_activities import _LOOP_MAX_ITEMS

        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression=f"range({_LOOP_MAX_ITEMS + 1})")
        )
        assert not res.ok
        assert res.error is not None and f"more than {_LOOP_MAX_ITEMS} items" in res.error
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression=f"range({_LOOP_MAX_ITEMS})")
        )
        assert res.ok and len(res.value) == _LOOP_MAX_ITEMS

    async def test_items_expression_reports_errors_raised_while_reading_items(self):
        # map() is lazy: the oversized center() runs only when the items are read.
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="['x'] | map('center', 10**10)")
        )
        assert not res.ok
        assert res.error is not None and "template size limit" in res.error
        res = await evaluate_loop(
            LoopEvalInput(run_id="r", kind="items", expression="['a', 'b'] | map('upper')")
        )
        assert res.ok and res.value == ["A", "B"]

    async def test_set_vars_refuses_an_oversized_value(self):
        res = await evaluate_set_vars(
            SetVarsInput(
                run_id="r",
                step_run_id="sr",
                node_id="sv",
                assignments=[{"name": "big", "expr": "'a' * 10**10"}],
                current_run_vars={"keep": 1},
            )
        )
        assert not res.ok
        assert res.error is not None and "template size limit" in res.error
        assert res.run_vars == {"keep": 1}
