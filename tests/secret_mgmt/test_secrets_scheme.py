# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression tests for secret backend scheme handling.

These tests cover two critical invariants:

1) Secret references are scheme-based (e.g. vault://path/key), not tag-based.
2) API responses include backend_scheme so the UI can generate correct refs.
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
from apps.api.models import Base, Device, NotificationDestination, Secret, SecretBackend, Site
from apps.api.routers.secrets import get_secret, list_secrets
from apps.api.routers.settings import delete_secrets_backend
from apps.api.schemas import SecretRead, SecretSummary
from tests.tenancy_helpers import DEFAULT_ORG_CTX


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
        realm_roles=["operator", "viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


class TestSecretReadIncludesBackendScheme:
    @pytest.mark.asyncio
    async def test_list_secrets_includes_backend_scheme(self, db_session: AsyncSession):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_internal",
            scheme="vault",
            name="Internal OpenBao",
            type="vault_kv2",
            enabled=True,
            is_default=True,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)
        await db_session.commit()
        await db_session.refresh(backend)

        secret = Secret(
            id=uuid4(),
            org_id=None,
            name="db-password",
            description=None,
            backend_id=backend.id,
            folder="orgs/default/secrets/db-password",
            created_at=datetime.now(UTC),
        )
        db_session.add(secret)
        await db_session.commit()

        result = await list_secrets(org=DEFAULT_ORG_CTX, db=db_session)
        assert len(result) == 1
        assert result[0].backend_scheme == "vault"

    @pytest.mark.asyncio
    async def test_get_secret_includes_backend_scheme_even_if_backend_disabled(
        self, db_session: AsyncSession
    ):
        # Backend disabled to avoid backend I/O in get_secret() (keys fetch).
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_internal",
            scheme="vault",
            name="Internal OpenBao",
            type="vault_kv2",
            enabled=False,
            is_default=True,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)
        await db_session.commit()
        await db_session.refresh(backend)

        secret = Secret(
            id=uuid4(),
            org_id=None,
            name="api-token",
            description=None,
            backend_id=backend.id,
            folder="orgs/default/secrets/api-token",
            created_at=datetime.now(UTC),
        )
        db_session.add(secret)
        await db_session.commit()
        await db_session.refresh(secret)

        result = await get_secret(secret_id=secret.id, org=DEFAULT_ORG_CTX, db=db_session)
        assert result.backend_scheme == "vault"


class TestDeleteBackendScansSchemeReferences:
    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_devices_access_config_reference_scheme(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        # tag != scheme is the important bit.
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        site = Site(
            id=uuid4(),
            name="Site A",
            tags={},
        )
        db_session.add(site)
        db_session.add(
            Device(
                id=uuid4(),
                name="router-ssh",
                hostname="router-ssh",
                mgmt_host="192.0.2.11",
                platform="ios-xe",
                site_id=site.id,
                access_config={
                    "ssh": {"password_ref": "{{ secret('vault://credentials/router/password') }}"}
                },
            )
        )
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "access" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_soft_deleted_device_access_config_reference_scheme(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        site = Site(
            id=uuid4(),
            name="Site Soft Deleted",
            tags={},
        )
        db_session.add(site)
        db_session.add(
            Device(
                id=uuid4(),
                name="router-soft-deleted-ssh",
                hostname="router-soft-deleted-ssh",
                mgmt_host="192.0.2.14",
                platform="ios-xe",
                site_id=site.id,
                deleted_at=datetime.now(UTC),
                access_config={
                    "ssh": {"password_ref": "{{ secret('vault://credentials/router/password') }}"}
                },
            )
        )
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "access" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_access_config_reference_with_double_quotes(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        site = Site(
            id=uuid4(),
            name="Site B",
            tags={},
        )
        db_session.add(site)
        db_session.add(
            Device(
                id=uuid4(),
                name="router-ssh-double-quoted",
                hostname="router-ssh-double-quoted",
                mgmt_host="192.0.2.12",
                platform="ios-xe",
                site_id=site.id,
                access_config={
                    "ssh": {"password_ref": '{{ secret("vault://credentials/router/password") }}'}
                },
            )
        )
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "access" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_access_config_reference_uses_jinja_filter(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        site = Site(
            id=uuid4(),
            name="Site C",
            tags={},
        )
        db_session.add(site)
        db_session.add(
            Device(
                id=uuid4(),
                name="router-ssh-filtered",
                hostname="router-ssh-filtered",
                mgmt_host="192.0.2.13",
                platform="ios-xe",
                site_id=site.id,
                access_config={
                    "ssh": {
                        "password_ref": "{{ secret('vault://credentials/router/password') | mandatory }}"
                    }
                },
            )
        )
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "access" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_delete_backend_ignores_bare_or_loose_scheme_fragments(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        site = Site(
            id=uuid4(),
            name="Site D",
            tags={},
        )
        db_session.add(site)
        db_session.add_all(
            [
                Device(
                    id=uuid4(),
                    name="router-ssh-bare",
                    hostname="router-ssh-bare",
                    mgmt_host="192.0.2.14",
                    platform="ios-xe",
                    site_id=site.id,
                    access_config={"ssh": {"password_ref": "vault://credentials/router/password"}},
                ),
                Device(
                    id=uuid4(),
                    name="router-ssh-loose",
                    hostname="router-ssh-loose",
                    mgmt_host="192.0.2.15",
                    platform="ios-xe",
                    site_id=site.id,
                    access_config={
                        "ssh": {"password_ref": "secret('vault://credentials/router/password')"}
                    },
                ),
            ]
        )
        await db_session.commit()

        await delete_secrets_backend(
            backend_id=backend.id,
            principal=mock_principal,
            db=db_session,
        )

        assert await db_session.get(SecretBackend, backend.id) is None

    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_notification_references_scheme_with_double_quotes(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        destination = NotificationDestination(
            id=uuid4(),
            name="webhook-double-quoted",
            type="webhook",
            enabled=True,
            config_json={"auth_token_ref": '{{ secret("vault://notifications/webhook/token") }}'},
            created_at=datetime.now(UTC),
        )
        db_session.add(destination)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "notification" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_delete_backend_blocks_if_notification_reference_uses_jinja_filters(
        self, db_session: AsyncSession, mock_principal: Principal
    ):
        backend = SecretBackend(
            id=uuid4(),
            tag="vault_prod",
            scheme="vault",
            name="Prod Vault",
            type="vault_kv2",
            enabled=True,
            is_default=False,
            config={},
            created_at=datetime.now(UTC),
        )
        db_session.add(backend)

        destination = NotificationDestination(
            id=uuid4(),
            name="webhook-filtered",
            type="webhook",
            enabled=True,
            config_json={
                "auth_token_ref": (
                    "{{ secret('vault://notifications/webhook/token') "
                    "| mandatory | regex_replace('^', 'Bearer ') }}"
                )
            },
            created_at=datetime.now(UTC),
        )
        db_session.add(destination)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await delete_secrets_backend(
                backend_id=backend.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409
        assert "notification" in str(exc.value.detail).lower()


class TestDeprecationContract:
    def test_secret_read_exposes_backend_scheme_only(self):
        schema = SecretRead.model_json_schema()
        props = schema.get("properties", {})
        assert "backend_scheme" in props
        assert "backend_tag" not in props

    def test_secret_summary_exposes_backend_scheme_only(self):
        schema = SecretSummary.model_json_schema()
        props = schema.get("properties", {})
        assert "backend_scheme" in props
        assert "backend_tag" not in props
