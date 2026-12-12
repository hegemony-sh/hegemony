# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Devices and sites written from the objects a provider already stored.

The defect this replaces is worth keeping in view: a NetBox device used to arrive with
its site nested inside it, keyed by slug, while ``list_sites`` emitted the same site
keyed by its numeric id. Both were materialised, so one NetBox site became two platform
rows -- and devices attached to the one with no parent link, which silently disconnected
the site tree from the devices hanging off it. Two reads, two keys, nobody's job to keep
them agreeing. These tests are about there being one read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    InventoryObject,
    InventoryProviderConfig,
    InventorySyncWatermark,
    Site,
)
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.discovery import discover_provider_object_types
from apps.api.services.inventory.projection import (
    FAILED_EXTERNAL_ID_SAMPLE,
    plan_bound_families,
    project_bound_families,
)
from apps.api.services.inventory.registry import PluginRegistry
from apps.api.services.inventory.sync import _mark_missing_stale, run_provider_sync
from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    DiscoveryResult,
    MaintenanceState,
    ObjectDescriptor,
    ObjectFieldMapping,
    ObjectRelationship,
    ObjectTypeSpec,
    ObjectTypeUIHints,
    ProjectionBinding,
    SiteRef,
)
from tests.inventory_fakes import TokenReferenceProviderConfig

PROVIDER = "netbox:primary"


async def _object(
    db: AsyncSession,
    object_type: str,
    external_id: str,
    name: str,
    *,
    descriptive: dict | None = None,
    attributes: dict | None = None,
    edges: list[dict] | None = None,
    sync_status: str = "active",
) -> None:
    db.add(
        InventoryObject(
            object_type=object_type,
            provider_id=PROVIDER,
            external_id=external_id,
            name=name,
            descriptive=descriptive or {},
            attributes=attributes or {},
            relationships=edges or [],
            sync_status=sync_status,
            last_seen_at=datetime.now(UTC),
        )
    )
    await db.commit()


def _edge(rel: str, object_type: str, external_id: str) -> dict:
    return {"rel": rel, "target_object_type": object_type, "target_external_id": external_id}


_DEVICE_BINDING = ProjectionBinding(
    target="device",
    object_type="device",
    name="name",
    hostname="primary_ip4.address",
    device_hostname="name",
    platform="platform",
    site_edge="site",
    maintenance_state="status",
    maintenance_state_map={"offline": "disabled", "staged": "maintenance"},
    secret_refs={"ssh.username_ref": "custom_fields.hegemony_ssh_user"},
    tags={"role": "role"},
    # The provider says what its address means; the platform no longer assumes. Drop
    # this and the CIDR suffix reaches mgmt_host, which is the point of the declaration.
    transforms={"hostname": ["host"]},
)
_SITE_BINDING = ProjectionBinding(
    target="site",
    object_type="site",
    name="name",
    parent_edge="region",
    location="physical_address",
    tags={"region": "region_slug", "group": "group_slug"},
    descriptive={"slug": "slug", "description": "description"},
)
_REGION_BINDING = ProjectionBinding(
    target="site",
    object_type="region",
    name="name",
    parent_edge="parent",
    external_id_prefix="region:",
)


def _bound_spec(object_type: str) -> ObjectTypeSpec:
    """The least a spec can be and still round-trip; this test is about the read."""
    return ObjectTypeSpec(
        id=object_type,
        display_name=object_type.title(),
        plural=f"{object_type.title()}s",
        description=f"A {object_type} this instance serves as an object family.",
        group="Dcim",
        field_schema={"type": "object", "properties": {"name": {"type": "string"}}},
        identity_keys=("id",),
        ui=ObjectTypeUIHints(columns=("name",), search_fields=("name",)),
    )


@pytest.mark.asyncio
async def test_a_device_is_written_from_the_object_that_was_stored(
    db_session: AsyncSession,
) -> None:
    """One read. The device row is a view of the object, not a second fetch of it."""
    await _object(
        db_session,
        "device",
        "41",
        "ams01-core-01",
        attributes={
            "name": "ams01-core-01",
            "primary_ip4": {"address": "10.0.0.1/24"},
            "device_type": {"manufacturer": "Juniper", "model": "MX204"},
            "platform": "junos",
            "status": "staged",
            "role": "core",
            "custom_fields": {"hegemony_ssh_user": "{{ secret('vault://netbox/ssh-user') }}"},
        },
        edges=[_edge("site", "site", "7")],
    )
    await _object(db_session, "site", "7", "ams01", attributes={"name": "Amsterdam 01"})

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING, _SITE_BINDING],
        seen_at=datetime.now(UTC),
    )

    assert (outcome.devices, outcome.sites) == (1, 1)
    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.source_object_id is not None
    assert device.source_object is not None
    assert device.source_object.external_id == "41"
    assert device.source_object.attributes["custom_fields"]["hegemony_ssh_user"]
    assert device.name == "ams01-core-01"
    assert device.hostname == "ams01-core-01"
    # NetBox states an interface address with its prefix length; what connects is the
    # address. The provider's own device path always dropped it, and projection does too.
    assert device.mgmt_host == "10.0.0.1"
    assert device.attributes["device_type"]["manufacturer"] == "Juniper"
    assert device.attributes["device_type"]["model"] == "MX204"
    assert device.platform == "junos"
    assert device.tags["role"] == "core"
    assert device.access_config["ssh"]["username_ref"] == "{{ secret('vault://netbox/ssh-user') }}"
    # NetBox says staged, which is "not yet in service" rather than "gone".
    assert device.maintenance_state == MaintenanceState.MAINTENANCE.value

    site = (await db_session.execute(select(Site))).scalars().one()
    assert site.name == "Amsterdam 01"
    assert device.site_id == site.id


@pytest.mark.asyncio
async def test_site_projection_preserves_provider_metadata_and_hierarchy_tags(
    db_session: AsyncSession,
) -> None:
    await _object(
        db_session,
        "site",
        "ams01",
        "Amsterdam 01",
        attributes={
            "name": "Amsterdam 01",
            "physical_address": "Damrak 1",
            "region_slug": "emea",
            "group_slug": "branches",
            "slug": "ams01",
            "description": "Primary Amsterdam site",
        },
        descriptive={"provider_url": "https://netbox.example/dcim/sites/1/"},
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_SITE_BINDING],
        seen_at=datetime.now(UTC),
    )

    site = (await db_session.execute(select(Site))).scalars().one()
    assert site.location == "Damrak 1"
    assert site.tags == {"region": "emea", "group": "branches"}
    assert site.description == "Primary Amsterdam site"
    assert site.descriptive["slug"] == "ams01"
    assert site.descriptive["provider_url"] == "https://netbox.example/dcim/sites/1/"


@pytest.mark.asyncio
async def test_delta_projection_preserves_unchanged_linked_site_metadata(
    db_session: AsyncSession,
) -> None:
    await _object(
        db_session,
        "site",
        "7",
        "ams01",
        attributes={"name": "Amsterdam 01", "physical_address": "Damrak 1"},
    )
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1"}},
        edges=[_edge("site", "site", "7")],
    )
    bindings = [_DEVICE_BINDING, _SITE_BINDING]
    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=bindings,
        seen_at=datetime.now(UTC),
    )
    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=bindings,
        seen_at=datetime.now(UTC),
        object_external_ids={"device": {"41"}, "site": set()},
    )
    site = (await db_session.execute(select(Site))).scalars().one()
    assert (site.name, site.location) == ("Amsterdam 01", "Damrak 1")


@pytest.mark.asyncio
async def test_one_source_site_becomes_exactly_one_platform_site(
    db_session: AsyncSession,
) -> None:
    """The defect that started this, made impossible rather than fixed.

    A device reaches its site through an edge that cites the same external id the site
    object is stored under, so there is only one key and only one row. There is no second
    listing to key it a second way.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1"}},
        edges=[_edge("site", "site", "7")],
    )
    await _object(
        db_session,
        "device",
        "42",
        "core-02",
        attributes={"primary_ip4": {"address": "10.0.0.2"}},
        edges=[_edge("site", "site", "7")],
    )
    await _object(db_session, "site", "7", "ams01", attributes={"name": "Amsterdam 01"})

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING, _SITE_BINDING],
        seen_at=datetime.now(UTC),
    )

    sites = (await db_session.execute(select(Site))).scalars().all()
    assert len(sites) == 1, "one NetBox site, one platform site"
    devices = (await db_session.execute(select(Device))).scalars().all()
    assert {device.site_id for device in devices} == {sites[0].id}


@pytest.mark.asyncio
async def test_the_site_tree_is_built_from_real_objects_and_real_edges(
    db_session: AsyncSession,
) -> None:
    """A region is a stored object with a row and an edge, not an invented site.

    The provider used to synthesise a site per region so the platform's single-parent
    site tree had something to hang from. Those rows described nothing: they had no
    source object, could not be listed, and collided with a real site of the same slug.
    Now the node *is* the projection of a region, and the prefix is what keeps a region
    and a site of the same name apart on ``(provider_id, external_id)``.
    """
    await _object(db_session, "region", "1", "emea", attributes={"name": "EMEA"})
    await _object(
        db_session,
        "region",
        "2",
        "benelux",
        attributes={"name": "Benelux"},
        edges=[_edge("parent", "region", "1")],
    )
    await _object(
        db_session,
        "site",
        "2",
        "ams01",
        attributes={"name": "Amsterdam 01"},
        edges=[_edge("region", "region", "2")],
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_SITE_BINDING, _REGION_BINDING],
        seen_at=datetime.now(UTC),
    )

    by_external = {
        site.external_id: site for site in (await db_session.execute(select(Site))).scalars().all()
    }
    # A region and a site both numbered 2; without the prefix they would be one row that
    # is its own parent.
    assert set(by_external) == {"region:1", "region:2", "2"}
    assert by_external["region:2"].parent_id == by_external["region:1"].id
    assert by_external["2"].parent_id == by_external["region:2"].id
    assert by_external["region:1"].parent_id is None


@pytest.mark.asyncio
async def test_a_projected_site_links_to_the_object_it_came_from(
    db_session: AsyncSession,
) -> None:
    """A site keeps its source object, as a device does, under its binding's prefix.

    The site page's "referenced by" list reads the edges that point at that object, so
    the link must name the region for ``region:2`` and the site for ``2``, never the
    other way round, and must be dropped once the object is soft-deleted.
    """
    await _object(db_session, "region", "2", "benelux", attributes={"name": "Benelux"})
    await _object(
        db_session,
        "site",
        "2",
        "ams01",
        attributes={"name": "Amsterdam 01"},
        edges=[_edge("region", "region", "2")],
    )
    bindings = [_SITE_BINDING, _REGION_BINDING]

    await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=bindings, seen_at=datetime.now(UTC)
    )

    objects = {
        (row.object_type, row.external_id): row
        for row in (await db_session.execute(select(InventoryObject))).scalars().all()
    }
    sites = {
        site.external_id: site for site in (await db_session.execute(select(Site))).scalars().all()
    }
    assert sites["region:2"].source_object_id == objects[("region", "2")].id
    assert sites["2"].source_object_id == objects[("site", "2")].id

    objects[("site", "2")].deleted_at = datetime.now(UTC)
    await db_session.commit()
    await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=bindings, seen_at=datetime.now(UTC)
    )
    await db_session.refresh(sites["2"])
    await db_session.refresh(sites["region:2"])
    assert sites["2"].source_object_id is None
    assert sites["region:2"].source_object_id == objects[("region", "2")].id


@pytest.mark.asyncio
async def test_a_site_prefix_is_matched_literally_when_linking_its_source(
    db_session: AsyncSession,
) -> None:
    """The prefix is cut from the site's key with LIKE, where ``_`` means any character.

    Read as a pattern, ``zone_`` would also match a site keyed ``zoneX2`` and link it to
    zone ``2``. Only the site keyed ``zone_2`` comes from that object.
    """
    zone_binding = ProjectionBinding(
        target="site", object_type="zone", name="name", external_id_prefix="zone_"
    )
    await _object(db_session, "zone", "2", "z2", attributes={"name": "Zone 2"})
    db_session.add(Site(name="other", provider_id=PROVIDER, external_id="zoneX2"))
    await db_session.commit()

    await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[zone_binding], seen_at=datetime.now(UTC)
    )

    zone = (await db_session.execute(select(InventoryObject))).scalars().one()
    sites = {
        site.external_id: site for site in (await db_session.execute(select(Site))).scalars().all()
    }
    assert sites["zone_2"].source_object_id == zone.id
    assert sites["zoneX2"].source_object_id is None


@pytest.mark.asyncio
async def test_provider_defaults_start_the_access_config_and_the_device_wins(
    db_session: AsyncSession,
) -> None:
    """Two sources for one structure, with the more specific one on top.

    A provider-level default is a setting the whole estate shares -- a transport port, a
    bastion -- and there is nothing in any one record to read it from, so it travels as
    a literal on the binding rather than as a path. A secret reference is a property of
    the device, so where both name the same key the device's value is the one that
    survives. Each default is copied per device, or the first device to be projected
    would edit the defaults every later one starts from.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={
            "primary_ip4": {"address": "10.0.0.1"},
            "custom_fields": {"hegemony_ssh_user": "{{ secret('vault://netbox/per-device') }}"},
        },
    )
    await _object(
        db_session,
        "device",
        "42",
        "core-02",
        attributes={"primary_ip4": {"address": "10.0.0.2"}},
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[
            replace(
                _DEVICE_BINDING,
                default_access_config={
                    "ssh": {"username_ref": "{{ secret('vault://shared') }}"},
                    "jump_host": {
                        "host": "bastion.example",
                        "port": 2222,
                        "username_ref": "{{ secret('vault://bastion/user') }}",
                        "private_key_ref": "{{ secret('vault://bastion/key') }}",
                    },
                },
            )
        ],
        seen_at=datetime.now(UTC),
    )

    by_external = {
        device.external_id: device
        for device in (await db_session.execute(select(Device))).scalars().all()
    }
    # The device that carries its own reference overrides the shared one...
    assert by_external["41"].access_config["ssh"]["username_ref"] == (
        "{{ secret('vault://netbox/per-device') }}"
    )
    # ...and keeps the default it says nothing about.
    assert by_external["41"].access_config["jump_host"]["port"] == 2222
    # The device that carries nothing gets the defaults untouched -- proving the first
    # device's write did not leak into them.
    assert by_external["42"].access_config["ssh"] == {
        "username_ref": "{{ secret('vault://shared') }}",
    }
    assert by_external["42"].access_config["jump_host"]["host"] == "bastion.example"


@pytest.mark.asyncio
async def test_a_boolean_access_flag_is_taken_only_as_a_boolean(
    db_session: AsyncSession,
) -> None:
    """The legacy SSH opt-in comes from the record's own boolean, and from nothing else.

    A record that says true is opted in, one that says false or nothing is not, and one
    that carries text is that record's failure: reading "false" as a flag would allow
    weak SSH for a device nobody opted in.
    """
    for external_id, custom_fields in (
        ("41", {"hegemony_ssh_allow_legacy_ssh": True}),
        ("42", {"hegemony_ssh_allow_legacy_ssh": False}),
        ("43", {"hegemony_ssh_allow_legacy_ssh": None}),
        ("44", {}),
        ("45", {"hegemony_ssh_allow_legacy_ssh": "true"}),
    ):
        await _object(
            db_session,
            "device",
            external_id,
            f"core-{external_id}",
            attributes={
                "primary_ip4": {"address": f"10.0.0.{external_id}"},
                "custom_fields": custom_fields,
            },
        )

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[
            replace(
                _DEVICE_BINDING,
                access_flags={
                    "ssh.allow_legacy_ssh": "custom_fields.hegemony_ssh_allow_legacy_ssh"
                },
            )
        ],
        seen_at=datetime.now(UTC),
    )

    assert outcome.failed["device"].external_ids == ["45"]
    flags = {
        device.external_id: (device.access_config or {}).get("ssh", {}).get("allow_legacy_ssh")
        for device in (await db_session.execute(select(Device))).scalars().all()
    }
    assert flags == {"41": True, "42": False, "43": None, "44": None}


@pytest.mark.asyncio
async def test_a_stored_binding_keeps_its_access_flags(db_session: AsyncSession) -> None:
    """A flag path dropped on the round trip would silently stop opting devices in."""
    from apps.api.services.inventory.discovery import binding_from_json, binding_to_json

    binding = replace(_DEVICE_BINDING, access_flags={"ssh.allow_legacy_ssh": "custom_fields.x"})

    assert binding_from_json(binding_to_json(binding)) == binding


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; compare them as the aware ones they were."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_raw_credential_value_fails_that_row_and_no_other(
    db_session: AsyncSession,
) -> None:
    """One record with a plaintext credential is that record's failure, not the sync's.

    The object rows are committed before projection runs, so an exception here used to
    lose every device and site this provider stored, the stale pass and the checkpoint
    -- over one field in one NetBox record. The row is counted and named by external id,
    never by the value that failed, and the rest project as if it were not there.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={
            "primary_ip4": {"address": "10.0.0.1"},
            "custom_fields": {"hegemony_ssh_user": "plaintext-user"},
        },
    )
    await _object(
        db_session, "device", "42", "core-02", attributes={"primary_ip4": {"address": "10.0.0.2"}}
    )

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING],
        seen_at=datetime.now(UTC),
    )

    assert outcome.devices == 1
    # A failure is not a skip: the row should have projected and could not.
    assert outcome.skipped == {}
    assert outcome.failed["device"].count == 1
    assert outcome.failed["device"].external_ids == ["41"]
    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.external_id == "42"


@pytest.mark.asyncio
async def test_the_failed_sample_is_bounded_and_the_count_is_not(
    db_session: AsyncSession,
) -> None:
    for index in range(FAILED_EXTERNAL_ID_SAMPLE + 2):
        await _object(
            db_session,
            "device",
            str(index),
            f"bad-{index}",
            attributes={
                "primary_ip4": {"address": f"10.0.0.{index + 1}"},
                "custom_fields": {"hegemony_ssh_user": "plaintext-user"},
            },
        )

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING],
        seen_at=datetime.now(UTC),
    )

    assert outcome.failed["device"].count == FAILED_EXTERNAL_ID_SAMPLE + 2
    assert outcome.failed["device"].external_ids == [
        str(index) for index in range(FAILED_EXTERNAL_ID_SAMPLE)
    ]


@pytest.mark.asyncio
async def test_a_failed_row_keeps_its_device_row_and_is_not_staled(
    db_session: AsyncSession,
) -> None:
    """Seen but not updated.

    The source listed the record, so its device is not missing. The pass could not
    rewrite it, so the row keeps what the last successful projection wrote; and it is
    touched as seen, so the stale pass that follows leaves it alone.
    """
    seen_at = datetime.now(UTC)
    db_session.add(
        Device(
            name="core-01",
            provider_id=PROVIDER,
            external_id="41",
            mgmt_host="10.0.0.9",
            sync_status="active",
            last_seen_at=seen_at - timedelta(hours=1),
        )
    )
    await db_session.commit()
    await _object(
        db_session,
        "device",
        "41",
        "core-01-renamed",
        attributes={
            "name": "core-01-renamed",
            "primary_ip4": {"address": "10.0.0.1"},
            "custom_fields": {"hegemony_ssh_user": "plaintext-user"},
        },
    )

    outcome = await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING], seen_at=seen_at
    )
    staled = await _mark_missing_stale(db_session, PROVIDER, seen_at)

    assert outcome.failed["device"].external_ids == ["41"]
    assert staled == 0
    device = (await db_session.execute(select(Device))).scalars().one()
    assert (device.name, device.mgmt_host, device.sync_status) == ("core-01", "10.0.0.9", "active")
    assert _as_utc(device.last_seen_at) == seen_at


@pytest.mark.asyncio
async def test_a_device_that_lost_its_address_goes_stale_in_that_pass(
    db_session: AsyncSession,
) -> None:
    """Retired now, not on the next full pass.

    A delta read must never stale on absence, and this is not absence: the source listed
    the record and listed it without an address. Waiting for the reconcile pass would
    leave a row nothing can reach targetable for up to a day.
    """
    seen_at = datetime.now(UTC)
    db_session.add(
        Device(
            name="core-01",
            provider_id=PROVIDER,
            external_id="41",
            mgmt_host="10.0.0.1",
            sync_status="active",
            last_seen_at=seen_at - timedelta(hours=1),
        )
    )
    await db_session.commit()
    await _object(db_session, "device", "41", "core-01", attributes={"primary_ip4": None})

    outcome = await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING], seen_at=seen_at
    )

    assert (outcome.skipped, outcome.failed, outcome.stale) == ({"device": 1}, {}, 1)
    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.sync_status == "stale"


@pytest.mark.asyncio
async def test_a_source_tag_stays_targetable_after_projection(
    db_session: AsyncSession,
) -> None:
    """The regression projection introduced, and the reason a binding needs a tag list.

    A NetBox tag is a flat label; device search and a run form's ``tag.*`` selector match
    on a ``key=value`` map. The provider's own device path turned each tag into
    ``tags["tag:<slug>"] = "true"``, which is what made "every device tagged
    maintenance-window-b" a selection an operator could make. A binding's ``tags`` map is
    one path to one key and cannot express a list, so projecting a device kept only
    ``role`` -- and a curated NetBox tag stopped being selectable without anything
    failing. ``tag_list`` is what restores it.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={
            "primary_ip4": {"address": "10.0.0.1"},
            "role": "core",
            # NetBox serves tags as records; a plain label is also accepted.
            "tags": [{"slug": "maintenance-window-b", "name": "Maintenance Window B"}, "wan-edge"],
        },
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[replace(_DEVICE_BINDING, tag_list="tags", tag_prefix="tag:")],
        seen_at=datetime.now(UTC),
    )

    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.tags["tag:maintenance-window-b"] == "true"
    assert device.tags["tag:wan-edge"] == "true"
    # ...and the mapped field is still there beside them.
    assert device.tags["role"] == "core"


@pytest.mark.asyncio
async def test_a_mapped_field_wins_a_key_a_source_tag_also_produced(
    db_session: AsyncSession,
) -> None:
    """Two sources, one namespace, and a rule that says which is authoritative.

    A NetBox tag literally named ``role`` lands on the same key as the mapped device
    role. The mapping is the plugin's editorial choice and the tag is whatever someone
    typed, so the mapping wins -- and this is why the prefix exists at all.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={
            "primary_ip4": {"address": "10.0.0.1"},
            "role": "core",
            "tags": ["role"],
        },
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        # Deliberately no prefix: the collision this documents is only reachable there.
        bindings=[replace(_DEVICE_BINDING, tag_list="tags", tag_prefix="")],
        seen_at=datetime.now(UTC),
    )

    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.tags["role"] == "core"


@pytest.mark.asyncio
async def test_an_edge_is_keyed_by_the_family_it_names_not_by_its_own_label(
    db_session: AsyncSession,
) -> None:
    """Which family an edge reaches is on the edge, not inferable from its name.

    The two coincide on every provider written so far -- a site's ``region`` edge does
    reach the ``region`` family -- and reading the label instead worked by that
    coincidence. A provider free to name an edge for the role rather than the target
    (``location`` reaching ``region``, which NetBox itself nearly does) would have the
    prefix looked up under a family that does not exist, fall back to no prefix at all,
    and key the device at a site row nobody stored.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1"}},
        # The edge is called "location"; the family it reaches is "region".
        edges=[_edge("location", "region", "9")],
    )
    await _object(db_session, "region", "9", "emea", attributes={"name": "EMEA"})

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[replace(_DEVICE_BINDING, site_edge="location"), _REGION_BINDING],
        seen_at=datetime.now(UTC),
    )

    site = (await db_session.execute(select(Site))).scalars().one()
    # Keyed under the region binding's prefix, because that is the family the edge names.
    assert site.external_id == "region:9"
    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.site_id == site.id


@pytest.mark.asyncio
async def test_an_object_that_cannot_be_a_device_is_skipped_and_counted(
    db_session: AsyncSession,
) -> None:
    """No management address, no device: nothing could connect to it.

    Storing it anyway would put a row in the device picker that every run targeting it
    fails on. Skipping silently would be worse, so it is counted and logged.
    """
    await _object(db_session, "device", "41", "no-mgmt-ip", attributes={"primary_ip4": None})

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING],
        seen_at=datetime.now(UTC),
    )

    assert outcome.devices == 0
    assert outcome.skipped == {"device": 1}
    assert (await db_session.execute(select(Device))).first() is None


@pytest.mark.asyncio
async def test_a_stale_object_stops_being_projected(db_session: AsyncSession) -> None:
    """One staleness rule instead of two.

    A projected row is written from an active object, so the pass that marks an object
    stale is the pass that stops projecting it. The device row is then left to the same
    stale-marking every provider-sourced device already gets.
    """
    await _object(
        db_session,
        "device",
        "41",
        "gone",
        attributes={"primary_ip4": {"address": "10.0.0.1"}},
        sync_status="stale",
    )

    outcome = await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_DEVICE_BINDING],
        seen_at=datetime.now(UTC),
    )

    assert outcome.devices == 0
    assert (await db_session.execute(select(Device))).first() is None


@pytest.mark.asyncio
async def test_a_provider_with_no_bindings_projects_nothing(db_session: AsyncSession) -> None:
    """Every provider that has not said keeps answering for devices and sites itself.

    This is what makes projection additive: Git, and any NetBox that has
    never been asked to describe itself, behave exactly as they did.
    """
    await _object(
        db_session, "device", "41", "core-01", attributes={"primary_ip4": {"address": "10.0.0.1"}}
    )

    outcome = await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[], seen_at=datetime.now(UTC)
    )

    assert (outcome.devices, outcome.sites, outcome.result) == (0, 0, None)
    assert (await db_session.execute(select(Device))).first() is None


@pytest.mark.asyncio
async def test_the_synthetic_hierarchy_rows_are_replaced_rather_than_migrated(
    db_session: AsyncSession,
) -> None:
    """What happens to the fake region sites an earlier release stored.

    The provider used to invent a site per NetBox region, keyed ``region:<slug>``, so the
    platform's single-parent site tree had something to hang from. Projection keys a
    region by the id its objects are stored under, so the new node is ``region:<id>`` and
    the old row is simply not reported any more.

    That is deliberately *not* a migration. A migration runs before any provider has been
    asked to describe itself, cannot know which providers will project, and has no way to
    learn a NetBox numeric id from a slug -- so any remapping it attempted would be a
    guess. The first sync after discovery re-parents the children onto the real region
    and leaves the old node to the same stale-marking every unreported site already gets,
    which needs no new mechanism and cannot be wrong.
    """
    stale_node = Site(
        provider_id=PROVIDER,
        external_id="region:benelux",
        name="Benelux",
    )
    db_session.add(stale_node)
    await db_session.flush()
    child = Site(
        provider_id=PROVIDER,
        external_id="ams01",
        name="Amsterdam 01",
        parent_id=stale_node.id,
    )
    db_session.add(child)
    await db_session.commit()

    await _object(db_session, "region", "2", "benelux", attributes={"name": "Benelux"})
    await _object(
        db_session,
        "site",
        "ams01",
        "ams01",
        attributes={"name": "Amsterdam 01"},
        edges=[_edge("region", "region", "2")],
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_SITE_BINDING, _REGION_BINDING],
        seen_at=datetime.now(UTC),
    )

    by_external = {
        site.external_id: site for site in (await db_session.execute(select(Site))).scalars().all()
    }
    # The site row an earlier release stored keeps its key and its identity -- sites are
    # keyed on their slug on both sides of the change, so this is the same row.
    assert by_external["ams01"].id == child.id
    # And it now hangs off the region that exists, not the one that was invented.
    assert by_external["ams01"].parent_id == by_external["region:2"].id
    assert by_external["region:benelux"].id == stale_node.id
    assert by_external["region:benelux"].parent_id is None


@pytest.mark.asyncio
async def test_a_bound_family_is_read_so_there_is_something_to_project_from(
    db_session: AsyncSession,
) -> None:
    """The end of the wire, which the tests above deliberately start past.

    Every other test here writes the objects itself and checks what projection makes of
    them. That leaves one link unchecked, and it is the one that carries the whole
    feature: the sync has to actually *read* a bound family. Devices and sites are
    skipped by the object loop by default -- a provider that answers for them separately
    would otherwise store each one twice -- and the object-type selection a provider
    config carries cannot name them either, because the platform excludes both from what
    an operator picks. A binding is what overrides both, and without this test nothing
    would notice it did not.
    """
    from apps.api.models import InventoryProviderConfig
    from apps.api.services.inventory.registry import PluginRegistry
    from apps.api.services.inventory.sync import run_provider_sync
    from hegemony_inventory_sdk import DiscoveryResult, ObjectDescriptor, ObjectFieldMapping
    from tests.inventory_fakes import TokenReferenceProviderConfig

    provider_type = "projector"
    provider_id = f"{provider_type}:primary"
    rows = {
        "device": [
            ObjectDescriptor(
                provider_id=provider_id,
                object_type="device",
                external_id="41",
                name="ams01-core-01",
                attributes={
                    "name": "ams01-core-01",
                    "configured_name": "live-core-01",
                    "primary_ip4": {"address": "10.0.0.1/24"},
                },
                relationships=(
                    ObjectRelationship(
                        rel="site", target_object_type="site", target_external_id="7"
                    ),
                ),
            )
        ],
        "site": [
            ObjectDescriptor(
                provider_id=provider_id,
                object_type="site",
                external_id="7",
                name="ams01",
                attributes={"name": "Amsterdam 01"},
            )
        ],
    }

    class _Projector:
        id = provider_id
        provider_type = "projector"
        supported_resources = frozenset({"device", "site"})
        capabilities = frozenset({Capability.READ, Capability.DISCOVER})

        def configured_projection_bindings(
            self, object_types: dict[str, object]
        ) -> tuple[ProjectionBinding, ...]:
            assert set(object_types) == {"device", "site"}
            return (replace(_DEVICE_BINDING, name="configured_name"), _SITE_BINDING)

        async def list_objects(
            self, object_type: str, query: object = None, **kwargs: object
        ) -> list[ObjectDescriptor]:
            return rows.get(object_type, [])

        async def discover(self, **kwargs: object) -> DiscoveryResult:
            return DiscoveryResult(
                source_version="4.3.0",
                object_types=tuple(_bound_spec(name) for name in rows),
                mappings={
                    name: ObjectFieldMapping(object_type=name, identity="id", name_field="name")
                    for name in rows
                },
                bindings=(_DEVICE_BINDING, _SITE_BINDING),
            )

    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            enabled=True,
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            config_version=1,
            # The selection an operator can make. It cannot name device or site: the
            # platform keeps both out of what the form offers, because they were never
            # optional. A binding has to reach past it or nothing is ever read.
            object_types=[],
        )
    )
    await db_session.commit()

    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Projector",
        description="Serves devices and sites as object families and binds them",
        capabilities=["read", "discover"],
        supported_resources=["device", "site"],
        factory=lambda **kwargs: _Projector(),
        config_model=TokenReferenceProviderConfig,
    )
    try:
        await discover_provider_object_types(db_session, provider_id=provider_id)
        result = await run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
    finally:
        registry_mod._PROVIDER_TYPES.pop(provider_type, None)

    assert result.status == "ok"
    # Stored as objects, which is the read projection works from...
    stored = (
        (
            await db_session.execute(
                select(InventoryObject.object_type).where(
                    InventoryObject.provider_id == provider_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(stored) == ["device", "site"]
    # ...and projected into the platform's own tables from it.
    device = (await db_session.execute(select(Device))).scalars().one()
    site = (await db_session.execute(select(Site))).scalars().one()
    assert (device.name, device.mgmt_host) == ("live-core-01", "10.0.0.1")
    assert (site.name, device.site_id) == ("Amsterdam 01", site.id)


@pytest.mark.asyncio
async def test_binding_only_sites_leaves_the_provider_devices_alone(
    db_session: AsyncSession,
) -> None:
    """A binding speaks for its own target and no other.

    An instance that serves sites but not devices sends one binding, and reading that as
    "this provider projects" would switch off the device read *and* still run the pass
    that declares a device missing. Every device the provider has would go stale on the
    strength of a listing that never ran -- and a stale device drops out of the picker,
    so a run that could target it yesterday cannot today.
    """
    from apps.api.models import InventoryProviderConfig
    from apps.api.services.inventory.registry import PluginRegistry
    from apps.api.services.inventory.sync import run_provider_sync
    from hegemony_inventory_sdk import DiscoveryResult, ObjectDescriptor, ObjectFieldMapping
    from tests.inventory_fakes import TokenReferenceProviderConfig

    provider_type = "siteonly"
    provider_id = f"{provider_type}:primary"

    class _SiteOnly:
        id = provider_id
        provider_type = "siteonly"
        supported_resources = frozenset({"device", "site"})
        capabilities = frozenset({Capability.READ, Capability.DISCOVER})

        async def list_objects(
            self, object_type: str, query: object = None, **kwargs: object
        ) -> list[ObjectDescriptor]:
            if object_type != "site":
                return []
            return [
                ObjectDescriptor(
                    provider_id=provider_id,
                    object_type="site",
                    external_id="7",
                    name="ams01",
                    attributes={"name": "Amsterdam 01"},
                )
            ]

        async def query_devices(self, expr: str, **kwargs: object) -> list[object]:
            # Still answers for its devices the way it always did.
            return [
                DeviceDescriptor(
                    provider_id=provider_id,
                    external_id="41",
                    name="core-01",
                    mgmt_host="10.0.0.1",
                )
            ]

        async def list_sites(self, **kwargs: object) -> list[SiteRef]:
            raise AssertionError("a bound site family must not also be listed separately")

        async def discover(self, **kwargs: object) -> DiscoveryResult:
            return DiscoveryResult(
                source_version="4.3.0",
                object_types=(_bound_spec("site"),),
                mappings={
                    "site": ObjectFieldMapping(object_type="site", identity="id", name_field="name")
                },
                bindings=(_SITE_BINDING,),
            )

    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            enabled=True,
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            config_version=1,
        )
    )
    await db_session.commit()

    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Site only",
        description="Binds its sites and answers for its devices the old way",
        capabilities=["read", "discover"],
        supported_resources=["device", "site"],
        factory=lambda **kwargs: _SiteOnly(),
        config_model=TokenReferenceProviderConfig,
    )
    try:
        await discover_provider_object_types(db_session, provider_id=provider_id)
        result = await run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
    finally:
        registry_mod._PROVIDER_TYPES.pop(provider_type, None)

    assert result.status == "ok"
    # The site came from the bound family...
    site = (await db_session.execute(select(Site))).scalars().one()
    assert site.name == "Amsterdam 01"
    # ...and the device still came from the provider's own device path, active.
    device = (await db_session.execute(select(Device))).scalars().one()
    assert (device.name, device.sync_status) == ("core-01", "active")


@pytest.mark.asyncio
async def test_a_projected_column_converts_only_what_the_binding_asks_for(
    db_session: AsyncSession,
) -> None:
    """The platform performs no conversion it was not asked to perform.

    It used to strip a CIDR suffix from every management address unconditionally, which
    put one NetBox fact inside the platform and gave every other field nowhere to say it
    needed anything. Now the binding declares it. A binding that does not gets the value
    the source stated, which is the only answer the platform is entitled to invent.
    """
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[replace(_DEVICE_BINDING, transforms={})],
        seen_at=datetime.now(UTC),
    )

    device = (await db_session.execute(select(Device))).scalars().one()
    assert device.mgmt_host == "10.0.0.1/24"


@pytest.mark.asyncio
async def test_a_transform_applies_to_any_projected_column_not_just_the_address(
    db_session: AsyncSession,
) -> None:
    """The vocabulary is general; the address was only the field that needed it first."""
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={
            "primary_ip4": {"address": "10.0.0.1/24"},
            "platform": "  JUNOS  ",
            "device_type": {"manufacturer": ["Juniper", "ignored"], "model": "MX204"},
        },
    )

    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[
            replace(
                _DEVICE_BINDING,
                transforms={
                    "hostname": ["host"],
                    "platform": ["strip", "lower"],
                },
            )
        ],
        seen_at=datetime.now(UTC),
    )

    device = (await db_session.execute(select(Device))).scalars().one()
    assert (device.mgmt_host, device.platform) == ("10.0.0.1", "junos")
    assert device.attributes["device_type"]["manufacturer"] == ["Juniper", "ignored"]


@pytest.mark.asyncio
async def test_a_stored_binding_keeps_its_transforms(db_session: AsyncSession) -> None:
    """Transforms survive the round-trip through storage, or they run only once.

    A binding is written at discovery and read back on every later sync, so a field the
    serializer forgets is a field that works until the next restart and then silently
    stops -- the worst shape this defect could take.
    """
    from apps.api.services.inventory.discovery import binding_from_json, binding_to_json

    restored = binding_from_json(binding_to_json(_DEVICE_BINDING))
    assert restored.transforms == {"hostname": ("host",)}
    assert restored == _DEVICE_BINDING


@pytest.mark.asyncio
async def test_a_plan_counts_the_rows_a_binding_would_supersede(
    db_session: AsyncSession,
) -> None:
    """The number an operator needs before the next sync acts, not after.

    A provider whose devices were written under one key and whose binding produces
    another does not fail: it writes a second set beside the first, and the first goes
    stale on the following pass. That is an estate replaced overnight with nothing red
    anywhere, so the count has to be visible while it is still a plan.
    """
    # Two devices already in the platform's table, keyed the way the old path wrote them.
    db_session.add_all(
        [
            Device(name="core-01", provider_id=PROVIDER, external_id="41", mgmt_host="10.0.0.1"),
            Device(name="core-02", provider_id=PROVIDER, external_id="42", mgmt_host="10.0.0.2"),
        ]
    )
    await db_session.commit()

    # The stored objects the binding reads: one matches an existing row, one is new.
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
    )
    await _object(
        db_session,
        "device",
        "99",
        "core-99",
        attributes={"primary_ip4": {"address": "10.0.0.99/24"}},
    )

    plan = await plan_bound_families(db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING])

    (entry,) = plan.entries
    assert (entry.object_type, entry.target) == ("device", "device")
    assert (entry.source_objects, entry.projects, entry.skipped) == (2, 2, 0)

    (target,) = plan.targets
    assert target.existing == 2
    assert target.kept == 1, "41 is written again and keeps its identity"
    assert target.superseded == 1, "42 has no object behind it and will go stale"
    assert target.created == 1, "99 arrives new"
    assert plan.superseded == 1


@pytest.mark.asyncio
async def test_first_projection_plan_does_not_claim_legacy_rows_are_rekeyed(
    db_session: AsyncSession,
) -> None:
    """Before source objects exist, the identity comparison is not yet knowable."""
    db_session.add(
        Device(name="core-01", provider_id=PROVIDER, external_id="41", mgmt_host="10.0.0.1")
    )
    await db_session.commit()

    plan = await plan_bound_families(db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING])

    (entry,) = plan.entries
    assert entry.source_objects == 0
    (target,) = plan.targets
    assert target.existing == 1
    assert target.superseded == 0


@pytest.mark.asyncio
async def test_a_plan_writes_nothing(db_session: AsyncSession) -> None:
    """Planning is a read. Asking what would happen must not make it happen."""
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
    )

    await plan_bound_families(db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING])

    assert (await db_session.execute(select(Device))).scalars().all() == []
    assert (await db_session.execute(select(Site))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_plan_counts_what_projection_would_skip(db_session: AsyncSession) -> None:
    """An object with no management address becomes no device, and the plan says so."""
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
    )
    await _object(db_session, "device", "42", "patch-panel", attributes={})

    plan = await plan_bound_families(db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING])

    (entry,) = plan.entries
    assert (entry.source_objects, entry.projects, entry.skipped) == (2, 1, 1)


@pytest.mark.asyncio
async def test_a_plan_leaves_out_a_table_no_binding_writes(db_session: AsyncSession) -> None:
    """Zeroes against an untouched table would read as 'all of this is about to go'."""
    db_session.add(Site(name="ams01", provider_id=PROVIDER, external_id="7"))
    await db_session.commit()
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
    )

    plan = await plan_bound_families(db_session, provider_id=PROVIDER, bindings=[_DEVICE_BINDING])

    assert [target.target for target in plan.targets] == ["device"]


@pytest.mark.asyncio
async def test_a_plan_agrees_with_what_projection_then_does(db_session: AsyncSession) -> None:
    """The plan is built from the functions that act, so the two cannot disagree.

    Asserted rather than assumed: a plan computed by separate code would be a second
    implementation of the rules, and a plan that can be wrong is worse than none.
    """
    db_session.add(
        Device(name="core-02", provider_id=PROVIDER, external_id="42", mgmt_host="10.0.0.2")
    )
    await db_session.commit()
    await _object(
        db_session,
        "device",
        "41",
        "core-01",
        attributes={"primary_ip4": {"address": "10.0.0.1/24"}},
        edges=[_edge("site", "site", "7")],
    )
    await _object(db_session, "site", "7", "ams01", attributes={"name": "Amsterdam 01"})

    bindings = [_DEVICE_BINDING, _SITE_BINDING]
    plan = await plan_bound_families(db_session, provider_id=PROVIDER, bindings=bindings)
    outcome = await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=bindings, seen_at=datetime.now(UTC)
    )

    planned_devices = next(t for t in plan.targets if t.target == "device")
    assert planned_devices.created + planned_devices.kept == outcome.devices
    planned_sites = next(t for t in plan.targets if t.target == "site")
    assert planned_sites.created + planned_sites.kept == outcome.sites
    # And the superseded row really is the one left behind.
    assert planned_devices.superseded == 1
    left_behind = (
        (await db_session.execute(select(Device).where(Device.external_id == "42"))).scalars().one()
    )
    assert left_behind.name == "core-02"


# ── The whole wire: a provider that binds its families, through run_provider_sync ─────

_PROJECTOR_TYPE = "projector"
_PROJECTOR_ID = f"{_PROJECTOR_TYPE}:primary"
_MARKER_1 = "2026-09-01T00:00:00Z"
_MARKER_2 = "2026-09-02T00:00:00Z"


def _device_row(
    external_id: str,
    *,
    name: str | None = None,
    address: str | None = "10.0.0.1/24",
    ssh_user: str | None = None,
    marker: str = _MARKER_1,
) -> ObjectDescriptor:
    attributes: dict[str, object] = {
        "name": name or f"core-{external_id}",
        "primary_ip4": {"address": address} if address is not None else None,
    }
    if ssh_user is not None:
        attributes["custom_fields"] = {"hegemony_ssh_user": ssh_user}
    return ObjectDescriptor(
        provider_id=_PROJECTOR_ID,
        object_type="device",
        external_id=external_id,
        name=name or f"core-{external_id}",
        attributes=attributes,
        relationships=(
            ObjectRelationship(rel="site", target_object_type="site", target_external_id="7"),
        ),
        source_version={"marker": marker},
    )


def _site_row(marker: str = _MARKER_1) -> ObjectDescriptor:
    return ObjectDescriptor(
        provider_id=_PROJECTOR_ID,
        object_type="site",
        external_id="7",
        name="ams01",
        attributes={"name": "Amsterdam 01"},
        source_version={"marker": marker},
    )


class _Projector:
    """Serves devices and sites as object families, binds them, and answers deltas."""

    id = _PROJECTOR_ID
    provider_type = _PROJECTOR_TYPE
    supported_resources = frozenset({"device", "site"})
    capabilities = frozenset({Capability.READ, Capability.DISCOVER, Capability.DELTA})

    def __init__(self, rows: dict[str, list[ObjectDescriptor]]) -> None:
        self.rows = rows
        #: Every ``since`` the platform asked with, per family: the plainest way to
        #: assert a pass was a delta, and where it resumed from.
        self.seen_since: list[tuple[str, str | None]] = []

    def configured_projection_bindings(
        self, object_types: dict[str, object]
    ) -> tuple[ProjectionBinding, ...]:
        return (_DEVICE_BINDING, _SITE_BINDING)

    async def list_objects(
        self, object_type: str, query: object = None, *, context: object, **kwargs: object
    ) -> list[ObjectDescriptor]:
        self.seen_since.append((object_type, getattr(context, "since", None)))
        return self.rows.get(object_type, [])

    async def discover(self, **kwargs: object) -> DiscoveryResult:
        return DiscoveryResult(
            source_version="4.3.0",
            object_types=(_bound_spec("device"), _bound_spec("site")),
            mappings={
                name: ObjectFieldMapping(object_type=name, identity="id", name_field="name")
                for name in ("device", "site")
            },
            bindings=(_DEVICE_BINDING, _SITE_BINDING),
        )


@contextmanager
def _registered_projector(provider: _Projector) -> Iterator[None]:
    PluginRegistry().register_provider_type(
        provider_type=_PROJECTOR_TYPE,
        display_name="Projector",
        description="Serves devices and sites as object families and binds them",
        capabilities=["read", "discover", "delta"],
        supported_resources=["device", "site"],
        factory=lambda **kwargs: provider,
        config_model=TokenReferenceProviderConfig,
    )
    try:
        yield
    finally:
        registry_mod._PROVIDER_TYPES.pop(_PROJECTOR_TYPE, None)


async def _projector_config(db: AsyncSession) -> None:
    db.add(
        InventoryProviderConfig(
            id=_PROJECTOR_ID,
            provider_type=_PROJECTOR_TYPE,
            name="primary",
            enabled=True,
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            config_version=1,
            object_types=[],
            delta_sync_enabled=True,
            full_reconcile_interval_seconds=86400,
        )
    )
    await db.commit()


async def _marker(db: AsyncSession, object_type: str) -> str | None:
    return await db.scalar(
        select(InventorySyncWatermark.marker).where(
            InventorySyncWatermark.provider_config_id == _PROJECTOR_ID,
            InventorySyncWatermark.object_type == object_type,
        )
    )


async def _devices_by_external_id(db: AsyncSession) -> dict[str, Device]:
    rows = (
        (await db.execute(select(Device).where(Device.provider_id == _PROJECTOR_ID)))
        .scalars()
        .all()
    )
    return {row.external_id: row for row in rows if row.external_id is not None}


async def _provider_status(db: AsyncSession) -> tuple[str | None, int]:
    row = await db.get(InventoryProviderConfig, _PROJECTOR_ID)
    assert row is not None
    await db.refresh(row)
    return row.last_sync_status, int(row.sync_failure_count or 0)


@pytest.mark.asyncio
async def test_a_device_without_an_address_does_not_make_the_run_partial(
    db_session: AsyncSession,
) -> None:
    """A PDU without a primary IP is the source being accurate, not the sync failing.

    Counting it as a failure made every run partial for as long as the record existed,
    and -- worse, and silently -- withheld the family's checkpoint, so a delta provider
    read its whole device table on every pass for ever.
    """
    provider = _Projector(
        {
            "device": [_device_row("41"), _device_row("42", address=None, marker=_MARKER_2)],
            "site": [_site_row()],
        }
    )
    await _projector_config(db_session)

    with _registered_projector(provider):
        await discover_provider_object_types(db_session, provider_id=_PROJECTOR_ID)
        result = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )

    assert (result.status, result.error_detail) == ("ok", None)
    assert set(await _devices_by_external_id(db_session)) == {"41"}
    assert await _provider_status(db_session) == ("ok", 0)
    # The checkpoint is recorded: the skipped row is not a reason to read again.
    assert await _marker(db_session, "device") == _MARKER_2


@pytest.mark.asyncio
async def test_a_device_that_loses_its_address_on_a_delta_pass_goes_stale_at_once(
    db_session: AsyncSession,
) -> None:
    """The choice, stated: stale-marked in the pass that saw it, not on the next full one.

    The delta pass listed the record itself, so this is knowledge and not absence, and
    a row nothing can reach should not stay targetable until the reconcile interval
    expires. Regaining an address restores it like any other projected row.
    """
    provider = _Projector({"device": [_device_row("41")], "site": [_site_row()]})
    await _projector_config(db_session)

    with _registered_projector(provider):
        await discover_provider_object_types(db_session, provider_id=_PROJECTOR_ID)
        first = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )
        assert first.status == "ok"
        assert (await _devices_by_external_id(db_session))["41"].sync_status == "active"

        provider.rows["device"] = [_device_row("41", address=None, marker=_MARKER_2)]
        second = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )
        assert second.status == "ok"
        # It was a delta pass, resumed from the first pass's marker...
        assert provider.seen_since[-2:] == [("device", _MARKER_1), ("site", _MARKER_1)]
        # ...and the row went stale in it all the same.
        assert (await _devices_by_external_id(db_session))["41"].sync_status == "stale"
        assert second.counts.items_stale == 1

        provider.rows["device"] = [_device_row("41", marker="2026-09-03T00:00:00Z")]
        third = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )

    assert third.status == "ok"
    assert (await _devices_by_external_id(db_session))["41"].sync_status == "active"
    assert third.counts.items_restored == 1


@pytest.mark.asyncio
async def test_a_bad_credential_reference_is_partial_named_retried_and_recovers(
    db_session: AsyncSession,
) -> None:
    """One row's failure, contained: the run says which row, and the next pass retries it.

    Valid rows project. The failed row's device keeps what the last good pass wrote and
    is not staled. The run is partial naming the external id and never the value. The
    family's checkpoint is withheld, so the next pass reads that row again -- and once
    the record is repaired, projects it and records the checkpoint it had been holding.
    """
    provider = _Projector({"device": [_device_row("41"), _device_row("42")], "site": [_site_row()]})
    await _projector_config(db_session)

    with _registered_projector(provider):
        await discover_provider_object_types(db_session, provider_id=_PROJECTOR_ID)
        first = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )
        assert first.status == "ok"
        assert await _marker(db_session, "device") == _MARKER_1

        provider.rows["device"] = [
            _device_row("41", name="core-41-renamed", marker=_MARKER_2),
            _device_row("42", name="core-42-renamed", ssh_user="plaintext-user", marker=_MARKER_2),
        ]
        second = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )

        assert second.status == "partial"
        assert second.error_detail == {
            "projection:device": {
                "code": "schema_validation_failed",
                "message": "1 device object(s) could not be projected: 42",
                "retryable": False,
                "cause_chain": [],
                "safe_details": {"failed": 1, "external_ids": ["42"]},
            }
        }
        assert "plaintext-user" not in json.dumps(second.error_detail)
        devices = await _devices_by_external_id(db_session)
        assert devices["41"].name == "core-41-renamed"
        assert (devices["42"].name, devices["42"].sync_status) == ("core-42", "active")
        assert await _provider_status(db_session) == ("partial", 1)
        # Withheld: the family resumes from where the last good pass got to.
        assert await _marker(db_session, "device") == _MARKER_1

        provider.rows["device"][1] = _device_row(
            "42",
            name="core-42-renamed",
            ssh_user="{{ secret('vault://netbox/ssh-user') }}",
            marker=_MARKER_2,
        )
        third = await run_provider_sync(
            db_session, provider_id=_PROJECTOR_ID, trigger_source="manual"
        )

    assert (third.status, third.error_detail) == ("ok", None)
    # The retry re-read the family from the withheld checkpoint...
    assert provider.seen_since[-2] == ("device", _MARKER_1)
    # ...projected the repaired row, and recorded the checkpoint it had been holding.
    devices = await _devices_by_external_id(db_session)
    assert devices["42"].name == "core-42-renamed"
    assert devices["42"].access_config["ssh"]["username_ref"] == (
        "{{ secret('vault://netbox/ssh-user') }}"
    )
    assert await _marker(db_session, "device") == _MARKER_2
    assert await _provider_status(db_session) == ("ok", 0)
