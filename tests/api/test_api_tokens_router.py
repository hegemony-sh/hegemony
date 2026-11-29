# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Integration tests for the api_tokens router and PAT RBAC branch.

Covers:
- Admin happy path (create, list, revoke) with auth disabled (mock admin).
- PAT bearer authentication path through the RBAC middleware:
    * valid token → request authenticates as the PAT's owner
    * revoked token → 401
    * expired token → 401
    * unknown ``hgm_pat_*`` → 401
    * malformed ``hgm_pat_*`` (e.g. random gibberish but right prefix) → 401
- PAT-cannot-mint-PAT: PAT-authenticated request to POST /api-tokens → 403.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from apps.api.auth import rbac_middleware as rbac_mod
from apps.api.db import get_db
from apps.api.main import app
from apps.api.models import PersonalAccessToken
from apps.api.services import api_tokens as svc
from packages.core import get_settings


@asynccontextmanager
async def _client_with_db(db_session) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Build a TestClient sharing the same DB session with router + middleware."""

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


# -----------------------------------------------------------------------------
# Admin happy-path (auth disabled — mock admin principal)
# -----------------------------------------------------------------------------


class TestApiTokensRouter:
    @pytest.mark.asyncio
    async def test_create_returns_plaintext_once_and_persists_hash_only(self, db_session):
        async with _client_with_db(db_session) as client:
            resp = await client.post(
                "/api-tokens",
                json={
                    "name": "Postman",
                    "scopes": ["viewer"],
                    "expires_in_days": 30,
                },
            )
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert body["token"].startswith(svc.TOKEN_PREFIX)
            assert body["display_prefix"] == body["token"][:12]
            assert body["scopes"] == ["viewer"]
            assert body["user_username"] == "dev"

        # Confirm only the hash is persisted (no plaintext column)
        from sqlalchemy import select

        rows = (await db_session.execute(select(PersonalAccessToken))).scalars().all()
        assert len(rows) == 1
        stored = rows[0]
        assert stored.token_hash == svc.hash_token(body["token"])
        # The plaintext must NOT appear anywhere on the row
        for col in (stored.name, stored.display_prefix, stored.user_username):
            assert body["token"] not in (col or "")

    @pytest.mark.asyncio
    async def test_list_excludes_revoked_by_default(self, db_session):
        async with _client_with_db(db_session) as client:
            r1 = await client.post(
                "/api-tokens",
                json={"name": "a", "scopes": ["viewer"]},
            )
            r2 = await client.post(
                "/api-tokens",
                json={"name": "b", "scopes": ["viewer"]},
            )
            assert r1.status_code == 201 and r2.status_code == 201
            tok_id_b = r2.json()["id"]

            rev = await client.delete(f"/api-tokens/{tok_id_b}")
            assert rev.status_code == 200
            assert rev.json()["revoked"] == 1

            active = await client.get("/api-tokens")
            assert active.status_code == 200
            assert active.json()["total"] == 1

            full = await client.get("/api-tokens?include_revoked=true")
            assert full.json()["total"] == 2

    @pytest.mark.asyncio
    async def test_revoke_unknown_returns_404(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.delete(f"/api-tokens/{uuid4()}")
            assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_create_rejects_unknown_scope(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/api-tokens",
                json={"name": "x", "scopes": ["wizard"]},
            )
            # Pydantic schema constrains the literal; expect 422 from validation
            assert r.status_code in (400, 422)

    @pytest.mark.asyncio
    async def test_platform_admin_bogus_org_id_returns_404_not_500(self, db_session):
        # A platform admin (dev mock) may name any org; a non-existent one
        # must be rejected cleanly instead of hitting the FK as a 500.
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/api-tokens",
                json={
                    "name": "bound",
                    "scopes": ["viewer"],
                    "org_id": str(uuid4()),
                },
            )
            assert r.status_code == 404, r.text


# -----------------------------------------------------------------------------
# PAT validation through the RBAC middleware (auth enabled)
# -----------------------------------------------------------------------------


class TestPatRbacAuth:
    @pytest.fixture(autouse=True)
    def _enable_auth(self, monkeypatch):
        # Flip the singleton so the middleware takes the real-auth code path.
        monkeypatch.setattr(get_settings(), "auth_disabled", False)

    async def _insert_pat(
        self,
        db_session,
        *,
        scopes: list[str],
        revoked: bool = False,
        expires_at: datetime | None = None,
    ) -> tuple[str, PersonalAccessToken]:
        plaintext, token_hash, display = svc.generate_token()
        row = PersonalAccessToken(
            id=uuid4(),
            user_username="bob",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            expires_at=expires_at,
            revoked_at=datetime.now(UTC) if revoked else None,
            issued_by_username="admin",
        )
        db_session.add(row)
        await db_session.commit()
        await db_session.refresh(row)
        return plaintext, row

    @pytest.mark.asyncio
    async def test_valid_pat_authenticates(self, db_session):
        plaintext, _ = await self._insert_pat(db_session, scopes=["admin"])
        async with _client_with_db(db_session) as client:
            r = await client.get(
                "/api-tokens",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert r.status_code == 200, r.text

    @pytest.mark.asyncio
    async def test_revoked_pat_returns_401(self, db_session):
        plaintext, _ = await self._insert_pat(db_session, scopes=["admin"], revoked=True)
        async with _client_with_db(db_session) as client:
            r = await client.get(
                "/api-tokens",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_expired_pat_returns_401(self, db_session):
        plaintext, _ = await self._insert_pat(
            db_session,
            scopes=["admin"],
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        async with _client_with_db(db_session) as client:
            r = await client.get(
                "/api-tokens",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_a_pat_from_before_a_pepper_rotation_works_and_moves(
        self, db_session, monkeypatch
    ):
        settings = get_settings()
        monkeypatch.setattr(settings, "pat_pepper", "old-pepper")
        monkeypatch.setattr(settings, "pat_pepper_previous", "")
        plaintext, row = await self._insert_pat(db_session, scopes=["admin"])
        headers = {"Authorization": f"Bearer {plaintext}"}
        monkeypatch.setattr(settings, "pat_pepper", "new-pepper")

        async with _client_with_db(db_session) as client:
            # A new pepper alone would lock the token out.
            assert (await client.get("/api-tokens", headers=headers)).status_code == 401
            monkeypatch.setattr(settings, "pat_pepper_previous", "old-pepper")
            r = await client.get("/api-tokens", headers=headers)
            assert r.status_code == 200, r.text

        await db_session.refresh(row)
        assert row.token_hash == svc.hash_token(plaintext)
        # Moved, so it keeps working once the previous pepper is gone.
        monkeypatch.setattr(settings, "pat_pepper_previous", "")
        async with _client_with_db(db_session) as client:
            r = await client.get("/api-tokens", headers=headers)
            assert r.status_code == 200, r.text

    @pytest.mark.asyncio
    async def test_unknown_pat_returns_401(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.get(
                "/api-tokens",
                headers={"Authorization": f"Bearer {svc.TOKEN_PREFIX}deadbeefnotreal"},
            )
            assert r.status_code == 401

    @pytest.mark.asyncio
    async def test_pat_cannot_mint_another_pat(self, db_session):
        plaintext, _ = await self._insert_pat(db_session, scopes=["admin"])
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/api-tokens",
                headers={"Authorization": f"Bearer {plaintext}"},
                json={"name": "evil", "scopes": ["admin"]},
            )
            assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_pat_cannot_revoke_via_pat(self, db_session):
        plaintext, row = await self._insert_pat(db_session, scopes=["admin"])
        async with _client_with_db(db_session) as client:
            r = await client.delete(
                f"/api-tokens/{row.id}",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert r.status_code == 403


# -----------------------------------------------------------------------------
# Org-admin confinement (direct router calls): a non-platform-admin manages
# only their active org's PATs; another org's tokens read as not-found.
# -----------------------------------------------------------------------------


def _org_admin_request(org_ctx):
    from starlette.requests import Request

    req = Request({"type": "http", "state": {}})
    req.state.org = org_ctx
    req.state.auth_method = "jwt"
    return req


def _org_admin_principal():
    from apps.api.auth.principal import Principal

    # No realm/client "admin" role -> is_platform_admin() is False; the org
    # role lives in the OrgContext, not in Keycloak claims.
    return Principal(sub="kc-orgadmin", username="orgadmin", realm_roles=[], client_roles=[])


def _org_ctx(org):
    from apps.api.tenancy import OrgContext

    return OrgContext(
        org_id=org.id,
        org_slug=org.slug,
        org_name=org.name,
        role="admin",
        is_platform_admin=False,
    )


async def _pat_in(db_session, org_id, name: str, tag: str) -> PersonalAccessToken:
    row = PersonalAccessToken(
        id=uuid4(),
        org_id=org_id,
        user_username="bob",
        name=name,
        token_hash=f"hash-{tag}".encode(),
        display_prefix=f"hgm_pat_{tag}"[:12],
        scopes=["viewer"],
        issued_by_username="admin",
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


class TestPatOrgConfinement:
    @pytest.mark.asyncio
    async def test_org_admin_list_confined_to_active_org(self, db_session, default_org, second_org):
        from apps.api.routers import api_tokens as router

        await _pat_in(db_session, default_org.id, "a-token", "a")
        await _pat_in(db_session, second_org.id, "b-token", "b")

        resp = await router.list_personal_access_tokens(
            request=_org_admin_request(_org_ctx(default_org)),
            principal=_org_admin_principal(),
            db=db_session,
        )
        names = {item.name for item in resp.items}
        assert names == {"a-token"}

    @pytest.mark.asyncio
    async def test_org_admin_cannot_revoke_other_orgs_token(
        self, db_session, default_org, second_org
    ):
        from fastapi import HTTPException

        from apps.api.routers import api_tokens as router

        other = await _pat_in(db_session, second_org.id, "b-token", "b2")

        with pytest.raises(HTTPException) as exc:
            await router.revoke_personal_access_token(
                request=_org_admin_request(_org_ctx(default_org)),
                token_id=other.id,
                principal=_org_admin_principal(),
                db=db_session,
            )
        assert exc.value.status_code == 404
        # The token must remain active in its own org.
        await db_session.refresh(other)
        assert other.revoked_at is None
