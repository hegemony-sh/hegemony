# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the secret-backend connectivity self-test endpoint.

POST /settings/secrets-backends/{id}/test builds the client and runs the plugin's
``test()``. The outcome always comes back with HTTP 200 (success + message) so the
UI renders pass/fail uniformly. Fixture style mirrors
``tests/api/test_secrets_claim.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth import Principal
from apps.api.models import Base, SecretBackend

# Alias: the endpoint's own name starts with test_, which pytest would collect.
from apps.api.routers.settings import (
    get_secrets_backend,
    list_secrets_backends,
    test_secrets_backend as run_connectivity_test,
)
from apps.api.services import secret_clients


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


class _FakeTestableClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def test(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def _patch_client(monkeypatch, client: Any) -> None:
    async def _get(_db, _backend):
        return client

    monkeypatch.setattr(secret_clients, "get_backend_client_for", _get)


def _backend_row(*, enabled: bool = True) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme=f"scheme_{uuid4().hex[:8]}",
        name="Testable Backend",
        type="vault",
        enabled=enabled,
        config={},
    )


@pytest.mark.asyncio
async def test_connectivity_success(db_session: AsyncSession, monkeypatch):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeTestableClient()
    _patch_client(monkeypatch, client)

    result = await run_connectivity_test(backend.id, db_session)

    assert result.success is True
    assert result.message is None
    assert client.calls == 1


@pytest.mark.asyncio
async def test_connectivity_failure_reports_backend_message(db_session: AsyncSession, monkeypatch):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    _patch_client(monkeypatch, _FakeTestableClient(error=RuntimeError("permission denied")))

    result = await run_connectivity_test(backend.id, db_session)

    assert result.success is False
    assert "permission denied" in (result.message or "")

    # The outcome is kept as the backend's health. Why it failed is the store's
    # own text, so a viewer, who may not run the test, does not get to read it.
    for role, reads_error in (("admin", True), ("viewer", False)):
        principal = Principal(sub="u", username="u", realm_roles=[role])
        (listed,) = await list_secrets_backends(principal, db_session)
        read = await get_secrets_backend(backend.id, principal, db_session)
        for shown in (listed, read):
            assert shown.last_test_ok is False
            assert shown.last_tested_at is not None
            assert ("permission denied" in (shown.last_test_error or "")) is reads_error


@pytest.mark.asyncio
async def test_connectivity_client_build_failure(db_session: AsyncSession, monkeypatch):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    async def _none(_db, _backend):
        return None

    monkeypatch.setattr(secret_clients, "get_backend_client_for", _none)

    result = await run_connectivity_test(backend.id, db_session)

    assert result.success is False
    assert "Failed to initialize" in (result.message or "")


@pytest.mark.asyncio
async def test_connectivity_disabled_backend_is_conflict(db_session: AsyncSession, monkeypatch):
    backend = _backend_row(enabled=False)
    db_session.add(backend)
    await db_session.commit()

    _patch_client(monkeypatch, _FakeTestableClient())

    with pytest.raises(HTTPException) as exc_info:
        await run_connectivity_test(backend.id, db_session)
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_connectivity_unknown_backend_is_404(db_session: AsyncSession):
    with pytest.raises(HTTPException) as exc_info:
        await run_connectivity_test(uuid4(), db_session)
    assert exc_info.value.status_code == 404
