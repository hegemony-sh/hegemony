# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for claiming discovered (unmanaged) backend secrets via POST /secrets.

A claim registers an existing backend path as a managed secret: metadata only, no
backend write, allowed on read-only backends. Fixture style mirrors
``tests/api/test_secrets_discovered.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth import Principal
from apps.api.models import Base, Secret, SecretBackend
from apps.api.routers import secrets as secrets_router
from apps.api.schemas import SecretCreate
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars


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


class _FakeReadableClient:
    """Serves existing data at one path; write/delete attempts are recorded."""

    def __init__(self, data: dict[str, dict[str, str]] | None = None) -> None:
        self.data = data if data is not None else {"Engineering/database": {"password": "s3cret"}}
        self.writes: list[tuple[str, dict[str, str]]] = []
        self.deletes: list[str] = []

    def read(self, path: str):
        return self.data.get(path)

    def write(self, path: str, values: dict[str, str]) -> None:
        self.writes.append((path, values))

    def delete(self, path: str) -> None:
        self.deletes.append(path)
        self.data.pop(path, None)


def _async_client(client: Any):
    async def _get(_db, _backend):
        return client

    return _get


def _backend_row(*, read_only: bool = False) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme="op",
        name="Claim Backend",
        type="vault",
        is_default=False,
        enabled=True,
        read_only=read_only,
        config={},
    )


def _claim_request(backend: SecretBackend, folder: str = "Engineering/database") -> SecretCreate:
    return SecretCreate(
        name="database",
        description="claimed from discovery",
        backend_id=backend.id,
        folder=folder,
        claim_existing=True,
    )


# --- schema validation -----------------------------------------------------------------


def test_claim_requires_folder():
    with pytest.raises(ValidationError, match="folder is required"):
        SecretCreate(name="x", claim_existing=True)


def test_claim_forbids_values():
    with pytest.raises(ValidationError, match="values must be empty"):
        SecretCreate(name="x", folder="a/b", claim_existing=True, values={"k": "v"})


def test_plain_create_still_requires_values():
    with pytest.raises(ValidationError, match="at least one key-value pair"):
        SecretCreate(name="x", folder="a/b")


# --- claim endpoint behaviour -----------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_registers_metadata_without_writing(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeReadableClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    result = await secrets_router.create_secret(
        _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert result.folder == "Engineering/database"
    assert result.keys == ["password"]
    # Nothing was written and the rotation age is unknown.
    assert client.writes == []
    assert result.last_rotated_at is None

    row = (await db_session.execute(select(Secret).where(Secret.name == "database"))).scalar_one()
    assert row.backend_id == backend.id
    assert row.folder == "Engineering/database"


@pytest.mark.asyncio
async def test_claim_works_on_read_only_backend(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Claiming writes nothing, so read-only backends — the ones most likely to hold
    unmanaged secrets — stay claimable."""
    backend = _backend_row(read_only=True)
    db_session.add(backend)
    await db_session.commit()

    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeReadableClient())
    )

    result = await secrets_router.create_secret(
        _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
    )
    assert result.keys == ["password"]


@pytest.mark.asyncio
async def test_claim_missing_backend_data_is_404(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeReadableClient(data={}))
    )

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_claim_of_already_managed_path_is_rejected(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="already-managed",
            backend_id=backend.id,
            folder="Engineering/database",
        )
    )
    await db_session.commit()

    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeReadableClient())
    )

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400
    assert "already manages" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_claim_of_path_managed_by_another_org_is_rejected(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """The backend-path check spans every org, like the unique index it guards.

    The request-scoped session guard hides other orgs' rows, so the check used to pass
    and the insert then failed on the index with a bare 409.
    """
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=uuid4(),
            name="owned-elsewhere",
            backend_id=backend.id,
            folder="Engineering/database",
        )
    )
    await db_session.commit()

    client = _FakeReadableClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    with org_context_vars(DEFAULT_ORG_CTX.org_id), pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400
    assert "already manages" in str(exc_info.value.detail)
    assert client.writes == []


@pytest.mark.asyncio
async def test_claim_allows_backend_native_folder_names(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Existing paths were named by the backend (e.g. a 1Password vault with spaces), so
    the strict create-time charset rules must not apply to claims."""
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeReadableClient(data={"Engineering Team/db password": {"password": "x"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    result = await secrets_router.create_secret(
        _claim_request(backend, folder="Engineering Team/db password"),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )
    assert result.folder == "Engineering Team/db password"


@pytest.mark.asyncio
async def test_claim_rejects_traversal_folder(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    monkeypatch.setattr(
        secrets_router, "get_backend_client_for", _async_client(_FakeReadableClient())
    )

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            _claim_request(backend, folder="../outside"),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
    assert exc_info.value.status_code == 400


# --- deleting (unclaiming) claimed secrets ------------------------------------------------


@pytest.mark.asyncio
async def test_delete_claimed_secret_never_deletes_backend_data(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Deleting a claimed secret is an unclaim: metadata goes, backend data stays."""
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeReadableClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    created = await secrets_router.create_secret(
        _claim_request(backend), mock_principal, DEFAULT_ORG_CTX, db_session
    )
    assert created.claimed is True

    result = await secrets_router.delete_secret(
        created.id, mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert result["backend_data_deleted"] is False
    assert client.deletes == []
    assert client.data["Engineering/database"] == {"password": "s3cret"}
    row = (
        await db_session.execute(select(Secret).where(Secret.id == created.id))
    ).scalar_one_or_none()
    assert row is None


@pytest.mark.asyncio
async def test_delete_claimed_secret_allowed_on_read_only_and_disabled_backend(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Unclaiming touches no backend data, so read-only/disabled gates must not block it."""
    backend = _backend_row(read_only=True)
    backend.enabled = False
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="claimed-on-frozen-backend",
            backend_id=backend.id,
            folder="Engineering/database",
            claimed=True,
        )
    )
    await db_session.commit()

    client = _FakeReadableClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    row = (
        await db_session.execute(select(Secret).where(Secret.name == "claimed-on-frozen-backend"))
    ).scalar_one()
    result = await secrets_router.delete_secret(row.id, mock_principal, DEFAULT_ORG_CTX, db_session)

    assert result["backend_data_deleted"] is False
    assert client.deletes == []


@pytest.mark.asyncio
async def test_delete_managed_secret_still_deletes_backend_data(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="managed-secret",
            backend_id=backend.id,
            folder="Engineering/database",
            claimed=False,
        )
    )
    await db_session.commit()

    client = _FakeReadableClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    row = (
        await db_session.execute(select(Secret).where(Secret.name == "managed-secret"))
    ).scalar_one()
    result = await secrets_router.delete_secret(row.id, mock_principal, DEFAULT_ORG_CTX, db_session)

    assert result["backend_data_deleted"] is True
    assert client.deletes == ["Engineering/database"]
