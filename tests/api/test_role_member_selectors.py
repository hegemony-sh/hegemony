# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for ``role_member`` target selectors on the API side.

A ``role_member`` selector narrows a role to the devices its ``device`` value
names when the step runs. The API checks the shape, that the role exists in
the run form, where the selector may sit, and that its template compiles.
"""

import pytest
from pydantic import ValidationError

from apps.api.routers.flows.lifecycle import _role_member_selector_errors
from apps.api.schemas import FlowDefinitionCreate, RoleMemberTargetSelector
from apps.api.services.egress_admission import _target_roles
from apps.api.target_resolver import resolve_targets
from packages.core.enums import FlowGraphNodeType

STEP = FlowGraphNodeType.STEP.value


def _member(device: str = "{{ loop.item }}", role: str = "switches") -> dict:
    return {"type": "role_member", "role": role, "device": device}


def _flow(selectors: list[dict]) -> dict:
    return {
        "name": "Rolling change",
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "change",
                    "type": "step",
                    "name": "Change",
                    "handler": "netcli.execute",
                    "target_selectors": selectors,
                },
                {
                    "id": "end",
                    "type": "terminal",
                    "name": "Done",
                    "terminal_status": "success",
                },
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_outcome": "start", "target": "change"},
                {"id": "e2", "source": "change", "source_outcome": "success", "target": "end"},
            ],
        },
    }


def test_selector_strips_and_refuses_blank_values():
    selector = RoleMemberTargetSelector.model_validate(_member("  {{ loop.item }} ", " switches "))
    assert selector.device == "{{ loop.item }}"
    assert selector.role == "switches"
    with pytest.raises(ValidationError):
        RoleMemberTargetSelector.model_validate(_member("   "))


def test_a_role_member_selector_must_name_a_role_of_the_run_form():
    with pytest.raises(ValueError) as exc_info:
        FlowDefinitionCreate.model_validate(_flow([_member()]))
    assert "undefined target role(s): switches" in str(exc_info.value)


@pytest.mark.asyncio
async def test_resolver_accepts_role_member_and_sends_no_payload():
    assert await resolve_targets([_member()]) == {"ips": []}
    with pytest.raises(ValueError, match="non-empty 'device'"):
        await resolve_targets([{"type": "role_member", "role": "switches", "device": ""}])


def test_role_member_roles_count_as_target_roles_for_handler_targeting():
    assert _target_roles([_member(), {"type": "role", "role": "peers"}]) == [
        "switches",
        "peers",
    ]


def test_a_valid_role_member_selector_passes_commit_checks():
    node = {"handler": "netcli.execute", "target_selectors": [_member()]}
    assert _role_member_selector_errors("change", node, STEP) == []


def test_role_member_is_refused_off_step_nodes():
    node = {"handler": "control.pause", "target_selectors": [_member()]}
    errors = _role_member_selector_errors("wait", node, FlowGraphNodeType.PAUSE.value)
    assert errors == ["Node 'wait': device-by-device targets (role_member) work only on steps"]


def test_whole_role_and_role_member_for_one_role_is_refused():
    node = {
        "handler": "netcli.execute",
        "target_selectors": [{"type": "role", "role": "switches"}, _member()],
    }
    errors = _role_member_selector_errors("change", node, STEP)
    assert errors == [
        "Node 'change': target role 'switches' is set both as a whole role "
        "and device by device; keep one"
    ]


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        ("{{ loop.item ", "invalid template syntax"),
        ("{{ loop.item | no_such_filter }}", "invalid template syntax"),
        ("{{ secret('orgs/x/y') }}", "may not use secret(), env(), or file()"),
    ],
)
def test_bad_device_templates_are_refused(device, expected):
    node = {"handler": "netcli.execute", "target_selectors": [_member(device)]}
    errors = _role_member_selector_errors("change", node, STEP)
    assert len(errors) == 1
    assert expected in errors[0]


def _rolling_graph(*, outside_device: str) -> dict:
    """A for-each loop whose body narrows a role per pass, plus a step after it."""
    member = {"type": "role_member", "role": "switches"}
    return {
        "start_node_id": "start",
        "nodes": [
            {"id": "start", "type": "start", "name": "Start"},
            {
                "id": "each",
                "type": "loop",
                "name": "Each switch",
                "loop_mode": "for_each",
                "items_expr": "targets.switches | map(attribute='name') | list",
                "max_iterations": 10,
            },
            {
                "id": "inside",
                "type": "step",
                "name": "Inside",
                "handler": "netcli.execute",
                "params": {"commands": ["show version"]},
                "target_selectors": [{**member, "device": "{{ loop.item }}"}],
            },
            {"id": "le", "type": "loop_end", "name": "End", "loop_ref": "each"},
            {
                "id": "after",
                "type": "step",
                "name": "After",
                "handler": "netcli.execute",
                "params": {"commands": ["show version"]},
                "target_selectors": [{**member, "device": outside_device}],
            },
            {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_outcome": "start", "target": "each"},
            {"id": "e2", "source": "each", "source_outcome": "iterate", "target": "inside"},
            {"id": "e3", "source": "inside", "source_outcome": "success", "target": "le"},
            {"id": "e4", "source": "each", "source_outcome": "done", "target": "after"},
            {"id": "e5", "source": "after", "source_outcome": "success", "target": "done"},
        ],
    }


async def _validation_warnings(db_session, graph: dict) -> list[str]:
    from uuid import uuid4

    from apps.api.models import FlowDefinition
    from apps.api.routers.flows.lifecycle import validate_flow

    flow = FlowDefinition(
        id=uuid4(),
        name=f"rolling-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db_session.add(flow)
    await db_session.flush()
    return (await validate_flow(flow.id, db_session)).warnings


@pytest.mark.asyncio
async def test_validation_warns_when_loop_item_is_read_outside_a_loop(db_session):
    warnings = await _validation_warnings(
        db_session, _rolling_graph(outside_device="{{ loop.item }}")
    )

    loop_warnings = [w for w in warnings if "reads loop values" in w]
    assert loop_warnings == [
        "Node 'after': the device of target role 'switches' reads loop values, but the "
        "step is not inside a loop body; it fails when it runs"
    ]


@pytest.mark.asyncio
async def test_validation_does_not_warn_for_other_values_outside_a_loop(db_session):
    warnings = await _validation_warnings(
        db_session, _rolling_graph(outside_device="{{ targets.switches[0] }}")
    )

    assert not [w for w in warnings if "reads loop values" in w]


@pytest.mark.parametrize(
    ("device", "warned"),
    [
        ("{{ loop.item }}", True),
        ("{{ loops.each.item }}", True),
        ("{{ loop['item'] }}", True),
        ("{{ run.vars.loop_item }}", False),
        ("{{ steps.loop.output.x }}", False),
        ("nx-01", False),
    ],
)
def test_loop_reference_detection(device, warned):
    from apps.api.routers.flows.lifecycle import _role_member_outside_loop_warnings

    node = {"id": "n", "target_selectors": [_member(device)]}
    assert bool(_role_member_outside_loop_warnings([node], set())) is warned


def _commit_errors(selectors: list[dict], node_type: str = "step") -> list[str]:
    """Errors from the gate ``commit_flow`` runs before it stores a version."""
    from apps.api.routers.flows.lifecycle import _control_flow_commit_errors

    graph = _flow(selectors)["graph"]
    graph["nodes"][1]["type"] = node_type
    return [
        e
        for e in _control_flow_commit_errors({"graph": graph})
        if "target role" in e or "role_member" in e
    ]


def test_commit_gate_accepts_a_valid_role_member_selector():
    assert _commit_errors([_member()]) == []


@pytest.mark.parametrize(
    ("selectors", "node_type", "expected"),
    [
        ([_member("{{ loop.item ")], "step", "invalid template syntax"),
        ([_member("{{ secret('orgs/x/y') }}")], "step", "may not use secret()"),
        ([{"type": "role", "role": "switches"}, _member()], "step", "both as a whole role"),
        ([_member()], "pause", "work only on steps"),
    ],
)
def test_commit_gate_refuses_bad_role_member_selectors(selectors, node_type, expected):
    errors = _commit_errors(selectors, node_type)
    assert len(errors) == 1
    assert expected in errors[0]


@pytest.mark.asyncio
async def test_validation_checks_role_member_on_every_node_type(db_session):
    graph = _rolling_graph(outside_device="{{ targets.switches[0] }}")
    graph["nodes"].append(
        {
            "id": "note_like",
            "type": "fork",
            "name": "Fork",
            "target_selectors": [{"type": "role_member", "role": "switches", "device": "nx-01"}],
        }
    )
    from uuid import uuid4

    from apps.api.models import FlowDefinition
    from apps.api.routers.flows.lifecycle import validate_flow

    flow = FlowDefinition(
        id=uuid4(),
        name=f"rolling-{uuid4().hex[:8]}",
        definition_json={"version": "2.0", "inputs": {}, "graph": graph},
        version=1,
    )
    db_session.add(flow)
    await db_session.flush()
    errors = (await validate_flow(flow.id, db_session)).errors

    assert "Node 'note_like': device-by-device targets (role_member) work only on steps" in errors
