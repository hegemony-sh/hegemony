# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pytest configuration and fixtures for Hegemony tests.

Sets up minimal environment for tests to run without full database/Temporal.
"""

import os
from typing import Any

# Set up minimal required environment before any app imports
# This allows tests to import from apps.api.* without Settings validation failures
os.environ.setdefault("HEGEMONY_DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("HEGEMONY_TEMPORAL_HOST", "localhost:7233")
# Disable auth during tests to avoid Keycloak dependency at module import time
os.environ.setdefault("HEGEMONY_AUTH_DISABLED", "true")
# Audit vocabulary drift is a test failure, never a production outage.
os.environ.setdefault("HEGEMONY_AUDIT_STRICT_VOCABULARY", "true")

# Load shared database fixtures from tests.conftest_db.
# Keep this file to global env/bootstrap, the SQLite type compilers, and the
# one helper every test package that builds a HandlerContext shares.
pytest_plugins = ["tests.conftest_db"]

# Register SQLite type compilers BEFORE any model imports
# This allows integration tests to use SQLite in-memory databases
# while production code uses PostgreSQL-specific types (JSONB, UUID)
from sqlalchemy.dialects.postgresql import JSONB, UUID  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.sql.expression import Extract  # noqa: E402


@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(element, compiler, **kw):
    """Compile JSONB as TEXT for SQLite."""
    return "TEXT"


@compiles(UUID, "sqlite")
def compile_uuid_sqlite(element, compiler, **kw):
    """Compile UUID as VARCHAR(36) for SQLite."""
    return "VARCHAR(36)"


@compiles(Extract, "sqlite")
def compile_extract_epoch_sqlite(element, compiler, **kw):
    """Compile EXTRACT(EPOCH FROM col) as CAST(strftime('%s', col) AS INTEGER) for SQLite.

    This allows epoch-based datetime arithmetic in maintenance job queries to run
    against the in-memory SQLite test database without dialect-specific SQL.
    """
    if element.field.lower() == "epoch":
        source = element.expr if hasattr(element, "expr") else element.column
        col_sql = compiler.process(source, **kw)
        return f"CAST(strftime('%s', {col_sql}) AS INTEGER)"
    return compiler.visit_extract(element, **kw)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_tenancy_state():
    """Keep multi-tenancy process-global state isolated between tests.

    Clears the org/membership TTL caches and the user-provisioning throttle,
    and asserts nothing leaked into the current_org_id ContextVar.
    """
    from apps.api.auth.org_cache import reset_org_caches_for_tests
    from apps.api.tenancy import UNSCOPED, current_org_id

    reset_org_caches_for_tests()
    token = current_org_id.set(UNSCOPED)
    yield
    current_org_id.reset(token)
    reset_org_caches_for_tests()


from hegemony_step_sdk import HandlerContext  # noqa: E402


def make_handler_context(**kwargs: Any) -> HandlerContext:
    """Build a ``HandlerContext``, spelling a step's phase and kind either way.

    Handlers read the two from ``ctx.tags`` (hegemony-step-plugins#20), which
    is the only shape the SDK has. Tests may still say ``phase=`` / ``kind=``
    where that reads better than a map literal; both fold into ``tags``, an
    explicit ``tags`` entry wins, and an empty value means "no such tag" —
    exactly as the worker treats it.
    """
    tags: dict[str, str] = dict(kwargs.pop("tags", None) or {})
    for key in ("phase", "kind"):
        value = kwargs.pop(key, "")
        if value and key not in tags:
            tags[key] = value
    kwargs["tags"] = tags
    return HandlerContext(**kwargs)
