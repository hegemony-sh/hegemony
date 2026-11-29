# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the schema-driven sensitive-field policy on backend configs.

Plugins mark credential fields with ``x_secret_ref`` in their config schema (the same
marker the UI uses to render the secret picker); the host derives the no-plaintext
policy from those markers, so out-of-tree types (e.g. 1Password's ``connect_token``)
are protected without hardcoding their field names. The static baseline still applies
to types the registry does not know.

Fixture style mirrors ``tests/api/test_settings_secret_backend_update.py``.
"""

from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import Base
from apps.api.routers.settings import create_secrets_backend, update_secrets_backend
from apps.api.schemas import SecretBackendCreate, SecretBackendUpdate
from apps.api.services.secret_backend_validation import sensitive_config_fields
from packages.core.secret_backends import registry as reg

_TEST_TYPE = "sensitive_marker_test"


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


@pytest.fixture
def marker_backend_type() -> Iterator[str]:
    """Register a backend type whose schema marks ``connect_token`` as a secret ref."""
    reg.ensure_backends_loaded()
    facade = reg.SecretBackendRegistry()
    facade.register_backend_type(
        backend_type=_TEST_TYPE,
        display_name="Sensitive Marker Test",
        description="test type",
        factory=lambda config: object(),
        config_schema={
            "type": "object",
            "required": ["host", "connect_token"],
            "properties": {
                "host": {"type": "string"},
                "connect_token": {"type": "string", "x_secret_ref": True},
            },
        },
    )
    try:
        yield _TEST_TYPE
    finally:
        reg._BACKEND_TYPES.pop(_TEST_TYPE, None)


def _create_request(config: dict, *, suffix: str) -> SecretBackendCreate:
    return SecretBackendCreate(
        tag=f"marker_{suffix}",
        scheme=f"marker_{suffix}",
        name="Marker Backend",
        type=_TEST_TYPE,
        is_default=False,
        config=config,
    )


def test_sensitive_fields_include_schema_markers(marker_backend_type: str):
    fields = sensitive_config_fields(marker_backend_type)
    assert "connect_token" in fields
    # The static baseline stays included.
    assert "token" in fields
    assert "host" not in fields


def test_sensitive_fields_fall_back_to_baseline_for_unknown_type():
    fields = sensitive_config_fields("no_such_type")
    assert "token" in fields
    assert "connect_token" not in fields


@pytest.mark.asyncio
async def test_create_rejects_plaintext_in_schema_marked_field(
    db_session: AsyncSession, mock_principal: Principal, marker_backend_type: str
):
    with pytest.raises(HTTPException) as exc_info:
        await create_secrets_backend(
            request=_create_request(
                {"host": "https://connect.example.com", "connect_token": "ops_plaintext_token"},
                suffix="plain",
            ),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "connect_token" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_accepts_placeholder_in_schema_marked_field(
    db_session: AsyncSession, mock_principal: Principal, marker_backend_type: str
):
    created = await create_secrets_backend(
        request=_create_request(
            {"host": "https://connect.example.com", "connect_token": "{{ env('OP_TOKEN') }}"},
            suffix="ph",
        ),
        principal=mock_principal,
        db=db_session,
    )
    assert created.config["connect_token"] == "{{ env('OP_TOKEN') }}"


@pytest.mark.asyncio
async def test_update_rejects_plaintext_in_schema_marked_field(
    db_session: AsyncSession, mock_principal: Principal, marker_backend_type: str
):
    created = await create_secrets_backend(
        request=_create_request(
            {"host": "https://connect.example.com", "connect_token": "{{ env('OP_TOKEN') }}"},
            suffix="upd",
        ),
        principal=mock_principal,
        db=db_session,
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_secrets_backend(
            backend_id=created.id,
            request=SecretBackendUpdate(
                scheme="marker_upd",
                config={"connect_token": "ops_now_plaintext"},
            ),
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "connect_token" in str(exc_info.value.detail)
