# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read-only behavior for provider-sourced inventory rows."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import Device, Site
from apps.api.routers.devices import delete_device, restore_device, update_device
from apps.api.routers.sites import (
    create_site,
    delete_site,
    duplicate_site,
    get_site_tree,
    update_site,
)
from apps.api.schemas import Device as DeviceRead, DeviceUpdate, SiteCreate, SiteUpdate
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.fixture
def principal() -> Principal:
    return Principal(
        sub="test-user",
        username="tester",
        realm_roles=["admin"],
        client_roles=["admin"],
    )


async def _external_device(db_session: AsyncSession) -> Device:
    device = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="nb-device-1",
        display_name="NetBox Router",
        name="netbox-router",
        hostname="netbox-router.example.test",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        mgmt_ips=["192.0.2.10"],
        platform="ios-xe",
        attributes={"vendor": "Cisco", "model": "ISR4331", "current_version": "17.9.4"},
        tags={"role": "core"},
        tags_local={"role": "core"},
        descriptive={"provider_url": "https://netbox.example.test/dcim/devices/1/"},
        access_config={},
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    return device


async def _external_site(db_session: AsyncSession) -> Site:
    site = Site(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="nb-site-1",
        display_name="NetBox DC",
        name="netbox-dc",
        description="Provider-owned site",
        location="Prague",
        tags={"region": "emea"},
        descriptive={"slug": "netbox-dc"},
    )
    db_session.add(site)
    await db_session.commit()
    await db_session.refresh(site)
    return site


@pytest.mark.asyncio
async def test_external_device_update_is_rejected(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _external_device(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await update_device(
            device.id,
            DeviceUpdate(hostname="edited.example.test"),
            principal,
            DEFAULT_ORG_CTX,
            db_session,
        )

    assert exc_info.value.status_code == 409
    assert "read-only" in str(exc_info.value.detail)
    await db_session.refresh(device)
    assert device.hostname == "netbox-router.example.test"


def test_external_device_read_preserves_empty_local_tag_override() -> None:
    device = Device(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="nb-device-2",
        display_name="NetBox Router 2",
        name="netbox-router-2",
        mgmt_host="192.0.2.11",
        mgmt_port=22,
        platform="ios-xe",
        maintenance_state="active",
        tags={"role": "core"},
        tags_local={},
        created_at=datetime.now(UTC),
    )

    response = DeviceRead.from_device(device)

    assert response.tags_local == {}


@pytest.mark.asyncio
async def test_external_device_delete_is_rejected(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _external_device(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await delete_device(device.id, principal, db_session)

    assert exc_info.value.status_code == 409
    await db_session.refresh(device)
    assert device.deleted_at is None


@pytest.mark.asyncio
async def test_external_device_restore_is_rejected(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _external_device(db_session)
    device.deleted_at = datetime.now(UTC)
    device.deleted_by = "setup"
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await restore_device(device.id, principal, db_session)

    assert exc_info.value.status_code == 409
    await db_session.refresh(device)
    assert device.deleted_at is not None


@pytest.mark.asyncio
async def test_external_site_update_is_rejected(
    db_session: AsyncSession, principal: Principal
) -> None:
    site = await _external_site(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await update_site(
            site.id,
            SiteUpdate(name="edited-site"),
            principal,
            db_session,
        )

    assert exc_info.value.status_code == 409
    assert "read-only" in str(exc_info.value.detail)
    await db_session.refresh(site)
    assert site.name == "netbox-dc"


@pytest.mark.asyncio
async def test_external_site_delete_is_rejected(
    db_session: AsyncSession, principal: Principal
) -> None:
    site = await _external_site(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await delete_site(site.id, principal, db_session)

    assert exc_info.value.status_code == 409
    await db_session.refresh(site)
    assert site.deleted_at is None


@pytest.mark.asyncio
async def test_local_child_cannot_be_created_under_external_site(
    db_session: AsyncSession, principal: Principal
) -> None:
    site = await _external_site(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await create_site(
            SiteCreate(name="local-child", parent_id=site.id),
            principal,
            db_session,
        )

    assert exc_info.value.status_code == 409
    assert "external provider-sourced site" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_duplicate_cannot_land_a_local_child_under_an_external_site(
    db_session: AsyncSession, principal: Principal
) -> None:
    """The copy is local and lands beside the original, so an external parent is refused.

    create_site and update_site already refuse a local child under a
    provider-sourced site; duplicate_site used to reach the same arrangement
    without the check.
    """
    parent = await _external_site(db_session)
    child = Site(
        id=uuid4(),
        provider_id="netbox:primary",
        external_id="nb-site-2",
        display_name="NetBox floor",
        name="netbox-floor",
        parent_id=parent.id,
    )
    db_session.add(child)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await duplicate_site(child.id, principal, db_session)

    assert exc_info.value.status_code == 409
    assert "external provider-sourced site" in str(exc_info.value.detail)
    copies = (
        (await db_session.execute(select(Site).where(Site.name.like("netbox-floor (copy)%"))))
        .scalars()
        .all()
    )
    assert copies == []


@pytest.mark.asyncio
async def test_site_tree_preserves_external_source_metadata(db_session: AsyncSession) -> None:
    site = await _external_site(db_session)

    tree = await get_site_tree(db_session)

    assert len(tree) == 1
    assert tree[0].id == site.id
    assert tree[0].provider_id == "netbox:primary"
    assert tree[0].external_id == "nb-site-1"
    assert tree[0].display_name == "NetBox DC"
    assert tree[0].descriptive == {"slug": "netbox-dc"}
