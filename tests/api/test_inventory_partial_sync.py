# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One failing object type no longer fails the whole sync: it is 'partial'.

Devices and sites commit on their own and each object type syncs in its own
transaction, so a NetBox IPAM endpoint that times out leaves the devices fresh,
the failed type's rows exactly as the previous sync left them (not stale), and
the run reported as partial with a structured envelope per failed type.
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    Device,
    InventoryObject,
    InventoryProviderConfig,
    InventorySyncHistory,
    Site,
)
from apps.api.services.inventory.errors import InventoryProviderError, ProviderErrorEnvelope
from apps.api.services.inventory.object_store import materialize_objects, restore_objects
from apps.api.services.inventory.sync import run_provider_sync
from hegemony_inventory_sdk import (
    DeviceDescriptor,
    InventoryProvider,
    ObjectDescriptor,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
    SiteRef,
)

PROVIDER = "acme:widgets"


class _WidgetProvider:
    """device, site, widget_a and widget_b; widget_b's listing fails when told to."""

    provider_type = "acme"
    supported_resources = frozenset(
        {ResourceType.DEVICE, ResourceType.SITE, "widget_a", "widget_b"}
    )

    def __init__(self, *, fail_widget_b: bool = True, fail_devices: bool = False) -> None:
        self.fail_widget_b = fail_widget_b
        self.fail_devices = fail_devices
        self.listed: list[str] = []

    def _error(
        self, code: ProviderErrorCode, operation: str, message: str
    ) -> InventoryProviderError:
        return InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=PROVIDER,
                provider_type=self.provider_type,
                operation=operation,
                code=code,
                message=message,
                retryable=code is not ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                cause_chain=["TimeoutError"],
                safe_details={"endpoint": "/api/widgets/"},
            )
        )

    async def list_sites(self, *, limit: int | None = None, context: ProviderCallContext) -> list:
        return [SiteRef(provider_id=PROVIDER, external_id="s1", name="Site 1")]

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        if self.fail_devices:
            raise self._error(ProviderErrorCode.UNAVAILABLE, "query_devices", "down")
        return [
            DeviceDescriptor(
                provider_id=PROVIDER, external_id="d1", name="d1", mgmt_host="192.0.2.1"
            )
        ]

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        self.listed.append(object_type)
        if object_type == "widget_b" and self.fail_widget_b:
            raise self._error(
                ProviderErrorCode.PAGINATION_FAILED, "list_objects", "page 2 timed out"
            )
        return [
            ObjectDescriptor(
                provider_id=PROVIDER,
                object_type=object_type,
                external_id=f"{object_type}-1",
                name="one",
            )
        ]


def _config(interval: int = 1800) -> InventoryProviderConfig:
    return InventoryProviderConfig(
        id=PROVIDER,
        provider_type="acme",
        name="widgets",
        enabled=True,
        config={},
        config_version=1,
        sync_interval_seconds=interval,
    )


def _install(monkeypatch: pytest.MonkeyPatch, provider: _WidgetProvider) -> None:
    async def fake_get_provider(*args: object, **kwargs: object) -> object:
        return provider

    monkeypatch.setattr("apps.api.services.inventory.sync.get_provider", fake_get_provider)


async def _history(db: AsyncSession) -> InventorySyncHistory:
    row = (
        (
            await db.execute(
                select(InventorySyncHistory)
                .where(InventorySyncHistory.provider_config_id == PROVIDER)
                .order_by(InventorySyncHistory.started_at.desc())
            )
        )
        .scalars()
        .first()
    )
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_one_failing_object_type_leaves_the_rest_fresh_and_reports_partial(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(_config())
    # A widget_b row from an earlier, successful sync.
    earlier = await materialize_objects(
        "widget_b",
        [
            ObjectDescriptor(
                provider_id=PROVIDER, object_type="widget_b", external_id="old", name="old"
            )
        ],
        db_session,
    )
    await restore_objects(db_session, earlier.object_ids, datetime.now(UTC))
    await db_session.commit()
    provider = _WidgetProvider(fail_widget_b=True)
    _install(monkeypatch, provider)

    result = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="tick")

    assert result.status == "partial"
    assert result.error_message == "partial: widget_b: pagination_failed"
    assert result.error_detail == {
        "widget_b": {
            "code": "pagination_failed",
            "message": "page 2 timed out",
            "retryable": True,
            "cause_chain": ["TimeoutError"],
            "safe_details": {"endpoint": "/api/widgets/"},
        }
    }
    assert provider.listed == ["widget_a", "widget_b"]

    # Devices, sites and widget_a are fresh and active.
    device = (
        await db_session.execute(select(Device).where(Device.provider_id == PROVIDER))
    ).scalar_one()
    assert device.sync_status == "active"
    site = (await db_session.execute(select(Site).where(Site.provider_id == PROVIDER))).scalar_one()
    assert site.sync_status == "active"
    objects = {
        (row.object_type, row.external_id): row.sync_status
        for row in (await db_session.execute(select(InventoryObject))).scalars()
    }
    assert objects == {("widget_a", "widget_a-1"): "active", ("widget_b", "old"): "active"}

    history = await _history(db_session)
    assert history.status == "partial"
    assert history.error_code == "partial"
    assert history.retryable is True
    assert history.error_detail is not None
    assert history.error_detail["widget_b"]["code"] == "pagination_failed"
    config = await db_session.get(InventoryProviderConfig, PROVIDER)
    assert config is not None
    await db_session.refresh(config)
    assert config.last_sync_status == "partial"
    assert config.sync_failure_count == 1
    assert result.finished_at is not None
    assert config.next_sync_at is not None
    next_at = (
        config.next_sync_at.replace(tzinfo=UTC)
        if config.next_sync_at.tzinfo is None
        else config.next_sync_at
    )
    assert int((next_at - result.finished_at).total_seconds()) == 60

    # The next run succeeds everywhere: ok, count reset, old widget_b row now stale.
    provider.fail_widget_b = False
    result = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="tick")
    assert result.status == "ok"
    assert result.error_detail is None
    await db_session.refresh(config)
    assert config.sync_failure_count == 0
    objects = {
        (row.object_type, row.external_id): row.sync_status
        for row in (await db_session.execute(select(InventoryObject))).scalars()
    }
    assert objects[("widget_b", "old")] == "stale"
    assert objects[("widget_b", "widget_b-1")] == "active"


@pytest.mark.asyncio
async def test_a_device_listing_failure_is_still_an_error_and_lists_no_object_type(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(_config())
    await db_session.commit()
    provider = _WidgetProvider(fail_devices=True)
    _install(monkeypatch, provider)

    result = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="tick")

    assert result.status == "error"
    assert result.error_message == "unavailable: down"
    assert result.error_detail is None
    assert provider.listed == []
    history = await _history(db_session)
    assert history.error_code == "unavailable"
    assert history.retryable is True
    assert history.error_detail is None


@pytest.mark.asyncio
@pytest.mark.parametrize("discovered_names", [("widget_a",), (), ("widget_b",)])
async def test_sync_uses_successful_discovery_instead_of_obsolete_catalogue_types(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    discovered_names: tuple[str, ...],
) -> None:
    """Even sync-all skips removed endpoints; an empty result cannot restore them."""
    from apps.api.services.inventory.discovery import discover_provider_object_types
    from hegemony_inventory_sdk import (
        Capability,
        DiscoveryResult,
        ObjectFieldMapping,
        ObjectTypeSpec,
    )

    class DiscoveredWidgets(_WidgetProvider):
        def _error(
            self, code: ProviderErrorCode, operation: str, message: str
        ) -> InventoryProviderError:
            """Keep a real missing-resource error visible for a discovered family."""
            return super()._error(ProviderErrorCode.NOT_FOUND, operation, "Resource not found")

        capabilities = frozenset({Capability.READ, Capability.DISCOVER})

        async def discover(self, *, context: ProviderCallContext) -> DiscoveryResult:
            """Return the complete family set advertised by this test instance."""
            return DiscoveryResult(
                object_types=tuple(
                    ObjectTypeSpec(id=name, display_name=name, plural=name)
                    for name in discovered_names
                ),
                mappings={
                    name: ObjectFieldMapping(object_type=name, identity="id", name_field="name")
                    for name in discovered_names
                },
            )

    db_session.add(_config())
    await db_session.commit()
    provider = DiscoveredWidgets()
    _install(monkeypatch, provider)
    await discover_provider_object_types(
        db_session, provider_id=PROVIDER, provider=cast(InventoryProvider, provider)
    )
    await db_session.commit()
    result = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="manual")
    assert result.status == ("partial" if discovered_names == ("widget_b",) else "ok")
    if discovered_names == ("widget_b",):
        assert result.error_message == "partial: widget_b: not_found"
    assert provider.listed == list(discovered_names)
