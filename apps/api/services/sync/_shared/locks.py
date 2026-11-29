# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _dialect_name(db: AsyncSession) -> str:
    bind = db.get_bind()
    if bind is None:
        return "unknown"
    return bind.dialect.name


async def try_xact_lock(db: AsyncSession, key: str) -> bool:
    if _dialect_name(db) != "postgresql":
        return True
    acquired = (
        await db.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": key},
        )
    ).scalar_one()
    return bool(acquired)


@asynccontextmanager
async def operation_lock(db: AsyncSession, key: str) -> AsyncIterator[bool]:
    if _dialect_name(db) != "postgresql":
        yield True
        return

    # Use transaction-scoped advisory locks instead of session-scoped locks.
    #
    # Why: many callers commit while inside the lock context (for example when
    # finalizing run rows). Session-scoped locks can become "phantom" busy
    # locks when acquire/unlock execute on different pooled connections across
    # commits. XACT locks are released automatically at transaction end and do
    # not require an explicit unlock call, avoiding leaked lock state.
    acquired = (
        await db.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": key},
        )
    ).scalar_one()
    if not bool(acquired):
        yield False
        return

    yield True
