# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bulk inventory mutation endpoint behavior."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit_coverage import get_route_policy
from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, Device, Site
from apps.api.routers.devices import (
    bulk_delete_devices,
    bulk_permanent_delete_devices,
    bulk_restore_devices,
    duplicate_device,
    update_device,
)
from apps.api.routers.sites import bulk_delete_sites, bulk_restore_sites, restore_site
from apps.api.schemas import BulkResourceActionRequest, DeviceUpdate
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.fixture
def principal() -> Principal:
    return Principal(
        sub="bulk-user",
        username="bulk-tester",
        realm_roles=["admin"],
        client_roles=["admin"],
    )


async def _site(
    db_session: AsyncSession,
    name: str,
    *,
    parent_id: UUID | None = None,
    provider_id: str = "local",
    external_id: str | None = None,
    deleted: bool = False,
) -> Site:
    site = Site(
        id=uuid4(),
        provider_id=provider_id,
        external_id=external_id,
        display_name=name,
        name=name,
        description=None,
        location=None,
        tags={},
        parent_id=parent_id,
        deleted_at=datetime.now(UTC) if deleted else None,
        deleted_by="setup" if deleted else None,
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
    provider_id: str = "local",
    deleted: bool = False,
) -> Device:
    device = Device(
        id=uuid4(),
        provider_id=provider_id,
        external_id=None if provider_id == "local" else f"external-{name}",
        display_name=name,
        name=name,
        hostname=f"{name}.example.test",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        mgmt_ips=["192.0.2.10"],
        platform="ios-xe",
        attributes={"vendor": "Cisco", "model": "ISR4331", "current_version": "17.9.4"},
        site_id=site_id,
        access_config={},
        tags={},
        tags_local={},
        deleted_at=datetime.now(UTC) if deleted else None,
        deleted_by="setup" if deleted else None,
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    return device


@pytest.mark.asyncio
async def test_bulk_delete_devices_soft_deletes_all_requested_local_devices(
    db_session: AsyncSession, principal: Principal
) -> None:
    first = await _device(db_session, "router-a")
    second = await _device(db_session, "router-b")

    response = await bulk_delete_devices(
        BulkResourceActionRequest(ids=[first.id, second.id]),
        principal,
        db_session,
    )

    assert response.total == 2
    assert response.succeeded == 2
    assert response.failed == 0
    assert [result.status for result in response.results] == ["deleted", "deleted"]

    await db_session.refresh(first)
    await db_session.refresh(second)
    assert first.deleted_at is not None
    assert second.deleted_at is not None
    assert first.deleted_by == principal.sub
    assert second.deleted_by == principal.sub


@pytest.mark.asyncio
async def test_bulk_delete_devices_returns_partial_failures_without_rolling_back_successes(
    db_session: AsyncSession, principal: Principal
) -> None:
    local = await _device(db_session, "local-router")
    external = await _device(db_session, "netbox-router", provider_id="netbox:primary")
    missing_id = uuid4()

    response = await bulk_delete_devices(
        BulkResourceActionRequest(ids=[local.id, external.id, missing_id]),
        principal,
        db_session,
    )

    assert response.total == 3
    assert response.succeeded == 1
    assert response.failed == 2
    assert [result.status for result in response.results] == ["deleted", "error", "error"]
    assert response.results[1].status_code == 409
    assert "read-only" in (response.results[1].detail or "")
    assert response.results[2].status_code == 404

    await db_session.refresh(local)
    await db_session.refresh(external)
    assert local.deleted_at is not None
    assert external.deleted_at is None


@pytest.mark.asyncio
async def test_update_device_name_keeps_display_name_in_sync(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _device(db_session, "router-before")

    response = await update_device(
        device.id,
        DeviceUpdate(name="router-after"),
        principal,
        DEFAULT_ORG_CTX,
        db_session,
    )

    assert response.name == "router-after"
    await db_session.refresh(device)
    assert device.display_name == "router-after"


@pytest.mark.asyncio
async def test_duplicate_device_display_name_uses_generated_unique_name(
    db_session: AsyncSession, principal: Principal
) -> None:
    device = await _device(db_session, "router-copy-source")
    await _device(db_session, "router-copy-source (copy)")

    response = await duplicate_device(device.id, principal, db_session)

    assert response.name == "router-copy-source (copy) 2"
    duplicated = await db_session.get(Device, response.id)
    assert duplicated is not None
    assert duplicated.display_name == "router-copy-source (copy) 2"


@pytest.mark.asyncio
async def test_bulk_device_restore_and_permanent_delete_preserve_state_requirements(
    db_session: AsyncSession, principal: Principal
) -> None:
    deleted_for_restore = await _device(db_session, "restore-me", deleted=True)
    active = await _device(db_session, "active-router")
    deleted_for_permanent = await _device(db_session, "purge-me", deleted=True)

    restore_response = await bulk_restore_devices(
        BulkResourceActionRequest(ids=[deleted_for_restore.id, active.id]),
        principal,
        db_session,
    )

    assert restore_response.succeeded == 1
    assert restore_response.failed == 1
    assert [result.status for result in restore_response.results] == ["restored", "error"]
    assert restore_response.results[1].status_code == 400

    await db_session.refresh(deleted_for_restore)
    assert deleted_for_restore.deleted_at is None

    policy = get_route_policy("POST", "/devices/bulk/restore")
    assert policy is not None
    rows = (await db_session.execute(select(AuditLog))).scalars().all()
    assert len(rows) == 1  # The rejected active device must not be audited as restored.
    entry = rows[0]
    assert entry.resource_type == policy.resource_type
    assert entry.action in policy.actions
    assert entry.resource_id == str(deleted_for_restore.id)
    assert policy.snapshot == "after"
    assert entry.details_json["after"]["name"] == "restore-me"
    assert "before" not in entry.details_json

    permanent_response = await bulk_permanent_delete_devices(
        BulkResourceActionRequest(ids=[deleted_for_permanent.id, active.id]),
        principal,
        db_session,
    )

    assert permanent_response.succeeded == 1
    assert permanent_response.failed == 1
    assert [result.status for result in permanent_response.results] == [
        "permanently_deleted",
        "error",
    ]
    assert permanent_response.results[1].status_code == 400
    assert await db_session.get(Device, deleted_for_permanent.id) is None
    assert await db_session.get(Device, active.id) is not None


@pytest.mark.asyncio
async def test_bulk_delete_sites_processes_selected_children_before_parents(
    db_session: AsyncSession, principal: Principal
) -> None:
    parent = await _site(db_session, "parent-site")
    child = await _site(db_session, "child-site", parent_id=parent.id)

    response = await bulk_delete_sites(
        BulkResourceActionRequest(ids=[parent.id, child.id]),
        principal,
        db_session,
    )

    assert response.total == 2
    assert response.succeeded == 2
    assert response.failed == 0
    # Results stay in request order even though processing is hierarchy-aware.
    assert [result.id for result in response.results] == [parent.id, child.id]
    assert [result.status for result in response.results] == ["deleted", "deleted"]

    await db_session.refresh(parent)
    await db_session.refresh(child)
    assert parent.deleted_at is not None
    assert child.deleted_at is not None


@pytest.mark.asyncio
async def test_bulk_delete_sites_reports_child_and_device_guard_failures_with_partial_success(
    db_session: AsyncSession, principal: Principal
) -> None:
    leaf = await _site(db_session, "leaf-site")
    parent = await _site(db_session, "parent-with-child")
    await _site(db_session, "active-child", parent_id=parent.id)
    device_site = await _site(db_session, "site-with-device")
    await _device(db_session, "assigned-device", site_id=device_site.id)

    response = await bulk_delete_sites(
        BulkResourceActionRequest(ids=[leaf.id, parent.id, device_site.id]),
        principal,
        db_session,
    )

    assert response.succeeded == 1
    assert response.failed == 2
    assert [result.status for result in response.results] == ["deleted", "error", "error"]
    assert response.results[1].detail == "Cannot delete site with child sites"
    assert response.results[2].detail == "Cannot delete site with assigned devices"

    await db_session.refresh(leaf)
    await db_session.refresh(parent)
    await db_session.refresh(device_site)
    assert leaf.deleted_at is not None
    assert parent.deleted_at is None
    assert device_site.deleted_at is None


@pytest.mark.asyncio
async def test_bulk_restore_sites_processes_selected_parents_before_children(
    db_session: AsyncSession, principal: Principal
) -> None:
    parent = await _site(db_session, "deleted-parent")
    child = await _site(db_session, "deleted-child", parent_id=parent.id)
    parent.deleted_at = datetime.now(UTC)
    parent.deleted_by = "setup"
    child.deleted_at = datetime.now(UTC)
    child.deleted_by = "setup"
    await db_session.commit()

    response = await bulk_restore_sites(
        BulkResourceActionRequest(ids=[child.id, parent.id]),
        principal,
        db_session,
    )

    assert response.succeeded == 2
    assert response.failed == 0
    # Results stay in request order even though parent was restored first.
    assert [result.id for result in response.results] == [child.id, parent.id]
    assert [result.status for result in response.results] == ["restored", "restored"]

    await db_session.refresh(parent)
    await db_session.refresh(child)
    assert parent.deleted_at is None
    assert child.deleted_at is None

    policy = get_route_policy("POST", "/sites/bulk/restore")
    assert policy is not None
    assert policy.snapshot == "after"
    rows = (await db_session.execute(select(AuditLog))).scalars().all()
    assert len(rows) == 2
    assert {row.resource_id for row in rows} == {str(parent.id), str(child.id)}
    for row in rows:
        assert row.resource_type == policy.resource_type
        assert row.action in policy.actions
        assert "after" in row.details_json
        assert "before" not in row.details_json


@pytest.mark.asyncio
async def test_restore_site_rejects_provider_owned_sites(
    db_session: AsyncSession, principal: Principal
) -> None:
    external = await _site(
        db_session,
        "external-site",
        provider_id="netbox:primary",
        external_id="site-1",
        deleted=True,
    )

    with pytest.raises(HTTPException) as exc_info:
        await restore_site(external.id, principal, db_session)

    assert exc_info.value.status_code == 409

    response = await bulk_restore_sites(
        BulkResourceActionRequest(ids=[external.id]),
        principal,
        db_session,
    )

    assert response.failed == 1
    assert response.results[0].status_code == 409

    await db_session.refresh(external)
    assert external.deleted_at is not None
