# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Searchable device inventory endpoint behavior."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from apps.api.models import Device, Site
from apps.api.routers.devices import (
    DEVICE_SEARCH_RESPONSES,
    search_devices,
    select_matching_device_ids,
)


def _request(query_string: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/devices/search",
            "query_string": query_string.encode(),
            "headers": [],
        }
    )


def test_device_search_documents_tag_filter_validation_error() -> None:
    assert 422 in DEVICE_SEARCH_RESPONSES
    assert DEVICE_SEARCH_RESPONSES[422]["description"] == "Invalid tag filter query parameter"


async def _site(
    db_session: AsyncSession,
    name: str,
    *,
    parent_id: UUID | None = None,
) -> Site:
    site = Site(
        id=uuid4(),
        provider_id="local",
        external_id=None,
        display_name=name,
        name=name,
        description=None,
        location=None,
        tags={},
        descriptive={},
        parent_id=parent_id,
    )
    db_session.add(site)
    await db_session.commit()
    await db_session.refresh(site)
    return site


async def _device(
    db_session: AsyncSession,
    name: str,
    *,
    site_id: UUID | None = None,
    tags: dict[str, str] | None = None,
    tags_local: dict[str, str] | None = None,
    provider_id: str = "local",
    platform: str = "ios-xe",
    vendor: str = "Cisco",
    deleted: bool = False,
    sync_status: str = "active",
) -> Device:
    device_tags = tags or {}
    device = Device(
        id=uuid4(),
        provider_id=provider_id,
        external_id=None if provider_id == "local" else f"ext-{name}",
        display_name=name,
        name=name,
        hostname=f"{name}.example.test",
        mgmt_host=f"192.0.2.{len(name)}",
        mgmt_port=22,
        mgmt_ips=[],
        platform=platform,
        attributes={"vendor": vendor, "model": "ISR4331", "current_version": "17.9.4"},
        site_id=site_id,
        access_config={},
        tags=device_tags,
        tags_local=device_tags if tags_local is None else tags_local,
        descriptive={},
        sync_status=sync_status,
        deleted_at=datetime.now(UTC) if deleted else None,
        deleted_by="setup" if deleted else None,
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    return device


@pytest.mark.asyncio
async def test_search_devices_filters_text_and_paginates(db_session: AsyncSession) -> None:
    await _device(db_session, "router-b")
    await _device(db_session, "router-a")
    await _device(db_session, "switch-a")

    response = await search_devices(
        _request(),
        db_session,
        page=1,
        per_page=1,
        include_deleted=False,
        q="router",
        site_id=None,
        include_site_descendants=False,
        provider_id=None,
        platform=None,
        vendor=None,
        sort_by="name",
        sort_dir="asc",
    )

    assert response.total == 2
    assert response.total_pages == 2
    assert [device.name for device in response.items] == ["router-a"]


@pytest.mark.asyncio
async def test_search_devices_filters_by_site_descendants_and_tags(
    db_session: AsyncSession,
) -> None:
    parent = await _site(db_session, "Prague")
    child = await _site(db_session, "Prague DC", parent_id=parent.id)
    other_site = await _site(db_session, "Berlin")
    parent_device = await _device(
        db_session,
        "edge-prg",
        site_id=parent.id,
        tags={"role": "core"},
    )
    child_device = await _device(
        db_session,
        "leaf-prg",
        site_id=child.id,
        tags={"role": "core"},
    )
    await _device(db_session, "edge-ber", site_id=other_site.id, tags={"role": "core"})
    await _device(db_session, "access-prg", site_id=child.id, tags={"role": "access"})

    response = await search_devices(
        _request("tag.role=core"),
        db_session,
        page=1,
        per_page=10,
        include_deleted=False,
        q=None,
        site_id=parent.id,
        include_site_descendants=True,
        provider_id=None,
        platform=None,
        vendor=None,
        sort_by="name",
        sort_dir="asc",
    )

    assert response.total == 2
    assert {device.id for device in response.items} == {parent_device.id, child_device.id}


@pytest.mark.asyncio
async def test_search_devices_filters_by_canonical_deep_object_tags(
    db_session: AsyncSession,
) -> None:
    core_device = await _device(db_session, "edge-core", tags={"role": "core"})
    await _device(db_session, "edge-access", tags={"role": "access"})

    response = await search_devices(
        _request("tags[role]=core"),
        db_session,
        page=1,
        per_page=10,
        include_deleted=False,
        q=None,
        site_id=None,
        include_site_descendants=False,
        provider_id=None,
        platform=None,
        vendor=None,
        sort_by="name",
        sort_dir="asc",
    )

    assert response.total == 1
    assert [device.id for device in response.items] == [core_device.id]


@pytest.mark.asyncio
async def test_select_matching_device_ids_truncates_to_limit(db_session: AsyncSession) -> None:
    first = await _device(db_session, "router-1", tags={"role": "core"})
    second = await _device(db_session, "router-2", tags={"role": "core"})
    await _device(db_session, "router-3", tags={"role": "core"})

    response = await select_matching_device_ids(
        _request("tag.role=core"),
        db_session,
        include_deleted=False,
        q="router",
        site_id=None,
        include_site_descendants=False,
        provider_id=None,
        platform=None,
        vendor=None,
        limit=2,
    )

    assert response.total == 3
    assert response.returned == 2
    assert response.truncated is True
    assert response.ids == [first.id, second.id]


async def _search_tags(db_session: AsyncSession, query: str) -> set:
    response = await search_devices(
        _request(query),
        db_session,
        page=1,
        per_page=10,
        include_deleted=False,
        q=None,
        site_id=None,
        include_site_descendants=False,
        provider_id=None,
        platform=None,
        vendor=None,
        sort_by="name",
        sort_dir="asc",
    )
    return {device.id for device in response.items}


@pytest.mark.asyncio
async def test_search_devices_matches_the_effective_tags_overlay_first(
    db_session: AsyncSession,
) -> None:
    """One tag rule: the local overlay wins per key, the provider's tags fill the rest.

    Matching either map would let a device show ``role=edge`` on its page and
    still be found by ``role=core``; the run form's picker and the local
    provider apply the same rule, so all three agree.
    """
    overlaid = await _device(
        db_session,
        "edge-1",
        provider_id="netbox:primary",
        tags={"role": "core", "site": "prg"},
        tags_local={"role": "edge", "rack": "r1"},
    )
    plain = await _device(db_session, "core-2", provider_id="netbox:primary", tags={"role": "core"})

    assert await _search_tags(db_session, "tags[role]=edge") == {overlaid.id}
    assert await _search_tags(db_session, "tags[role]=core") == {plain.id}
    assert await _search_tags(db_session, "tags[rack]=r1") == {overlaid.id}
    assert await _search_tags(db_session, "tags[site]=prg") == {overlaid.id}
    assert await _search_tags(db_session, "tag.role=edge") == {overlaid.id}


@pytest.mark.asyncio
async def test_search_devices_filters_by_sync_status(db_session: AsyncSession) -> None:
    """A device its provider stopped reporting is kept, marked stale, and filterable as such."""
    stale = await _device(db_session, "gone-1", provider_id="netbox:primary", sync_status="stale")
    seen = await _device(db_session, "seen-1", provider_id="netbox:primary")

    async def ids(**kwargs) -> set:
        response = await search_devices(
            _request(""),
            db_session,
            page=1,
            per_page=10,
            include_deleted=False,
            q=None,
            site_id=None,
            include_site_descendants=False,
            provider_id=None,
            platform=None,
            vendor=None,
            sort_by="name",
            sort_dir="asc",
            **kwargs,
        )
        return {device.id for device in response.items}

    assert await ids(sync_status="stale") == {stale.id}
    assert await ids(sync_status="active") == {seen.id}
    assert await ids() == {stale.id, seen.id}


@pytest.mark.asyncio
async def test_vendor_search_reads_inventory_attributes(db_session: AsyncSession) -> None:
    await _device(db_session, "edge-cisco", vendor="Cisco")
    await _device(db_session, "edge-juniper", vendor="Juniper")
    response = await search_devices(
        _request(),
        db_session,
        page=1,
        per_page=10,
        include_deleted=False,
        q=None,
        site_id=None,
        include_site_descendants=False,
        provider_id=None,
        platform=None,
        vendor="CIS",
        sort_by="vendor",
        sort_dir="asc",
    )
    assert response.total == 1
    assert response.items[0].name == "edge-cisco"
    assert response.items[0].attributes["vendor"] == "Cisco"
