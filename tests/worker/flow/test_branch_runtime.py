# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for branch node support in the graph runtime and the
``evaluate_branch`` activity (condition evaluation, short-circuit, value
mode, error handling)."""

from typing import Any

import pytest

from apps.worker.flow_activities import BranchInput, evaluate_branch
from apps.worker.flow_graph_runtime import (
    NODE_TYPE_BRANCH,
    OUTCOME_BRANCH_ERROR,
    OUTCOME_ELSE,
    GraphRuntime,
    branch_outcomes,
    case_outcome,
)
from apps.worker.graph_engine.engine import _outcome_completes_token

# ==============================================================================
# Runtime: outcomes, compilation, trigger limits
# ==============================================================================


def _branch_node(node_id: str = "br", cases: list[dict] | None = None) -> dict:
    return {
        "id": node_id,
        "type": NODE_TYPE_BRANCH,
        "name": "Branch",
        "branch_mode": "rules",
        "cases": cases
        if cases is not None
        else [
            {"id": "c1", "label": "low disk", "when": "steps.check.output.free_gb | int < 10"},
            {"id": "c2", "label": "no backup", "when": "not steps.backup.output.ok"},
        ],
    }


def _branch_graph() -> dict:
    return {
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            _branch_node(),
            {"id": "a", "type": "step", "name": "A", "handler": "x.y"},
            {"id": "b", "type": "step", "name": "B", "handler": "x.y"},
            {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "br"},
            {"id": "e2", "source": "br", "source_outcome": "case:c1", "target": "a"},
            {"id": "e3", "source": "br", "source_outcome": "case:c2", "target": "b"},
            {"id": "e4", "source": "br", "source_outcome": "else", "target": "end"},
            {"id": "e5", "source": "a", "source_outcome": "success", "target": "end"},
            {"id": "e6", "source": "b", "source_outcome": "success", "target": "end"},
        ],
    }


class TestBranchRuntime:
    def test_case_outcome_format(self):
        assert case_outcome("c1") == "case:c1"

    def test_branch_outcomes_includes_cases_else_error(self):
        node = _branch_node()
        assert branch_outcomes(node) == ["case:c1", "case:c2", "else", "error"]

    def test_branch_outcomes_empty_cases(self):
        node = _branch_node(cases=[])
        assert branch_outcomes(node) == ["else", "error"]

    def test_node_outcomes_for_branch(self):
        runtime = GraphRuntime.compile(_branch_graph())
        node = runtime.get_node("br")
        assert node is not None
        assert runtime.node_outcomes(node) == ["case:c1", "case:c2", "else", "error"]

    def test_routing_by_case_outcome(self):
        runtime = GraphRuntime.compile(_branch_graph())
        assert runtime.get_next_nodes("br", "case:c1") == ["a"]
        assert runtime.get_next_nodes("br", "case:c2") == ["b"]
        assert runtime.get_next_nodes("br", "else") == ["end"]
        assert runtime.get_next_nodes("br", "error") == []

    def test_no_cycle_in_branch_graph(self):
        runtime = GraphRuntime.compile(_branch_graph())
        assert runtime.has_cycle is False

    def test_cycle_detected_through_branch_back_edge(self):
        graph = _branch_graph()
        # Wire step a's failure outcome back to the branch to form a loop
        graph["edges"].append(
            {"id": "e7", "source": "a", "source_outcome": "failure", "target": "br"}
        )
        runtime = GraphRuntime.compile(graph)
        assert runtime.has_cycle is True

    def test_trigger_limit_defaults_to_one_for_branch(self):
        runtime = GraphRuntime.compile(_branch_graph())
        assert runtime.get_trigger_limit("br") == 1

    def test_trigger_limit_override_on_branch(self):
        graph = _branch_graph()
        for node in graph["nodes"]:
            if node["id"] == "br":
                node["trigger_limit"] = 0
        runtime = GraphRuntime.compile(graph)
        assert runtime.get_trigger_limit("br") == 0

    def test_join_expected_count_with_branch_inside_fork_branch(self):
        """A branch inside a fork branch consolidates to one arrival at the join."""
        graph = {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {"id": "fork", "type": "fork", "name": "Fork"},
                _branch_node(),
                {"id": "a", "type": "step", "name": "A", "handler": "x.y"},
                {"id": "b", "type": "step", "name": "B", "handler": "x.y"},
                {"id": "other", "type": "step", "name": "Other", "handler": "x.y"},
                {"id": "join", "type": "join", "name": "Join", "join_mode": "all"},
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "fork"},
                {"id": "e2", "source": "fork", "source_outcome": "fork", "target": "br"},
                {"id": "e3", "source": "fork", "source_outcome": "fork", "target": "other"},
                {"id": "e4", "source": "br", "source_outcome": "case:c1", "target": "a"},
                {"id": "e5", "source": "br", "source_outcome": "case:c2", "target": "b"},
                {"id": "e6", "source": "br", "source_outcome": "else", "target": "join"},
                {"id": "e7", "source": "a", "source_outcome": "success", "target": "join"},
                {"id": "e8", "source": "b", "source_outcome": "success", "target": "join"},
                {"id": "e9", "source": "other", "source_outcome": "success", "target": "join"},
                {"id": "e10", "source": "join", "source_outcome": "joined", "target": "end"},
            ],
        }
        runtime = GraphRuntime.compile(graph)
        # Two fork branches -> exactly two expected arrivals; the branch node's
        # alternative paths within one branch must not inflate the count.
        assert runtime.join_expected_counts["join"] == 2


class TestOutcomeCompletesToken:
    def test_case_and_else_complete(self):
        assert _outcome_completes_token("case:c1") is True
        assert _outcome_completes_token(OUTCOME_ELSE) is True

    def test_error_and_failure_fail(self):
        assert _outcome_completes_token(OUTCOME_BRANCH_ERROR) is False
        assert _outcome_completes_token("failure") is False

    def test_step_outcomes_unchanged(self):
        assert _outcome_completes_token("success") is True
        assert _outcome_completes_token("approved") is True
        assert _outcome_completes_token("cancelled") is False


# ==============================================================================
# evaluate_branch activity
# ==============================================================================


@pytest.fixture
def branch_env(monkeypatch):
    """Stub the API-backed context fetches with static data."""
    step_outputs = {
        "check": {"success": True, "output": {"free_gb": 5, "ok": True}},
        "backup": {"success": True, "output": {"ok": False}},
        "detect": {"success": True, "output": {"platform": "iosxe"}},
        "flash": {
            "success": True,
            "output": {"free": {"core01": 2954240, "c3850-a": 566607872, "c9300": 9716330496}},
        },
    }

    async def fake_fetch(run_id: str):
        return step_outputs

    async def fake_vars(org_id, *, allow_default_fallback=False):
        return {"region": "emea"}

    monkeypatch.setattr("apps.worker.flow_activities._fetch_step_outputs", fake_fetch)
    monkeypatch.setattr("apps.worker.template_resolver._get_org_variables", fake_vars)
    return step_outputs


def _branch_input(**overrides) -> BranchInput:
    base: dict[str, Any] = dict(
        run_id="run-1",
        step_run_id="sr-1",
        node_id="br",
        branch_mode="rules",
        cases=[
            {"id": "c1", "label": "low disk", "when": "steps.check.output.free_gb | int < 10"},
            {"id": "c2", "label": "no backup", "when": "not steps.backup.output.ok"},
        ],
        flow_name="flow",
        run_name="run",
    )
    base.update(overrides)
    return BranchInput(**base)


@pytest.mark.asyncio
class TestEvaluateBranch:
    async def test_first_true_case_wins_and_short_circuits(self, branch_env):
        result = await evaluate_branch(_branch_input())
        assert result.outcome == "case:c1"
        assert result.chosen_case_id == "c1"
        assert result.chosen_case_label == "low disk"
        assert result.evaluated["c1"] is True
        # Short-circuit: c2 never evaluated
        assert "c2" not in result.evaluated
        assert result.error is None

    async def test_second_case_matches(self, branch_env):
        result = await evaluate_branch(
            _branch_input(
                cases=[
                    {
                        "id": "c1",
                        "label": "high disk",
                        "when": "steps.check.output.free_gb | int > 100",
                    },
                    {"id": "c2", "label": "no backup", "when": "not steps.backup.output.ok"},
                ]
            )
        )
        assert result.outcome == "case:c2"
        assert result.evaluated["c1"] is False
        assert result.evaluated["c2"] is True

    async def test_bare_true_keeps_plain_summary(self, branch_env):
        result = await evaluate_branch(_branch_input())
        assert result.summary == "Case 'low disk' matched"

    async def test_summary_names_what_the_condition_returned(self, branch_env):
        # A condition returning the failing targets still matches (non-empty
        # list is truthy) and the summary says which ones.
        when = (
            "steps.flash.output.free | dictsort | selectattr('1', 'lt', 100000000)"
            " | map(attribute='0') | list"
        )
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "Not enough free space", "when": when}])
        )
        assert result.outcome == "case:c1"
        assert result.evaluated["c1"] == ["core01"]
        assert result.summary == "Case 'Not enough free space' matched: [\"core01\"]"

    async def test_summary_shows_returned_string(self, branch_env):
        when = "'core01: ' ~ steps.flash.output.free.core01 ~ ' bytes free'"
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "low", "when": when}])
        )
        assert result.summary == "Case 'low' matched: core01: 2954240 bytes free"

    async def test_summary_detail_is_bounded(self, branch_env):
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "long", "when": "'x' * 1000"}])
        )
        detail = result.summary.removeprefix("Case 'long' matched: ")
        assert detail.endswith("…")
        assert len(detail) == 201

    async def test_empty_list_does_not_match(self, branch_env):
        when = "steps.flash.output.free | dictsort | selectattr('1', 'lt', 1) | list"
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "low", "when": when}])
        )
        assert result.outcome == OUTCOME_ELSE
        assert result.evaluated["c1"] == []

    async def test_no_match_routes_else(self, branch_env):
        result = await evaluate_branch(
            _branch_input(
                cases=[{"id": "c1", "label": "impossible", "when": "1 > 2"}],
            )
        )
        assert result.outcome == "else"
        assert result.chosen_case_id is None

    async def test_value_mode_matches_equals(self, branch_env):
        result = await evaluate_branch(
            _branch_input(
                branch_mode="value",
                value_expr="steps.detect.output.platform",
                cases=[
                    {"id": "c1", "label": "NX-OS", "equals": "nxos"},
                    {"id": "c2", "label": "IOS-XE", "equals": "iosxe"},
                ],
            )
        )
        assert result.outcome == "case:c2"
        assert result.evaluated["__value__"] == "iosxe"

    async def test_value_mode_no_match_routes_else(self, branch_env):
        result = await evaluate_branch(
            _branch_input(
                branch_mode="value",
                value_expr="steps.detect.output.platform",
                cases=[{"id": "c1", "label": "NX-OS", "equals": "nxos"}],
            )
        )
        assert result.outcome == "else"

    async def test_undefined_reference_routes_error(self, branch_env):
        result = await evaluate_branch(
            _branch_input(
                cases=[{"id": "c1", "label": "bad", "when": "steps.nonexistent.output.x"}],
            )
        )
        assert result.outcome == "error"
        assert result.error is not None

    async def test_syntax_error_routes_error(self, branch_env):
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "bad", "when": "1 +* 2"}]),
        )
        assert result.outcome == "error"
        assert result.error is not None

    async def test_secret_helper_unavailable(self, branch_env):
        """secret()/env()/file() are not registered — using them is an error."""
        result = await evaluate_branch(
            _branch_input(
                cases=[{"id": "c1", "label": "sneaky", "when": "secret('vault://x/y')"}],
            )
        )
        assert result.outcome == "error"

    async def test_vars_available_in_context(self, branch_env):
        result = await evaluate_branch(
            _branch_input(cases=[{"id": "c1", "label": "region", "when": "vars.region == 'emea'"}]),
        )
        assert result.outcome == "case:c1"


def test_branch_evidence_value_bounds_non_strings():
    """Lists/dicts are bounded by encoded size, not just long strings."""
    from apps.worker.flow_activities import _BRANCH_EVIDENCE_MAX_CHARS, _branch_evidence_value

    big_list = ["x" * 50] * 100
    bounded = _branch_evidence_value(big_list)
    assert isinstance(bounded, str)
    assert len(bounded) == _BRANCH_EVIDENCE_MAX_CHARS + 1  # cap + ellipsis

    small = {"a": 1}
    assert _branch_evidence_value(small) == {"a": 1}
