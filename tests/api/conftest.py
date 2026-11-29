# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared fixtures for API tests.

``api_client`` drives the real ASGI app over HTTP with the test database
session shared by the router (``get_db``), the middleware (its provisioning
and PAT sessions), and any independent audit writer that falls back to the
default session factory — so everything a request writes is visible on
``db_session`` afterwards.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio

import apps.api.auth.rbac_middleware as rbac_mod
import apps.api.db as db_module
from apps.api.db import get_db
from apps.api.main import app


@pytest_asyncio.fixture
async def api_client(db_session, monkeypatch) -> AsyncGenerator[httpx.AsyncClient, None]:
    """An HTTP client for the app whose every DB path shares ``db_session``."""

    async def _get_test_db():
        yield db_session

    @asynccontextmanager
    async def _fake_session_factory():
        yield db_session

    app.dependency_overrides[get_db] = _get_test_db
    monkeypatch.setattr(rbac_mod, "async_session_factory", _fake_session_factory)
    monkeypatch.setattr(db_module, "async_session_factory", _fake_session_factory)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def _reset_tf_state_refusal_windows():
    """The managed-state refusal throttle is process-wide; start every test with it empty."""
    from apps.api.services.tf_state.events import reset_refusal_windows_for_tests

    reset_refusal_windows_for_tests()
    yield
    reset_refusal_windows_for_tests()
