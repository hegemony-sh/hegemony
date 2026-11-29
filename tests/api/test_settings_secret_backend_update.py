# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the secrets-backend update endpoint's config merge/delete semantics.

Mirrors the fixture setup in
``tests/secret_mgmt/test_settings_backend_cache_invalidation.py`` (in-memory
SQLite + a direct call into the router function).
"""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base
from apps.api.routers.settings import create_secrets_backend, update_secrets_backend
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
async def test_update_with_null_config_value_deletes_key(
    db_session: AsyncSession, mock_principal: Principal
):
    """An explicit null in request.config removes that key from stored config.

    This is how the UI asks the server to clear a field: SchemaForm drops the
    key locally, and the form's submit handler re-adds it as `null` so the
    server doesn't silently keep the old value via the merge below.
    """
    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="vault_null_test",
            scheme="vault_null",
            name="Vault Null Test",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=False,
            config={
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "token": "{{ env('VAULT_TOKEN') }}",
            },
            description="before",
        ),
        principal=mock_principal,
        db=db_session,
    )

    updated = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(
            scheme="vault_null",
            config={"token": None},
        ),
        principal=mock_principal,
        db=db_session,
    )

    assert "token" not in updated.config
    assert updated.config["address"] == "http://vault:8200"
    assert updated.config["kv_mount"] == "hegemony"


@pytest.mark.asyncio
async def test_update_config_omitted_keys_are_merge_preserved(
    db_session: AsyncSession, mock_principal: Principal
):
    """Keys absent from request.config (not sent as null) keep their stored value."""
    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="vault_merge_test",
            scheme="vault_merge",
            name="Vault Merge Test",
            type="vault_kv2",
            schema_type="vault_approle",
            is_default=False,
            config={
                "address": "http://vault:8200",
                "kv_mount": "hegemony",
                "token": "{{ env('VAULT_TOKEN') }}",
            },
            description="before",
        ),
        principal=mock_principal,
        db=db_session,
    )

    updated = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(
            scheme="vault_merge",
            config={"kv_mount": "hegemony-v2"},
        ),
        principal=mock_principal,
        db=db_session,
    )

    assert updated.config["kv_mount"] == "hegemony-v2"
    # Untouched keys survive the partial update.
    assert updated.config["address"] == "http://vault:8200"
    assert updated.config["token"] == "{{ env('VAULT_TOKEN') }}"


@pytest.mark.asyncio
async def test_update_toggles_enabled(db_session: AsyncSession, mock_principal: Principal):
    """The enabled flag is admin-toggleable through the update endpoint."""
    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="vault_enable_test",
            scheme="vault_enable",
            name="Vault Enable Test",
            type="vault_kv2",
            config={"address": "http://vault:8200"},
        ),
        principal=mock_principal,
        db=db_session,
    )
    assert created.enabled is True

    disabled = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(scheme="vault_enable", enabled=False),
        principal=mock_principal,
        db=db_session,
    )
    assert disabled.enabled is False

    re_enabled = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(scheme="vault_enable", enabled=True),
        principal=mock_principal,
        db=db_session,
    )
    assert re_enabled.enabled is True


@pytest.mark.asyncio
async def test_disable_refused_while_another_backend_references_scheme(
    db_session: AsyncSession, mock_principal: Principal
):
    """Disabling a tier-0 backend would break the tier-1 backends resolving through it."""
    tier0 = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="boot_backend",
            scheme="boot_backend",
            name="Bootstrap",
            type="vault_kv2",
            config={"address": "http://vault:8200"},
        ),
        principal=mock_principal,
        db=db_session,
    )
    await create_secrets_backend(
        request=SecretBackendCreate(
            tag="dependent_backend",
            scheme="dependent_backend",
            name="Dependent",
            type="vault_kv2",
            config={
                "address": "http://other:8200",
                "token": "{{ secret('boot_backend://path/key') }}",
            },
        ),
        principal=mock_principal,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_secrets_backend(
            backend_id=tier0.id,
            request=SecretBackendUpdate(scheme="boot_backend", enabled=False),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "cannot be disabled" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_rejects_unknown_backend_type(
    db_session: AsyncSession, mock_principal: Principal
):
    """A typo'd type must fail at create time, not as a 503 at first client build."""
    with pytest.raises(HTTPException) as exc_info:
        await create_secrets_backend(
            request=SecretBackendCreate(
                tag="typo_backend",
                scheme="typo_backend",
                name="Typo Backend",
                type="vautl_kv2",
                config={"address": "http://vault:8200"},
            ),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "Unknown secret backend type" in str(exc_info.value.detail)
