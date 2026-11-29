# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for devices."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.defaults import DEFAULT_DEVICE_PLATFORM
from packages.core.enums import PlatformSyncResourceFamily

from .....device_attributes import DeviceAttributes
from .....models import Device, Site
from .....schemas_config_exchange import DeviceBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import (
    _coerce_int,
    _coerce_optional_str,
    _coerce_string_dict,
    _coerce_string_list,
    _slug,
)
from .site import SiteAdapter, normalize_site_path


def _is_local_device(device: Device) -> bool:
    return getattr(device, "provider_id", "local") in {None, "local"}


def _coerce_platform_string(value: object, *, device_name: str) -> str:
    platform = (
        DEFAULT_DEVICE_PLATFORM if value is None else str(getattr(value, "value", value)).strip()
    )
    if not platform:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Device '{device_name}' has an empty platform",
        )
    if len(platform) > 100:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Device '{device_name}' has a platform longer than 100 characters",
        )
    return platform


class DeviceAdapter(PlatformSyncAdapter):
    """Exports and applies devices.

    Only locally-managed devices take part: provider-synced ones belong to their
    inventory provider, not to a configuration bundle.
    """

    family = PlatformSyncResourceFamily.DEVICE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`DeviceBundle`."""
        return DeviceBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted locally-managed device, ordered by name.

        Each payload references its site by hierarchy path (via
        :meth:`SiteAdapter.build_site_path`) rather than by id, so bundles stay
        portable.
        """
        devices = (
            (
                await db.execute(
                    select(Device)
                    .where(
                        Device.deleted_at.is_(None),
                        (Device.provider_id == "local") | (Device.provider_id.is_(None)),
                    )
                    .order_by(Device.name.asc())
                )
            )
            .scalars()
            .all()
        )
        sites = (
            (
                await db.execute(
                    select(Site).where(Site.deleted_at.is_(None)).order_by(Site.name.asc())
                )
            )
            .scalars()
            .all()
        )
        by_site_id = {site.id: site for site in sites}
        site_adapter = SiteAdapter()
        site_path_by_id = {
            site.id: site_adapter.build_site_path(site, by_site_id) for site in sites
        }

        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"devices/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "attributes": row.attributes or {},
                    "hostname": row.hostname,
                    "mgmt_host": row.mgmt_host,
                    "mgmt_port": row.mgmt_port,
                    "mgmt_ips": row.mgmt_ips,
                    "platform": str(
                        getattr(row.platform, "value", row.platform) or DEFAULT_DEVICE_PLATFORM
                    ),
                    "site": site_path_by_id.get(row.site_id),
                    "access_config": getattr(row, "access_config", None) or {},
                    "tags": row.tags,
                },
            )
            for row in devices
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live device payloads keyed by name, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the locally-managed device named ``natural_key``.

        The payload's ``site`` is resolved by hierarchy path first, then by bare
        name; imported tags are written to both ``tags`` and ``tags_local``.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the name belongs to
                a provider-owned device or the referenced site does not exist;
                ``BUNDLE_INVALID`` when the platform value is empty or too long.
        """
        name = str(payload.get("name") or natural_key)
        existing_rows = (
            (
                await db.execute(
                    select(Device).where(Device.name == name, Device.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
        non_local = [device for device in existing_rows if not _is_local_device(device)]
        if non_local:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=f"Device '{name}' is owned by inventory provider '{non_local[0].provider_id}' and cannot be managed by platform sync",
            )
        existing = next((device for device in existing_rows if _is_local_device(device)), None)

        sites = (
            (
                await db.execute(
                    select(Site).where(Site.deleted_at.is_(None)).order_by(Site.name.asc())
                )
            )
            .scalars()
            .all()
        )
        site_by_name = {site.name: site for site in sites}
        by_site_id = {site.id: site for site in sites}
        site_adapter = SiteAdapter()
        site_by_path = {site_adapter.build_site_path(site, by_site_id): site for site in sites}
        # Trimmed per segment, since import trims the site names the path is
        # built from: a padded reference would otherwise fail to resolve a site
        # that is sitting right there.
        site_path = normalize_site_path(payload.get("site"))
        site_id = None
        if site_path:
            site = site_by_path.get(site_path) or site_by_name.get(site_path)
            if site is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=f"Device '{name}' references site '{site_path}' not found",
                )
            site_id = site.id

        platform = _coerce_platform_string(payload.get("platform"), device_name=name)
        attributes = TypeAdapter(DeviceAttributes).validate_python(payload.get("attributes", {}))
        raw_access_config = payload.get("access_config")
        access_config: dict[str, Any] = {}
        if isinstance(raw_access_config, dict):
            access_config = {str(key): value for key, value in raw_access_config.items()}

        if existing is None:
            db.add(
                Device(
                    id=uuid4(),
                    name=name,
                    attributes=dict(attributes),
                    hostname=_coerce_optional_str(payload.get("hostname")),
                    mgmt_host=str(payload.get("mgmt_host") or payload.get("hostname") or name),
                    mgmt_port=_coerce_int(payload.get("mgmt_port"), 22),
                    mgmt_ips=_coerce_string_list(payload.get("mgmt_ips")),
                    platform=platform,
                    site_id=site_id,
                    provider_id="local",
                    external_id=None,
                    display_name=name,
                    access_config=dict(access_config),
                    tags=_coerce_string_dict(payload.get("tags")),
                    tags_local=_coerce_string_dict(payload.get("tags")),
                )
            )
            return

        if "attributes" in payload:
            existing.attributes = dict(attributes)
        existing.hostname = _coerce_optional_str(payload.get("hostname"))
        existing.mgmt_host = str(payload.get("mgmt_host") or existing.mgmt_host or existing.name)
        existing.mgmt_port = _coerce_int(payload.get("mgmt_port"), existing.mgmt_port or 22)
        if "mgmt_ips" in payload:
            existing.mgmt_ips = _coerce_string_list(payload.get("mgmt_ips"))
        existing.platform = platform
        existing.site_id = site_id
        if "access_config" in payload:
            existing.access_config = dict(access_config)
        existing.tags = _coerce_string_dict(payload.get("tags"))
        existing.tags_local = _coerce_string_dict(payload.get("tags"))
        existing.updated_at = datetime.now(UTC)
