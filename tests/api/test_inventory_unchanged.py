# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A sync rewrites only what changed: unchanged rows are detected and left alone.

Every pass used to stamp a wall-clock ``last_seen_at`` into the descriptive JSON,
so every row differed on every sync, ``updated`` meant "pre-existing" and
``items_unchanged`` was always 0. A content hash over the provider-owned
columns now says whether a row has anything to rewrite.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryObject
from apps.api.services.inventory.materialization import (
    CONTENT_HASH_KEY,
    materialize_device_descriptors,
)
from apps.api.services.inventory.object_store import materialize_objects
from hegemony_inventory_sdk import DeviceDescriptor, ObjectDescriptor, SiteRef

PROVIDER = "netbox:primary"


def _device(index: int, *, version: str = "1", site: SiteRef | None = None) -> DeviceDescriptor:
    return DeviceDescriptor(
        provider_id=PROVIDER,
        external_id=f"dev-{index}",
        name=f"dev-{index}",
        mgmt_host="192.0.2.1",
        attributes={"current_version": version},
        site=site,
        tags={"role": "core"},
    )


def _object(index: int, *, name: str | None = None) -> ObjectDescriptor:
    return ObjectDescriptor(
        provider_id=PROVIDER,
        object_type="ip_prefix",
        external_id=f"p-{index}",
        name=name or f"10.0.{index}.0/24",
        attributes={"prefix": name or f"10.0.{index}.0/24"},
    )


async def _materialize(db: AsyncSession, descriptors, sites=None):
    result = await materialize_device_descriptors(
        descriptors, db, sites=sites, selector_type="provider_auto_sync", selector_index=0
    )
    await db.commit()
    return result


async def _rows(db: AsyncSession) -> dict[str, Device]:
    rows = (await db.execute(select(Device).where(Device.provider_id == PROVIDER))).scalars()
    return {str(row.external_id): row for row in rows}


@pytest.mark.asyncio
async def test_a_second_identical_pass_updates_nothing(db_session: AsyncSession) -> None:
    site = SiteRef(provider_id=PROVIDER, external_id="site-1", name="Site 1")
    descriptors = [_device(index, site=site) for index in range(5)]

    first = await _materialize(db_session, descriptors, sites=[site])
    assert (first.created_count, first.updated_count, first.unchanged_count) == (5, 0, 0)
    before = {key: row.updated_at for key, row in (await _rows(db_session)).items()}
    for row in (await _rows(db_session)).values():
        assert CONTENT_HASH_KEY in row.descriptive
        assert "last_seen_at" not in row.descriptive

    second = await _materialize(db_session, [_device(i, site=site) for i in range(5)], sites=[site])
    assert (second.created_count, second.updated_count, second.unchanged_count) == (0, 0, 5)
    # Unchanged rows are still the sync's rows: they are returned for the
    # restore/touch pass and as resolved targets.
    assert len(second.device_ids) == 5
    assert len(second.resolved_targets) == 5
    # Nothing was rewritten: the ORM's onupdate hook did not fire on any row.
    assert {key: row.updated_at for key, row in (await _rows(db_session)).items()} == before


@pytest.mark.asyncio
async def test_a_changed_row_is_the_only_one_updated(db_session: AsyncSession) -> None:
    await _materialize(db_session, [_device(index) for index in range(3)])

    result = await _materialize(db_session, [_device(0, version="2"), _device(1), _device(2)])

    assert (result.created_count, result.updated_count, result.unchanged_count) == (0, 1, 2)
    rows = await _rows(db_session)
    assert rows["dev-0"].attributes["current_version"] == "2"
    assert rows["dev-1"].attributes["current_version"] == "1"


@pytest.mark.asyncio
async def test_a_re_parented_device_counts_as_changed(db_session: AsyncSession) -> None:
    site_a = SiteRef(provider_id=PROVIDER, external_id="a", name="A")
    site_b = SiteRef(provider_id=PROVIDER, external_id="b", name="B")
    await _materialize(db_session, [_device(0, site=site_a)], sites=[site_a, site_b])

    result = await _materialize(db_session, [_device(0, site=site_b)], sites=[site_a, site_b])

    assert (result.updated_count, result.unchanged_count) == (1, 0)


@pytest.mark.asyncio
async def test_a_soft_deleted_row_that_reappears_unchanged_is_restored(
    db_session: AsyncSession,
) -> None:
    """Deletion markers stay out of the hash, so the upsert still restores the row."""
    await _materialize(db_session, [_device(0)])
    row = (await _rows(db_session))["dev-0"]
    row.deleted_at = datetime.now(UTC) - timedelta(days=1)
    row.deleted_by = "operator"
    await db_session.commit()

    result = await _materialize(db_session, [_device(0)])

    assert (result.created_count, result.updated_count, result.unchanged_count) == (0, 1, 0)
    row = (await _rows(db_session))["dev-0"]
    assert row.deleted_at is None
    assert row.deleted_by is None


@pytest.mark.asyncio
async def test_objects_detect_unchanged_rows_the_same_way(db_session: AsyncSession) -> None:
    first = await materialize_objects("ip_prefix", [_object(i) for i in range(4)], db_session)
    await db_session.commit()
    assert (first.created_count, first.updated_count, first.unchanged_count) == (4, 0, 0)

    second = await materialize_objects("ip_prefix", [_object(i) for i in range(4)], db_session)
    await db_session.commit()
    assert (second.created_count, second.updated_count, second.unchanged_count) == (0, 0, 4)
    assert len(second.object_ids) == 4

    third = await materialize_objects(
        "ip_prefix", [_object(0, name="changed")] + [_object(i) for i in range(1, 4)], db_session
    )
    await db_session.commit()
    assert (third.created_count, third.updated_count, third.unchanged_count) == (0, 1, 3)
    rows = {
        row.external_id: row
        for row in (await db_session.execute(select(InventoryObject))).scalars()
    }
    assert rows["p-0"].name == "changed"
    assert CONTENT_HASH_KEY in rows["p-1"].descriptive
