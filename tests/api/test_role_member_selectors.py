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
        ("{{ secret('orgs/x/y') }}", "may not use secret(), env(), or file()"),
    ],
)
def test_bad_device_templates_are_refused(device, expected):
    node = {"handler": "netcli.execute", "target_selectors": [_member(device)]}
    errors = _role_member_selector_errors("change", node, STEP)
    assert len(errors) == 1
    assert expected in errors[0]
