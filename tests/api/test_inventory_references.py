# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory "referenced by": the objects whose edges point at one object."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryObject, Site
from apps.api.routers import inventory as inventory_router
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx

_PROVIDER = "netbox:primary"


def _edge(rel: str, object_type: str, external_id: str) -> dict[str, str]:
    return {"rel": rel, "target_object_type": object_type, "target_external_id": external_id}


async def _add(
    db: AsyncSession,
    object_type: str,
    external_id: str,
    *,
    name: str | None = None,
    edges: list[dict[str, str]] | None = None,
    provider_id: str = _PROVIDER,
    sync_status: str = "active",
    org_id: Any = None,
) -> InventoryObject:
    row = InventoryObject(
        object_type=object_type,
        provider_id=provider_id,
        external_id=external_id,
        name=name or f"{object_type} {external_id}",
        attributes={},
        relationships=edges or [],
        sync_status=sync_status,
    )
    if org_id is not None:
        row.org_id = org_id
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@pytest.mark.asyncio
async def test_a_tenant_lists_the_devices_and_prefixes_that_point_at_it(
    db_session: AsyncSession,
) -> None:
    """The reverse of a device's ``tenant`` edge, grouped by type and relationship."""
    tenant = await _add(db_session, "netbox.tenant", "7", name="Acme")
    other_tenant = await _add(db_session, "netbox.tenant", "8")
    for index in range(3):
        await _add(
            db_session,
            "netbox.device",
            f"d{index}",
            name=f"edge-{index}",
            edges=[_edge("tenant", "netbox.tenant", "7"), _edge("site", "netbox.site", "1")],
        )
    await _add(db_session, "netbox.prefix", "p1", edges=[_edge("tenant", "netbox.tenant", "7")])
    # Not counted: another tenant, a stale object, another provider, the same id in
    # another family.
    await _add(db_session, "netbox.device", "x1", edges=[_edge("tenant", "netbox.tenant", "8")])
    await _add(
        db_session,
        "netbox.device",
        "x2",
        edges=[_edge("tenant", "netbox.tenant", "7")],
        sync_status="stale",
    )
    await _add(
        db_session,
        "netbox.device",
        "x3",
        edges=[_edge("tenant", "netbox.tenant", "7")],
        provider_id="netbox:other",
    )
    await _add(db_session, "netbox.device", "x4", edges=[_edge("tenant", "netbox.group", "7")])

    summary = await inventory_router.get_inventory_object_referenced_by(
        "netbox.tenant", tenant.id, DEFAULT_ORG_CTX, db_session
    )
    assert [(g.object_type, g.rel, g.count) for g in summary.groups] == [
        ("netbox.device", "tenant", 3),
        ("netbox.prefix", "tenant", 1),
    ]
    assert summary.total == 4

    page = await inventory_router.list_inventory_object_referenced_by(
        "netbox.tenant",
        tenant.id,
        "netbox.device",
        DEFAULT_ORG_CTX,
        db_session,
        rel="tenant",
        page=1,
        per_page=2,
    )
    assert [item.name for item in page.items] == ["edge-0", "edge-1"]
    assert (page.total, page.total_pages) == (3, 2)

    empty = await inventory_router.get_inventory_object_referenced_by(
        "netbox.tenant", other_tenant.id, DEFAULT_ORG_CTX, db_session
    )
    assert (empty.total, [(g.object_type, g.count) for g in empty.groups]) == (
        1,
        [("netbox.device", 1)],
    )


@pytest.mark.asyncio
async def test_an_object_with_two_edges_to_the_target_is_counted_once(
    db_session: AsyncSession,
) -> None:
    device = await _add(db_session, "netbox.device", "1")
    await _add(
        db_session,
        "netbox.cable",
        "c1",
        edges=[_edge("a_device", "netbox.device", "1"), _edge("b_device", "netbox.device", "1")],
    )

    summary = await inventory_router.get_inventory_object_referenced_by(
        "netbox.device", device.id, DEFAULT_ORG_CTX, db_session
    )
    assert [(g.rel, g.count) for g in summary.groups] == [("a_device", 1), ("b_device", 1)]
    assert summary.total == 1

    only_b = await inventory_router.list_inventory_object_referenced_by(
        "netbox.device", device.id, "netbox.cable", DEFAULT_ORG_CTX, db_session, rel="b_device"
    )
    assert only_b.total == 1
    nothing = await inventory_router.list_inventory_object_referenced_by(
        "netbox.device", device.id, "netbox.cable", DEFAULT_ORG_CTX, db_session, rel="tenant"
    )
    assert (nothing.total, nothing.items) == (0, [])


@pytest.mark.asyncio
async def test_a_referencing_item_names_the_device_or_site_projected_from_it(
    db_session: AsyncSession,
) -> None:
    """A tenant's device rows link to the device page, a region's sites to the site page."""
    region = await _add(db_session, "netbox.region", "r1")
    device_object = await _add(
        db_session, "netbox.device", "1", edges=[_edge("region", "netbox.region", "r1")]
    )
    site_object = await _add(
        db_session, "netbox.site", "1", edges=[_edge("region", "netbox.region", "r1")]
    )
    device = Device(
        name="edge-1",
        hostname="edge-1",
        mgmt_host="192.0.2.1",
        provider_id=_PROVIDER,
        external_id="1",
        source_object_id=device_object.id,
    )
    site = Site(
        name="Prague", provider_id=_PROVIDER, external_id="1", source_object_id=site_object.id
    )
    db_session.add_all([device, site])
    await db_session.commit()

    devices = await inventory_router.list_inventory_object_referenced_by(
        "netbox.region", region.id, "netbox.device", DEFAULT_ORG_CTX, db_session
    )
    sites = await inventory_router.list_inventory_object_referenced_by(
        "netbox.region", region.id, "netbox.site", DEFAULT_ORG_CTX, db_session
    )
    assert [(item.device_id, item.site_id) for item in devices.items] == [(device.id, None)]
    assert [(item.device_id, item.site_id) for item in sites.items] == [(None, site.id)]


@pytest.mark.asyncio
async def test_referenced_by_is_scoped_to_the_callers_org(
    db_session: AsyncSession, second_org
) -> None:
    """Another org's object is not found, and its edges never count toward ours."""
    theirs = await _add(db_session, "netbox.tenant", "7", org_id=second_org.id)
    mine = await _add(db_session, "netbox.tenant", "7", provider_id="netbox:mine")
    await _add(
        db_session,
        "netbox.device",
        "1",
        edges=[_edge("tenant", "netbox.tenant", "7")],
        org_id=second_org.id,
    )

    with pytest.raises(HTTPException) as denied:
        await inventory_router.get_inventory_object_referenced_by(
            "netbox.tenant", theirs.id, DEFAULT_ORG_CTX, db_session
        )
    assert denied.value.status_code == 404
    with pytest.raises(HTTPException):
        await inventory_router.list_inventory_object_referenced_by(
            "netbox.tenant", theirs.id, "netbox.device", DEFAULT_ORG_CTX, db_session
        )

    summary = await inventory_router.get_inventory_object_referenced_by(
        "netbox.tenant", mine.id, DEFAULT_ORG_CTX, db_session
    )
    assert (summary.total, summary.groups) == (0, [])

    their_view = await inventory_router.get_inventory_object_referenced_by(
        "netbox.tenant", theirs.id, org_ctx(second_org), db_session
    )
    assert their_view.total == 1


@pytest.mark.asyncio
async def test_the_site_read_names_its_live_source_object(db_session: AsyncSession) -> None:
    """The site page asks what points at the site through the object named here.

    The site list names it under the same rule, so the two reads never disagree.
    """
    from apps.api.routers import sites as sites_router

    source = await _add(db_session, "netbox.site", "1")
    site = Site(name="Prague", provider_id=_PROVIDER, external_id="1", source_object_id=source.id)
    local = Site(name="Lab")
    db_session.add_all([site, local])
    await db_session.commit()

    read = await sites_router.get_site(site.id, db_session)
    assert (read.source_object_id, read.source_object_type) == (source.id, "netbox.site")
    plain = await sites_router.get_site(local.id, db_session)
    assert (plain.source_object_id, plain.source_object_type) == (None, None)

    async def listed() -> dict:
        rows = await sites_router.list_sites(
            db_session, include_children=True, include_deleted=False, deleted_only=False
        )
        return {row.name: (row.source_object_id, row.source_object_type) for row in rows}

    assert await listed() == {"Prague": (source.id, "netbox.site"), "Lab": (None, None)}

    # A soft-deleted object is no source, even before the next sync clears the link.
    source.deleted_at = source.created_at
    await db_session.commit()
    gone = await sites_router.get_site(site.id, db_session)
    assert (gone.source_object_id, gone.source_object_type) == (None, None)
    assert (await listed())["Prague"] == (None, None)
