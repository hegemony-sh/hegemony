# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Validation rules of a Device target field: how many devices, and what each must be.

Run creation checks them on the devices it loaded (a device query's matches
included), so a schedule, a webhook or a nested run is held to them as well
as the run form.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, FlowDefinition, FlowDefinitionVersion, Run, Site, StepRun
from apps.api.routers.flow_interface import preview_resolve
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
    InterfacePreviewResolveRequest,
    RunCreate,
)
from apps.api.services.flow_interface import get_registry
from apps.api.services.flow_interface.field_types.core import InventoryDeviceField
from apps.api.services.flow_interface.validation import (
    ops_for_type,
    validate_field_value,
    validate_rule_definitions,
)
from apps.api.services.runs import _prepare_run_request_payload, create_run_from_request
from packages.core.enums import MaintenanceState, RunStatus, StepStatus


def _rule(op, value=None, value2=None, *, field_id=None):
    rule: dict = {"id": "r", "op": op}
    if field_id is not None:
        rule["operand"] = {"kind": "field", "field_id": field_id}
    elif value is not None:
        rule["operand"] = {"kind": "value", "value": value}
    if value2 is not None:
        rule["operand2"] = {"kind": "value", "value": value2}
    return rule


def _facts(name, **extra):
    return {
        "id": name,
        "name": name,
        "platform": "iosxe",
        "site_id": "s1",
        "tags": {},
        "maintenance_state": "active",
        "sync_status": "active",
        **extra,
    }


def _check(rule, devices, values=None):
    return validate_field_value(
        field_type="inventory.device",
        config={"validations": [rule]},
        value=devices,
        values=values or {},
        variables={},
    )


# ── The rules ─────────────────────────────────────────────────────────────────


def test_device_rules_are_offered_on_the_field_type():
    manifest = InventoryDeviceField().manifest()
    assert manifest.capabilities.supports_validation is True
    offered = [spec.op for spec in manifest.capabilities.validation_ops]
    assert offered == list(ops_for_type("inventory.device"))


@pytest.mark.parametrize(
    ("rule", "devices", "errors"),
    [
        (_rule("count_gte", 2), [_facts("a")], ["Must pick at least 2 devices"]),
        (_rule("count_lte", 1), [_facts("a"), "b"], ["Must pick at most 1 device"]),
        (_rule("count_eq", 2), [_facts("a"), _facts("b")], []),
        # The same device twice is one device.
        (_rule("count_gte", 2), [_facts("a"), _facts("a")], ["Must pick at least 2 devices"]),
        (_rule("platform_in", "IOSXE, nxos"), [_facts("a"), _facts("b", platform="NXOS")], []),
        (
            _rule("platform_in", "nxos"),
            [_facts("sw1"), _facts("sw2", platform="nxos")],
            ["Must have the platform nxos (not met by sw1)"],
        ),
        (_rule("same_site"), [_facts("a"), _facts("b")], []),
        (
            _rule("same_site"),
            [_facts("a"), _facts("b", site_id="s2")],
            ["Must all be at one site"],
        ),
        (_rule("same_site"), [_facts("a", site_id=None), _facts("b", site_id=None)], []),
        (_rule("tag_eq", "role", "core"), [_facts("a", tags={"role": "core"})], []),
        (
            _rule("tag_eq", "role", "core"),
            [_facts("a", tags={"role": "edge"}), _facts("b")],
            ["Must have the tag role = 'core' (not met by a, b)"],
        ),
        (_rule("state_in", "active"), [_facts("a")], []),
        (
            _rule("state_in", "active, maintenance"),
            [_facts("a", maintenance_state="disabled")],
            ["Must be in the state active or maintenance (not met by a)"],
        ),
        (_rule("is_synced"), [_facts("a")], []),
        (
            _rule("is_synced"),
            [_facts("gone", sync_status="stale")],
            ["Must still be reported by its inventory source (not met by gone)"],
        ),
    ],
)
def test_device_rules(rule, devices, errors):
    assert _check(rule, devices) == errors


_COUNT_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "apps/ui/e2e/fixtures/form-rule-cases.json").read_text(
        encoding="utf-8"
    )
)["device_count_rules"]


@pytest.mark.parametrize("case", _COUNT_CASES)
def test_device_count_rules_agree_with_the_run_form(case):
    """The run form checks only the count (it holds device ids); the same cases here."""
    from apps.api.services.flow_interface.validation import _eval_device

    rule = case["rule"]
    ok, message = _eval_device(rule["op"], case["value"], rule["operand"]["value"], rule, {}, {})
    assert ok is case["ok"]
    if "message" in case:
        assert message == case["message"]


def test_a_tag_value_can_come_from_another_field():
    rule = {**_rule("tag_eq", "site_code"), "operand2": {"kind": "field", "field_id": "dc"}}
    device = _facts("a", tags={"site_code": "prg1"})
    assert _check(rule, [device], {"dc": "prg1"}) == []
    assert _check(rule, [device], {"dc": "vie1"}) == [
        "Must have the tag site_code = 'vie1' (not met by a)"
    ]


def test_a_device_nobody_looked_up_is_not_checked_beyond_the_count():
    # An id with no device row: the count counts it, the other rules leave it
    # to the unknown-device check.
    assert _check(_rule("platform_in", "nxos"), ["missing"]) == []
    assert _check(_rule("same_site"), [_facts("a"), "missing"]) == []
    assert _check(_rule("count_eq", 2), [_facts("a"), "missing"]) == []


def test_an_empty_limit_is_not_checked_also_in_a_not_group():
    config = {
        "validations": {
            "combinator": "NOT",
            "children": [_rule("count_gte", field_id="min_devices")],
        }
    }
    errors = validate_field_value(
        field_type="inventory.device",
        config=config,
        value=[_facts("a")],
        values={},
        variables={},
    )
    assert errors == []


def test_device_rule_definitions():
    def problems(rule):
        return validate_rule_definitions("inventory.device", {"validations": [rule]})

    assert problems(_rule("platform_in", "iosxe")) == []
    assert problems(_rule("state_in", "active maintenance")) == []
    assert problems(_rule("tag_eq", "role", "core")) == []
    assert problems(_rule("same_site")) == []
    assert problems(_rule("platform_in", " , ")) == [
        "validation 'platform_in' needs at least one platform, e.g. iosxe, nxos"
    ]
    assert problems(_rule("state_in", "active, broken")) == [
        "validation 'state_in' needs states from: active, maintenance, disabled"
    ]
    assert problems(_rule("tag_eq", " ", "core")) == ["validation 'tag_eq' needs a tag name"]
    assert problems(_rule("same_site", "x")) == ["validation 'same_site' does not take an operand"]
    # The field type checks its rules with its own settings.
    assert InventoryDeviceField().validate_definition(
        {"allow_query": True, "validations": [_rule("is_synced", "x")]}
    ) == ["validation 'is_synced' does not take an operand"]


# ── Run creation and the preview ──────────────────────────────────────────────


def _contract(rules: list[dict], *, allow_query: bool = False) -> CompiledInterfaceContract:
    return CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["fleet"])])],
        fields={
            "fleet": CompiledField(
                type="inventory.device",
                label="Fleet",
                routes_to="related_targets",
                role="fleet",
                multiple=True,
                config={
                    "option_source": {"kind": "inventory.devices"},
                    "allow_query": allow_query,
                    "validations": rules,
                },
            ),
        },
    )


def _device(org_id, name, *, platform="iosxe", site_id=None, tags=None, **extra):
    return Device(
        id=uuid4(),
        name=name,
        hostname=name,
        mgmt_host="10.0.0.10",
        mgmt_ips=["10.0.0.10"],
        platform=platform,
        site_id=site_id,
        tags=tags or {},
        org_id=org_id,
        **extra,
    )


async def _prepare(db_session, org_id, contract, params):
    return await _prepare_run_request_payload(
        db_session,
        contract=contract,
        related_targets={},
        params=params,
        created_by="schedule",
        user_subject=None,
        user_roles=None,
        run_id=uuid4(),
        flow_id=uuid4(),
        run_org_id=org_id,
    )


@pytest.mark.asyncio
async def test_run_creation_refuses_devices_that_break_a_rule(
    db_session: AsyncSession, default_org
):
    prg = Site(id=uuid4(), name="prg", provider_id="local", tags={}, org_id=default_org.id)
    vie = Site(id=uuid4(), name="vie", provider_id="local", tags={}, org_id=default_org.id)
    db_session.add_all([prg, vie])
    await db_session.commit()
    core = _device(default_org.id, "core-1", site_id=prg.id, tags={"role": "core"})
    edge = _device(default_org.id, "edge-1", platform="nxos", site_id=vie.id)
    down = _device(default_org.id, "core-2", site_id=prg.id, tags={"role": "core"})
    down.maintenance_state = MaintenanceState.DISABLED
    db_session.add_all([core, edge, down])
    await db_session.commit()
    contract = _contract(
        [_rule("platform_in", "iosxe"), _rule("same_site"), _rule("state_in", "active")]
    )

    targets, *_ = await _prepare(db_session, default_org.id, contract, {"fleet": [str(core.id)]})
    assert targets == {"fleet": [core.id]}

    with pytest.raises(HTTPException) as refused:
        await _prepare(
            db_session, default_org.id, contract, {"fleet": [str(core.id), str(edge.id)]}
        )
    assert refused.value.status_code == 400
    detail = str(refused.value.detail)
    assert "Target field 'Fleet': Must have the platform iosxe (not met by edge-1)" in detail
    assert "Target field 'Fleet': Must all be at one site" in detail

    with pytest.raises(HTTPException) as disabled:
        await _prepare(
            db_session, default_org.id, contract, {"fleet": [str(core.id), str(down.id)]}
        )
    assert "Must be in the state active (not met by core-2)" in str(disabled.value.detail)


@pytest.mark.asyncio
async def test_a_device_query_is_held_to_the_rules_on_its_matches(
    db_session: AsyncSession, default_org
):
    db_session.add_all(
        [
            _device(default_org.id, "edge-a", tags={"role": "edge"}),
            _device(default_org.id, "edge-b", platform="nxos", tags={"role": "edge"}),
        ]
    )
    await db_session.commit()
    contract = _contract([_rule("platform_in", "iosxe")], allow_query=True)

    with pytest.raises(HTTPException) as refused:
        await _prepare(
            db_session, default_org.id, contract, {"fleet": {"query": {"tag.role": "edge"}}}
        )
    assert "Must have the platform iosxe (not met by edge-b)" in str(refused.value.detail)


@pytest.mark.asyncio
async def test_the_preview_reports_a_broken_device_rule(db_session: AsyncSession, default_org):
    small = _device(default_org.id, "edge-1")
    db_session.add(small)
    await db_session.commit()
    form = {
        "nodes": [
            {
                "id": "sec",
                "kind": "section",
                "position_x": 0,
                "position_y": 0,
                "data": {"label": "Targets"},
            },
            {
                "id": "dev",
                "kind": "field",
                "parent_id": "sec",
                "position_x": 10,
                "position_y": 10,
                "data": {
                    "field_id": "fleet",
                    "field_type": "inventory.device",
                    "label": "Fleet",
                    "config": {
                        "role": "fleet",
                        "multiple": True,
                        "option_source": {"kind": "inventory.devices"},
                        "validations": [_rule("count_gte", 2)],
                    },
                },
            },
        ],
        "edges": [],
    }
    flow = FlowDefinition(
        id=uuid4(),
        name=f"device-rules-{uuid4().hex[:8]}",
        org_id=default_org.id,
        definition_json={"form": form},
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await preview_resolve(
        flow_id=flow.id,
        body=InterfacePreviewResolveRequest(submitted_values={"fleet": [str(small.id)]}),
        principal=SimpleNamespace(sub="preview-user", all_roles=[]),
        org=SimpleNamespace(org_id=default_org.id),
        db=db_session,
    )
    assert "Target field 'Fleet': Must pick at least 2 devices" in response.errors
    assert get_registry().get_field_type("inventory.device") is not None


@pytest.mark.asyncio
async def test_a_child_run_retry_returns_the_child_after_its_device_changed(
    db_session: AsyncSession, default_org, monkeypatch: pytest.MonkeyPatch
):
    """The parent's retry gets its child back; the rules admitted it when it was created."""
    core = _device(default_org.id, "core-1")
    db_session.add(core)
    child_definition = {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "end", "type": "terminal"},
            ],
            "edges": [{"id": "e1", "source": "start", "target": "end", "source_outcome": "start"}],
        },
        "form": {
            "nodes": [
                {
                    "id": "sec",
                    "kind": "section",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {"label": "Targets"},
                },
                {
                    "id": "dev",
                    "kind": "field",
                    "parent_id": "sec",
                    "position_x": 10,
                    "position_y": 10,
                    "data": {
                        "field_id": "fleet",
                        "field_type": "inventory.device",
                        "label": "Fleet",
                        "config": {
                            "role": "fleet",
                            "multiple": True,
                            "option_source": {"kind": "inventory.devices"},
                            "validations": [_rule("state_in", "active")],
                        },
                    },
                },
            ],
            "edges": [],
        },
    }
    parent_flow = FlowDefinition(
        id=uuid4(),
        name=f"parent-{uuid4().hex[:6]}",
        definition_json={},
        version=1,
        committed_version=1,
        org_id=default_org.id,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name=f"child-{uuid4().hex[:6]}",
        definition_json=child_definition,
        version=1,
        committed_version=1,
        org_id=default_org.id,
    )
    child_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=child_flow.id,
        version=1,
        definition_json=child_definition,
        schema_version=2,
        message="v1",
        created_by="tester",
    )
    parent_run = Run(
        id=uuid4(),
        name="Parent",
        flow_id=parent_flow.id,
        flow_version=1,
        flow_name=parent_flow.name,
        flow_definition_version=1,
        workflow_id=f"parent-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        submitted_inputs_json={},
        resolved_inputs_snapshot_json={},
        step_targets_resolved_json={},
        params_json={},
        org_id=default_org.id,
    )
    parent_step = StepRun(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="launch",
        name="Launch",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=0,
        status=StepStatus.RUNNING,
        max_attempts=1,
    )
    db_session.add_all([parent_flow, child_flow, child_version, parent_run, parent_step])
    await db_session.commit()

    class _FakeTemporal:
        async def start_workflow(self, *args, **kwargs):
            return SimpleNamespace(result_run_id="child-temporal-run")

    async def _client():
        return _FakeTemporal()

    monkeypatch.setattr("apps.api.services.runs.get_temporal_client", _client)

    def request():
        return RunCreate(
            flow_id=child_flow.id,
            version=1,
            name=None,
            related_targets={},
            params={"fleet": [str(core.id)]},
        )

    first = await create_run_from_request(
        db_session,
        request(),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step.id,
    )
    core.maintenance_state = MaintenanceState.DISABLED
    await db_session.commit()

    retried = await create_run_from_request(
        db_session,
        request(),
        created_by="tester",
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step.id,
    )
    assert retried.run_id == first.run_id
