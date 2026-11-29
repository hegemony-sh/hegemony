# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cross-organization cache of authenticated API structure, with a one-day lifetime."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventorySchemaCache

MAX_AGE = timedelta(days=1)


def utc(value: datetime) -> datetime:
    """Normalize database timestamps, including SQLite's naive UTC values."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class SchemaCache:
    """Transaction-bound storage of shared API schemas without provider data."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def entry(self, key: str) -> InventorySchemaCache | None:
        """Return fresh schema metadata or None when absent or expired."""
        row = await self.db.scalar(
            select(InventorySchemaCache)
            .where(InventorySchemaCache.key == key)
            .execution_options(populate_existing=True)
        )
        return row if row and utc(row.updated_at) > datetime.now(UTC) - MAX_AGE else None

    async def get(self, key: str) -> dict[str, Any] | None:
        """Lock an instance through the transaction and return its fresh document."""
        # Serialize first loads and refreshes across API/worker processes. The lock is
        # released with the caller's transaction, including on a failed network read.
        if self.db.get_bind().dialect.name == "postgresql":
            await self.db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": int(key[:15], 16)}
            )
        row = await self.entry(key)
        return dict(row.schema) if row else None

    async def put(self, key: str, schema: dict[str, Any]) -> None:
        """Store a successful refresh under the lock acquired by get."""
        row = await self.db.get(InventorySchemaCache, key)
        if row is None:
            row = InventorySchemaCache(key=key, schema=schema, updated_at=datetime.now(UTC))
            self.db.add(row)
        else:
            row.schema = schema
            row.updated_at = datetime.now(UTC)
        await self.db.flush()
