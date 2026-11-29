# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared fixtures for multi-tenancy tests."""

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest_asyncio.fixture
async def session_factory(db_engine):
    """Session factory bound to the per-test SQLite engine.

    Mirrors what the RBAC middleware receives (db.async_session_factory) so
    org resolution / cache functions can be exercised directly.
    """
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
