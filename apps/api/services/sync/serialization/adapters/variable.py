# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for global variables."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import Variable
from .....schemas_config_exchange import VariableBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_optional_str, _set_orm_attr, _slug


class VariableAdapter(PlatformSyncAdapter):
    """Exports and applies global variables."""

    family = PlatformSyncResourceFamily.VARIABLE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`VariableBundle`."""
        return VariableBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted variable as a ``variables/<slug>.yaml`` item, ordered by name."""
        rows = (
            (
                await db.execute(
                    select(Variable)
                    .where(Variable.deleted_at.is_(None))
                    .order_by(Variable.name.asc())
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"variables/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "value": row.value,
                    "description": row.description,
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live variable payloads keyed by name, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the variable named ``natural_key``.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` when the payload lacks a ``value`` key.
        """
        if "value" not in payload:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Variable '{natural_key}' payload must include 'value'",
            )
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(
                select(Variable).where(Variable.name == name, Variable.deleted_at.is_(None))
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                Variable(
                    id=uuid4(),
                    name=name,
                    value=payload.get("value"),
                    description=_coerce_optional_str(payload.get("description")),
                )
            )
            return

        existing.value = payload.get("value")
        _set_orm_attr(existing, "description", _coerce_optional_str(payload.get("description")))
        existing.updated_at = datetime.now(UTC)
