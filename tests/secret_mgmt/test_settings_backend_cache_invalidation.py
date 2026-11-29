# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for settings backend cache invalidation hooks.

These tests ensure that settings CRUD operations invalidate cached API-side
backend clients immediately.
"""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base, SecretBackend
from apps.api.routers.settings import (
    create_secrets_backend,
    delete_secrets_backend,
    update_secrets_backend,
)
from apps.api.schemas import SecretBackendCreate, SecretBackendUpdate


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
    """Create a mock principal for testing."""
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.mark.asyncio
async def test_create_backend_invalidates_client_cache(
    monkeypatch, db_session: AsyncSession, mock_principal: Principal
):
    called_ids: list[str] = []

    def _clear_cache(backend_id=None):
        called_ids.append(str(backend_id) if backend_id is not None else "None")

    monkeypatch.setattr("apps.api.services.secret_clients.clear_backend_client_cache", _clear_cache)

    request = SecretBackendCreate(
        tag="vault_create_test",
        scheme="vault_create",
        name="Vault Create",
        type="vault_kv2",
        schema_type="vault_approle",
        is_default=False,
        config={
            "address": "http://vault:8200",
            "kv_mount": "hegemony",
            "api_role_id": "{{ file('hegemony_vault_api_role_id') }}",
            "api_secret_id": "{{ file('hegemony_vault_api_secret_id') }}",
        },
        description="test",
    )

    created = await create_secrets_backend(request=request, principal=mock_principal, db=db_session)

    assert called_ids == [str(created.id)]


@pytest.mark.asyncio
async def test_update_backend_invalidates_client_cache(
    monkeypatch, db_session: AsyncSession, mock_principal: Principal
):
    called_ids: list[str] = []

    def _clear_cache(backend_id=None):
        called_ids.append(str(backend_id) if backend_id is not None else "None")

    monkeypatch.setattr("apps.api.services.secret_clients.clear_backend_client_cache", _clear_cache)

    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="vault_update_test",
            scheme="vault_update",
            name="Vault Update",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=False,
            config={
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "api_role_id": "{{ file('hegemony_vault_api_role_id') }}",
                "api_secret_id": "{{ file('hegemony_vault_api_secret_id') }}",
            },
            description="before",
        ),
        principal=mock_principal,
        db=db_session,
    )

    called_ids.clear()  # isolate update behavior

    updated = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(
            scheme="vault_update",
            name="Vault Update Renamed",
            description="after",
        ),
        principal=mock_principal,
        db=db_session,
    )

    assert updated.name == "Vault Update Renamed"
    # Updates clear the whole cache: tier-1 clients embed secrets resolved from other
    # backends, so a change here can affect clients beyond the updated backend.
    assert called_ids == ["None"]


@pytest.mark.asyncio
async def test_delete_backend_invalidates_client_cache(
    monkeypatch, db_session: AsyncSession, mock_principal: Principal
):
    called_ids: list[str] = []

    def _clear_cache(backend_id=None):
        called_ids.append(str(backend_id) if backend_id is not None else "None")

    monkeypatch.setattr("apps.api.services.secret_clients.clear_backend_client_cache", _clear_cache)

    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="vault_delete_test",
            scheme="vault_delete",
            name="Vault Delete",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=False,
            config={
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "api_role_id": "{{ file('hegemony_vault_api_role_id') }}",
                "api_secret_id": "{{ file('hegemony_vault_api_secret_id') }}",
            },
            description="for-delete",
        ),
        principal=mock_principal,
        db=db_session,
    )

    called_ids.clear()  # isolate delete behavior

    await delete_secrets_backend(
        backend_id=created.id,
        principal=mock_principal,
        db=db_session,
    )

    # Deletes clear the whole cache: tier-1 clients may embed secrets resolved from
    # the deleted backend.
    assert called_ids == ["None"]

    remaining = await db_session.execute(
        select(SecretBackend).where(SecretBackend.id == created.id)
    )
    assert remaining.scalar_one_or_none() is None
