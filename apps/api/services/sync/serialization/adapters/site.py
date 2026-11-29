# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for sites."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import Site
from .....schemas_config_exchange import SiteBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_optional_str, _coerce_string_dict, _set_orm_attr, _slug


def _is_local_site(site: Site) -> bool:
    """The same rule the sites router applies: anything but ``local`` is provider-owned."""
    return (getattr(site, "provider_id", "local") or "local") == "local"


def normalize_site_path(value: object) -> str | None:
    """Return a site path with every segment trimmed, or ``None`` if empty.

    A path is stored site names joined by ``/``, and import trims those names,
    so a reference carrying padding addresses a site that does not exist unless
    it is trimmed the same way. Every other adapter already strips the names it
    resolves by; this is the shape that rule takes for a path.
    """
    if not isinstance(value, str):
        return None
    segments = (segment.strip() for segment in value.split("/"))
    return "/".join(segment for segment in segments if segment) or None


class SiteAdapter(PlatformSyncAdapter):
    """Exports and applies sites, addressing each by its path through the hierarchy.

    Paths are built defensively: a parent cycle in the stored data stops the walk
    instead of hanging the export.

    Provider-sourced sites are outside this adapter's authority, exactly as
    provider-sourced devices are outside :class:`DeviceAdapter`'s: they are not
    exported (a NetBox tree serialized as local YAML would be re-imported as
    local rows), a bundle path that lands on one is refused rather than
    rewritten, and a local site cannot be placed under a provider-owned parent
    by import any more than through the API. Paths are still built over the
    whole live tree so a local site under a provider region keeps the path the
    router shows.
    """

    family = PlatformSyncResourceFamily.SITE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`SiteBundle`."""
        return SiteBundle

    def build_site_path(self, site: Site, by_id: Mapping[object, Site]) -> str:
        """Build a slash-delimited site path, stopping safely on parent cycles."""
        parts = [site.name]
        current = site
        seen: set[object] = {site.id}
        while current.parent_id and current.parent_id in by_id:
            parent = by_id[current.parent_id]
            if parent.id in seen:
                break
            seen.add(parent.id)
            current = parent
            parts.insert(0, current.name)
        return "/".join(parts)

    async def _live_rows(self, db: AsyncSession) -> list[Site]:
        return list(
            (
                await db.execute(
                    select(Site).where(Site.deleted_at.is_(None)).order_by(Site.name.asc())
                )
            )
            .scalars()
            .all()
        )

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted local site keyed by its hierarchy path.

        Items are ordered by path depth (parents before children) and each payload
        references its parent by path, not by id, so bundles stay portable.
        Provider-sourced sites are not exported; paths are still resolved over
        the whole tree so a local site under a provider region keeps its path.
        """
        rows = await self._live_rows(db)
        by_id = {row.id: row for row in rows}
        pairs = [(row, self.build_site_path(row, by_id)) for row in rows if _is_local_site(row)]
        pairs.sort(key=lambda item: (item[1].count("/"), item[1]))

        exports: list[AdapterExportItem] = []
        for row, natural_key in pairs:
            parent = None
            if row.parent_id and row.parent_id in by_id:
                parent = self.build_site_path(by_id[row.parent_id], by_id)
            exports.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=natural_key,
                    relative_path=f"sites/{_slug(natural_key)}.yaml",
                    payload={
                        "name": row.name,
                        "description": row.description,
                        "location": row.location,
                        "tags": row.tags,
                        "parent": parent,
                    },
                )
            )
        return exports

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live site payloads keyed by hierarchy path, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the site at hierarchy path ``natural_key``.

        The payload's ``parent`` path is resolved against the live site tree; a
        parent that does not resolve leaves the site at the root instead of failing.
        """
        name = str(payload.get("name") or natural_key.split("/")[-1])
        parent_path = normalize_site_path(payload.get("parent"))

        rows = await self._live_rows(db)
        by_id = {row.id: row for row in rows}
        by_path = {self.build_site_path(row, by_id): row for row in rows}

        existing = by_path.get(natural_key)
        if existing is not None and not _is_local_site(existing):
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Site '{natural_key}' is owned by inventory provider "
                    f"'{existing.provider_id}' and cannot be managed by platform sync"
                ),
            )
        parent = by_path.get(parent_path) if parent_path else None
        if parent is not None and not _is_local_site(parent):
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    f"Site '{natural_key}' names parent '{parent_path}', which is owned by "
                    f"inventory provider '{parent.provider_id}'; a local site cannot be "
                    "placed under a provider-sourced site"
                ),
            )
        parent_id = parent.id if parent is not None else None

        if existing is None:
            db.add(
                Site(
                    id=uuid4(),
                    name=name,
                    description=_coerce_optional_str(payload.get("description")),
                    location=_coerce_optional_str(payload.get("location")),
                    tags=payload.get("tags") if isinstance(payload.get("tags"), dict) else {},
                    parent_id=parent_id,
                )
            )
            return

        existing.name = name
        _set_orm_attr(existing, "description", _coerce_optional_str(payload.get("description")))
        _set_orm_attr(existing, "location", _coerce_optional_str(payload.get("location")))
        _set_orm_attr(existing, "tags", _coerce_string_dict(payload.get("tags")))
        existing.parent_id = parent_id
        existing.updated_at = datetime.now(UTC)
