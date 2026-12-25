# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bulk inventory statements stay under asyncpg's 32,767-bind ceiling.

asyncpg rejects any statement carrying more binds than that, and a multi-row
upsert spends one bind per column per row, so one unpaged ``INSERT`` topped out
around 1,365 devices and a larger provider failed every interval as a bare
``INTERNAL_ERROR``. Every bulk statement now runs in pages. These tests pin the
page sizes against the statements as compiled for asyncpg, and drive the page
loops on SQLite with the sizes shrunk so a page boundary falls inside a small
fleet. A PostgreSQL-only case, gated on ``HEGEMONY_TEST_DATABASE_URL``, runs the
real upserts past the old ceiling.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.dialects.postgresql import asyncpg as asyncpg_dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import Device, InventoryObject, Organization, Site
from apps.api.services.inventory import paging
from apps.api.services.inventory.materialization import (
    _device_row_values,
    _site_row_values,
    device_upsert_statement,
    materialize_device_descriptors,
    site_upsert_statement,
)
from apps.api.services.inventory.object_store import (
    _row_values,
    materialize_objects,
    object_upsert_statement,
    restore_objects,
)
from apps.api.services.inventory.sync import _restore_and_touch, _restore_and_touch_sites
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG, current_org_id
from hegemony_inventory_sdk import DeviceDescriptor, ObjectDescriptor, SiteRef

ASYNCPG_BIND_LIMIT = 32767
PROVIDER = "netbox:paged"
ORG = uuid4()


def _device(index: int, *, site: SiteRef | None = None, version: str = "1") -> DeviceDescriptor:
    return DeviceDescriptor(
        provider_id=PROVIDER,
        external_id=f"dev-{index}",
        name=f"dev-{index}",
        mgmt_host="192.0.2.1",
        site=site,
        attributes={"current_version": version},
    )


def _site(index: int, *, parent: str | None = None, name: str | None = None) -> SiteRef:
    return SiteRef(
        provider_id=PROVIDER,
        external_id=f"site-{index}",
        name=name or f"site {index}",
        parent_external_id=parent,
    )


def _object(index: int, *, name: str | None = None) -> ObjectDescriptor:
    return ObjectDescriptor(
        provider_id=PROVIDER,
        object_type="ip_prefix",
        external_id=f"prefix-{index}",
        name=name or f"10.{index // 256}.{index % 256}.0/24",
    )


def _binds(statement: Any) -> int:
    """How many positional binds asyncpg would receive for ``statement``."""
    compiled = statement.compile(
        dialect=asyncpg_dialect.dialect(), compile_kwargs={"render_postcompile": True}
    )
    return len(compiled.positiontup)


_UPSERTS: list[tuple[str, Callable[[int], Any]]] = [
    (
        "device",
        lambda n: device_upsert_statement(
            [_device_row_values(_device(i), {}, org_id=ORG) for i in range(n)]
        ),
    ),
    (
        "site",
        lambda n: site_upsert_statement([_site_row_values(_site(i), org_id=ORG) for i in range(n)]),
    ),
    (
        "object",
        lambda n: object_upsert_statement(
            [
                _row_values("ip_prefix", _object(i), external_id=f"prefix-{i}", org_id=ORG)
                for i in range(n)
            ]
        ),
    ),
]


@pytest.mark.parametrize(("label", "build"), _UPSERTS, ids=[label for label, _ in _UPSERTS])
def test_one_upsert_page_fits_under_the_asyncpg_bind_ceiling(
    label: str, build: Callable[[int], Any]
) -> None:
    """Pins UPSERT_PAGE_ROWS against the widest row each upsert can carry.

    Two compilations give the per-row cost and the fixed cost (the ``SET``
    literals that do not scale with rows), so a column added to any of the three
    tables fails this test instead of the next large sync.
    """
    one, two = _binds(build(1)), _binds(build(2))
    per_row = two - one
    fixed = one - per_row
    assert per_row > 0
    assert fixed + per_row * paging.UPSERT_PAGE_ROWS <= ASYNCPG_BIND_LIMIT, (
        f"{label}: {per_row} binds per row puts a {paging.UPSERT_PAGE_ROWS}-row page "
        f"over asyncpg's {ASYNCPG_BIND_LIMIT}-bind limit"
    )


def test_one_key_page_fits_under_the_asyncpg_bind_ceiling() -> None:
    """The widest key lookup is the three-column object key; pins KEY_PAGE_ROWS."""
    keys = [("ip_prefix", PROVIDER, f"prefix-{i}") for i in range(paging.KEY_PAGE_ROWS)]
    statement = select(InventoryObject.id).where(
        tuple_(
            InventoryObject.object_type,
            InventoryObject.provider_id,
            InventoryObject.external_id,
        ).in_(keys)
    )
    assert _binds(statement) == 3 * paging.KEY_PAGE_ROWS
    assert _binds(statement) <= ASYNCPG_BIND_LIMIT


def test_pages_slices_in_order_and_keeps_the_remainder() -> None:
    assert list(paging.pages(range(7), 3)) == [[0, 1, 2], [3, 4, 5], [6]]
    assert list(paging.pages([], 3)) == []
    with pytest.raises(ValueError, match="positive"):
        list(paging.pages([1], 0))


@pytest.fixture
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink both page sizes so a few hundred rows span several pages."""
    monkeypatch.setattr(paging, "UPSERT_PAGE_ROWS", 100)
    monkeypatch.setattr(paging, "KEY_PAGE_ROWS", 100)


@pytest.mark.asyncio
@pytest.mark.usefixtures("small_pages")
async def test_device_and_site_page_loops_merge_every_page(db_session: AsyncSession) -> None:
    """Every paged lookup must union its pages, or counts and links go wrong.

    With 100-key pages, 301 devices and 250 sites cross a page boundary in the
    existing-key lookups, the parent-link pass, the site-id lookup and the
    restore passes. A page loop that returned only its last page would report
    the second pass as mostly *created* and leave most sites without a parent.
    """
    root = _site(0)
    sites = [root] + [_site(i, parent=root.external_id) for i in range(1, 250)]
    descriptors = [_device(i, site=sites[i % len(sites)]) for i in range(301)]

    first = await materialize_device_descriptors(
        descriptors, db_session, sites=sites, selector_type="provider_auto_sync", selector_index=0
    )
    assert (first.created_count, first.updated_count) == (301, 0)
    assert (first.site_created_count, first.site_updated_count) == (250, 0)
    assert len(first.device_ids) == 301
    assert len(first.site_ids) == 250

    root_id = (
        await db_session.execute(select(Site.id).where(Site.external_id == root.external_id))
    ).scalar_one()
    parents = (
        await db_session.execute(select(Site.parent_id).where(Site.external_id != root.external_id))
    ).scalars()
    assert list(parents) == [root_id] * 249

    # Every site but the root moves on; one of them only by losing its parent.
    changed = [
        root,
        _site(1),
        *(_site(i, parent=root.external_id, name=f"renamed {i}") for i in range(2, 250)),
    ]
    second = await materialize_device_descriptors(
        [_device(i, site=changed[i % len(changed)], version="2") for i in range(301)],
        db_session,
        sites=changed,
        selector_type="provider_auto_sync",
        selector_index=0,
    )
    assert (second.created_count, second.updated_count) == (0, 301)
    assert (second.site_created_count, second.site_updated_count) == (0, 249)

    # A site sent as it is stored is neither created nor updated.
    third = await materialize_device_descriptors(
        [], db_session, sites=changed, selector_type="provider_auto_sync", selector_index=0
    )
    assert (third.site_created_count, third.site_updated_count) == (0, 0)
    assert third.site_ids == second.site_ids

    # The restore passes page their id lists too: mark everything stale, then
    # restore through the same ids the materialization returned.
    await db_session.execute(update(Device).values(sync_status="stale"))
    await db_session.execute(update(Site).values(sync_status="stale"))
    seen_at = datetime.now(UTC)
    assert await _restore_and_touch(db_session, PROVIDER, second.device_ids, seen_at) == 301
    assert await _restore_and_touch_sites(db_session, PROVIDER, second.site_ids, seen_at) == 250
    device_statuses = (await db_session.execute(select(Device.sync_status))).scalars().all()
    site_statuses = (await db_session.execute(select(Site.sync_status))).scalars().all()
    assert set(device_statuses) == {"active"} and len(device_statuses) == 301
    assert set(site_statuses) == {"active"} and len(site_statuses) == 250


@pytest.mark.asyncio
async def test_a_parent_listed_later_counts_the_child_as_updated(db_session: AsyncSession) -> None:
    """The child's own columns stay as stored; only its link to the parent changes."""
    child, parent = _site(1, parent="site-2"), _site(2)
    for sites, counts in (([child], (1, 0)), ([child, parent], (1, 1)), ([child, parent], (0, 0))):
        result = await materialize_device_descriptors(
            [], db_session, sites=sites, selector_type="provider_auto_sync", selector_index=0
        )
        assert (result.site_created_count, result.site_updated_count) == counts


@pytest.mark.asyncio
@pytest.mark.usefixtures("small_pages")
async def test_object_page_loops_merge_every_page(db_session: AsyncSession) -> None:
    first = await materialize_objects("ip_prefix", [_object(i) for i in range(301)], db_session)
    assert (first.created_count, first.updated_count) == (301, 0)
    assert len(first.object_ids) == 301

    second = await materialize_objects(
        "ip_prefix", [_object(i, name=f"changed-{i}") for i in range(301)], db_session
    )
    assert (second.created_count, second.updated_count) == (0, 301)

    await db_session.execute(update(InventoryObject).values(sync_status="stale"))
    assert await restore_objects(db_session, second.object_ids, datetime.now(UTC)) == 301
    statuses = (await db_session.execute(select(InventoryObject.sync_status))).scalars().all()
    assert set(statuses) == {"active"} and len(statuses) == 301


# ---------------------------------------------------------------------------
# PostgreSQL only: the real multi-row upserts, past the old ceiling.
# ---------------------------------------------------------------------------

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
_PG_OBJECTS = 3000
_PG_DEVICES = 2000

pytestmark_pg = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)


async def _pg_cleanup(session: AsyncSession, *, created_org: bool) -> None:
    await session.execute(delete(Device).where(Device.provider_id == PROVIDER))
    await session.execute(delete(Site).where(Site.provider_id == PROVIDER))
    await session.execute(delete(InventoryObject).where(InventoryObject.provider_id == PROVIDER))
    if created_org:
        await session.execute(delete(Organization).where(Organization.id == DEFAULT_ORG_ID))
    await session.commit()


@pytestmark_pg
@pytest.mark.asyncio
async def test_postgresql_upserts_past_the_old_bind_ceiling() -> None:
    """2,000 devices and 3,000 objects in one pass: the sizes that used to fail.

    Before paging, 24 binds a device row meant asyncpg refused the device
    upsert at about 1,365 rows and the object upsert at about 2,047; this
    pass ran as ``INTERNAL_ERROR`` every interval.
    """
    engine = create_async_engine(_PG_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    token = current_org_id.set(DEFAULT_ORG_ID)
    created_org = False
    try:
        async with factory() as session:
            if await session.get(Organization, DEFAULT_ORG_ID) is None:
                session.add(
                    Organization(
                        id=DEFAULT_ORG_ID,
                        slug=DEFAULT_ORG_SLUG,
                        name=DEFAULT_ORG_NAME,
                        is_active=True,
                    )
                )
                await session.commit()
                created_org = True
            await _pg_cleanup(session, created_org=False)

            sites = [_site(0)] + [_site(i, parent="site-0") for i in range(1, 40)]
            devices = [_device(i, site=sites[i % len(sites)]) for i in range(_PG_DEVICES)]
            result = await materialize_device_descriptors(
                devices, session, sites=sites, selector_type="provider_auto_sync", selector_index=0
            )
            objects = await materialize_objects(
                "ip_prefix", [_object(i) for i in range(_PG_OBJECTS)], session
            )
            seen_at = datetime.now(UTC)
            await _restore_and_touch(session, PROVIDER, result.device_ids, seen_at)
            await _restore_and_touch_sites(session, PROVIDER, result.site_ids, seen_at)
            await restore_objects(session, objects.object_ids, seen_at)
            await session.commit()

            assert (result.created_count, result.updated_count) == (_PG_DEVICES, 0)
            assert len(result.device_ids) == _PG_DEVICES
            assert (objects.created_count, objects.updated_count) == (_PG_OBJECTS, 0)
            assert len(objects.object_ids) == _PG_OBJECTS

            again = await materialize_device_descriptors(
                [_device(i, site=sites[i % len(sites)], version="2") for i in range(_PG_DEVICES)],
                session,
                sites=sites,
                selector_type="provider_auto_sync",
                selector_index=0,
            )
            objects_again = await materialize_objects(
                "ip_prefix", [_object(i, name=f"changed-{i}") for i in range(_PG_OBJECTS)], session
            )
            await session.commit()
            assert (again.created_count, again.updated_count) == (0, _PG_DEVICES)
            assert (again.site_created_count, again.site_updated_count) == (0, 0)
            assert (objects_again.created_count, objects_again.updated_count) == (0, _PG_OBJECTS)
            versions = (
                await session.execute(
                    select(Device.attributes["current_version"].as_string()).where(
                        Device.provider_id == PROVIDER
                    )
                )
            ).scalars()
            assert set(versions) == {"2"}

            await _pg_cleanup(session, created_org=created_org)
    finally:
        current_org_id.reset(token)
        await engine.dispose()
