# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Local database-backed inventory provider."""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from time import monotonic
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, Site
from apps.api.services.inventory.errors import InventoryProviderError, ProviderErrorEnvelope
from apps.api.services.inventory.provider import (
    DeviceDescriptor,
    InventoryProvider,
    ProviderCallContext,
    ProviderTestResult,
    ResourceRef,
    SiteRef,
)
from apps.api.services.inventory.tags import effective_tag_value, effective_tags
from apps.api.services.inventory.validation import validate_access_config
from hegemony_inventory_sdk import Capability, ProviderErrorCode, ResourceType
from packages.core.defaults import DEFAULT_DEVICE_PLATFORM

from .config import LocalProviderConfig


class LocalInventoryProvider(InventoryProvider):
    """The provider backing devices and sites created in Hegemony itself.

    Locally-managed inventory is exposed through the same provider interface as
    external sources, so targeting and querying do not need to know where a device
    came from. Read-only in the provider sense: it never writes, because the
    platform's own tables are already the source of truth.
    """

    id = "local"
    provider_type = "local"
    capabilities = frozenset({Capability.READ, Capability.QUERY})
    supported_resources = frozenset({ResourceType.DEVICE, ResourceType.SITE})
    config_schema = LocalProviderConfig.model_json_schema()

    def __init__(self, *, db: AsyncSession) -> None:
        self.db = db

    async def list(
        self,
        resource_type: ResourceType,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ResourceRef]:
        """List non-deleted devices or sites as :class:`ResourceRef` rows, ordered by name.

        ``query`` and ``cursor`` are accepted for interface compatibility but
        ignored; an unsupported resource type yields an empty list.
        """
        if resource_type == ResourceType.DEVICE:
            stmt = select(Device).where(Device.deleted_at.is_(None)).order_by(Device.name)
            if limit:
                stmt = stmt.limit(limit)
            rows = (await self.db.execute(stmt)).scalars().all()
            return [
                ResourceRef(
                    provider_id="local",
                    resource_type=ResourceType.DEVICE,
                    external_id=str(row.id),
                    display_name=getattr(row, "display_name", None) or row.name,
                    descriptive={"name": row.name, "mgmt_host": row.mgmt_host},
                )
                for row in rows
            ]
        if resource_type == ResourceType.SITE:
            sites = await self.list_sites(limit=limit, context=context)
            return [
                ResourceRef(
                    provider_id="local",
                    resource_type=ResourceType.SITE,
                    external_id=site.external_id,
                    display_name=site.name,
                    descriptive=site.descriptive,
                )
                for site in sites
            ]
        return []

    async def get(
        self,
        resource_type: ResourceType,
        external_id: str,
        *,
        context: ProviderCallContext,
    ) -> DeviceDescriptor | SiteRef | ResourceRef:
        """Return the descriptor for one device or site; ``external_id`` is the row's UUID.

        Raises:
            InventoryProviderError: ``NOT_FOUND`` when ``external_id`` is not a UUID
                or the row is missing or soft-deleted; ``MALFORMED_QUERY`` for an
                unsupported resource type.
        """
        if resource_type == ResourceType.DEVICE:
            device_id = self._parse_uuid(external_id, context.operation)
            row = (
                await self.db.execute(
                    select(Device).where(Device.id == device_id, Device.deleted_at.is_(None))
                )
            ).scalar_one_or_none()
            if row is None:
                raise self._error(
                    ProviderErrorCode.NOT_FOUND,
                    "Local inventory device not found",
                    context.operation,
                )
            return self._descriptor_from_device(row)
        if resource_type == ResourceType.SITE:
            site_id = self._parse_uuid(external_id, context.operation)
            row = (
                await self.db.execute(
                    select(Site).where(Site.id == site_id, Site.deleted_at.is_(None))
                )
            ).scalar_one_or_none()
            if row is None:
                raise self._error(
                    ProviderErrorCode.NOT_FOUND,
                    "Local inventory site not found",
                    context.operation,
                )
            return self._site_ref(row)
        raise self._error(
            ProviderErrorCode.MALFORMED_QUERY,
            f"Unsupported resource type: {resource_type}",
            context.operation,
        )

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        """Filter non-deleted devices by a query-string expression.

        ``expr`` is parsed as URL query parameters: ``name`` matches as a
        case-insensitive substring, ``site`` must be a site UUID, and ``role`` or
        ``tag.<key>`` match tag values exactly.

        Raises:
            InventoryProviderError: ``MALFORMED_QUERY`` when the ``site`` filter is
                not a UUID.
        """
        filters = []
        parsed = parse_qs(expr, keep_blank_values=False)
        name = parsed.get("name", [None])[0]
        site = parsed.get("site", [None])[0]
        role = parsed.get("role", [None])[0]
        if name:
            filters.append(Device.name.ilike(f"%{name}%"))
        if site:
            try:
                filters.append(Device.site_id == UUID(site))
            except ValueError:
                raise self._error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    "Local inventory site filter must be a UUID",
                    context.operation,
                ) from None
        tag_filters: dict[str, str] = {}
        for key, values in parsed.items():
            if key.startswith("tag.") and values:
                tag_filters[key[4:]] = values[0]
        if role:
            tag_filters["role"] = role
        dialect_name = self.db.get_bind().dialect.name
        for key, value in tag_filters.items():
            filters.append(
                effective_tag_value(Device.tags, Device.tags_local, key, dialect_name) == value
            )
        # Only rows this provider owns: a device another provider materialized
        # is that provider's to serve, and re-describing it as local would give
        # it a second identity keyed on its row id.
        stmt = select(Device).where(Device.deleted_at.is_(None), Device.provider_id == "local")
        if filters:
            stmt = stmt.where(and_(*filters))
        stmt = stmt.order_by(Device.name)
        if limit:
            stmt = stmt.limit(limit)
        rows = (await self.db.execute(stmt)).scalars().all()
        return [self._descriptor_from_device(row) for row in rows]

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        """List every non-deleted site as a :class:`SiteRef`, ordered by name."""
        stmt = select(Site).where(Site.deleted_at.is_(None)).order_by(Site.name)
        if limit:
            stmt = stmt.limit(limit)
        rows = (await self.db.execute(stmt)).scalars().all()
        return [self._site_ref(row) for row in rows]

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """Probe the database with a one-row device query and report its latency."""
        start = monotonic()
        await self.db.execute(select(Device.id).limit(1))
        return ProviderTestResult(
            ok=True,
            provider_id="local",
            provider_type="local",
            latency_ms=int((monotonic() - start) * 1000),
            message="Local inventory database is reachable",
        )

    def _site_ref(self, site: Site) -> SiteRef:
        return SiteRef(
            provider_id="local",
            external_id=str(site.id),
            name=site.name,
            parent_external_id=str(site.parent_id) if site.parent_id else None,
            location=site.location,
            tags={str(k): str(v) for k, v in (site.tags or {}).items()},
            descriptive={"description": site.description},
        )

    def _descriptor_from_device(self, device: Device) -> DeviceDescriptor:
        access_config = validate_access_config(
            getattr(device, "access_config", None) or {},
            provider_id="local",
            provider_type="local",
            operation="query_devices",
            allow_raw_literals=True,
        )
        tags = effective_tags(device.tags, getattr(device, "tags_local", None))
        site_rel = getattr(device, "site_rel", None)
        return DeviceDescriptor(
            provider_id="local",
            external_id=str(device.id),
            name=device.name,
            display_name=getattr(device, "display_name", None) or device.name,
            hostname=device.hostname,
            mgmt_host=device.mgmt_host,
            mgmt_port=device.mgmt_port,
            platform=str(
                getattr(device.platform, "value", device.platform) or DEFAULT_DEVICE_PLATFORM
            ),
            attributes=device.attributes or {},
            site=self._site_ref(site_rel) if site_rel is not None else None,
            role=str(tags.get("role")) if isinstance(tags, dict) and tags.get("role") else None,
            tags={str(k): str(v) for k, v in tags.items()} if isinstance(tags, dict) else {},
            access_config=access_config,
            descriptive=getattr(device, "descriptive", None) or {},
        )

    def _parse_uuid(self, external_id: str, operation: str) -> UUID:
        try:
            return UUID(external_id)
        except ValueError as exc:
            raise self._error(
                ProviderErrorCode.NOT_FOUND,
                "Local inventory resource not found",
                operation,
            ) from exc

    def _error(
        self,
        code: ProviderErrorCode,
        message: str,
        operation: str,
        *,
        retryable: bool = False,
    ) -> InventoryProviderError:
        return InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=self.id,
                provider_type=self.provider_type,
                operation=operation,
                code=code,
                message=message,
                retryable=retryable,
            )
        )
