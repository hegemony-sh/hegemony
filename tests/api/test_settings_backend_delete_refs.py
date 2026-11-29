# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow-definition reference checks on secret-backend deletion.

Flow steps may embed ``{{ secret('scheme://...') }}`` refs; deleting the backend
they resolve through would only surface at run time. Deletion must be refused while
a live flow draft or its committed version references the backend's scheme.
Fixture style mirrors ``tests/api/test_settings_secret_backend_update.py``.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base, FlowDefinition, FlowDefinitionVersion, SecretBackend
from apps.api.routers.settings import delete_secrets_backend


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def _backend_row(scheme: str) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme=scheme,
        name="Delete Ref Backend",
        type="vault_kv2",
        enabled=True,
        config={},
    )


def _flow_row(name: str, definition: dict) -> FlowDefinition:
    return FlowDefinition(
        id=uuid4(),
        name=name,
        definition_json=definition,
    )


_REFERENCING_DEFINITION = {
    "steps": [
        {
            "id": "step-1",
            "handler": "netcli.execute",
            "params": {"password": "{{ secret('flowdel://orgs/default/secrets/db/password') }}"},
        }
    ]
}


@pytest.mark.asyncio
async def test_delete_refused_while_flow_draft_references_backend(
    db_session: AsyncSession, mock_principal: Principal
):
    backend = _backend_row("flowdel")
    db_session.add(backend)
    db_session.add(_flow_row("uses-secret", _REFERENCING_DEFINITION))
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await delete_secrets_backend(backend.id, mock_principal, db_session)
    assert exc_info.value.status_code == 409
    assert "flow definition(s) reference it" in str(exc_info.value.detail)
    assert "'uses-secret'" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_delete_refused_while_committed_version_references_backend(
    db_session: AsyncSession, mock_principal: Principal
):
    """Runs execute the committed version, so it counts even if the draft was edited."""
    backend = _backend_row("flowdel")
    flow = _flow_row("committed-ref", {"steps": []})
    flow.committed_version = 1
    db_session.add_all(
        [
            backend,
            flow,
            FlowDefinitionVersion(
                id=uuid4(),
                flow_id=flow.id,
                version=1,
                definition_json=_REFERENCING_DEFINITION,
                created_at=datetime.now(UTC),
            ),
        ]
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await delete_secrets_backend(backend.id, mock_principal, db_session)
    assert exc_info.value.status_code == 409
    assert "'committed-ref'" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_delete_ignores_soft_deleted_flows_and_bare_literals(
    db_session: AsyncSession, mock_principal: Principal
):
    backend = _backend_row("flowdel")
    deleted_flow = _flow_row("deleted-flow", _REFERENCING_DEFINITION)
    deleted_flow.deleted_at = datetime.now(UTC)
    db_session.add_all(
        [
            backend,
            deleted_flow,
            # A bare scheme:// literal is not a secret() reference.
            _flow_row("bare-literal", {"steps": [{"params": {"url": "flowdel://not/a/ref"}}]}),
        ]
    )
    await db_session.commit()

    await delete_secrets_backend(backend.id, mock_principal, db_session)  # must not raise
