# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PATCH /devices/{id}/overlay: the one write a provider-sourced device accepts.

It touches exactly the operator-owned columns (the tag overlay and the
maintenance-state override), which a provider sync never writes, so what an
operator sets survives every later sync; provider truth stays read-only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, Device
from apps.api.routers.devices import (
    DEVICE_OVERLAY_COLUMNS,
    update_device,
    update_device_overlay,
)
from apps.api.schemas import DeviceOverlayUpdate, DeviceUpdate
from apps.api.services.inventory.materialization import (
    DEVICE_UPSERT_UNTOUCHED_COLUMNS,
    materialize_device_descriptors,
)
from hegemony_inventory_sdk import DeviceDescriptor, MaintenanceState
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx

PROVIDER = "netbox:primary"


@pytest.fixture
def principal() -> Principal:
    return Principal(
        sub="noc-engineer",
        username="noc",
        realm_roles=["operator"],
        client_roles=["operator"],
    )


def _descriptor(
    state: MaintenanceState | None = None, tags: dict | None = None
) -> DeviceDescriptor:
    kwargs: dict[str, Any] = {
        "provider_id": PROVIDER,
        "external_id": "nb-1",
        "name": "netbox-router",
        "mgmt_host": "192.0.2.10",
        "tags": tags if tags is not None else {"role": "core"},
    }
    if state is not None:
        kwargs["maintenance_state"] = state
    return DeviceDescriptor(**kwargs)


async def _sync(db: AsyncSession, state: MaintenanceState | None = None) -> Device:
    """One provider pass, the way a real sync materializes the device."""
    await materialize_device_descriptors(
        [_descriptor(state)], db, selector_type="provider_auto_sync", selector_index=0
    )
    await db.commit()
    return (
        await db.execute(
            select(Device).where(Device.provider_id == PROVIDER, Device.external_id == "nb-1")
        )
    ).scalar_one()


async def _local_device(db: AsyncSession) -> Device:
    device = Device(
        id=uuid4(),
        provider_id="local",
        name="local-router",
        hostname="local-router",
        mgmt_host="192.0.2.20",
        mgmt_port=22,
        mgmt_ips=[],
        platform="ios-xe",
        tags={"role": "edge"},
        tags_local={"role": "edge"},
        descriptive={},
        access_config={},
    )
    db.add(device)
    await db.commit()
    return device


async def _patch(
    db: AsyncSession, device: Device, principal: Principal, org=DEFAULT_ORG_CTX, **fields: Any
):
    return await update_device_overlay(device.id, DeviceOverlayUpdate(**fields), principal, org, db)


def test_the_route_can_write_only_columns_a_sync_never_touches() -> None:
    """Pins the exception so it cannot widen silently into provider truth."""
    assert DEVICE_OVERLAY_COLUMNS <= DEVICE_UPSERT_UNTOUCHED_COLUMNS
    assert set(DeviceOverlayUpdate.model_fields) == {"tags_local", "maintenance_state_override"}
    assert set(DeviceOverlayUpdate.model_fields) | {"maintenance_state"} == DEVICE_OVERLAY_COLUMNS


@pytest.mark.asyncio
async def test_overlay_survives_provider_syncs_and_clears_back_to_provider_truth(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _sync(db_session, MaintenanceState.MAINTENANCE)
    assert device.maintenance_state.value == "maintenance"

    read = await _patch(
        db_session,
        device,
        principal,
        tags_local={"owner": "noc"},
        maintenance_state_override="active",
    )
    assert read.tags_local == {"owner": "noc"}
    assert read.maintenance_state == "active"
    assert read.maintenance_state_override == "active"
    # Provider truth is untouched by the overlay.
    assert read.tags == {"role": "core"}

    # Two more syncs: the provider still says maintenance and role=core.
    for _ in range(2):
        device = await _sync(db_session, MaintenanceState.MAINTENANCE)
        await db_session.refresh(device)
        assert device.tags_local == {"owner": "noc"}
        assert device.maintenance_state.value == "active"
        assert device.maintenance_state_override == "active"
        assert device.tags == {"role": "core"}
        assert device.descriptive["provider_maintenance_state"] == "maintenance"

    # Clearing the override puts the provider's stamped state back at once.
    read = await _patch(db_session, device, principal, maintenance_state_override=None)
    assert read.maintenance_state_override is None
    assert read.maintenance_state == "maintenance"
    assert read.tags_local == {"owner": "noc"}

    read = await _patch(db_session, device, principal, tags_local=None)
    assert read.tags_local == {}


@pytest.mark.asyncio
async def test_provider_truth_stays_read_only(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _sync(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await update_device(
            device.id, DeviceUpdate(name="renamed"), principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_a_local_device_takes_the_override_but_not_a_tag_overlay(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _local_device(db_session)

    read = await _patch(db_session, device, principal, maintenance_state_override="disabled")
    assert read.maintenance_state == "disabled"

    with pytest.raises(HTTPException) as exc_info:
        await _patch(db_session, device, principal, tags_local={"owner": "noc"})
    assert exc_info.value.status_code == 422
    assert "PUT /devices/{device_id}" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_an_empty_body_is_refused(db_session: AsyncSession, principal: Principal) -> None:
    device = await _sync(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await _patch(db_session, device, principal)
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_other_orgs_and_deleted_devices_are_not_found(
    db_session: AsyncSession, principal: Principal, second_org
) -> None:
    device = await _sync(db_session)
    with pytest.raises(HTTPException) as exc_info:
        await _patch(db_session, device, principal, org_ctx(second_org), tags_local={"a": "b"})
    assert exc_info.value.status_code == 404

    device.deleted_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc_info:
        await _patch(db_session, device, principal, tags_local={"a": "b"})
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_the_write_is_audited_with_only_the_overlay_fields(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _sync(db_session, MaintenanceState.MAINTENANCE)
    await _patch(
        db_session,
        device,
        principal,
        tags_local={"owner": "noc"},
        maintenance_state_override="active",
    )

    entry = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_type == "device", AuditLog.action == "annotate")
                .order_by(AuditLog.ts.desc())
            )
        )
        .scalars()
        .first()
    )
    assert entry is not None
    assert entry.event_type == "entity.updated"
    assert entry.resource_id == str(device.id)
    assert entry.actor_sub == "noc-engineer"
    assert set(entry.details_json["before"]) == {
        "id",
        "name",
        "provider_id",
        "external_id",
        "tags_local",
        "maintenance_state",
        "maintenance_state_override",
    }
    assert entry.details_json["before"]["tags_local"] == {}
    assert entry.details_json["before"]["maintenance_state"] == "maintenance"
    assert entry.details_json["after"]["tags_local"] == {"owner": "noc"}
    assert entry.details_json["after"]["maintenance_state"] == "active"
    assert entry.details_json["after"]["maintenance_state_override"] == "active"
