# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for device-target form fields → related_targets routing.

Covers:
- compiler: inventory.device fields compile with routes_to/role/multiple.
- resolver: device-target fields are skipped (not resolved as inputs).
- run creation: _split_target_fields routes device params into related_targets.
- preview resolve: single-select device fields are normalized before conditions.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, FlowDefinition
from apps.api.routers.flow_interface import _normalize_preview_targets, preview_resolve
from apps.api.schemas import (
    CompiledField,
    CompiledInterfaceContract,
    CompiledRow,
    CompiledSection,
    ConditionExpression,
    InterfaceGraph,
    InterfaceNode,
    InterfaceNodeData,
    InterfacePreviewResolveRequest,
    _collect_roles_from_interface_graph,
)
from apps.api.services.flow_interface import (
    compile_interface_graph,
    get_registry,
)
from apps.api.services.flow_interface.base import RequestContext
from apps.api.services.flow_interface.option_sources.inventory import InventoryDevicesOptionSource
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.flow_interface.targets import (
    build_target_selections,
    coerce_device_ids,
    filter_active_related_targets,
    filter_available_target_field_related_targets,
    validate_target_fields,
)
from apps.api.services.runs import _load_flow_contract, _split_target_fields
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import InterfaceNodeKind, MaintenanceState


def _device_graph(*, role: str | None, multiple: bool, required: bool = True) -> InterfaceGraph:
    section = InterfaceNode(
        id="sec1",
        kind=InterfaceNodeKind.SECTION,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(label="Targeting"),
    )
    config: dict = {"option_source": {"kind": "inventory.devices"}, "multiple": multiple}
    if role is not None:
        config["role"] = role
    field = InterfaceNode(
        id="fld1",
        kind=InterfaceNodeKind.FIELD,
        parent_id="sec1",
        position_x=10,
        position_y=10,
        data=InterfaceNodeData(
            field_id="primary_device",
            field_type="inventory.device",
            label="Primary device",
            required=required,
            config=config,
        ),
    )
    return InterfaceGraph(nodes=[section, field], edges=[])


# ── Compiler ──────────────────────────────────────────────────────────────────


def test_compiler_device_field_routes_to_related_targets():
    contract, problems = compile_interface_graph(
        _device_graph(role="switch", multiple=True), get_registry()
    )
    assert not any(p.severity == "error" for p in problems)
    field = contract.fields["primary_device"]
    assert field.routes_to == "related_targets"
    assert field.multiple is True
    assert field.role == "switch"


def test_compiler_device_field_role_defaults_to_field_id():
    contract, _ = compile_interface_graph(_device_graph(role=None, multiple=False), get_registry())
    assert contract.fields["primary_device"].role == "primary_device"


def test_collect_roles_from_interface_graph_ignores_non_field_nodes():
    roles = _collect_roles_from_interface_graph(
        {
            "nodes": [
                {
                    "id": "sec1",
                    "kind": InterfaceNodeKind.SECTION.value,
                    "position_x": 0,
                    "position_y": 0,
                    "data": {
                        "label": "Targeting",
                        "field_id": "ghost-role",
                        "field_type": "inventory.device",
                        "config": {"role": "ghost-role"},
                    },
                }
            ],
            "edges": [],
        }
    )

    assert roles == set()


# ── Resolver ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolver_skips_device_target_fields():
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev", "name"])])
        ],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
                required=True,
            ),
            "name": CompiledField(type="core.text", label="Name"),
        },
    )
    ctx = RequestContext(user_subject="u", db=None)
    # Device field is required but absent from params — must NOT error, because
    # it is validated on the targeting path, not as an input.
    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"name": "hello"}, ctx, get_registry()
    )
    assert errors == []
    assert "dev" not in resolved
    assert resolved["name"] == "hello"


# ── Run-creation split ────────────────────────────────────────────────────────


def test_coerce_device_ids_handles_scalar_and_list():
    a, b = uuid4(), uuid4()
    assert coerce_device_ids(str(a)) == [a]
    assert coerce_device_ids([str(a), str(b)]) == [a, b]
    assert coerce_device_ids(None) == []
    assert coerce_device_ids("") == []


def test_coerce_device_ids_rejects_invalid_values():
    with pytest.raises(ValueError, match="Invalid device id"):
        coerce_device_ids(["not-a-uuid"])


def test_split_target_fields_routes_device_params():
    dev_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev", "vlan"])])
        ],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
            ),
            "vlan": CompiledField(type="core.number", label="VLAN"),
        },
    )
    related, params = _split_target_fields(contract, {}, {"dev": [str(dev_id)], "vlan": 74})
    assert related == {"switch": [dev_id]}
    assert params == {"vlan": 74}  # device field stripped from inputs


def test_split_target_fields_explicit_related_targets_win():
    explicit_id, form_id = uuid4(), uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
            ),
        },
    )
    related, params = _split_target_fields(
        contract, {"switch": [explicit_id]}, {"dev": [str(form_id)]}
    )
    assert related == {"switch": [explicit_id]}
    assert params == {}


def test_split_target_fields_empty_explicit_related_targets_do_not_override_form_value():
    form_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
            ),
        },
    )

    related, params = _split_target_fields(contract, {"switch": []}, {"dev": [str(form_id)]})

    assert related == {"switch": [form_id]}
    assert params == {}


def test_filter_active_related_targets_drops_hidden_roles_and_unknown_roles():
    active_id, hidden_id, orphan_id = uuid4(), uuid4(), uuid4()
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(
                id="s", title="S", rows=[CompiledRow(field_ids=["mode", "active", "hidden"])]
            )
        ],
        fields={
            "mode": CompiledField(type="core.text", label="Mode"),
            "active": CompiledField(
                type="inventory.device",
                label="Active device",
                routes_to="related_targets",
                role="active_role",
                visible_when=ConditionExpression(
                    field_id="mode",
                    operator="eq",
                    value="basic",
                ),
            ),
            "hidden": CompiledField(
                type="inventory.device",
                label="Hidden device",
                routes_to="related_targets",
                role="hidden_role",
                visible_when=ConditionExpression(
                    field_id="mode",
                    operator="eq",
                    value="advanced",
                ),
            ),
        },
    )
    related_targets = {
        "active_role": [active_id],
        "hidden_role": [hidden_id],
        "orphan_role": [orphan_id],
    }
    submitted_inputs = {"mode": "basic"}
    target_selections = build_target_selections(contract, related_targets)

    assert filter_active_related_targets(
        contract,
        related_targets,
        submitted_inputs,
        target_selections,
        resolved_inputs={"mode": "basic"},
    ) == {"active_role": [active_id]}


def test_required_target_default_without_available_device_does_not_satisfy_requirement():
    missing_default_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
                required=True,
                default_value=str(missing_default_id),
            ),
        },
    )

    target_selections = build_target_selections(contract, {})

    assert validate_target_fields(contract, {}, target_selections, {}) == [
        "Required target field 'dev' was not provided"
    ]


def test_filter_available_target_field_related_targets_only_drops_form_role_missing_ids():
    available_id = uuid4()
    missing_form_id = uuid4()
    legacy_missing_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
            ),
        },
    )

    filtered = filter_available_target_field_related_targets(
        contract,
        {
            "switch": [available_id, missing_form_id],
            "legacy": [legacy_missing_id],
        },
        {available_id},
    )

    assert filtered == {
        "switch": [available_id],
        "legacy": [legacy_missing_id],
    }


def test_split_target_fields_rejects_invalid_device_values():
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
            ),
        },
    )

    with pytest.raises(ValueError, match="Field 'dev': Invalid device id"):
        _split_target_fields(contract, {}, {"dev": ["not-a-uuid"]})


def test_split_target_fields_rejects_duplicate_target_role():
    # Two device fields mapping to the same role must be rejected (not silently
    # merged) — matching preview-resolve's behaviour.
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev_a", "dev_b"])])
        ],
        fields={
            "dev_a": CompiledField(
                type="inventory.device",
                label="A",
                routes_to="related_targets",
                role="switch",
            ),
            "dev_b": CompiledField(
                type="inventory.device",
                label="B",
                routes_to="related_targets",
                role="switch",
            ),
        },
    )
    with pytest.raises(ValueError, match="duplicate target role 'switch'"):
        _split_target_fields(contract, {}, {"dev_a": [str(uuid4())]})


def test_split_target_fields_applies_target_default_when_omitted():
    default_device_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
                default_value=str(default_device_id),
            ),
        },
    )

    related, params = _split_target_fields(contract, {}, {})

    assert related == {"switch": [default_device_id]}
    assert params == {}


def test_split_target_fields_no_contract_passthrough():
    related, params = _split_target_fields(None, {}, {"vlan": 74})
    assert related == {}
    assert params == {"vlan": 74}


def test_preview_target_normalization_rejects_duplicate_roles():
    first_device_id = uuid4()
    second_device_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[
            CompiledSection(
                id="s", title="S", rows=[CompiledRow(field_ids=["primary", "secondary"])]
            )
        ],
        fields={
            "primary": CompiledField(
                type="inventory.device",
                label="Primary",
                routes_to="related_targets",
                role="shared",
            ),
            "secondary": CompiledField(
                type="inventory.device",
                label="Secondary",
                routes_to="related_targets",
                role="shared",
            ),
        },
    )

    resolution_inputs, target_selections, related_targets, default_target_roles, errors = (
        _normalize_preview_targets(
            contract,
            {
                "primary": [str(first_device_id)],
                "secondary": [str(second_device_id)],
            },
        )
    )

    assert resolution_inputs == {}
    assert target_selections == {
        "primary": str(first_device_id),
        "secondary": str(second_device_id),
    }
    assert related_targets == {"shared": [first_device_id]}
    assert default_target_roles == set()
    assert errors == [
        "Field 'secondary': duplicate target role 'shared' already used by field 'primary'"
    ]


def test_preview_target_normalization_applies_target_default():
    default_device_id = uuid4()
    contract = CompiledInterfaceContract(
        sections=[CompiledSection(id="s", title="S", rows=[CompiledRow(field_ids=["dev"])])],
        fields={
            "dev": CompiledField(
                type="inventory.device",
                label="Device",
                routes_to="related_targets",
                role="switch",
                default_value=str(default_device_id),
            ),
        },
    )

    resolution_inputs, target_selections, related_targets, default_target_roles, errors = (
        _normalize_preview_targets(
            contract,
            {},
        )
    )

    assert resolution_inputs == {}
    assert target_selections == {"dev": str(default_device_id)}
    assert related_targets == {"switch": [default_device_id]}
    assert default_target_roles == {"switch"}
    assert errors == []


def test_load_flow_contract_uses_present_empty_interface_graph_instead_of_legacy_inputs():
    contract = _load_flow_contract(
        {
            "graph": {"nodes": [], "edges": []},
            "form": {},
            "inputs": {"legacy_value": {"type": "string", "required": True}},
        }
    )

    assert contract is not None
    assert contract.fields == {}


@pytest.mark.asyncio
async def test_inventory_option_source_honors_tag_filters_and_exact_metadata(
    db_session: AsyncSession,
):
    matching_one = Device(
        id=uuid4(),
        name="core-1",
        mgmt_host="192.0.2.1",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={"role": "core"},
        descriptive={},
        tags_local={},
        access_config={},
    )
    matching_two = Device(
        id=uuid4(),
        name="core-2",
        mgmt_host="192.0.2.2",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={"role": "core"},
        descriptive={},
        tags_local={},
        access_config={},
    )
    non_matching = Device(
        id=uuid4(),
        name="edge-1",
        mgmt_host="192.0.2.3",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={"role": "edge"},
        descriptive={},
        tags_local={},
        access_config={},
    )
    db_session.add_all([matching_one, matching_two, non_matching])
    await db_session.commit()

    result = await InventoryDevicesOptionSource().fetch(
        {"tag.role": "core"},
        None,
        1,
        RequestContext(user_subject="tester", db=db_session),
    )

    assert [item.label for item in result.options] == ["core-1"]
    assert result.total == 2
    assert result.truncated is True


@pytest.mark.asyncio
async def test_inventory_option_source_fails_closed_on_malformed_site_id(
    db_session: AsyncSession,
):
    device = Device(
        id=uuid4(),
        name="core-1",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={},
        descriptive={},
        tags_local={},
        access_config={},
    )
    db_session.add(device)
    await db_session.commit()

    result = await InventoryDevicesOptionSource().fetch(
        {"site_id": "not-a-uuid"},
        None,
        25,
        RequestContext(user_subject="tester", db=db_session),
    )

    assert result.options == []
    assert result.total == 0
    assert result.truncated is False


@pytest.mark.asyncio
async def test_preview_resolve_normalizes_single_target_selection_for_conditions(
    db_session: AsyncSession,
):
    selected_device_id = uuid4()
    flow = FlowDefinition(
        id=uuid4(),
        name="Preview target flow",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Targeting"},
                    },
                    {
                        "id": "device1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_type": "inventory.device",
                            "label": "Primary device",
                            "config": {
                                "role": "primary",
                                "multiple": False,
                                "option_source": {"kind": "inventory.devices"},
                            },
                        },
                    },
                    {
                        "id": "hostname1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 100,
                        "data": {
                            "field_id": "hostname",
                            "field_type": "core.text",
                            "label": "Hostname",
                        },
                    },
                ],
                "edges": [
                    {
                        "id": "edge1",
                        "source": "device1",
                        "target": "hostname1",
                        "relations": [
                            {
                                "semantic_type": "visible_when",
                                "operator": "eq",
                                "value": str(selected_device_id),
                            }
                        ],
                    }
                ],
            },
        },
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await preview_resolve(
        flow_id=flow.id,
        body=InterfacePreviewResolveRequest(
            submitted_values={
                "primary": [str(selected_device_id)],
                "hostname": "edge-1",
            }
        ),
        principal=SimpleNamespace(sub="preview-user", all_roles=[]),
        org=SimpleNamespace(org_id=DEFAULT_ORG_ID),
        db=db_session,
    )

    assert response.errors == []
    assert response.related_targets == {"primary": [str(selected_device_id)]}
    assert response.resolved["hostname"] == "edge-1"


@pytest.mark.asyncio
async def test_preview_resolve_unavailable_target_default_does_not_satisfy_required(
    db_session: AsyncSession,
):
    missing_default_id = uuid4()
    flow = FlowDefinition(
        id=uuid4(),
        name="Preview missing target default",
        definition_json={
            "form": {
                "nodes": [
                    {
                        "id": "sec1",
                        "kind": "section",
                        "position_x": 0,
                        "position_y": 0,
                        "data": {"label": "Targets"},
                    },
                    {
                        "id": "device1",
                        "kind": "field",
                        "parent_id": "sec1",
                        "position_x": 10,
                        "position_y": 10,
                        "data": {
                            "field_id": "primary",
                            "field_type": "inventory.device",
                            "label": "Primary",
                            "required": True,
                            "default_value": str(missing_default_id),
                            "config": {
                                "role": "primary",
                                "multiple": False,
                                "option_source": {"kind": "inventory.devices"},
                            },
                        },
                    },
                ],
                "edges": [],
            },
        },
        version=1,
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()

    response = await preview_resolve(
        flow_id=flow.id,
        body=InterfacePreviewResolveRequest(submitted_values={}),
        principal=SimpleNamespace(sub="preview-user", all_roles=[]),
        org=SimpleNamespace(org_id=DEFAULT_ORG_ID),
        db=db_session,
    )

    assert "Required target field 'primary' was not provided" in response.errors
    assert response.related_targets == {"primary": []}


@pytest.mark.asyncio
async def test_inventory_option_source_matches_the_effective_tags_overlay_first(
    db_session: AsyncSession,
):
    """The picker agrees with device search: the local overlay wins per key."""
    overlaid = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="1",
        name="edge-1",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={"role": "core"},
        descriptive={},
        tags_local={"role": "edge", "rack": "r1"},
        access_config={},
    )
    plain = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="2",
        name="core-2",
        mgmt_host="192.0.2.11",
        mgmt_port=22,
        platform="ios-xe",
        attributes={"vendor": "cisco"},
        tags={"role": "core"},
        descriptive={},
        tags_local={},
        access_config={},
    )
    db_session.add_all([overlaid, plain])
    await db_session.commit()
    source = InventoryDevicesOptionSource()
    context = RequestContext(user_subject="tester", db=db_session)

    edge = await source.fetch({"tag.role": "edge"}, None, 25, context)
    assert [item.label for item in edge.options] == ["edge-1"]
    core = await source.fetch({"tag.role": "core"}, None, 25, context)
    assert [item.label for item in core.options] == ["core-2"]
    rack = await source.fetch({"tag.rack": "r1"}, None, 25, context)
    assert [item.label for item in rack.options] == ["edge-1"]

    assert await source.contains(str(overlaid.id), {"tag.role": "edge"}, context) is True
    assert await source.contains(str(overlaid.id), {"tag.role": "core"}, context) is False
    assert await source.contains(str(plain.id), {"tag.role": "core"}, context) is True


@pytest.mark.asyncio
async def test_inventory_option_source_filters_stale_devices_and_says_why_in_metadata(
    db_session: AsyncSession,
):
    """A picker can leave stale devices out, and every option carries both states."""
    stale = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="1",
        name="gone-1",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        platform="ios-xe",
        tags={},
        descriptive={},
        tags_local={},
        access_config={},
        sync_status="stale",
    )
    seen = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="2",
        name="seen-1",
        mgmt_host="192.0.2.11",
        mgmt_port=22,
        platform="ios-xe",
        tags={},
        descriptive={},
        tags_local={},
        access_config={},
        maintenance_state=MaintenanceState.MAINTENANCE,
    )
    db_session.add_all([stale, seen])
    await db_session.commit()
    source = InventoryDevicesOptionSource()
    context = RequestContext(user_subject="tester", db=db_session)

    active_only = await source.fetch({"sync_status": "active"}, None, 25, context)
    assert [item.label for item in active_only.options] == ["seen-1"]
    assert active_only.options[0].metadata["sync_status"] == "active"
    assert active_only.options[0].metadata["maintenance_state"] == "maintenance"

    everything = await source.fetch({}, None, 25, context)
    by_label = {item.label: item.metadata for item in everything.options}
    assert by_label["gone-1"]["sync_status"] == "stale"
    assert by_label["gone-1"]["maintenance_state"] == "active"

    assert await source.contains(str(stale.id), {"sync_status": "active"}, context) is False
    bogus = await source.fetch({"sync_status": "bogus"}, None, 25, context)
    assert bogus.options == []
