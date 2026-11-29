# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``devices.tags_local`` is a local overlay, so a provider sync must not write it.

``Device.tags`` holds what the inventory provider reports. ``Device.tags_local``
was added beside it, in the same migration as the provider columns, to hold an
operator's own annotations. The sync wrote its tags into *both* on every pass,
which made the overlay a mirror that was overwritten every 30 minutes -- so
there was nowhere to record a local fact about a provider-sourced device, and
the column had no meaning of its own.

These tests pin the contract the fix establishes: the sync refreshes ``tags``
and never touches ``tags_local``, in either dialect path.

The PostgreSQL ``ON CONFLICT DO UPDATE`` path is the one that actually runs in
production and the one this suite never executes, because the tests run on
SQLite. It is pinned here through :func:`device_upsert_refresh` instead, which
exists to make that mapping assertable.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device
from apps.api.services.inventory.materialization import (
    DEVICE_UPSERT_UNTOUCHED_COLUMNS,
    _device_row_values,
    device_upsert_refresh,
    materialize_device_descriptors,
)
from hegemony_inventory_sdk import DeviceDescriptor

PROVIDER = "netbox:primary"


def _descriptor(external_id: str, tags: dict[str, str] | None = None) -> DeviceDescriptor:
    """Build a provider descriptor carrying the given tags."""
    return DeviceDescriptor(
        provider_id=PROVIDER,
        external_id=external_id,
        name=external_id,
        mgmt_host="192.0.2.10",
        tags=dict(tags or {}),
    )


async def _sync(db: AsyncSession, *descriptors: DeviceDescriptor) -> None:
    """Materialize descriptors the way the provider sync job does."""
    await materialize_device_descriptors(
        list(descriptors), db, selector_type="provider_sync", selector_index=0
    )
    await db.commit()


async def _row(db: AsyncSession, external_id: str) -> Device:
    """Read back the device this provider materialized for ``external_id``."""
    return (
        await db.execute(
            select(Device).where(Device.provider_id == PROVIDER, Device.external_id == external_id)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_newly_synced_provider_device_has_an_empty_overlay(
    db_session: AsyncSession,
) -> None:
    """The provider's tags land in ``tags`` only; the overlay starts empty.

    Seeding the overlay from the provider would be the same bug one step later:
    the copy would then be frozen, and every reader that prefers the overlay
    would keep showing it after the provider renamed the tag.
    """
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))

    row = await _row(db_session, "dev-1")
    assert row.tags == {"site": "ams01"}
    assert row.tags_local == {}


@pytest.mark.asyncio
async def test_a_local_annotation_survives_a_provider_resync(db_session: AsyncSession) -> None:
    """The regression this fix exists for: an operator's overlay is durable."""
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))

    row = await _row(db_session, "dev-1")
    row.tags_local = {"owner": "network-team", "ticket": "NET-4711"}
    await db_session.commit()

    # Two more passes, as the maintenance job would run them.
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))

    row = await _row(db_session, "dev-1")
    assert row.tags_local == {"owner": "network-team", "ticket": "NET-4711"}


@pytest.mark.asyncio
async def test_provider_tags_stay_fresh_while_the_overlay_is_left_alone(
    db_session: AsyncSession,
) -> None:
    """Renaming a tag upstream updates ``tags`` and does not disturb the overlay."""
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))
    row = await _row(db_session, "dev-1")
    row.tags_local = {"owner": "network-team"}
    await db_session.commit()

    await _sync(db_session, _descriptor("dev-1", {"site": "ams02", "tier": "edge"}))

    row = await _row(db_session, "dev-1")
    assert row.tags == {"site": "ams02", "tier": "edge"}
    assert row.tags_local == {"owner": "network-team"}


@pytest.mark.asyncio
async def test_a_cleared_overlay_is_not_reseeded_from_the_provider(
    db_session: AsyncSession,
) -> None:
    """Failure path: empty means "no local annotation", not "fill me in".

    A COALESCE-style rule that re-seeded an empty overlay would make it
    impossible to clear one -- the next sync would put the mirror straight back.
    """
    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))
    row = await _row(db_session, "dev-1")
    row.tags_local = {"owner": "network-team"}
    await db_session.commit()

    row = await _row(db_session, "dev-1")
    row.tags_local = {}
    await db_session.commit()

    await _sync(db_session, _descriptor("dev-1", {"site": "ams01"}))

    row = await _row(db_session, "dev-1")
    assert row.tags_local == {}


@pytest.mark.asyncio
async def test_the_role_a_provider_reports_lands_in_tags_not_the_overlay(
    db_session: AsyncSession,
) -> None:
    """``_descriptor_tags`` synthesizes a ``role`` key; it is provider truth."""
    descriptor = DeviceDescriptor(
        provider_id=PROVIDER,
        external_id="dev-role",
        name="dev-role",
        mgmt_host="192.0.2.11",
        role="core",
    )
    await _sync(db_session, descriptor)

    row = await _row(db_session, "dev-role")
    assert row.tags == {"role": "core"}
    assert row.tags_local == {}


def test_the_postgresql_upsert_never_refreshes_the_overlay() -> None:
    """Pins the production path the SQLite suite cannot execute.

    A column absent from ``ON CONFLICT DO UPDATE SET`` keeps its stored value,
    so ``tags_local`` being absent here *is* the update-path fix.
    """
    refreshed = set(device_upsert_refresh(pg_insert(Device).excluded))

    assert "tags_local" not in refreshed
    assert "tags" in refreshed


def test_every_device_column_is_either_refreshed_or_deliberately_untouched() -> None:
    """No column may be forgotten by accident.

    A new column added to ``Device`` fails this test until somebody decides,
    explicitly, whether a provider re-sync owns it. That is the whole point:
    ``tags_local`` was refreshed for no better reason than that it sat next to
    ``tags`` in the same dict.
    """
    refreshed = set(device_upsert_refresh(pg_insert(Device).excluded))
    columns = {column.name for column in Device.__table__.columns}

    assert refreshed & DEVICE_UPSERT_UNTOUCHED_COLUMNS == set()
    assert refreshed | DEVICE_UPSERT_UNTOUCHED_COLUMNS == columns


def test_a_new_provider_row_on_postgresql_does_not_seed_the_overlay() -> None:
    """Pins the INSERT half of the PostgreSQL upsert, beside the SET half above.

    The SQLite branch never builds a row through ``_device_row_values`` -- it
    constructs ``Device`` directly -- so without this a ``"tags_local": tags``
    slipped back into that dict would re-seed the mirror on every newly
    discovered provider device in production while the whole suite stayed
    green.
    """
    descriptor = DeviceDescriptor(
        provider_id=PROVIDER,
        external_id="dev-new",
        name="dev-new",
        mgmt_host="192.0.2.12",
        tags={"env": "prod"},
    )

    values = _device_row_values(descriptor, {}, org_id=uuid4())

    assert "tags_local" not in values
    assert values["tags"] == {"env": "prod"}
