# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic object contract: device/site default wrappers over the legacy methods."""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from typing import Any

import pytest

from hegemony_inventory_sdk import (
    DeviceDescriptor,
    InventoryProvider,
    InventoryProviderError,
    ObjectDescriptor,
    ProviderCallContext,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
    device_to_object_descriptor,
)


class _LegacyOnlyProvider(InventoryProvider):
    """A provider implementing only the device/site contract (no list_objects override)."""

    id = "fake:1"
    provider_type = "fake"
    capabilities = frozenset()
    supported_resources = frozenset()
    config_schema: Mapping[str, Any] = {}

    async def list(
        self,
        resource_type: ResourceType,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ResourceRef]:
        return []

    async def get(
        self, resource_type: ResourceType, external_id: str, *, context: ProviderCallContext
    ) -> DeviceDescriptor | SiteRef | ResourceRef:
        if resource_type == ResourceType.DEVICE:
            return DeviceDescriptor(
                provider_id=self.id,
                external_id=external_id,
                name="dev",
                mgmt_host="10.0.0.9",
                platform="ios-xe",
            )
        return SiteRef(provider_id=self.id, external_id=external_id, name="Site")

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        return [
            DeviceDescriptor(
                provider_id=self.id,
                external_id="d1",
                name="dev1",
                mgmt_host="10.0.0.1",
                platform="ios-xe",
                role="core",
                site=SiteRef(provider_id=self.id, external_id="s1", name="Site 1"),
            )
        ]

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        return [
            SiteRef(provider_id=self.id, external_id="s1", name="Site 1", parent_external_id="s0")
        ]

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        return ProviderTestResult(ok=True, provider_id=self.id, provider_type=self.provider_type)


def _ctx(operation: str) -> ProviderCallContext:
    return ProviderCallContext(provider_id="fake:1", operation=operation)


def test_device_to_object_descriptor_maps_fields() -> None:
    device = DeviceDescriptor(
        provider_id="fake:1",
        external_id="d1",
        name="dev1",
        mgmt_host="10.0.0.1",
        platform="ios-xe",
        role="core",
        site=SiteRef(provider_id="fake:1", external_id="s1", name="Site 1"),
    )
    obj = device_to_object_descriptor(device)
    assert obj.object_type == "device"
    assert obj.external_id == "d1"
    assert obj.attributes["mgmt_host"] == "10.0.0.1"
    assert obj.attributes["platform"] == "ios-xe"
    assert obj.attributes["role"] == "core"
    assert obj.relationships[0].rel == "site"
    assert obj.relationships[0].target_external_id == "s1"


@pytest.mark.asyncio
async def test_list_objects_device_delegates_to_query_devices() -> None:
    provider = _LegacyOnlyProvider()
    objects = await provider.list_objects("device", context=_ctx("list_objects"))
    assert [o.object_type for o in objects] == ["device"]
    assert objects[0].external_id == "d1"
    assert objects[0].attributes["mgmt_host"] == "10.0.0.1"


@pytest.mark.asyncio
async def test_list_objects_site_delegates_to_list_sites() -> None:
    provider = _LegacyOnlyProvider()
    objects = await provider.list_objects("site", context=_ctx("list_objects"))
    assert [o.object_type for o in objects] == ["site"]
    assert objects[0].relationships[0].rel == "parent"
    assert objects[0].relationships[0].target_external_id == "s0"


@pytest.mark.asyncio
async def test_get_object_device_wraps_get() -> None:
    provider = _LegacyOnlyProvider()
    obj = await provider.get_object("device", "d9", context=_ctx("get_object"))
    assert isinstance(obj, ObjectDescriptor)
    assert obj.object_type == "device"
    assert obj.external_id == "d9"


@pytest.mark.asyncio
async def test_list_objects_unknown_type_is_not_supported() -> None:
    provider = _LegacyOnlyProvider()
    with pytest.raises(InventoryProviderError):
        await provider.list_objects("ip_prefix", context=_ctx("list_objects"))
