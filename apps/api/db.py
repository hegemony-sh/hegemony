# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Database configuration and session management for Hegemony API."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from packages.core import get_settings

settings = get_settings()

# Configure connection pool for better performance under parallel workflow execution.
# Pool settings are configurable via environment variables (HEGEMONY_DB_POOL_SIZE, etc.)
# pool_size: Number of connections to keep open persistently.
# max_overflow: Additional connections allowed when pool is exhausted.
# pool_timeout: Seconds to wait for a connection before raising an error.
# pool_recycle: Seconds before a connection is recycled to prevent stale connections.
# pool_pre_ping: Verify connections are alive before checkout (prevents stale connection errors).
engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout,
    pool_recycle=settings.db_pool_recycle,
    pool_pre_ping=settings.db_pool_pre_ping,
)
async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    """Base class for SQLAlchemy models."""

    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides a database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def get_db_context() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for database sessions (used in worker)."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Initialize the database.

    Note: Table creation is handled by Alembic migrations.
    This function now just verifies database connectivity.
    Run the migrate command (``python -m apps.api.migrate``) to apply them.
    """
    # Verify database connectivity
    async with engine.begin() as conn:
        await conn.execute(sa.text("SELECT 1"))


# Install the multi-tenancy session guards (org-scoped SELECT criteria and
# org stamping on flush — see apps.api.tenancy_orm). Class-level Session
# events, so every session in the process is covered; no-ops while the
# current_org_id ContextVar is UNSCOPED.
from .audit_session import install_audit_session_guards  # noqa: E402
from .tenancy_orm import install_tenancy_guards  # noqa: E402

install_tenancy_guards()
# Audit rows: log entries a rollback or close would lose; refuse ORM edits.
install_audit_session_guards()
