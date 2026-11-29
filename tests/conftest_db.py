# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Database fixtures for integration tests.

Provides a SQLite database for fast, isolated tests.
Uses async SQLAlchemy with the same models as production.

SQLite type compilers for JSONB/UUID are registered in conftest.py
to ensure they're loaded before any model imports.

Usage:
    @pytest.mark.asyncio
    async def test_create_device(db_session):
        device = Device(hostname="test-router", ...)
        db_session.add(device)
        await db_session.commit()
        assert device.id is not None
"""

import shutil
from collections.abc import AsyncGenerator
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

# Import models to register them with Base.metadata
# This MUST happen after conftest.py registers the SQLite type compilers
import apps.api.models  # noqa: F401
from apps.api.db import Base
from apps.api.tenancy import DEFAULT_ORG_ID, OrgScopedMixin


# Test-only convenience: org-scoped models carry a NOT NULL org_id in
# production, stamped explicitly by handlers (or by the tenancy guards when
# a request org is active). Tests construct model instances directly all
# over the suite; default any unset org_id to the seeded default org so the
# suite doesn't need to thread org_id through every fixture. Registered
# AFTER the production guards (imported above via apps.api.db), which stamp
# the *active* org first when one is set — this only fills the remainder.
@event.listens_for(Session, "before_flush")
def _stamp_default_org_for_tests(session, flush_context, instances):
    for obj in session.new:
        if isinstance(obj, OrgScopedMixin) and obj.org_id is None:
            obj.org_id = DEFAULT_ORG_ID


@pytest.fixture(scope="session")
def event_loop_policy():
    """Use default event loop policy for session-scoped fixtures."""
    import asyncio

    return asyncio.DefaultEventLoopPolicy()


def _enable_foreign_keys(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


# Ready-made databases, one per schema this process has seen. Creating every
# table takes about 0.6s and copying the finished file about 0.01s, so each
# test gets a copy rather than a fresh build. The key is every table with its
# columns, so a test that registers more models or columns gets a database
# built with them. Each xdist worker is its own process and builds its own.
_SCHEMA_TEMPLATES: dict[tuple, Path] = {}


def _schema_key() -> tuple:
    return tuple(
        sorted(
            (name, tuple(column.name for column in table.columns))
            for name, table in Base.metadata.tables.items()
        )
    )


def _schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A SQLite file holding every table and the seeded default organization."""
    from apps.api.models import Organization
    from apps.api.tenancy import DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG

    key = _schema_key()
    template = _SCHEMA_TEMPLATES.get(key)
    if template is not None:
        return template

    template = tmp_path_factory.mktemp("schema-template") / "template.db"
    engine = create_engine(f"sqlite:///{template}")
    event.listen(engine, "connect", _enable_foreign_keys)
    try:
        Base.metadata.create_all(engine)
        # Seed the default organization (mirrors the baseline migration, 001_baseline_1_0_0)
        with Session(engine) as session:
            session.add(
                Organization(
                    id=DEFAULT_ORG_ID,
                    slug=DEFAULT_ORG_SLUG,
                    name=DEFAULT_ORG_NAME,
                    is_active=True,
                )
            )
            session.commit()
    finally:
        engine.dispose()
    _SCHEMA_TEMPLATES[key] = template
    return template


@pytest_asyncio.fixture(scope="function")
async def db_engine(tmp_path, tmp_path_factory):
    """Create a test database engine.

    Uses a temp file SQLite database for reliable async operations.
    Each test function gets a fresh database: its own copy of a file that
    already holds every table and the default organization.
    """
    db_path = tmp_path / "test.db"
    shutil.copyfile(_schema_template(tmp_path_factory), db_path)
    db_url = f"sqlite+aiosqlite:///{db_path}"

    engine = create_async_engine(
        db_url,
        echo=False,
        connect_args={"check_same_thread": False},
    )
    event.listen(engine.sync_engine, "connect", _enable_foreign_keys)

    yield engine

    # Cleanup
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(db_engine) -> AsyncGenerator[AsyncSession, None]:
    """Provide a database session for tests.

    Each test gets its own session with automatic rollback on completion.
    """
    async_session_factory = async_sessionmaker(
        db_engine,
        expire_on_commit=False,
        class_=AsyncSession,
    )

    async with async_session_factory() as session:
        yield session
        # Rollback any uncommitted changes
        await session.rollback()


# ============================================================
# Factory Fixtures for Common Test Data
# ============================================================


@pytest_asyncio.fixture
async def default_org(db_session: AsyncSession):
    """Return the seeded default organization."""
    from sqlalchemy import select

    from apps.api.models import Organization
    from apps.api.tenancy import DEFAULT_ORG_ID

    result = await db_session.execute(select(Organization).where(Organization.id == DEFAULT_ORG_ID))
    return result.scalar_one()


@pytest_asyncio.fixture
async def second_org(db_session: AsyncSession):
    """Create a second organization for cross-tenant isolation tests."""
    from apps.api.models import Organization

    org = Organization(
        id=uuid4(),
        slug="org-b",
        name="Org B",
        is_active=True,
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


@pytest_asyncio.fixture
async def sample_site(db_session: AsyncSession):
    """Create a sample site for testing."""
    from apps.api.models import Site

    site = Site(
        id=uuid4(),
        name="Test Site",
        description="A test site for unit tests",
        tags={"env": "test", "region": "us-east"},
    )
    db_session.add(site)
    await db_session.commit()
    await db_session.refresh(site)
    return site


@pytest_asyncio.fixture
async def sample_device(db_session: AsyncSession, sample_site):
    """Create a sample device for testing."""
    from apps.api.models import Device

    device = Device(
        id=uuid4(),
        name="test-router-01",
        hostname="test-router-01",
        mgmt_host="10.0.0.1",
        mgmt_ips=["10.0.0.1"],
        platform="ios-xe",
        site_id=sample_site.id,
        access_config={
            "ssh": {
                "username_ref": "{{ env('TEST_SSH_USER') }}",
                "password_ref": "{{ env('TEST_SSH_PASS') }}",
            }
        },
        tags={"role": "core", "region": "us-east"},
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    return device


@pytest_asyncio.fixture
async def sample_flow(db_session: AsyncSession):
    """Create a sample flow definition for testing."""
    from apps.api.models import FlowDefinition

    flow = FlowDefinition(
        id=uuid4(),
        name="Test Flow",
        description="A test flow for unit tests",
        definition_json={
            "version": "1.0",
            "nodes": [
                {"node_id": "start", "node_type": "start"},
                {
                    "node_id": "step1",
                    "node_type": "step",
                    "step": {
                        "name": "Test Step",
                        "tags": {"phase": "PREPARE", "kind": "CHECK"},
                        "handler": "probe.connectivity",
                        "params": {},
                    },
                },
                {"node_id": "end", "node_type": "terminal"},
            ],
            "edges": [
                {"from_node": "start", "to_node": "step1"},
                {"from_node": "step1", "to_node": "end"},
            ],
        },
        version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


@pytest_asyncio.fixture
async def sample_run(db_session: AsyncSession, sample_flow, sample_device):
    """Create a sample run for testing."""
    from apps.api.models import Run
    from packages.core.enums import RunStatus

    run = Run(
        id=uuid4(),
        name="Test Run",
        flow_id=sample_flow.id,
        flow_version=sample_flow.version,
        flow_name=sample_flow.name,
        workflow_id=f"test-workflow-{uuid4().hex[:8]}",
        status=RunStatus.PENDING,
        related_targets_json={"target": [str(sample_device.id)]},
        display_targets_json={"target": [sample_device.name]},
    )
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    return run
