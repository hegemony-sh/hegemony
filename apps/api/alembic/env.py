# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Alembic environment configuration for async SQLAlchemy."""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import models to ensure they're registered with Base.metadata
from apps.api import models  # noqa: F401  (side-effect: registers ORM classes)
from apps.api.db import Base
from apps.api.extension_migrations import platform_autogenerate_includes

# Get database URL from centralized settings
from packages.core import get_settings
from packages.core.tls import accept_private_cas_as_in_1_0

settings = get_settings()
# The database may have a certificate from a private CA.
accept_private_cas_as_in_1_0()

# this is the Alembic Config object
config = context.config

# Override sqlalchemy.url from settings
config.set_main_option("sqlalchemy.url", settings.database_url)

# Interpret the config file for Python logging
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Model's MetaData object for 'autogenerate' support
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # Autogenerate leaves the extensions' tables alone (they are not in
        # target_metadata); offline, no version tables can be read.
        include_object=platform_autogenerate_includes(None),
        # Commit each migration in its own transaction rather than wrapping the
        # whole batch in one. Bounds the blast radius of the heavy tenancy
        # migrations (026->032): a lock_timeout/failure part-way no longer rolls
        # back the migrations that already succeeded, and locks release between
        # migrations instead of being held until the final commit.
        transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations with the given connection."""
    # transaction_per_migration: each migration commits on its own so a failure
    # part-way through a batch keeps the migrations that already applied and
    # releases their locks (see the offline path above for the rationale).
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=platform_autogenerate_includes(connection),
        transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
