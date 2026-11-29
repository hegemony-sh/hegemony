# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the dynamic option sources of the Flow Interface Builder.

Covers the file-attachment (``attachment.csv``) and inventory
(``inventory.sites`` / ``inventory.providers``) option sources, plus the
compiler wiring that turns ``options_filter`` edges into cascading filters and
carries per-field source ``config``.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    FlowAttachment,
    FlowAttachmentVersion,
    FlowDefinition,
    FlowDefinitionVersion,
    InventoryObject,
    InventoryProviderConfig,
    Site,
)
from apps.api.routers import flow_interface as flow_interface_router
from apps.api.routers.flow_interface import get_field_options, validate_interface
from apps.api.schemas import (
    EdgeRelation,
    InterfaceEdge,
    InterfaceGraph,
    InterfaceNode,
    InterfaceNodeData,
    InterfaceOptionsRequest,
    InterfaceValidateRequest,
)
from apps.api.services.flow_interface import compile_interface_graph, get_registry
from apps.api.services.flow_interface.base import NULL_FILTER_VALUE, RequestContext
from apps.api.services.flow_interface.option_sources import attachment as attachment_source
from apps.api.services.flow_interface.option_sources.attachment import (
    AttachmentCsvOptionSource,
)
from apps.api.services.flow_interface.option_sources.inventory import (
    InventoryDevicesOptionSource,
    InventoryObjectsOptionSource,
    InventoryProvidersOptionSource,
    InventorySitesOptionSource,
)
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.flow_interface.targets import (
    build_target_selections,
    validate_target_field_membership,
)
from packages.core.enums import InterfaceNodeKind
from tests.inventory_fakes import registered_object_type, unregistered_object_type

_LOCATIONS_CSV = (
    "region,datacenter,code\nemea,Frankfurt,fra1\nemea,London,lon1\namer,Virginia,iad1\n"
)


async def _make_flow(db_session: AsyncSession) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name="Option Source Flow",
        definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}, "target_roles": []},
    )
    db_session.add(flow)
    await db_session.commit()
    return flow


async def _add_attachment(
    db_session: AsyncSession, flow_id: UUID, filename: str, content: str
) -> FlowAttachment:
    att = FlowAttachment(
        id=uuid4(),
        flow_id=flow_id,
        filename=filename,
        content=content,
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        size_bytes=len(content.encode()),
        created_by="tester",
    )
    db_session.add(att)
    await db_session.commit()
    return att


def _csv_config(**overrides: Any) -> dict[str, Any]:
    cfg = {"filename": "data/locations.csv"}
    cfg.update(overrides)
    return {"__source_config": cfg}


# ── attachment.csv ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_csv_rows_become_options_with_value_and_label(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    result = await AttachmentCsvOptionSource().fetch(
        _csv_config(value_column="code", label_column="datacenter"),
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id),
    )

    assert [(o.value, o.label) for o in result.options] == [
        ("fra1", "Frankfurt"),
        ("lon1", "London"),
        ("iad1", "Virginia"),
    ]
    assert result.total == 3
    assert result.truncated is False


@pytest.mark.asyncio
async def test_csv_column_filter_cascades(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    # A parent "region" field value narrows the datacenter options.
    result = await AttachmentCsvOptionSource().fetch(
        {**_csv_config(value_column="code", label_column="datacenter"), "region": "emea"},
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id),
    )

    assert [o.value for o in result.options] == ["fra1", "lon1"]


@pytest.mark.asyncio
async def test_csv_dedupes_by_value_for_parent_select(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    # region column has emea twice → distinct parent options.
    result = await AttachmentCsvOptionSource().fetch(
        _csv_config(value_column="region"),
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id),
    )

    assert [o.value for o in result.options] == ["emea", "amer"]


@pytest.mark.asyncio
async def test_csv_search_and_limit_truncation(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)
    ctx = RequestContext(user_subject="tester", db=db_session, flow_id=flow.id)

    searched = await AttachmentCsvOptionSource().fetch(
        _csv_config(value_column="code", label_column="datacenter"), "london", 100, ctx
    )
    assert [o.value for o in searched.options] == ["lon1"]

    limited = await AttachmentCsvOptionSource().fetch(
        _csv_config(value_column="code", label_column="datacenter"), None, 1, ctx
    )
    assert len(limited.options) == 1
    assert limited.total == 3
    assert limited.truncated is True


@pytest.mark.asyncio
async def test_csv_missing_attachment_fails_soft(db_session: AsyncSession):
    flow = await _make_flow(db_session)

    result = await AttachmentCsvOptionSource().fetch(
        _csv_config(filename="data/nope.csv", value_column="code"),
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id),
    )

    assert result.options == []
    assert result.total == 0


@pytest.mark.asyncio
async def test_csv_reads_pinned_version_snapshot(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    # Live draft has different content than the pinned version.
    await _add_attachment(db_session, flow.id, "data/locations.csv", "code\ndraft1\n")

    flow_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=flow.definition_json,
    )
    db_session.add(flow_version)
    await db_session.flush()

    version_content = "code,datacenter\nv1,Version DC\n"
    db_session.add(
        FlowAttachmentVersion(
            id=uuid4(),
            flow_definition_version_id=flow_version.id,
            flow_id=flow.id,
            version=1,
            filename="data/locations.csv",
            content=version_content,
            content_hash=hashlib.sha256(version_content.encode()).hexdigest(),
            size_bytes=len(version_content.encode()),
        )
    )
    await db_session.commit()

    result = await AttachmentCsvOptionSource().fetch(
        _csv_config(value_column="code", label_column="datacenter"),
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id, flow_version=1),
    )

    assert [(o.value, o.label) for o in result.options] == [("v1", "Version DC")]


# ── inventory.sites ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sites_option_source_filters_by_parent(db_session: AsyncSession):
    root = Site(id=uuid4(), name="emea", provider_id="local", tags={"tier": "region"})
    db_session.add(root)
    await db_session.commit()

    child_a = Site(id=uuid4(), name="frankfurt", provider_id="local", parent_id=root.id, tags={})
    child_b = Site(id=uuid4(), name="london", provider_id="local", parent_id=root.id, tags={})
    other = Site(id=uuid4(), name="virginia", provider_id="local", tags={})
    db_session.add_all([child_a, child_b, other])
    await db_session.commit()

    result = await InventorySitesOptionSource().fetch(
        {"parent_id": str(root.id)},
        None,
        100,
        RequestContext(user_subject="tester", db=db_session),
    )

    assert sorted(o.label for o in result.options) == ["frankfurt", "london"]
    assert result.total == 2


@pytest.mark.asyncio
async def test_sites_option_source_search_and_tag_filter(db_session: AsyncSession):
    db_session.add_all(
        [
            Site(id=uuid4(), name="core-site", provider_id="local", tags={"role": "core"}),
            Site(id=uuid4(), name="edge-site", provider_id="local", tags={"role": "edge"}),
        ]
    )
    await db_session.commit()
    ctx = RequestContext(user_subject="tester", db=db_session)

    by_tag = await InventorySitesOptionSource().fetch({"tag.role": "core"}, None, 100, ctx)
    assert [o.label for o in by_tag.options] == ["core-site"]

    by_search = await InventorySitesOptionSource().fetch({}, "edge", 100, ctx)
    assert [o.label for o in by_search.options] == ["edge-site"]


# ── inventory.providers ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_providers_option_source_lists_and_filters_by_type(db_session: AsyncSession):
    db_session.add_all(
        [
            InventoryProviderConfig(id="netbox:prod", provider_type="netbox", name="prod"),
            InventoryProviderConfig(id="netbox:dev", provider_type="netbox", name="dev"),
            InventoryProviderConfig(id="git:main", provider_type="git", name="main"),
        ]
    )
    await db_session.commit()
    ctx = RequestContext(user_subject="tester", db=db_session)

    # The built-in local provider is always offered alongside configured ones.
    all_providers = await InventoryProvidersOptionSource().fetch({}, None, 100, ctx)
    assert {o.value for o in all_providers.options} == {
        "local",
        "netbox:prod",
        "netbox:dev",
        "git:main",
    }

    netbox_only = await InventoryProvidersOptionSource().fetch(
        {"provider_type": "netbox"}, None, 100, ctx
    )
    assert {o.value for o in netbox_only.options} == {"netbox:prod", "netbox:dev"}


# ── compiler: cascading + config plumbing ─────────────────────────────────────


def _cascade_graph() -> InterfaceGraph:
    section = InterfaceNode(
        id="sec1",
        kind=InterfaceNodeKind.SECTION,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(label="Location"),
    )
    region = InterfaceNode(
        id="n_region",
        kind=InterfaceNodeKind.FIELD,
        parent_id="sec1",
        position_x=0,
        position_y=10,
        data=InterfaceNodeData(
            label="Region",
            field_id="region",
            field_type="core.enum",
            config={
                "option_source": {
                    "kind": "attachment.csv",
                    "config": {"filename": "data/locations.csv", "value_column": "region"},
                }
            },
        ),
    )
    datacenter = InterfaceNode(
        id="n_dc",
        kind=InterfaceNodeKind.FIELD,
        parent_id="sec1",
        position_x=0,
        position_y=20,
        data=InterfaceNodeData(
            label="Datacenter",
            field_id="datacenter",
            field_type="core.enum",
            config={
                "option_source": {
                    "kind": "attachment.csv",
                    "config": {
                        "filename": "data/locations.csv",
                        "value_column": "code",
                        "label_column": "datacenter",
                    },
                }
            },
        ),
    )
    edge = InterfaceEdge(
        id="e1",
        source="n_region",
        target="n_dc",
        relations=[EdgeRelation(semantic_type="options_filter", value="region")],
    )
    return InterfaceGraph(nodes=[section, region, datacenter], edges=[edge])


def test_compiler_wires_options_filter_edge_and_config():
    contract, problems = compile_interface_graph(_cascade_graph(), get_registry())

    assert not [p for p in problems if p.severity.value == "error"]

    dc = contract.fields["datacenter"]
    assert dc.option_source is not None
    # The options_filter edge (value="region") became a cascading filter keyed
    # by the CSV column name, deriving its value from the region field.
    assert dc.option_source.filters is not None
    assert "region" in dc.option_source.filters
    assert dc.option_source.filters["region"].from_field == "region"
    # Per-field source config is carried through to the compiled contract.
    assert dc.option_source.config == {
        "filename": "data/locations.csv",
        "value_column": "code",
        "label_column": "datacenter",
    }


# ── List-valued (multi-select parent) cascading filters ──────────────────────


@pytest.mark.asyncio
async def test_csv_list_valued_filter_matches_any_element(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    result = await AttachmentCsvOptionSource().fetch(
        {
            **_csv_config(value_column="code", label_column="datacenter"),
            "region": ["emea", "amer"],
        },
        None,
        100,
        RequestContext(user_subject="tester", db=db_session, flow_id=flow.id),
    )

    assert [o.value for o in result.options] == ["fra1", "lon1", "iad1"]


@pytest.mark.asyncio
async def test_sites_list_valued_parent_and_provider_filters(db_session: AsyncSession):
    root_a = Site(id=uuid4(), name="emea", provider_id="local", tags={})
    root_b = Site(id=uuid4(), name="amer", provider_id="local", tags={})
    db_session.add_all([root_a, root_b])
    await db_session.commit()

    db_session.add_all(
        [
            Site(id=uuid4(), name="frankfurt", provider_id="local", parent_id=root_a.id, tags={}),
            Site(id=uuid4(), name="virginia", provider_id="local", parent_id=root_b.id, tags={}),
            Site(id=uuid4(), name="orphan", provider_id="local", tags={}),
        ]
    )
    await db_session.commit()
    ctx = RequestContext(user_subject="tester", db=db_session)

    both = await InventorySitesOptionSource().fetch(
        {"parent_id": [str(root_a.id), str(root_b.id)]}, None, 100, ctx
    )
    assert sorted(o.label for o in both.options) == ["frankfurt", "virginia"]

    # Non-string provider_id must fail closed, not silently drop the filter.
    bad_provider = await InventorySitesOptionSource().fetch({"provider_id": 123}, None, 100, ctx)
    assert bad_provider.options == []
    assert bad_provider.total == 0


# ── Options endpoint (full wiring: config injection + cascading + version) ───


class _StubPrincipal:
    sub = "test-user-sub"
    all_roles: list[str] = []


def _csv_interface_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {
                "id": "sec1",
                "kind": "section",
                "position_x": 0,
                "position_y": 0,
                "data": {"label": "Location"},
            },
            {
                "id": "n_region",
                "kind": "field",
                "parent_id": "sec1",
                "position_x": 0,
                "position_y": 10,
                "data": {
                    "field_id": "region",
                    "field_type": "core.enum",
                    "label": "Region",
                    "config": {
                        "option_source": {
                            "kind": "attachment.csv",
                            "config": {
                                "filename": "data/locations.csv",
                                "value_column": "region",
                            },
                        }
                    },
                },
            },
            {
                "id": "n_dc",
                "kind": "field",
                "parent_id": "sec1",
                "position_x": 0,
                "position_y": 20,
                "data": {
                    "field_id": "datacenter",
                    "field_type": "core.enum",
                    "label": "Datacenter",
                    "config": {
                        "option_source": {
                            "kind": "attachment.csv",
                            "config": {
                                "filename": "data/locations.csv",
                                "value_column": "code",
                                "label_column": "datacenter",
                            },
                        }
                    },
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n_region",
                "target": "n_dc",
                "relations": [{"semantic_type": "options_filter", "value": "region"}],
            }
        ],
    }


async def _make_csv_flow(db_session: AsyncSession) -> FlowDefinition:
    flow = FlowDefinition(
        id=uuid4(),
        name="CSV Options Flow",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "inputs": {},
            "target_roles": [],
            "form": _csv_interface_graph(),
        },
    )
    db_session.add(flow)
    await db_session.commit()
    return flow


@pytest.mark.asyncio
async def test_options_endpoint_serves_csv_options_with_cascading(db_session: AsyncSession):
    flow = await _make_csv_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    unfiltered = await get_field_options(
        flow_id=flow.id,
        body=InterfaceOptionsRequest(field_id="datacenter"),
        principal=_StubPrincipal(),
        version=None,
        db=db_session,
    )
    assert [o.value for o in unfiltered.options] == ["fra1", "lon1", "iad1"]

    cascaded = await get_field_options(
        flow_id=flow.id,
        body=InterfaceOptionsRequest(field_id="datacenter", current_values={"region": "emea"}),
        principal=_StubPrincipal(),
        version=None,
        db=db_session,
    )
    assert [o.value for o in cascaded.options] == ["fra1", "lon1"]

    multi_parent = await get_field_options(
        flow_id=flow.id,
        body=InterfaceOptionsRequest(
            field_id="datacenter", current_values={"region": ["emea", "amer"]}
        ),
        principal=_StubPrincipal(),
        version=None,
        db=db_session,
    )
    assert [o.value for o in multi_parent.options] == ["fra1", "lon1", "iad1"]


@pytest.mark.asyncio
async def test_options_endpoint_resolves_pinned_version_attachment(db_session: AsyncSession):
    flow = await _make_csv_flow(db_session)
    await _add_attachment(
        db_session, flow.id, "data/locations.csv", "region,datacenter,code\ndraft,Draft DC,d1\n"
    )

    flow_version = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=flow.id,
        version=1,
        definition_json=flow.definition_json,
    )
    db_session.add(flow_version)
    await db_session.flush()

    pinned_csv = "region,datacenter,code\npinned,Pinned DC,p1\n"
    db_session.add(
        FlowAttachmentVersion(
            id=uuid4(),
            flow_definition_version_id=flow_version.id,
            flow_id=flow.id,
            version=1,
            filename="data/locations.csv",
            content=pinned_csv,
            content_hash=hashlib.sha256(pinned_csv.encode()).hexdigest(),
            size_bytes=len(pinned_csv.encode()),
        )
    )
    await db_session.commit()

    pinned = await get_field_options(
        flow_id=flow.id,
        body=InterfaceOptionsRequest(field_id="datacenter"),
        principal=_StubPrincipal(),
        version=1,
        db=db_session,
    )
    assert [(o.value, o.label) for o in pinned.options] == [("p1", "Pinned DC")]

    live = await get_field_options(
        flow_id=flow.id,
        body=InterfaceOptionsRequest(field_id="datacenter"),
        principal=_StubPrincipal(),
        version=None,
        db=db_session,
    )
    assert [(o.value, o.label) for o in live.options] == [("d1", "Draft DC")]


# ── Static filters, defaults, and authoring validation ───────────────────────


@pytest.mark.asyncio
async def test_providers_default_to_enabled_and_opt_in_to_disabled(db_session: AsyncSession):
    db_session.add_all(
        [
            InventoryProviderConfig(id="netbox:prod", provider_type="netbox", name="prod"),
            InventoryProviderConfig(
                id="netbox:old", provider_type="netbox", name="old", enabled=False
            ),
        ]
    )
    await db_session.commit()
    ctx = RequestContext(user_subject="tester", db=db_session)

    default = await InventoryProvidersOptionSource().fetch({}, None, 100, ctx)
    assert {o.value for o in default.options} == {"local", "netbox:prod"}
    # The synthetic local entry is offered first.
    assert default.options[0].value == "local"

    with_disabled = await InventoryProvidersOptionSource().fetch(
        {"enabled_only": False}, None, 100, ctx
    )
    assert {o.value for o in with_disabled.options} == {"local", "netbox:prod", "netbox:old"}


@pytest.mark.asyncio
async def test_sites_null_parent_static_filter_selects_roots(db_session: AsyncSession):
    root = Site(id=uuid4(), name="emea", provider_id="local", tags={})
    db_session.add(root)
    await db_session.commit()
    db_session.add(
        Site(id=uuid4(), name="frankfurt", provider_id="local", parent_id=root.id, tags={})
    )
    await db_session.commit()

    result = await InventorySitesOptionSource().fetch(
        {"parent_id": NULL_FILTER_VALUE},
        None,
        100,
        RequestContext(user_subject="tester", db=db_session),
    )

    assert [o.label for o in result.options] == ["emea"]


@pytest.mark.asyncio
async def test_devices_null_site_static_filter_selects_unassigned(db_session: AsyncSession):
    site = Site(id=uuid4(), name="emea", provider_id="local", tags={})
    db_session.add(site)
    await db_session.commit()
    db_session.add_all(
        [
            Device(id=uuid4(), name="edge-1", mgmt_host="192.0.2.1", site_id=site.id, tags={}),
            Device(id=uuid4(), name="spare-1", mgmt_host="192.0.2.2", site_id=None, tags={}),
        ]
    )
    await db_session.commit()

    result = await InventoryDevicesOptionSource().fetch(
        {"site_id": NULL_FILTER_VALUE},
        None,
        100,
        RequestContext(user_subject="tester", db=db_session),
    )

    assert [o.label for o in result.options] == ["spare-1"]


def _field_node(field_id: str, option_source: dict[str, Any]) -> InterfaceNode:
    return InterfaceNode(
        id=f"n_{field_id}",
        kind=InterfaceNodeKind.FIELD,
        parent_id="sec1",
        position_x=0,
        position_y=10,
        data=InterfaceNodeData(
            label=field_id.title(),
            field_id=field_id,
            field_type="core.enum",
            config={"option_source": option_source},
        ),
    )


def _section_node() -> InterfaceNode:
    return InterfaceNode(
        id="sec1",
        kind=InterfaceNodeKind.SECTION,
        position_x=0,
        position_y=0,
        data=InterfaceNodeData(label="Section"),
    )


def test_compiler_static_filters_null_sentinel_and_reserved_keys():
    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node(
                "site",
                {
                    "kind": "inventory.sites",
                    "filters": {
                        "parent_id": {"static_value": None},
                        "provider_id": {"static_value": "local"},
                        "__source_config": {"static_value": "evil"},
                    },
                },
            ),
        ],
        edges=[],
    )

    contract, problems = compile_interface_graph(graph, get_registry())

    src = contract.fields["site"].option_source
    assert src is not None and src.filters is not None
    assert src.filters["parent_id"].static_value == NULL_FILTER_VALUE
    assert src.filters["provider_id"].static_value == "local"
    # Reserved keys are dropped with a warning, never compiled.
    assert "__source_config" not in src.filters
    assert any(p.code == "RESERVED_FILTER_KEY" for p in problems)


def test_compiler_warns_on_reserved_edge_key_and_missing_csv_filename():
    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node("region", {"kind": "attachment.csv"}),
            _field_node("datacenter", {"kind": "attachment.csv"}),
        ],
        edges=[
            InterfaceEdge(
                id="e1",
                source="n_region",
                target="n_datacenter",
                relations=[EdgeRelation(semantic_type="options_filter", value="__static_options")],
            )
        ],
    )

    contract, problems = compile_interface_graph(graph, get_registry())

    dc = contract.fields["datacenter"].option_source
    assert dc is not None and (dc.filters is None or "__static_options" not in dc.filters)
    codes = [p.code for p in problems]
    assert "RESERVED_FILTER_KEY" in codes
    # Both CSV fields lack config.filename → pure config validation warns.
    assert codes.count("OPTION_SOURCE_CONFIG") == 2


@pytest.mark.asyncio
async def test_validate_endpoint_warns_on_missing_attachment_and_unknown_columns(
    db_session: AsyncSession,
):
    flow = await _make_csv_flow(db_session)

    missing = await validate_interface(
        flow_id=flow.id, principal=_StubPrincipal(), body=None, db=db_session
    )
    assert "ATTACHMENT_NOT_FOUND" in [p.code for p in missing.problems]
    assert missing.valid is True  # warnings must not invalidate the graph

    # File exists but lacks the configured code/datacenter columns. The
    # cascade key ('region') IS a column, so no filter warning yet.
    att = await _add_attachment(db_session, flow.id, "data/locations.csv", "region,name\nemea,x\n")
    unknown = await validate_interface(
        flow_id=flow.id, principal=_StubPrincipal(), body=None, db=db_session
    )
    codes = [p.code for p in unknown.problems]
    assert "ATTACHMENT_NOT_FOUND" not in codes
    assert "CSV_COLUMN_UNKNOWN" in codes
    assert "CSV_FILTER_UNKNOWN" not in codes
    assert unknown.valid is True

    # Header no longer contains the cascade's filter key ('region') — the
    # options_filter edge would filter every row out at run time.
    att.content = "zone,name\nemea,x\n"
    await db_session.commit()
    bad_filter = await validate_interface(
        flow_id=flow.id, principal=_StubPrincipal(), body=None, db=db_session
    )
    filter_problems = [p for p in bad_filter.problems if p.code == "CSV_FILTER_UNKNOWN"]
    assert filter_problems and "region" in filter_problems[0].message
    assert bad_filter.valid is True


@pytest.mark.asyncio
async def test_validate_endpoint_parses_each_header_once_and_keeps_messages_short(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    flow = await _make_flow(db_session)
    wide_header = ",".join(f"column_{i}" for i in range(5_000))
    await _add_attachment(db_session, flow.id, "data/wide.csv", wide_header + "\n")
    field_nodes = [
        {
            "id": f"n{i}",
            "kind": "field",
            "position_x": 0,
            "position_y": i,
            "data": {
                "field_id": f"f{i}",
                "field_type": "core.enum",
                "label": f"F{i}",
                "config": {
                    "option_source": {
                        "kind": "attachment.csv",
                        "config": {
                            "filename": "data/wide.csv",
                            "value_column": "missing_value",
                            "label_column": "missing_label",
                            "description_column": "missing_description",
                        },
                    }
                },
            },
        }
        for i in range(50)
    ]
    parses = [0]
    original = flow_interface_router.csv_header_columns

    def counting(content: str, delimiter: str = ",") -> list[str]:
        parses[0] += 1
        return original(content, delimiter)

    monkeypatch.setattr(flow_interface_router, "csv_header_columns", counting)

    result = await validate_interface(
        flow_id=flow.id,
        principal=_StubPrincipal(),
        body=InterfaceValidateRequest(graph=InterfaceGraph.model_validate({"nodes": field_nodes})),
        db=db_session,
    )

    unknown = [p for p in result.problems if p.code == "CSV_COLUMN_UNKNOWN"]
    assert len(unknown) == 150
    assert parses[0] == 1
    assert all(len(p.message) < 1_000 for p in unknown)
    assert "column_0, column_1" in unknown[0].message
    # Columns past the parse cap are not used at run time, so they are not listed.
    assert "and 990 more" in unknown[0].message


def test_csv_short_rows_are_not_padded_to_header_width():
    content = "a,b,c,d\n1\n2,x\n\n3,y,z,w,extra\n"

    rows, columns = AttachmentCsvOptionSource._parse_rows_uncached(content, ",", True)

    assert columns == ["a", "b", "c", "d"]
    assert rows == [{"a": "1"}, {"a": "2", "b": "x"}, {"a": "3", "b": "y", "c": "z", "d": "w"}]


def test_csv_blank_header_yields_no_rows():
    content = "\n" + "x\n" * 1_000

    rows, columns = AttachmentCsvOptionSource._parse_rows_uncached(content, ",", True)

    assert rows == []
    assert columns == []


def test_csv_parse_caps_columns_and_cells(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(attachment_source, "_MAX_PARSED_CELLS", 1_000)
    header = ",".join(f"h{i}" for i in range(attachment_source.MAX_CSV_COLUMNS + 500))
    content = header + "\n" + "v,w\n" * 2_000

    rows, columns = AttachmentCsvOptionSource._parse_rows_uncached(content, ",", True)

    assert len(columns) == attachment_source.MAX_CSV_COLUMNS
    assert len(rows) == 500
    assert rows[0] == {"h0": "v", "h1": "w"}


def test_csv_parse_cache_is_bounded_by_size(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(attachment_source, "_PARSE_CACHE", OrderedDict())
    monkeypatch.setattr(attachment_source, "_PARSE_CACHE_SIZES", {})
    monkeypatch.setattr(attachment_source, "_PARSE_CACHE_MAX_BYTES", 5_000)
    content = "a,b\n" + "1,2\n" * 10

    for index in range(20):
        AttachmentCsvOptionSource._parse_rows(content, ",", True, content_hash=f"hash-{index}")

    assert 0 < len(attachment_source._PARSE_CACHE) < 20
    assert sum(attachment_source._PARSE_CACHE_SIZES.values()) <= 5_000
    assert set(attachment_source._PARSE_CACHE) == set(attachment_source._PARSE_CACHE_SIZES)


# ── Membership validation (contains) for dynamic sources ─────────────────────


@pytest.mark.asyncio
async def test_contains_checks_membership_per_source(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)
    ctx = RequestContext(user_subject="tester", db=db_session, flow_id=flow.id)

    csv_source = AttachmentCsvOptionSource()
    csv_filters = _csv_config(value_column="code")
    assert await csv_source.contains("fra1", csv_filters, ctx) is True
    assert await csv_source.contains("banana", csv_filters, ctx) is False
    # Cascade-aware: iad1 exists, but not within region=emea.
    assert await csv_source.contains("iad1", {**csv_filters, "region": "emea"}, ctx) is False
    # Unconfigured source cannot determine membership.
    assert await csv_source.contains("fra1", {}, ctx) is None

    site = Site(id=uuid4(), name="emea", provider_id="local", tags={})
    db_session.add(site)
    db_session.add(
        InventoryProviderConfig(id="netbox:prod", provider_type="netbox", name="prod"),
    )
    db_session.add(
        InventoryProviderConfig(id="netbox:old", provider_type="netbox", name="old", enabled=False),
    )
    await db_session.commit()

    sites_source = InventorySitesOptionSource()
    assert await sites_source.contains(str(site.id), {}, ctx) is True
    assert await sites_source.contains(str(uuid4()), {}, ctx) is False
    assert await sites_source.contains("not-a-uuid", {}, ctx) is False

    providers_source = InventoryProvidersOptionSource()
    assert await providers_source.contains("netbox:prod", {}, ctx) is True
    assert await providers_source.contains("local", {}, ctx) is True
    # Disabled providers aren't offered by default, so they aren't members.
    assert await providers_source.contains("netbox:old", {}, ctx) is False
    assert await providers_source.contains("local", {"provider_type": "netbox"}, ctx) is False


@pytest.mark.asyncio
async def test_resolver_rejects_values_outside_dynamic_option_set(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)
    contract, problems = compile_interface_graph(_cascade_graph(), get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session, flow_id=flow.id)

    # A value the CSV offers (within its cascade) resolves cleanly.
    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"region": "emea", "datacenter": "fra1"}, ctx, get_registry()
    )
    assert errors == []
    assert resolved["datacenter"] == "fra1"

    # A value the form never offered is rejected.
    _, errors, _ = await resolve_contract_inputs(
        contract, {"datacenter": "banana"}, ctx, get_registry()
    )
    assert any("banana" in e and "allowed options" in e for e in errors)

    # Cascade consistency: iad1 is a real code, but not an emea one.
    _, errors, _ = await resolve_contract_inputs(
        contract, {"region": "emea", "datacenter": "iad1"}, ctx, get_registry()
    )
    assert any("iad1" in e and "allowed options" in e for e in errors)

    # Jinja-template values resolve on the worker — membership is skipped.
    _, errors, _ = await resolve_contract_inputs(
        contract, {"datacenter": "{{ vars.dc }}"}, ctx, get_registry()
    )
    assert errors == []


@pytest.mark.asyncio
async def test_resolver_flags_invalid_entries_in_dynamic_multi_select(db_session: AsyncSession):
    flow = await _make_flow(db_session)
    await _add_attachment(db_session, flow.id, "data/locations.csv", _LOCATIONS_CSV)

    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            InterfaceNode(
                id="n_dcs",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=0,
                position_y=10,
                data=InterfaceNodeData(
                    label="Datacenters",
                    field_id="datacenters",
                    field_type="core.multi_enum",
                    config={
                        "option_source": {
                            "kind": "attachment.csv",
                            "config": {"filename": "data/locations.csv", "value_column": "code"},
                        }
                    },
                ),
            ),
        ],
        edges=[],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session, flow_id=flow.id)

    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"datacenters": ["fra1", "nope"]}, ctx, get_registry()
    )
    assert any("nope" in e and "allowed options" in e for e in errors)
    assert not any("fra1" in e for e in errors)


@pytest.mark.asyncio
async def test_resolver_names_rejected_values_from_id_based_sources(db_session: AsyncSession):
    """A plain enum backed by inventory rejects by name, not by bare UUID."""
    root = Site(id=uuid4(), name="root-site", provider_id="local", tags={})
    stray = Site(id=uuid4(), name="stray-site", provider_id="local", tags={})
    db_session.add_all([root, stray])
    await db_session.commit()
    # stray is a child, so a "root sites only" filter excludes it.
    stray.parent_id = root.id
    await db_session.commit()

    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            InterfaceNode(
                id="n_site",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=0,
                position_y=10,
                data=InterfaceNodeData(
                    label="Site",
                    field_id="site",
                    field_type="core.enum",
                    config={
                        "option_source": {
                            "kind": "inventory.sites",
                            "filters": {"parent_id": {"static_value": None}},
                        }
                    },
                ),
            ),
        ],
        edges=[],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session)

    _, errors, _ = await resolve_contract_inputs(
        contract, {"site": str(stray.id)}, ctx, get_registry()
    )
    assert len(errors) == 1
    assert "stray-site" in errors[0]
    assert str(stray.id) in errors[0]


@pytest.mark.asyncio
async def test_device_target_membership_enforces_cascade(db_session: AsyncSession):
    """A device-target field's cascade is a contract, not just a picker filter."""
    emea = Site(id=uuid4(), name="emea", provider_id="local", tags={})
    amer = Site(id=uuid4(), name="amer", provider_id="local", tags={})
    db_session.add_all([emea, amer])
    await db_session.commit()
    emea_device = Device(id=uuid4(), name="fra-edge-01", mgmt_host="192.0.2.1", site_id=emea.id)
    amer_device = Device(id=uuid4(), name="iad-edge-01", mgmt_host="192.0.2.2", site_id=amer.id)
    db_session.add_all([emea_device, amer_device])
    await db_session.commit()

    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node("site", {"kind": "inventory.sites"}),
            InterfaceNode(
                id="n_targets",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=0,
                position_y=20,
                data=InterfaceNodeData(
                    label="Routers",
                    field_id="targets",
                    field_type="inventory.device",
                    config={"role": "targets", "option_source": {"kind": "inventory.devices"}},
                ),
            ),
        ],
        edges=[
            InterfaceEdge(
                id="e_site_targets",
                source="n_site",
                target="n_targets",
                relations=[EdgeRelation(semantic_type="options_filter", value="site_id")],
            )
        ],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session)

    submitted = {"site": str(emea.id)}

    # The device at the chosen site is accepted.
    ok = await validate_target_field_membership(
        contract,
        submitted,
        build_target_selections(contract, {"targets": [emea_device.id]}),
        submitted,
        ctx,
        get_registry(),
    )
    assert ok == []

    # A device from another site is rejected even though it exists — the form
    # would never have offered it under this cascade.
    rejected = await validate_target_field_membership(
        contract,
        submitted,
        build_target_selections(contract, {"targets": [amer_device.id]}),
        submitted,
        ctx,
        get_registry(),
    )
    assert len(rejected) == 1
    # Named, not just id'd: a bare UUID tells the operator nothing about which
    # device they picked. The id stays for API callers.
    assert "iad-edge-01" in rejected[0]
    assert str(amer_device.id) in rejected[0]


@pytest.mark.asyncio
async def test_rejected_targets_are_named_even_when_several_fail(db_session: AsyncSession):
    """Every rejected device is named, and one query answers them all."""
    keep = Site(id=uuid4(), name="keep", provider_id="local", tags={})
    other = Site(id=uuid4(), name="other", provider_id="local", tags={})
    db_session.add_all([keep, other])
    await db_session.commit()
    strays = [
        Device(id=uuid4(), name=f"stray-0{n}", mgmt_host=f"192.0.2.{n}", site_id=other.id)
        for n in (1, 2)
    ]
    db_session.add_all(strays)
    await db_session.commit()

    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node("site", {"kind": "inventory.sites"}),
            InterfaceNode(
                id="n_targets",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=0,
                position_y=20,
                data=InterfaceNodeData(
                    label="Routers",
                    field_id="targets",
                    field_type="inventory.device",
                    config={"role": "targets", "option_source": {"kind": "inventory.devices"}},
                ),
            ),
        ],
        edges=[
            InterfaceEdge(
                id="e_site_targets",
                source="n_site",
                target="n_targets",
                relations=[EdgeRelation(semantic_type="options_filter", value="site_id")],
            )
        ],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session)
    submitted = {"site": str(keep.id)}

    errors = await validate_target_field_membership(
        contract,
        submitted,
        build_target_selections(contract, {"targets": [d.id for d in strays]}),
        submitted,
        ctx,
        get_registry(),
    )
    assert len(errors) == 2
    joined = " ".join(errors)
    assert "stray-01" in joined
    assert "stray-02" in joined


@pytest.mark.asyncio
async def test_unknown_device_id_falls_back_to_the_raw_id(db_session: AsyncSession):
    """A selection that names no real device still produces a usable error."""
    site = Site(id=uuid4(), name="solo", provider_id="local", tags={})
    db_session.add(site)
    await db_session.commit()

    graph = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node("site", {"kind": "inventory.sites"}),
            InterfaceNode(
                id="n_targets",
                kind=InterfaceNodeKind.FIELD,
                parent_id="sec1",
                position_x=0,
                position_y=20,
                data=InterfaceNodeData(
                    label="Routers",
                    field_id="targets",
                    field_type="inventory.device",
                    config={"role": "targets", "option_source": {"kind": "inventory.devices"}},
                ),
            ),
        ],
        edges=[
            InterfaceEdge(
                id="e_site_targets",
                source="n_site",
                target="n_targets",
                relations=[EdgeRelation(semantic_type="options_filter", value="site_id")],
            )
        ],
    )
    contract, problems = compile_interface_graph(graph, get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    ctx = RequestContext(user_subject="tester", db=db_session)
    submitted = {"site": str(site.id)}
    ghost = uuid4()

    errors = await validate_target_field_membership(
        contract,
        submitted,
        build_target_selections(contract, {"targets": [ghost]}),
        submitted,
        ctx,
        get_registry(),
    )
    assert len(errors) == 1
    assert str(ghost) in errors[0]


# ── inventory.objects ─────────────────────────────────────────────────────────


def _objects_config(**overrides: Any) -> dict[str, Any]:
    return {"__source_config": {"object_type": "vlan", **overrides}}


async def _add_vlans(db_session: AsyncSession) -> dict[str, InventoryObject]:
    rows = {
        "prod_users": InventoryObject(
            object_type="vlan",
            provider_id="netbox:prod",
            external_id="10",
            name="users",
            display_name="VLAN 100 users",
            attributes={"vid": 100, "site": "ams01"},
            sync_status="active",
        ),
        "lab_users": InventoryObject(
            object_type="vlan",
            provider_id="netbox:lab",
            external_id="10",
            name="users",
            display_name="VLAN 100 users",
            attributes={"vid": 100, "site": "lab"},
            sync_status="active",
        ),
        "prod_voice": InventoryObject(
            object_type="vlan",
            provider_id="netbox:prod",
            external_id="20",
            name="voice",
            attributes={"vid": 200, "site": "ams01"},
            sync_status="active",
        ),
        "prod_old": InventoryObject(
            object_type="vlan",
            provider_id="netbox:prod",
            external_id="30",
            name="old",
            attributes={"vid": 300, "site": "ams01"},
            sync_status="stale",
        ),
        "prefix": InventoryObject(
            object_type="ip_prefix",
            provider_id="netbox:prod",
            external_id="p1",
            name="10.0.0.0/24",
            attributes={"prefix": "10.0.0.0/24"},
            sync_status="active",
        ),
    }
    db_session.add_all(rows.values())
    await db_session.commit()
    for row in rows.values():
        await db_session.refresh(row)
    return rows


@pytest.mark.asyncio
async def test_objects_source_serves_one_type_and_active_rows_by_default(
    db_session: AsyncSession,
):
    rows = await _add_vlans(db_session)
    ctx = RequestContext(user_subject="tester", db=db_session)
    source = InventoryObjectsOptionSource()

    result = await source.fetch(_objects_config(), None, 100, ctx)
    # The prefix is another type; the stale VLAN is not offered unless asked for.
    assert [o.label for o in result.options] == ["VLAN 100 users", "VLAN 100 users", "voice"]
    assert result.total == 3
    assert result.truncated is False
    by_value = {o.value: o for o in result.options}
    assert set(by_value) == {
        str(rows["prod_users"].id),
        str(rows["lab_users"].id),
        str(rows["prod_voice"].id),
    }
    prod_users = by_value[str(rows["prod_users"].id)]
    assert prod_users.metadata["provider_id"] == "netbox:prod"
    assert prod_users.metadata["object_type"] == "vlan"
    assert prod_users.description == "10"

    stale = await source.fetch({**_objects_config(), "sync_status": "stale"}, None, 100, ctx)
    assert [o.label for o in stale.options] == ["old"]
    both = await source.fetch(
        {**_objects_config(), "sync_status": ["active", "stale"]}, None, 100, ctx
    )
    assert both.total == 4

    # Unconfigured, or configured for a type nothing synced, offers nothing.
    assert (await source.fetch({}, None, 100, ctx)).total == 0
    assert (await source.fetch(_objects_config(object_type="rack"), None, 100, ctx)).total == 0


@pytest.mark.asyncio
async def test_objects_source_value_field_dedupes_across_providers(db_session: AsyncSession):
    await _add_vlans(db_session)
    ctx = RequestContext(user_subject="tester", db=db_session)
    source = InventoryObjectsOptionSource()

    by_vid = await source.fetch(_objects_config(value_field="attr.vid"), None, 100, ctx)
    # VLAN 100 exists in prod and lab: one option, its VID as the value a step can use.
    assert [(o.value, o.label) for o in by_vid.options] == [
        ("100", "VLAN 100 users"),
        ("200", "voice"),
    ]
    # Two selectable values, not the three rows behind them.
    assert by_vid.total == 2
    assert by_vid.truncated is False

    by_name = await source.fetch(_objects_config(value_field="name"), None, 100, ctx)
    assert [o.value for o in by_name.options] == ["users", "voice"]
    by_external = await source.fetch(_objects_config(value_field="external_id"), None, 100, ctx)
    assert [o.value for o in by_external.options] == ["10", "20"]
    # An attribute the rows lack yields no options rather than empty values.
    missing = await source.fetch(_objects_config(value_field="attr.nope"), None, 100, ctx)
    assert missing.options == []

    # The limit bounds options, not rows: the two rows sharing "users" must not
    # consume the budget that "voice" needs — there is no offset to reach it by.
    capped = await source.fetch(_objects_config(value_field="name"), None, 2, ctx)
    assert [o.value for o in capped.options] == ["users", "voice"]
    assert capped.total == 2
    assert capped.truncated is False
    one = await source.fetch(_objects_config(value_field="name"), None, 1, ctx)
    assert [o.value for o in one.options] == ["users"]
    assert (one.total, one.truncated) == (2, True)


@pytest.mark.asyncio
async def test_objects_source_filters_and_search(db_session: AsyncSession):
    await _add_vlans(db_session)
    ctx = RequestContext(user_subject="tester", db=db_session)
    source = InventoryObjectsOptionSource()
    cfg = _objects_config()

    lab = await source.fetch({**cfg, "provider_id": "netbox:lab"}, None, 100, ctx)
    assert [o.metadata["provider_id"] for o in lab.options] == ["netbox:lab"]

    ams = await source.fetch({**cfg, "attr.site": "ams01"}, None, 100, ctx)
    assert [o.label for o in ams.options] == ["VLAN 100 users", "voice"]
    either = await source.fetch({**cfg, "attr.site": ["ams01", "lab"]}, None, 100, ctx)
    assert either.total == 3
    # A numeric cascade value (a VID picked elsewhere) matches the JSON number.
    by_vid = await source.fetch({**cfg, "attr.vid": 200}, None, 100, ctx)
    assert [o.label for o in by_vid.options] == ["voice"]
    unset = await source.fetch({**cfg, "attr.site": NULL_FILTER_VALUE}, None, 100, ctx)
    assert unset.total == 0

    searched = await source.fetch(cfg, "voi", 100, ctx)
    assert [o.label for o in searched.options] == ["voice"]
    by_external = await source.fetch({**cfg, "q": "20"}, None, 100, ctx)
    assert [o.label for o in by_external.options] == ["voice"]

    # Malformed filters fail closed.
    assert (await source.fetch({**cfg, "provider_id": 5}, None, 100, ctx)).total == 0
    assert (await source.fetch({**cfg, "attr.": "x"}, None, 100, ctx)).total == 0


@pytest.mark.asyncio
async def test_objects_source_membership_follows_value_field_and_filters(
    db_session: AsyncSession,
):
    rows = await _add_vlans(db_session)
    ctx = RequestContext(user_subject="tester", db=db_session)
    source = InventoryObjectsOptionSource()
    cfg = _objects_config()

    assert await source.contains(str(rows["prod_voice"].id), cfg, ctx) is True
    assert await source.contains(str(rows["prod_old"].id), cfg, ctx) is False  # stale
    assert await source.contains(str(rows["prefix"].id), cfg, ctx) is False  # other type
    assert await source.contains(str(uuid4()), cfg, ctx) is False
    assert await source.contains("not-a-uuid", cfg, ctx) is False
    # Unconfigured source cannot determine membership.
    assert await source.contains(str(rows["prod_voice"].id), {}, ctx) is None

    by_vid = _objects_config(value_field="attr.vid")
    assert await source.contains("100", by_vid, ctx) is True
    assert await source.contains("300", by_vid, ctx) is False
    assert await source.contains("300", {**by_vid, "sync_status": "stale"}, ctx) is True
    # Cascade-aware: VID 200 exists, but not in the lab provider.
    assert await source.contains("200", {**by_vid, "provider_id": "netbox:lab"}, ctx) is False
    verdicts = await source.contains_many(["100", "999", ""], by_vid, ctx)
    assert verdicts == {"100": True, "999": False, "": False}

    named = await source.describe_many([str(rows["prod_voice"].id), "100"], ctx)
    assert named == {str(rows["prod_voice"].id): "voice"}


@pytest.mark.asyncio
async def test_objects_source_serves_a_type_no_spec_is_registered_for(db_session: AsyncSession):
    """Rows come from what a provider syncs, not from what registers a UI spec.

    An ``ObjectTypeSpec`` drives the browse pages and widens free-text search;
    it is not a gate on what a provider may serve. A plugin can sync a type
    without one, so the select offers those rows and membership accepts exactly
    the values it offered — anything else would blank a working form and then
    reject every submission to it.
    """
    rows = await _add_vlans(db_session)
    ctx = RequestContext(user_subject="tester", db=db_session)
    source = InventoryObjectsOptionSource()
    cfg = _objects_config()
    from apps.api.services.inventory.registry import get_object_type

    # Hidden explicitly: an installed plugin may serve "vlan", and the premise
    # here is "nothing declares this type", not "this environment has no plugin".
    with unregistered_object_type("vlan"):
        assert get_object_type("vlan") is None
        assert (await source.fetch(cfg, None, 100, ctx)).total == 3
        assert await source.contains(str(rows["prod_voice"].id), cfg, ctx) is True

        # A spec only adds its search fields: 200 is the voice VLAN's VID and
        # appears in no column, so it matches nothing until a spec declares it.
        assert (await source.fetch(cfg, "200", 100, ctx)).options == []

    with registered_object_type("vlan", search_fields=("vid",)):
        found = await source.fetch(cfg, "200", 100, ctx)
    assert [o.label for o in found.options] == ["voice"]


def test_objects_source_config_validation():
    source = InventoryObjectsOptionSource()
    missing = ["inventory.objects needs a configured object_type"]
    assert source.validate_config(None) == missing
    assert source.validate_config({"object_type": " "}) == missing
    bad_field = ["value_field must be id, external_id, name, or attr.<attribute>"]
    assert source.validate_config({"object_type": "vlan", "value_field": "bogus"}) == bad_field
    assert source.validate_config({"object_type": "vlan", "value_field": "attr."}) == bad_field
    assert source.validate_config({"object_type": "vlan"}) == []
    assert source.validate_config({"object_type": "vlan", "value_field": "attr.vid"}) == []


def test_compiler_registers_objects_source_and_checks_its_config():
    unconfigured = InterfaceGraph(
        nodes=[_section_node(), _field_node("vlan", {"kind": "inventory.objects"})],
        edges=[],
    )
    contract, problems = compile_interface_graph(unconfigured, get_registry())
    assert contract.fields["vlan"].option_source is not None
    assert [p.code for p in problems].count("OPTION_SOURCE_CONFIG") == 1

    configured = InterfaceGraph(
        nodes=[
            _section_node(),
            _field_node(
                "vlan",
                {
                    "kind": "inventory.objects",
                    "config": {"object_type": "vlan", "value_field": "attr.vid"},
                },
            ),
        ],
        edges=[],
    )
    contract, problems = compile_interface_graph(configured, get_registry())
    src = contract.fields["vlan"].option_source
    assert src is not None
    assert src.config == {"object_type": "vlan", "value_field": "attr.vid"}
    assert not [p for p in problems if p.code == "OPTION_SOURCE_CONFIG"]


@pytest.mark.asyncio
async def test_validate_endpoint_warns_on_unregistered_object_type(db_session: AsyncSession):
    flow = await _make_csv_flow(db_session)

    def graph(object_type: str) -> InterfaceGraph:
        return InterfaceGraph(
            nodes=[
                _section_node(),
                _field_node(
                    "vlan", {"kind": "inventory.objects", "config": {"object_type": object_type}}
                ),
            ],
            edges=[],
        )

    unknown = await validate_interface(
        flow_id=flow.id,
        principal=_StubPrincipal(),
        body=InterfaceValidateRequest(graph=graph("review.unknown")),
        db=db_session,
    )
    problems = [p for p in unknown.problems if p.code == "OBJECT_TYPE_UNKNOWN"]
    assert problems and "review.unknown" in problems[0].message
    assert problems[0].node_id == "n_vlan"
    assert unknown.valid is True  # a warning, not an error

    with registered_object_type("vlan", display_name="VLAN"):
        known = await validate_interface(
            flow_id=flow.id,
            principal=_StubPrincipal(),
            body=InterfaceValidateRequest(graph=graph("vlan")),
            db=db_session,
        )
    assert "OBJECT_TYPE_UNKNOWN" not in [p.code for p in known.problems]


@pytest.mark.asyncio
async def test_objects_search_uses_tenant_discovered_fields(db_session):
    from datetime import UTC, datetime

    from apps.api.models import InventoryDiscoveredObjectType
    from apps.api.services.inventory.discovery import spec_to_json
    from hegemony_inventory_sdk import ObjectTypeSpec, ObjectTypeUIHints
    from tests.tenancy_helpers import DEFAULT_ORG_CTX

    rows = await _add_vlans(db_session)
    db_session.add(
        InventoryProviderConfig(id="netbox:prod", provider_type="netbox", name="prod", enabled=True)
    )
    await db_session.commit()
    with unregistered_object_type("vlan"):
        db_session.add(
            InventoryDiscoveredObjectType(
                provider_config_id="netbox:prod",
                object_type="vlan",
                spec=spec_to_json(
                    ObjectTypeSpec(
                        id="vlan",
                        display_name="VLAN",
                        field_schema={"type": "object", "properties": {"vid": {"type": "integer"}}},
                        ui=ObjectTypeUIHints(search_fields=("vid",)),
                    )
                ),
                mapping={},
                discovered_at=datetime.now(UTC),
            )
        )
        await db_session.commit()
        context = RequestContext(
            user_subject="tester", db=db_session, org_id=DEFAULT_ORG_CTX.org_id
        )
        result = await InventoryObjectsOptionSource().fetch(_objects_config(), "200", 100, context)
        assert [option.value for option in result.options] == [str(rows["prod_voice"].id)]
