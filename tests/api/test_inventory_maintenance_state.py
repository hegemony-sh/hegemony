# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Provider-supplied device lifecycle state: materialization and filtering.

A source of truth knows whether a device is offline, staged or decommissioning.
``DeviceDescriptor.maintenance_state`` carries that through, and the column is a
local marker too — so an absent provider opinion must not overwrite it.

``maintenance_state`` is new in inventory SDK 0.3.1. Core reads it with
``getattr`` so a host running an older provider wheel keeps working, and these
tests mirror that: the ones that need a provider to *declare* a state skip
against an SDK that has no such field, rather than failing. The SDK that CI
pins (``.github/plugin-pins.json``) carries the field, so there they run.
"""

from __future__ import annotations

from dataclasses import fields
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device
from apps.api.services.flow_interface.option_sources.inventory import (
    InventoryDevicesOptionSource,
)
from apps.api.services.inventory.materialization import (
    DeviceMaterializationResult,
    apply_maintenance_state_override,
    materialize_device_descriptors,
    provider_maintenance_state,
)
from hegemony_inventory_sdk import DeviceDescriptor, MaintenanceState

PROVIDER = "netbox:primary"

SDK_CARRIES_STATE = "maintenance_state" in {f.name for f in fields(DeviceDescriptor)}
needs_sdk_field = pytest.mark.skipif(
    not SDK_CARRIES_STATE,
    reason="inventory SDK predates DeviceDescriptor.maintenance_state (added in 0.3.1)",
)


def _descriptor(external_id: str, state: Any = None) -> DeviceDescriptor:
    """Build a descriptor, declaring a lifecycle state only when the SDK has the field.

    The kwargs go in through a mapping on purpose: naming ``maintenance_state``
    at the call site would fail static type checking against an older SDK, which
    is exactly the version CI resolves today.
    """
    kwargs: dict[str, Any] = {
        "provider_id": PROVIDER,
        "external_id": external_id,
        "name": external_id,
        "mgmt_host": "192.0.2.10",
    }
    if state is not None and SDK_CARRIES_STATE:
        kwargs["maintenance_state"] = state
    return DeviceDescriptor(**kwargs)


async def _materialize(
    db: AsyncSession, *descriptors: DeviceDescriptor
) -> DeviceMaterializationResult:
    result = await materialize_device_descriptors(
        list(descriptors), db, selector_type="provider_sync", selector_index=0
    )
    await db.commit()
    return result


async def _row(db: AsyncSession, external_id: str) -> Device:
    return (
        await db.execute(
            select(Device).where(Device.provider_id == PROVIDER, Device.external_id == external_id)
        )
    ).scalar_one()


async def _state(db: AsyncSession, external_id: str) -> str:
    return (await _row(db, external_id)).maintenance_state.value


@needs_sdk_field
@pytest.mark.asyncio
async def test_provider_state_lands_on_the_device(db_session: AsyncSession) -> None:
    await _materialize(
        db_session,
        _descriptor("offline-1", MaintenanceState.DISABLED),
        _descriptor("staged-1", MaintenanceState.MAINTENANCE),
        _descriptor("live-1", MaintenanceState.ACTIVE),
    )

    assert await _state(db_session, "offline-1") == "disabled"
    assert await _state(db_session, "staged-1") == "maintenance"
    assert await _state(db_session, "live-1") == "active"


@pytest.mark.asyncio
async def test_a_device_without_a_provider_opinion_defaults_to_active(
    db_session: AsyncSession,
) -> None:
    await _materialize(db_session, _descriptor("plain-1"))

    assert await _state(db_session, "plain-1") == "active"


@needs_sdk_field
@pytest.mark.asyncio
async def test_an_absent_provider_opinion_does_not_clobber_an_existing_state(
    db_session: AsyncSession,
) -> None:
    """The column is a local marker as well as a provider signal.

    A provider that stops reporting a status — or one whose status is unmapped —
    must leave whatever the row already had alone.
    """
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))
    assert await _state(db_session, "router-1") == "disabled"

    await _materialize(db_session, _descriptor("router-1"))

    assert await _state(db_session, "router-1") == "disabled"


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_changed_provider_opinion_wins(db_session: AsyncSession) -> None:
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.ACTIVE))

    assert await _state(db_session, "router-1") == "active"


@needs_sdk_field
@pytest.mark.asyncio
async def test_device_option_source_filters_by_maintenance_state(
    db_session: AsyncSession,
) -> None:
    """The run-form device picker can exclude devices the source says are not in service."""
    await _materialize(
        db_session,
        _descriptor("live-1", MaintenanceState.ACTIVE),
        _descriptor("offline-1", MaintenanceState.DISABLED),
    )
    source = InventoryDevicesOptionSource()

    clauses = source._filter_clauses({"maintenance_state": "active"}, "sqlite")
    assert clauses is not None
    active_only = (await db_session.execute(select(Device).where(*clauses))).scalars().all()

    assert [device.external_id for device in active_only] == ["live-1"]


@pytest.mark.asyncio
async def test_device_option_source_fails_closed_on_an_unknown_state(
    db_session: AsyncSession,
) -> None:
    """An unknown state is malformed input, handled like every other bad filter."""
    source = InventoryDevicesOptionSource()

    assert source._filter_clauses({"maintenance_state": "quarantined"}, "sqlite") is None


@pytest.mark.asyncio
async def test_a_locally_set_state_survives_a_provider_with_no_opinion(
    db_session: AsyncSession,
) -> None:
    """The case for keeping this out of the upsert.

    A provider that has no opinion about lifecycle must not reset a row's state
    to active on the next sync. Applying the state in the upsert's ``set_`` could
    not express this: ``excluded`` is never NULL for a NOT NULL column, so a
    coalesce against it always took the provider's value.
    """
    await _materialize(db_session, _descriptor("router-1"))
    await db_session.execute(
        update(Device)
        .where(Device.provider_id == PROVIDER, Device.external_id == "router-1")
        .values(maintenance_state=MaintenanceState.MAINTENANCE)
    )
    await db_session.commit()

    await _materialize(db_session, _descriptor("router-1"))

    assert await _state(db_session, "router-1") == "maintenance"


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_local_override_outranks_the_provider_until_cleared(
    db_session: AsyncSession,
) -> None:
    """Who owns ``maintenance_state``: the override while it stands, the provider otherwise.

    An operator forces a device the provider reports as in maintenance back to
    active. The provider then moves it to disabled: the effective state stays
    active, the provider's opinion is stamped beside it, and the sync counts no
    transition (nothing moved). Clearing the override puts the stamped opinion
    back at once; the next sync then owns the column again and its next change
    is counted.
    """
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.MAINTENANCE))
    row = await _row(db_session, "router-1")
    apply_maintenance_state_override(row, MaintenanceState.ACTIVE)
    await db_session.commit()
    assert await _state(db_session, "router-1") == "active"

    result = await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))

    row = await _row(db_session, "router-1")
    await db_session.refresh(row)
    assert row.maintenance_state.value == "active"
    assert row.maintenance_state_override == "active"
    assert row.descriptive["provider_maintenance_state"] == "disabled"
    assert provider_maintenance_state(row) == MaintenanceState.DISABLED
    assert result.devices_maintenance_by_state == {}
    assert result.devices_maintenance_changed == 0

    apply_maintenance_state_override(row, None)
    await db_session.commit()
    assert row.maintenance_state_override is None
    assert await _state(db_session, "router-1") == "disabled"

    result = await _materialize(db_session, _descriptor("router-1", MaintenanceState.MAINTENANCE))
    assert await _state(db_session, "router-1") == "maintenance"
    assert result.devices_maintenance_by_state == {"maintenance": 1}


@pytest.mark.asyncio
async def test_clearing_an_override_without_a_provider_opinion_falls_back_to_active(
    db_session: AsyncSession,
) -> None:
    await _materialize(db_session, _descriptor("router-1"))
    row = await _row(db_session, "router-1")
    assert row.descriptive["provider_maintenance_state"] is None

    apply_maintenance_state_override(row, MaintenanceState.DISABLED)
    await db_session.commit()
    assert await _state(db_session, "router-1") == "disabled"
    assert row.maintenance_state_override == "disabled"

    apply_maintenance_state_override(row, None)
    await db_session.commit()
    assert await _state(db_session, "router-1") == "active"
    assert row.maintenance_state_override is None


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_sync_counts_existing_devices_whose_state_it_changed(
    db_session: AsyncSession,
) -> None:
    """The audit entry has to be able to say a provider moved N devices.

    Without a count, an operator reading ``entity.synced`` sees add/update/stale
    numbers and no sign that a provider just flipped live devices to ``disabled``.
    """
    await _materialize(
        db_session,
        _descriptor("router-1", MaintenanceState.ACTIVE),
        _descriptor("router-2", MaintenanceState.ACTIVE),
    )

    result = await _materialize(
        db_session,
        _descriptor("router-1", MaintenanceState.DISABLED),
        _descriptor("router-2", MaintenanceState.MAINTENANCE),
    )

    assert result.devices_maintenance_changed == 2


@needs_sdk_field
@pytest.mark.asyncio
async def test_the_count_is_broken_down_by_the_state_devices_moved_to(
    db_session: AsyncSession,
) -> None:
    """A total cannot answer the question the audit entry exists for.

    "3 devices changed" does not say whether any of them was flipped to
    ``disabled`` by the upstream system -- which is the change an auditor is
    looking for, and the one the docstring on the pass itself calls out. The
    grouping is already built to drive the updates, so the breakdown is free.
    """
    await _materialize(
        db_session,
        _descriptor("router-1", MaintenanceState.ACTIVE),
        _descriptor("router-2", MaintenanceState.ACTIVE),
        _descriptor("router-3", MaintenanceState.ACTIVE),
    )

    result = await _materialize(
        db_session,
        _descriptor("router-1", MaintenanceState.DISABLED),
        _descriptor("router-2", MaintenanceState.DISABLED),
        _descriptor("router-3", MaintenanceState.MAINTENANCE),
    )

    assert result.devices_maintenance_by_state == {"disabled": 2, "maintenance": 1}
    # The total stays consistent with the breakdown because it is derived from it.
    assert result.devices_maintenance_changed == 3


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_state_nothing_moved_to_is_absent_rather_than_zero(
    db_session: AsyncSession,
) -> None:
    """The entry should read as what happened, not as a census of the enum.

    A provider re-reporting the states its devices already hold must produce an
    empty breakdown, not ``{"active": 0, "disabled": 0}`` -- an auditor scanning
    for a state name would otherwise find one in every sync that changed nothing.
    """
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))

    again = await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))

    assert again.devices_maintenance_by_state == {}


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_state_the_device_already_holds_is_not_counted(db_session: AsyncSession) -> None:
    """Counting matched rows instead of changed ones would report a standing fleet.

    A provider re-reports the same states on every sync, so a count of rows the
    UPDATE *matched* would claim the whole fleet moved every half hour and make
    the number useless for spotting the sync that actually changed something.
    """
    await _materialize(db_session, _descriptor("router-1", MaintenanceState.ACTIVE))
    first = await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))
    assert first.devices_maintenance_changed == 1

    again = await _materialize(db_session, _descriptor("router-1", MaintenanceState.DISABLED))

    assert again.devices_maintenance_changed == 0
    assert await _state(db_session, "router-1") == "disabled"


@needs_sdk_field
@pytest.mark.asyncio
async def test_a_newly_discovered_device_is_not_counted_as_a_change(
    db_session: AsyncSession,
) -> None:
    """A device that arrives already disabled is an addition, not a transition.

    Its state comes from the insert, so this pass has nothing to correct. The
    row is reported as ``items_added``; counting it here as well would double-
    report it and blur the one thing the counter exists to show — a device that
    *was* one thing and is now another.
    """
    result = await _materialize(db_session, _descriptor("offline-1", MaintenanceState.DISABLED))

    assert result.devices_maintenance_changed == 0
    assert await _state(db_session, "offline-1") == "disabled"


@pytest.mark.asyncio
async def test_a_provider_with_no_opinion_changes_nothing(db_session: AsyncSession) -> None:
    """No declared state means no write, and therefore nothing to report."""
    result = await _materialize(db_session, _descriptor("plain-1"))

    assert result.devices_maintenance_changed == 0
