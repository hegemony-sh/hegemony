# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Write-time cross-org reference integrity (what the SELECT-scoping net can't cover).

The session guard filters reads and stamps writes, but does not validate
foreign-key targets supplied in a request body. These tests prove the
explicit reference checks reject cross-org FKs.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

import apps.api.auth.rbac_middleware as rbac_mod
from apps.api.db import get_db
from apps.api.main import app
from apps.api.models import NotificationDestination, Site


@asynccontextmanager
async def _client_with_db(db_session) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _get_test_db():
        yield db_session

    @asynccontextmanager
    async def _fake_session_factory():
        yield db_session

    app.dependency_overrides[get_db] = _get_test_db
    original = rbac_mod.async_session_factory
    rbac_mod.async_session_factory = _fake_session_factory  # type: ignore[assignment]
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        rbac_mod.async_session_factory = original


class TestDeviceSiteReference:
    @pytest.mark.asyncio
    async def test_create_device_rejects_cross_org_site(self, db_session, default_org, second_org):
        # Site lives in org B.
        site_b = Site(id=uuid4(), name="site-b", org_id=second_org.id)
        db_session.add(site_b)
        await db_session.commit()

        async with _client_with_db(db_session) as client:
            # Default org tries to attach the device to org B's site.
            r = await client.post(
                "/devices",
                json={"name": "d1", "mgmt_host": "10.0.0.1", "site_id": str(site_b.id)},
            )
            assert r.status_code == 404, r.text
            assert "site" in r.text.lower()

    @pytest.mark.asyncio
    async def test_create_device_accepts_same_org_site(self, db_session, default_org):
        site = Site(id=uuid4(), name="site-a", org_id=default_org.id)
        db_session.add(site)
        await db_session.commit()

        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/devices",
                json={"name": "d1", "mgmt_host": "10.0.0.1", "site_id": str(site.id)},
            )
            assert r.status_code in (200, 201), r.text
            assert r.json()["site_id"] == str(site.id)


class TestSubscriptionReferences:
    @pytest.mark.asyncio
    async def test_subscription_rejects_cross_org_destination(
        self, db_session, default_org, second_org
    ):
        from apps.api.models import FlowDefinition

        flow = FlowDefinition(
            id=uuid4(),
            name="f",
            definition_json={"version": "1.0", "nodes": [], "edges": []},
            version=1,
            org_id=default_org.id,
        )
        dest_b = NotificationDestination(
            id=uuid4(),
            name="dest-b",
            type="email",
            enabled=True,
            config_json={"to": ["x@example.com"]},
            org_id=second_org.id,
        )
        db_session.add_all([flow, dest_b])
        await db_session.commit()

        async with _client_with_db(db_session) as client:
            # flow is in default org, destination is in org B -> cross-org -> 404
            r = await client.post(
                f"/flows/{flow.id}/subscriptions",
                json={"destination_id": str(dest_b.id), "event": "run.completed"},
            )
            assert r.status_code == 404, r.text
