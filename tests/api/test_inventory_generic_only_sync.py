# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression: a generic-only provider syncs without touching device/site.

Covers two framework guarantees the bundled providers do
*not* exercise. The demo declares ``ResourceType`` enum members and returns empty lists
for device/site, masking both paths:

* ``supported_resources`` may be declared as plain strings (the SDK's open object-type
  space), not only ``ResourceType`` enum members. The sync engine must not assume
  ``.value``.
* A provider that serves only a custom object type and raises "not supported" for
  device/site must still sync cleanly — the engine must skip device/site entirely
  rather than calling (and failing on) them.
"""

from __future__ import annotations

import builtins
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryObject, InventoryProviderConfig, Site
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.registry import PluginRegistry
from apps.api.services.inventory.sync import run_provider_sync
from hegemony_inventory_sdk import (
    DeviceDescriptor,
    InventoryProvider,
    ObjectDescriptor,
    ProviderCallContext,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
    not_supported,
)

_PROVIDER_TYPE = "genericonly"
_OBJECT_TYPE = "widget"  # deliberately NOT a ResourceType member


class _GenericOnlyConfig(BaseModel):
    model_config = ConfigDict(extra="allow")


class _GenericOnlyProvider(InventoryProvider):
    """Serves a single custom object type; device/site are genuinely unsupported."""

    provider_type = _PROVIDER_TYPE
    # Declared as plain strings, exercising the open object-type contract.
    supported_resources = frozenset({_OBJECT_TYPE})
    config_schema: dict[str, Any] = {}

    def __init__(self, *, provider_id: str, config: dict[str, Any], services: object) -> None:
        self.id = provider_id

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
        raise not_supported(self.id, self.provider_type, "get")

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        raise not_supported(self.id, self.provider_type, "query_devices")

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        raise not_supported(self.id, self.provider_type, "list_sites")

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        return ProviderTestResult(ok=True, provider_id=self.id, provider_type=self.provider_type)

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        if object_type != _OBJECT_TYPE:
            raise not_supported(self.id, self.provider_type, f"list_objects:{object_type}")
        return [
            ObjectDescriptor(
                provider_id=self.id,
                object_type=_OBJECT_TYPE,
                external_id="w1",
                name="Widget One",
                attributes={"color": "blue"},
            )
        ]


@pytest.fixture
def generic_only_provider_type() -> Iterator[None]:
    previous = registry_mod._PROVIDER_TYPES.get(_PROVIDER_TYPE)
    PluginRegistry().register_provider_type(
        provider_type=_PROVIDER_TYPE,
        display_name="Generic-only plugin",
        description="Serves a custom object type and nothing else",
        capabilities=["read"],
        supported_resources=[_OBJECT_TYPE],
        factory=lambda **kwargs: _GenericOnlyProvider(**kwargs),
        config_model=_GenericOnlyConfig,
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._PROVIDER_TYPES.pop(_PROVIDER_TYPE, None)
        else:
            registry_mod._PROVIDER_TYPES[_PROVIDER_TYPE] = previous


@pytest.mark.asyncio
@pytest.mark.usefixtures("generic_only_provider_type")
async def test_generic_only_provider_syncs_without_device_site(
    db_session: AsyncSession,
) -> None:
    provider_id = f"{_PROVIDER_TYPE}:demo"
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=_PROVIDER_TYPE,
            name="demo",
            enabled=True,
            config={},
            config_version=1,
        )
    )
    await db_session.commit()

    # A site this provider owns but never reports: a provider that does not
    # enumerate sites has no authority to declare one missing, so this must
    # survive the sync active. Seeded explicitly — asserting "no stale sites"
    # against an empty table would pass however stale-marking behaved.
    db_session.add(Site(provider_id=provider_id, external_id="orphan-site", name="Orphan Site"))
    await db_session.commit()

    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    # query_devices/list_sites raise "not supported"; a successful sync proves the
    # engine skipped them rather than calling them.
    assert result.status == "ok"
    assert result.counts.items_added == 1
    assert result.counts.sites_added == 0
    untouched = (
        await db_session.execute(
            select(Site).where(Site.provider_id == provider_id, Site.external_id == "orphan-site")
        )
    ).scalar_one()
    assert untouched.sync_status == "active"

    rows = (
        (
            await db_session.execute(
                select(InventoryObject).where(InventoryObject.object_type == _OBJECT_TYPE)
            )
        )
        .scalars()
        .all()
    )
    assert [r.name for r in rows] == ["Widget One"]
    assert rows[0].attributes == {"color": "blue"}
    assert rows[0].provider_id == provider_id

    # No device/site rows were created for this provider.
    device_count = await db_session.scalar(
        select(func.count()).select_from(Device).where(Device.provider_id == provider_id)
    )
    site_external_ids = (
        (await db_session.execute(select(Site.external_id).where(Site.provider_id == provider_id)))
        .scalars()
        .all()
    )
    assert device_count == 0
    # Only the row seeded above survives: the sync created no site rows of its own.
    assert site_external_ids == ["orphan-site"]
