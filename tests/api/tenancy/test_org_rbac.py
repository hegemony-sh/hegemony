# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HTTP-level per-org RBAC enforcement (Phase 3 flip).

Exercised through Personal Access Tokens, which synthesize a principal whose
roles are the token scopes and whose org binding drives resolution — the
whole strict-enforcement path (classify_route -> resolve_org_context ->
effective_org_roles) without needing to mint Keycloak JWTs.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

import apps.api.auth.rbac_middleware as rbac_mod
from apps.api.db import get_db
from apps.api.main import app
from apps.api.models import PersonalAccessToken
from apps.api.services import api_tokens as pat_svc
from packages.core import get_settings


@asynccontextmanager
async def _client_with_db(db_session) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _get_test_db():
        yield db_session

    @asynccontextmanager
    async def _fake_session_factory():
        yield db_session

    app.dependency_overrides[get_db] = _get_test_db
    original_factory = rbac_mod.async_session_factory
    rbac_mod.async_session_factory = _fake_session_factory  # type: ignore[assignment]
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        rbac_mod.async_session_factory = original_factory


async def _mint_pat(db_session, *, scopes, org_id=None) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    row = PersonalAccessToken(
        id=uuid4(),
        org_id=org_id,
        user_username="bot",
        name="test",
        token_hash=token_hash,
        display_prefix=display,
        scopes=scopes,
        issued_by_username="admin",
    )
    db_session.add(row)
    await db_session.commit()
    return plaintext


def _auth(token, org_ref=None):
    headers = {"Authorization": f"Bearer {token}"}
    if org_ref:
        headers["X-Org-Id"] = org_ref
    return headers


@pytest.fixture(autouse=True)
def _enable_auth(monkeypatch):
    # Real-auth path so the middleware performs strict org resolution + the
    # per-org effective-role check instead of the dev mock admin.
    monkeypatch.setattr(get_settings(), "auth_disabled", False)


class TestPerOrgRoleEnforcement:
    @pytest.mark.asyncio
    async def test_viewer_scope_reads_but_cannot_write(self, db_session, default_org):
        token = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)
        async with _client_with_db(db_session) as client:
            r = await client.get("/variables", headers=_auth(token))
            assert r.status_code == 200, r.text

            # POST /variables requires admin; viewer scope must be refused.
            r = await client.post(
                "/variables", json={"name": "X", "value": "v"}, headers=_auth(token)
            )
            assert r.status_code == 403, r.text

    @pytest.mark.asyncio
    async def test_admin_scope_can_write(self, db_session, default_org):
        token = await _mint_pat(db_session, scopes=["admin"], org_id=default_org.id)
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/variables", json={"name": "SMTP", "value": "v"}, headers=_auth(token)
            )
            assert r.status_code == 201, r.text


class TestPatOrgBinding:
    @pytest.mark.asyncio
    async def test_bound_pat_conflicting_header_is_403(self, db_session, default_org, second_org):
        token = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)
        async with _client_with_db(db_session) as client:
            # Header names a different org than the token is bound to.
            r = await client.get("/variables", headers=_auth(token, org_ref="org-b"))
            assert r.status_code == 403, r.text

    @pytest.mark.asyncio
    async def test_bound_pat_matching_header_ok(self, db_session, default_org):
        token = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)
        async with _client_with_db(db_session) as client:
            r = await client.get("/variables", headers=_auth(token, org_ref="default"))
            assert r.status_code == 200, r.text

    @pytest.mark.asyncio
    async def test_platform_admin_pat_selects_org_via_header(
        self, db_session, default_org, second_org
    ):
        # NULL org binding = platform token; an admin-scoped one is a platform
        # admin and may select any org via X-Org-Id without a membership.
        token = await _mint_pat(db_session, scopes=["admin"], org_id=None)
        async with _client_with_db(db_session) as client:
            r = await client.get("/variables", headers=_auth(token, org_ref="org-b"))
            assert r.status_code == 200, r.text

    @pytest.mark.asyncio
    async def test_platform_nonadmin_pat_without_membership_is_403(
        self, db_session, default_org, second_org
    ):
        # A non-admin platform token has no membership (its sub is pat:<id>),
        # so it cannot reach an arbitrary org it was not bound to.
        token = await _mint_pat(db_session, scopes=["viewer"], org_id=None)
        async with _client_with_db(db_session) as client:
            r = await client.get("/variables", headers=_auth(token, org_ref="org-b"))
            assert r.status_code == 403, r.text

    @pytest.mark.asyncio
    async def test_bound_admin_pat_cannot_escape_to_platform_or_other_org(
        self, db_session, default_org, second_org
    ):
        token = await _mint_pat(db_session, scopes=["admin"], org_id=default_org.id)
        async with _client_with_db(db_session) as client:
            # The admin scope remains valid for org-scoped writes but cannot
            # create organizations through a platform-admin route.
            r = await client.post(
                "/orgs",
                json={"slug": "pat-escape", "name": "PAT Escape"},
                headers=_auth(token),
            )
            assert r.status_code == 403, r.text

            # Nor may the binding be bypassed through a target-org route.
            r = await client.get("/orgs/org-b/members", headers=_auth(token))
            assert r.status_code == 403, r.text


class TestPatOrgScopedDataIsolation:
    @pytest.mark.asyncio
    async def test_bound_pat_sees_only_its_org_rows(self, db_session, default_org, second_org):
        from apps.api.models import Variable

        db_session.add(Variable(id=uuid4(), name="in-default", value="a", org_id=default_org.id))
        db_session.add(Variable(id=uuid4(), name="in-b", value="b", org_id=second_org.id))
        await db_session.commit()

        token = await _mint_pat(db_session, scopes=["viewer"], org_id=second_org.id)
        async with _client_with_db(db_session) as client:
            r = await client.get("/variables", headers=_auth(token))
            assert r.status_code == 200, r.text
            names = {v["name"] for v in r.json()}
            assert names == {"in-b"}
