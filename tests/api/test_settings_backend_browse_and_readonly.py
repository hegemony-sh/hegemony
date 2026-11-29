# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for read-only secret-backend types and the backend-contents browse endpoint.

Mirrors the in-memory-SQLite + direct-router-call fixture style of
``tests/api/test_settings_secret_backend_update.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.permissions import ADMIN_ROLES, lookup_permission
from apps.api.auth.principal import Principal
from apps.api.models import Base, SecretBackend
from apps.api.routers import secrets as secrets_router
from apps.api.routers.settings import list_secrets_backend_items
from apps.api.schemas import SecretCreate
from apps.api.services import secret_clients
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
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def _backend_row(backend_type: str, *, read_only: bool = False) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme=f"s{uuid4().hex[:8]}",
        name="Test Backend",
        type=backend_type,
        is_default=False,
        enabled=True,
        read_only=read_only,
        config={},
    )


def test_ensure_backend_writable_rejects_read_only_backend():
    """read_only is an admin-set flag on the backend instance, not a type capability."""
    with pytest.raises(HTTPException) as exc_info:
        secrets_router._ensure_backend_writable(_backend_row("vault", read_only=True))
    assert exc_info.value.status_code == 400
    assert "read-only" in exc_info.value.detail


def test_ensure_backend_writable_allows_writable_backend():
    secrets_router._ensure_backend_writable(_backend_row("vault"))  # must not raise


@pytest.mark.asyncio
async def test_create_secret_against_read_only_backend_returns_400(
    db_session: AsyncSession, mock_principal: Principal
):
    """The write is rejected up front with a clear 400, not a 503 from the backend."""
    backend = _backend_row("vault", read_only=True)
    db_session.add(backend)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            request=SecretCreate(
                name="db-password", values={"password": "x"}, backend_id=backend.id
            ),
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    assert exc_info.value.status_code == 400
    assert "read-only" in exc_info.value.detail


@pytest.mark.asyncio
async def test_browse_still_works_on_read_only_backend(db_session: AsyncSession, monkeypatch):
    """Read-only blocks writes only; listing backend contents stays allowed."""
    backend = _backend_row("vault", read_only=True)
    db_session.add(backend)
    await db_session.commit()
    monkeypatch.setattr(
        secret_clients, "get_backend_client", lambda _b, **_kw: _ListableFakeClient()
    )

    root = await list_secrets_backend_items(backend_id=backend.id, path="", db=db_session)
    assert root.entries == ["Engineering/", "Shared/"]


class _ListableFakeClient:
    def read(self, path: str) -> dict[str, Any] | None:  # pragma: no cover - unused
        return None

    def write(self, path: str, data: Any) -> None:  # pragma: no cover - unused
        return None

    def delete(self, path: str) -> None:  # pragma: no cover - unused
        return None

    def test(self) -> None:  # pragma: no cover - unused
        return None

    def list(self, path: str = "") -> list[str]:
        return ["Engineering/", "Shared/"] if path == "" else ["Database"]


class _PlainFakeClient:
    """A backend client without ``list`` — browsing must 501."""

    def read(self, path: str) -> dict[str, Any] | None:  # pragma: no cover - unused
        return None


@pytest.mark.asyncio
async def test_browse_lists_backend_contents(db_session: AsyncSession, monkeypatch):
    backend = _backend_row("vault_kv2")
    db_session.add(backend)
    await db_session.commit()
    monkeypatch.setattr(
        secret_clients, "get_backend_client", lambda _b, **_kw: _ListableFakeClient()
    )

    root = await list_secrets_backend_items(backend_id=backend.id, path="", db=db_session)
    assert root.path == ""
    assert root.entries == ["Engineering/", "Shared/"]

    # Paths are normalized (slashes stripped) before hitting the backend client.
    vault = await list_secrets_backend_items(
        backend_id=backend.id, path="/Engineering/", db=db_session
    )
    assert vault.path == "Engineering"
    assert vault.entries == ["Database"]


@pytest.mark.asyncio
async def test_browse_returns_501_when_backend_cannot_list(db_session: AsyncSession, monkeypatch):
    backend = _backend_row("vault_kv2")
    db_session.add(backend)
    await db_session.commit()
    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _b, **_kw: _PlainFakeClient())

    with pytest.raises(HTTPException) as exc_info:
        await list_secrets_backend_items(backend_id=backend.id, path="", db=db_session)
    assert exc_info.value.status_code == 501


@pytest.mark.asyncio
async def test_backend_read_only_flag_roundtrips_via_settings_endpoints(
    db_session: AsyncSession, mock_principal: Principal
):
    from apps.api.routers.settings import create_secrets_backend, update_secrets_backend
    from apps.api.schemas import SecretBackendCreate, SecretBackendUpdate

    created = await create_secrets_backend(
        request=SecretBackendCreate(
            tag="ro_roundtrip",
            scheme="ro_rt",
            name="RO Roundtrip",
            type="vault",
            is_default=False,
            read_only=True,
            config={"address": "http://vault:8200"},
        ),
        principal=mock_principal,
        db=db_session,
    )
    assert created.read_only is True

    updated = await update_secrets_backend(
        backend_id=created.id,
        request=SecretBackendUpdate(scheme="ro_rt", read_only=False),
        principal=mock_principal,
        db=db_session,
    )
    assert updated.read_only is False


def test_browse_route_is_admin_gated():
    rule = lookup_permission(
        "GET", "/settings/secrets-backends/00000000-0000-0000-0000-000000000000/items"
    )
    assert rule is not None, "Missing RBAC rule for the backend items browse route"
    assert rule.policy == "roles"
    assert rule.required_roles == ADMIN_ROLES
