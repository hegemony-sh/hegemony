# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's device-transport override is checked in validation and at commit.

Drafts and imports store a definition without parsing it as FlowGraphNode,
so the schema's pattern alone would let a malformed id reach a committed
version.
"""

from __future__ import annotations

import pytest

from apps.api.routers.flows.lifecycle import _control_flow_commit_errors, _step_transport_errors


@pytest.mark.parametrize("transport", [None, "netmiko", "asyncssh", "my_plugin.v2-x"])
def test_a_step_may_carry_a_transport_id_or_none(transport: str | None) -> None:
    node = {"id": "s1", "type": "step", "transport": transport}
    assert _step_transport_errors("s1", node, "step") == []


@pytest.mark.parametrize("node_type", ["start", "fork", "join", "terminal", "branch", "pause"])
def test_no_other_node_type_may_carry_one(node_type: str) -> None:
    node = {"id": "n1", "type": node_type, "transport": "asyncssh"}
    errors = _step_transport_errors("n1", node, node_type)
    assert errors == [f"Node 'n1' (type={node_type}): transport is only supported on step nodes"]


@pytest.mark.parametrize("bad", ["", "has space", "{{ inputs.t }}", "x" * 65, 3])
def test_a_malformed_transport_is_refused(bad: object) -> None:
    errors = _step_transport_errors("s1", {"id": "s1", "type": "step", "transport": bad}, "step")
    assert len(errors) == 1
    assert "is not a transport id" in errors[0]


def _graph(**step: object) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {"id": "s1", "type": "step", "name": "Show", "handler": "core.log", **step},
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "s1"},
                {"id": "e2", "source": "s1", "source_outcome": "success", "target": "end"},
            ],
        }
    }


def test_the_commit_gate_refuses_a_malformed_transport() -> None:
    errors = _control_flow_commit_errors(_graph(transport="has space"))
    assert any("is not a transport id" in error for error in errors)


def test_the_commit_gate_passes_a_valid_transport() -> None:
    assert _control_flow_commit_errors(_graph(transport="asyncssh")) == []
