# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device facts survive local editing, projection, exchange and run snapshots."""

from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import Device, InventoryObject
from apps.api.routers.devices import create_device, duplicate_device, update_device
from apps.api.schemas import Device as DeviceRead, DeviceCreate, DeviceUpdate
from apps.api.schemas_config_exchange import DeviceBundle
from apps.api.services.runs import build_device_data
from apps.api.services.sync.serialization.adapters.device import DeviceAdapter
from tests.tenancy_helpers import DEFAULT_ORG_CTX

FACTS = {
    "vendor": "Cisco",
    "model": "C8300",
    "current_version": "17.12.4",
    "asset_tag": "GON-01",
    "critical": True,
    "priority": 3,
    "owners": ["Faramir"],
    "support": {"hours": 24},
    "retired": None,
}
PRINCIPAL = Principal(sub="admin", username="admin", realm_roles=["admin"], client_roles=["admin"])


@pytest.mark.asyncio
async def test_local_attributes_crud_duplicate_and_exchange(db_session):
    created = await create_device(
        DeviceCreate(name="palantir", mgmt_host="192.0.2.1", attributes=FACTS),
        PRINCIPAL,
        DEFAULT_ORG_CTX,
        db_session,
    )
    assert created.attributes == FACTS
    updated = await update_device(
        created.id, DeviceUpdate(hostname="stone.example"), PRINCIPAL, DEFAULT_ORG_CTX, db_session
    )
    assert updated.attributes == FACTS  # omitted differs from empty
    copied = await duplicate_device(created.id, PRINCIPAL, db_session)
    assert copied.attributes == FACTS
    assert copied.source_object_id is None
    adapter = DeviceAdapter()
    exported = next(
        item for item in await adapter.export_items(db_session) if item.natural_key == "palantir"
    )
    bundle = DeviceBundle.model_validate(exported.payload)
    payload = bundle.model_dump()
    payload["name"] = "imported"
    await adapter.apply_upsert(db_session, "imported", payload)
    await db_session.commit()
    imported = await db_session.scalar(select(Device).where(Device.name == "imported"))
    assert imported.attributes == FACTS
    cleared = await update_device(
        created.id, DeviceUpdate(attributes={}), PRINCIPAL, DEFAULT_ORG_CTX, db_session
    )
    assert cleared.attributes == {}
    await db_session.refresh(imported)
    assert imported.attributes == FACTS


@pytest.mark.asyncio
async def test_provider_attributes_are_linked_read_only_and_copied_to_local(db_session):
    source = InventoryObject(
        provider_id="netbox:gondor",
        object_type="device",
        external_id="41",
        name="source",
        attributes=deepcopy(FACTS),
        relationships=[
            {"rel": "tenant", "target_object_type": "tenant", "target_external_id": "7"}
        ],
    )
    db_session.add(source)
    await db_session.flush()
    device = Device(
        name="projected",
        provider_id=source.provider_id,
        external_id="41",
        mgmt_host="192.0.2.2",
        source_object_id=source.id,
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    data = DeviceRead.from_device(device)
    assert data.attributes == FACTS
    assert data.source_object_id == source.id
    assert data.relationships == source.relationships
    with pytest.raises(HTTPException) as denied:
        await update_device(
            device.id,
            DeviceUpdate(attributes={"asset_tag": "wrong"}),
            PRINCIPAL,
            DEFAULT_ORG_CTX,
            db_session,
        )
    assert denied.value.status_code == 409
    copied = await duplicate_device(device.id, PRINCIPAL, db_session)
    assert copied.attributes == FACTS
    assert copied.provider_id == "local"
    assert copied.source_object_id is None
    source.attributes = {"asset_tag": "GON-02"}
    await db_session.commit()
    await db_session.refresh(device)
    assert DeviceRead.from_device(device).attributes == {"asset_tag": "GON-02"}
    assert copied.attributes == FACTS


def test_run_snapshot_is_nested_and_independent_of_later_edits():
    device = Device(
        id=uuid4(),
        name="palantir",
        mgmt_host="192.0.2.1",
        mgmt_port=22,
        platform="ios-xe",
        hostname="stone.example",
        mgmt_ips=["2001:db8::1"],
        tags={"realm": "gondor"},
        tags_local={"owner": "Faramir"},
        attributes={**deepcopy(FACTS), "mgmt_host": "not-a-connection-override"},
        access_config={"ssh": {"username_ref": "ref"}},
    )
    snapshot = build_device_data(device)
    assert snapshot["hostname"] == "stone.example"
    assert snapshot["mgmt_ips"] == ["2001:db8::1"]
    assert snapshot["mgmt_host"] == "192.0.2.1"
    assert snapshot["attributes"]["mgmt_host"] == "not-a-connection-override"
    assert snapshot["tags"] == {"realm": "gondor", "owner": "Faramir"}
    device.attributes["owners"].append("Aragorn")
    device.mgmt_ips.append("192.0.2.3")
    device.access_config["ssh"]["username_ref"] = "changed"
    assert snapshot["attributes"]["owners"] == ["Faramir"]
    assert snapshot["mgmt_ips"] == ["2001:db8::1"]
    assert snapshot["access_config"]["ssh"]["username_ref"] == "ref"


@pytest.mark.parametrize(
    "attributes", [None, [], {"": "bad"}, {"value": float("nan")}, {"large": "x" * 262144}]
)
def test_invalid_attributes_rejected_by_api_and_exchange(attributes):
    for model in (DeviceCreate, DeviceUpdate, DeviceBundle):
        with pytest.raises(ValidationError):
            model.model_validate(
                {"name": "invalid", "mgmt_host": "192.0.2.1", "attributes": attributes}
            )


@pytest.mark.asyncio
async def test_single_yaml_round_trip_preserves_attributes_and_addresses(db_session):
    import yaml

    from apps.api.schemas_config_exchange import ImportRequest
    from apps.api.services.sync.serialization.layouts.single_yaml import (
        export_single_yaml,
        import_single_yaml,
    )

    document = yaml.safe_dump(
        {
            "schema_version": 2,
            "devices": [
                {
                    "name": "yaml-device",
                    "mgmt_host": "192.0.2.50",
                    "mgmt_ips": ["2001:db8::50"],
                    "attributes": FACTS,
                }
            ],
        }
    )
    imported = await import_single_yaml(ImportRequest(yaml_content=document), db_session)
    assert imported.success, imported
    exported = yaml.safe_load(await export_single_yaml(db_session))
    device = next(row for row in exported["devices"] if row["name"] == "yaml-device")
    assert device["attributes"] == FACTS
    assert device["mgmt_ips"] == ["2001:db8::50"]
    again = await import_single_yaml(
        ImportRequest(yaml_content=yaml.safe_dump(exported)), db_session
    )
    assert again.success, again
    row = await db_session.scalar(select(Device).where(Device.name == "yaml-device"))
    assert row.attributes == FACTS
    assert row.mgmt_ips == ["2001:db8::50"]


def test_a_tombstoned_source_is_absent_to_the_device():
    """A soft-deleted object is gone as far as projection is concerned, so it is gone here.

    The link can outlive the object -- the object was soft-deleted after the device was
    linked, or an earlier backfill linked to a tombstone -- and a device must not read
    facts from a source nobody can list any more. It falls back to its own attributes.
    """
    from datetime import UTC, datetime

    from apps.api.services.inventory.device_data import device_inventory_data

    org_id = uuid4()
    source = InventoryObject(
        id=uuid4(),
        org_id=org_id,
        provider_id="netbox:gondor",
        object_type="device",
        external_id="41",
        name="retired",
        attributes={"from_source": True},
        deleted_at=datetime.now(UTC),
    )
    device = Device(
        org_id=org_id,
        provider_id="netbox:gondor",
        source_object_id=source.id,
        source_object=source,
        attributes={"own": True},
    )
    data = device_inventory_data(device)
    assert data["attributes"] == {"own": True}
    assert data["source_object_id"] is None
    assert data["source_object_type"] is None


@pytest.mark.asyncio
async def test_a_source_deleted_after_linking_is_dropped_by_the_next_projection(db_session):
    """Deletion after a valid link: the read path stops using it at once, the next
    projection pass clears the link, and a live object with the same identity is
    never mistaken for the tombstone."""
    from datetime import UTC, datetime

    from apps.api.services.inventory.projection import project_bound_families
    from hegemony_inventory_sdk import ProjectionBinding

    source = InventoryObject(
        provider_id="netbox:gondor",
        object_type="device",
        external_id="41",
        name="source",
        attributes=deepcopy(FACTS),
        last_seen_at=datetime.now(UTC),
    )
    db_session.add(source)
    await db_session.flush()
    device = Device(
        name="projected",
        provider_id=source.provider_id,
        external_id="41",
        mgmt_host="192.0.2.2",
        attributes={"own": True},
        source_object_id=source.id,
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    assert DeviceRead.from_device(device).attributes == FACTS

    source.deleted_at = datetime.now(UTC)
    await db_session.commit()
    await db_session.refresh(device)
    read = DeviceRead.from_device(device)
    assert read.attributes == {"own": True}
    assert read.source_object_id is None

    await project_bound_families(
        db_session,
        provider_id="netbox:gondor",
        bindings=[ProjectionBinding(target="device", object_type="device", hostname="mgmt")],
        seen_at=datetime.now(UTC),
    )
    await db_session.commit()
    await db_session.refresh(device)
    assert device.source_object_id is None


def test_source_link_never_exposes_another_org_or_provider():
    from apps.api.services.inventory.device_data import device_inventory_data

    source = InventoryObject(
        id=uuid4(),
        org_id=uuid4(),
        provider_id="netbox:other",
        object_type="device",
        external_id="41",
        name="private",
        attributes={"private": True},
    )
    device = Device(
        org_id=uuid4(),
        provider_id="netbox:gondor",
        source_object_id=source.id,
        source_object=source,
        attributes={},
    )
    assert device_inventory_data(device)["attributes"] == {}
    device.org_id = source.org_id
    assert device_inventory_data(device)["attributes"] == {}
    assert device_inventory_data(device)["source_object_id"] is None


@pytest.mark.parametrize("schema", [DeviceCreate, DeviceUpdate, DeviceBundle])
@pytest.mark.parametrize("field", ["vendor", "model", "current_version"])
def test_descriptive_facts_have_no_top_level_aliases(schema, field):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        schema.model_validate({"name": "edge", "mgmt_host": "192.0.2.1", field: "old"})
    assert field not in DeviceRead.model_fields
    assert not hasattr(Device, field)
