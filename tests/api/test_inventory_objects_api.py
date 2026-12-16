# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic inventory object API: object-types manifest + objects list/detail."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from apps.api.models import InventoryObject
from apps.api.routers import inventory as inventory_router
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.registry import PluginRegistry
from hegemony_inventory_sdk import ObjectTypeSpec, ObjectTypeUIHints
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx

_TYPE = "widget"


def _request(query_string: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/inventory/objects/widget",
            "headers": [],
            "query_string": query_string.encode(),
        }
    )


@pytest.fixture
def widget_object_type() -> Iterator[None]:
    previous = registry_mod._OBJECT_TYPES.get(_TYPE)
    PluginRegistry().register_object_type(
        ObjectTypeSpec(
            id=_TYPE,
            display_name="Widget",
            plural="Widgets",
            group="Hardware",
            field_schema={
                "type": "object",
                "properties": {
                    "color": {"type": "string"},
                    "description": {"type": "string"},
                    "rank": {"type": "integer"},
                },
            },
            ui=ObjectTypeUIHints(
                icon="box",
                columns=("name", "color"),
                search_fields=("color", "description"),
            ),
        )
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._OBJECT_TYPES.pop(_TYPE, None)
        else:
            registry_mod._OBJECT_TYPES[_TYPE] = previous


async def _add_widget(
    db: AsyncSession,
    *,
    external_id: str = "w1",
    name: str = "Widget 1",
    color: str = "red",
    description: str | None = None,
    rank: int | None = None,
    sync_status: str = "active",
    provider_id: str = "acme:1",
    org_id: object = None,
) -> InventoryObject:
    attributes: dict[str, object] = {"color": color}
    if description is not None:
        attributes["description"] = description
    if rank is not None:
        attributes["rank"] = rank
    row = InventoryObject(
        object_type=_TYPE,
        provider_id=provider_id,
        external_id=external_id,
        name=name,
        attributes=attributes,
        sync_status=sync_status,
    )
    if org_id is not None:
        row.org_id = org_id
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _discovered(
    db: AsyncSession, object_type: str, spec: ObjectTypeSpec, *, provider: str = "netbox:primary"
) -> None:
    """Store one object type as a provider instance described it."""
    from apps.api.models import InventoryDiscoveredObjectType, InventoryProviderConfig
    from apps.api.services.inventory.discovery import spec_to_json

    if (await db.get(InventoryProviderConfig, provider)) is None:
        db.add(
            InventoryProviderConfig(
                id=provider,
                provider_type=provider.split(":", 1)[0],
                name=provider.split(":", 1)[1],
                enabled=True,
                config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
                config_version=1,
            )
        )
        await db.flush()
    db.add(
        InventoryDiscoveredObjectType(
            provider_config_id=provider,
            object_type=object_type,
            spec=spec_to_json(spec),
            mapping={},
            source_version="4.3.0",
            discovered_at=datetime.now(UTC),
        )
    )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_object_types_manifest_includes_registered_type(db_session: AsyncSession) -> None:
    resp = await inventory_router.get_object_types(org=DEFAULT_ORG_CTX, db=db_session)
    manifest = {m.id: m for m in resp.items}
    assert _TYPE in manifest
    assert manifest[_TYPE].display_name == "Widget"
    assert manifest[_TYPE].ui.columns == ["name", "color"]
    assert manifest[_TYPE].ui.search_fields == ["color", "description"]
    assert "color" in manifest[_TYPE].field_schema["properties"]
    # A plugin that registers fifty types names the family each belongs to, and the
    # provider form groups the picker by it.
    assert manifest[_TYPE].group == "Hardware"


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_excludes_stale_by_default(db_session: AsyncSession) -> None:
    await _add_widget(db_session, external_id="w1", name="Widget 1")
    await _add_widget(db_session, external_id="w2", name="Widget 2", sync_status="stale")

    resp = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    assert [o.name for o in resp.items] == ["Widget 1"]
    assert resp.total == 1
    assert resp.page == 1
    assert resp.per_page == 50
    assert resp.total_pages == 1

    resp_all = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, include_stale=True
    )
    assert {o.name for o in resp_all.items} == {"Widget 1", "Widget 2"}
    assert resp_all.total == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_paginates_with_total_pages(
    db_session: AsyncSession,
) -> None:
    await _add_widget(db_session, external_id="w1", name="Alpha")
    await _add_widget(db_session, external_id="w2", name="Beta")
    await _add_widget(db_session, external_id="w3", name="Gamma")

    resp = await inventory_router.list_inventory_objects(
        _request(),
        _TYPE,
        DEFAULT_ORG_CTX,
        db_session,
        page=2,
        per_page=2,
    )

    assert [o.name for o in resp.items] == ["Gamma"]
    assert resp.total == 3
    assert resp.page == 2
    assert resp.per_page == 2
    assert resp.total_pages == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_sorts_by_top_level_and_attribute_fields(
    db_session: AsyncSession,
) -> None:
    await _add_widget(db_session, external_id="w3", name="Gamma", color="red", rank=30)
    await _add_widget(db_session, external_id="w1", name="Alpha", color="blue", rank=10)
    await _add_widget(db_session, external_id="w2", name="Beta", color="green", rank=20)

    by_external = await inventory_router.list_inventory_objects(
        _request(),
        _TYPE,
        DEFAULT_ORG_CTX,
        db_session,
        sort_by="external_id",
        sort_dir="desc",
    )
    assert [o.external_id for o in by_external.items] == ["w3", "w2", "w1"]

    by_color = await inventory_router.list_inventory_objects(
        _request(),
        _TYPE,
        DEFAULT_ORG_CTX,
        db_session,
        sort_by="color",
        sort_dir="asc",
    )
    assert [o.attributes["color"] for o in by_color.items] == ["blue", "green", "red"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_unknown_sort_falls_back_to_name(
    db_session: AsyncSession,
) -> None:
    await _add_widget(db_session, external_id="w1", name="Alpha")
    await _add_widget(db_session, external_id="w2", name="Beta")
    await _add_widget(db_session, external_id="w3", name="Gamma")

    resp = await inventory_router.list_inventory_objects(
        _request(),
        _TYPE,
        DEFAULT_ORG_CTX,
        db_session,
        sort_by="not_in_manifest",
        sort_dir="desc",
    )

    assert [o.name for o in resp.items] == ["Gamma", "Beta", "Alpha"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_searches_top_level_and_manifest_fields(
    db_session: AsyncSession,
) -> None:
    await _add_widget(
        db_session,
        external_id="alpha-ext",
        name="Alpha",
        color="Red",
        description="Aggregation",
    )
    await _add_widget(
        db_session,
        external_id="beta-ext",
        name="Beta",
        color="Blue",
        description="Core uplink",
    )

    by_attribute = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, q="core"
    )
    assert [o.name for o in by_attribute.items] == ["Beta"]
    assert by_attribute.total == 1

    by_external_id = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, q="ALPHA-EXT"
    )
    assert [o.name for o in by_external_id.items] == ["Alpha"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_filters_by_manifest_column(
    db_session: AsyncSession,
) -> None:
    await _add_widget(db_session, external_id="w1", name="Alpha", color="Red")
    await _add_widget(db_session, external_id="w2", name="Beta", color="Blue")

    by_color = await inventory_router.list_inventory_objects(
        _request("filter_color=blue"), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    assert [o.name for o in by_color.items] == ["Beta"]
    assert by_color.total == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_filters_by_provider_id(db_session: AsyncSession) -> None:
    # The same external id from two providers is two rows; one type page lists both.
    await _add_widget(db_session, external_id="w1", name="Alpha", provider_id="acme:prod")
    await _add_widget(db_session, external_id="w1", name="Alpha", provider_id="acme:lab")
    await _add_widget(db_session, external_id="w2", name="Beta", provider_id="acme:lab")

    everything = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    assert everything.total == 3

    lab = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, provider_id=["acme:lab"]
    )
    assert [(o.provider_id, o.name) for o in lab.items] == [
        ("acme:lab", "Alpha"),
        ("acme:lab", "Beta"),
    ]
    assert lab.total == 2

    # Repeatable, exact, and tolerant of padding and empty values.
    both = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, provider_id=["acme:prod", " acme:lab ", ""]
    )
    assert both.total == 3
    nothing = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, provider_id=["acme"]
    )
    assert nothing.total == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_provider_id_is_a_list_column(
    db_session: AsyncSession,
) -> None:
    await _add_widget(db_session, external_id="w1", name="Alpha", provider_id="acme:prod")
    await _add_widget(db_session, external_id="w2", name="Beta", provider_id="acme:lab")

    by_provider = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session, sort_by="provider_id", sort_dir="desc"
    )
    assert [o.provider_id for o in by_provider.items] == ["acme:prod", "acme:lab"]

    contains = await inventory_router.list_inventory_objects(
        _request("filter_provider_id=prod"), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    assert [o.name for o in contains.items] == ["Alpha"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_get_inventory_object_by_id(db_session: AsyncSession) -> None:
    row = await _add_widget(db_session)
    obj = await inventory_router.get_inventory_object(_TYPE, row.id, db_session)
    assert obj.external_id == "w1"
    assert obj.attributes["color"] == "red"


@pytest.mark.asyncio
async def test_list_inventory_objects_unknown_type_is_404(db_session: AsyncSession) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.list_inventory_objects(
            _request(), "does-not-exist", DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_object_type_counts_report_what_the_estate_holds(db_session: AsyncSession) -> None:
    """Counts drive navigation, so they follow the same rules as the lists.

    A plugin registers every type it can serve; a provider reads the few its config
    names. Building a menu from the registry alone offers mostly empty pages, so a
    caller needs to know which types have rows -- and "has rows" has to mean the same
    thing the list page means, or the menu links to an empty table.
    """
    await _add_widget(db_session, external_id="w1")
    await _add_widget(db_session, external_id="w2", provider_id="acme:2")
    await _add_widget(db_session, external_id="w3", sync_status="stale")
    gadget = InventoryObject(
        object_type="gadget",
        provider_id="acme:1",
        external_id="g1",
        name="Gadget 1",
        attributes={},
        sync_status="active",
    )
    db_session.add(gadget)
    await db_session.commit()

    active = await inventory_router.get_object_type_counts(DEFAULT_ORG_CTX, db=db_session)
    # Every provider's rows count together, the way the list page shows them together.
    assert active.counts == {"widget": 2, "gadget": 1}

    with_stale = await inventory_router.get_object_type_counts(
        DEFAULT_ORG_CTX, db=db_session, include_stale=True
    )
    assert with_stale.counts == {"widget": 3, "gadget": 1}

    # A type nothing synced is absent rather than zero, and a soft-deleted row is gone.
    assert "sprocket" not in active.counts
    gadget.deleted_at = datetime.now(UTC)
    await db_session.commit()
    after_delete = await inventory_router.get_object_type_counts(DEFAULT_ORG_CTX, db=db_session)
    assert after_delete.counts == {"widget": 2}


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_object_types_manifest_serves_what_an_instance_discovered(
    db_session: AsyncSession,
) -> None:
    """A family only one instance serves still reaches the pages that render it.

    Without this a discovered family syncs into rows no page can list: the browse and
    detail pages are driven entirely by this manifest, and a type absent from it has no
    columns, no search fields and no name.
    """
    from hegemony_inventory_sdk import ObjectTypeSpec, ObjectTypeUIHints

    await _discovered(
        db_session,
        "netbox_dns.records",
        ObjectTypeSpec(
            id="netbox_dns.records",
            display_name="DNS Record",
            group="Netbox Dns",
            field_schema={"type": "object", "properties": {"zone": {"type": "string"}}},
            ui=ObjectTypeUIHints(columns=("name", "zone")),
        ),
    )

    manifest = {
        m.id: m
        for m in (await inventory_router.get_object_types(org=DEFAULT_ORG_CTX, db=db_session)).items
    }
    assert manifest["netbox_dns.records"].display_name == "DNS Record"
    assert manifest["netbox_dns.records"].ui.columns == ["name", "zone"]
    # And the registered type is still there: this is a union, not a replacement.
    assert _TYPE in manifest


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_discovered_only_type_can_be_listed(db_session: AsyncSession) -> None:
    object_type = "netbox_dns.records"
    await _discovered(
        db_session,
        object_type,
        ObjectTypeSpec(
            id=object_type,
            display_name="DNS Record",
            field_schema={"type": "object", "properties": {"zone": {"type": "string"}}},
            ui=ObjectTypeUIHints(columns=("name", "zone")),
        ),
    )
    db_session.add(
        InventoryObject(
            object_type=object_type,
            provider_id="netbox:primary",
            external_id="record-1",
            name="www.example.com",
            attributes={"zone": "example.com"},
            sync_status="active",
        )
    )
    await db_session.commit()

    response = await inventory_router.list_inventory_objects(
        _request(), object_type, DEFAULT_ORG_CTX, db_session
    )

    assert [item.external_id for item in response.items] == ["record-1"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_a_discovered_schema_is_merged_into_the_registered_one(
    db_session: AsyncSession,
) -> None:
    """Two instances of one provider type can serve different fields, and both show.

    A 4.1 NetBox serves a prefix's ``site`` where a 4.3 serves its ``scope``. Declaring
    only one leaves a browse page with a dead column for whichever half of the estate is
    on the other release, so the manifest declares the union and each instance's own
    mapping fills only what it serves. Presentation stays with the plugin, which is the
    side that has an opinion worth keeping.
    """
    from hegemony_inventory_sdk import (
        ObjectTypeRelationshipSpec,
        ObjectTypeSpec,
        ObjectTypeUIHints,
    )

    await _discovered(
        db_session,
        _TYPE,
        ObjectTypeSpec(
            id=_TYPE,
            display_name="Widget, as this instance has it",
            field_schema={"type": "object", "properties": {"voltage": {"type": "number"}}},
            relationships=(
                ObjectTypeRelationshipSpec(
                    rel="owner", target_object_type="contact", label="Owner"
                ),
            ),
            ui=ObjectTypeUIHints(columns=("voltage",)),
        ),
    )

    manifest = {
        m.id: m
        for m in (await inventory_router.get_object_types(org=DEFAULT_ORG_CTX, db=db_session)).items
    }
    properties = manifest[_TYPE].field_schema["properties"]
    assert "color" in properties, "the registered schema is still declared"
    assert "voltage" in properties, "and so is what only this instance serves"
    assert manifest[_TYPE].display_name == "Widget"
    assert manifest[_TYPE].ui.columns == ["name", "color"]
    assert [
        (relationship.rel, relationship.target_object_type, relationship.label)
        for relationship in manifest[_TYPE].relationships
    ] == [("owner", "contact", "Owner")]

    widget = await _add_widget(db_session, external_id="w-voltage")
    widget.attributes = {**widget.attributes, "voltage": 230}
    await db_session.commit()

    response = await inventory_router.list_inventory_objects(
        _request("filter_voltage=230"), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    assert [item.external_id for item in response.items] == ["w-voltage"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_resolve_inventory_object_by_provider_identity(db_session: AsyncSession) -> None:
    row = await _add_widget(db_session, external_id="w1", provider_id="acme:1")

    resolved = await inventory_router.resolve_inventory_object(
        _TYPE, "acme:1", "w1", DEFAULT_ORG_CTX, db_session
    )

    assert resolved.id == row.id
    assert resolved.external_id == "w1"


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_resolve_inventory_object_is_scoped_to_the_callers_org(
    db_session: AsyncSession, second_org
) -> None:
    """A provider id is guessable and an external id is the source's own.

    A source numbers its records the same way for every tenant, and a non-default org's
    provider id is derived from a name plus the org id, so the same external id under
    a knowable provider id exists in two tenants at once. The route filters on the
    caller's org explicitly rather than trusting the session guard alone: a foreign
    provider id resolves nothing, and each org resolves its own row.
    """
    their_provider = f"acme:1:{second_org.id}"
    mine = await _add_widget(db_session, external_id="w1", name="Mine", provider_id="acme:1")
    theirs = await _add_widget(
        db_session,
        external_id="w1",
        name="Theirs",
        provider_id=their_provider,
        org_id=second_org.id,
    )

    resolved = await inventory_router.resolve_inventory_object(
        _TYPE, "acme:1", "w1", DEFAULT_ORG_CTX, db_session
    )
    assert (resolved.id, resolved.name) == (mine.id, "Mine")

    other = await inventory_router.resolve_inventory_object(
        _TYPE, their_provider, "w1", org_ctx(second_org), db_session
    )
    assert (other.id, other.name) == (theirs.id, "Theirs")

    # A foreign provider id resolves nothing: existence in another tenant is not disclosed.
    for provider_id, org in ((their_provider, DEFAULT_ORG_CTX), ("acme:1", org_ctx(second_org))):
        with pytest.raises(HTTPException) as denied:
            await inventory_router.resolve_inventory_object(
                _TYPE, provider_id, "w1", org, db_session
            )
        assert denied.value.status_code == 404


@pytest.mark.asyncio
async def test_object_type_counts_can_be_scoped_to_one_provider(db_session: AsyncSession) -> None:
    """A provider's page shows what that provider synced, not a shared type's total."""
    await _add_widget(db_session, external_id="w1")
    await _add_widget(db_session, external_id="w2", provider_id="acme:2")
    await _add_widget(db_session, external_id="w3", provider_id="acme:2")

    one = await inventory_router.get_object_type_counts(
        DEFAULT_ORG_CTX, db=db_session, provider_id="acme:1"
    )
    two = await inventory_router.get_object_type_counts(
        DEFAULT_ORG_CTX, db=db_session, provider_id="acme:2"
    )
    unknown = await inventory_router.get_object_type_counts(
        DEFAULT_ORG_CTX, db=db_session, provider_id="nope"
    )
    everyone = await inventory_router.get_object_type_counts(DEFAULT_ORG_CTX, db=db_session)

    assert one.counts == {"widget": 1}
    assert two.counts == {"widget": 2}
    assert unknown.counts == {}
    assert everyone.counts == {"widget": 3}


@pytest.mark.asyncio
async def test_object_type_counts_are_scoped_to_the_callers_org(
    db_session: AsyncSession, second_org
) -> None:
    """The counts pick the types a browse page offers, so they count what it lists."""
    await _add_widget(db_session, external_id="w1", name="Mine")
    await _add_widget(db_session, external_id="w2", name="Theirs", org_id=second_org.id)
    await _add_widget(db_session, external_id="w3", name="Theirs too", org_id=second_org.id)

    mine = await inventory_router.get_object_type_counts(DEFAULT_ORG_CTX, db=db_session)
    theirs = await inventory_router.get_object_type_counts(org_ctx(second_org), db=db_session)

    assert mine.counts == {"widget": 1}
    assert theirs.counts == {"widget": 2}


@pytest.mark.asyncio
@pytest.mark.usefixtures("widget_object_type")
async def test_list_inventory_objects_is_scoped_to_the_callers_org(
    db_session: AsyncSession, second_org
) -> None:
    await _add_widget(db_session, external_id="w1", name="Mine")
    await _add_widget(db_session, external_id="w2", name="Theirs", org_id=second_org.id)

    mine = await inventory_router.list_inventory_objects(
        _request(), _TYPE, DEFAULT_ORG_CTX, db_session
    )
    theirs = await inventory_router.list_inventory_objects(
        _request(), _TYPE, org_ctx(second_org), db_session
    )

    assert [o.name for o in mine.items] == ["Mine"]
    assert [o.name for o in theirs.items] == ["Theirs"]


@pytest.mark.asyncio
async def test_discovered_object_types_are_read_for_the_callers_org_only(
    db_session: AsyncSession, second_org
) -> None:
    """What one tenant's instance serves never shapes another tenant's manifest."""
    from apps.api.models import InventoryDiscoveredObjectType, InventoryProviderConfig
    from apps.api.services.inventory.discovery import (
        available_object_type,
        available_object_types,
        spec_to_json,
    )

    object_type = "netbox_dns.records"
    for org_id, provider, column in (
        (None, "netbox:mine", "mine_only"),
        (second_org.id, "netbox:theirs", "theirs_only"),
    ):
        config = InventoryProviderConfig(
            id=provider, provider_type="netbox", name=provider, enabled=True, config={}
        )
        discovered = InventoryDiscoveredObjectType(
            provider_config_id=provider,
            object_type=object_type,
            spec=spec_to_json(
                ObjectTypeSpec(
                    id=object_type,
                    display_name="DNS Record",
                    field_schema={"type": "object", "properties": {column: {"type": "string"}}},
                    ui=ObjectTypeUIHints(columns=("name", column)),
                )
            ),
            mapping={"object_type": object_type, "identity": "id", "name_field": "name"},
            discovered_at=datetime.now(UTC),
        )
        if org_id is not None:
            config.org_id = org_id
            discovered.org_id = org_id
        db_session.add(config)
        await db_session.flush()
        db_session.add(discovered)
    await db_session.commit()

    mine = {spec.id: spec for spec in await available_object_types(db_session, org=DEFAULT_ORG_CTX)}
    theirs = {
        spec.id: spec for spec in await available_object_types(db_session, org=org_ctx(second_org))
    }
    assert set(mine[object_type].field_schema["properties"]) == {"mine_only"}
    assert set(theirs[object_type].field_schema["properties"]) == {"theirs_only"}

    one = await available_object_type(db_session, org=DEFAULT_ORG_CTX, object_type=object_type)
    assert one is not None
    assert set(one.field_schema["properties"]) == {"mine_only"}

    # And the manifest route, which is what the browse pages actually read.
    manifest = {
        m.id: m
        for m in (
            await inventory_router.get_object_types(org=org_ctx(second_org), db=db_session)
        ).items
    }
    assert manifest[object_type].ui.columns == ["name", "theirs_only"]
