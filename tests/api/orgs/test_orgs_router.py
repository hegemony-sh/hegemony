# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HTTP tests for the organization & membership management endpoints."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

import apps.api.auth.rbac_middleware as rbac_mod
from apps.api.db import get_db
from apps.api.main import app
from apps.api.models import AuditLog, OrgMembership, PersonalAccessToken, User
from apps.api.services import api_tokens as pat_svc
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


async def _add_user(db_session, *, sub=None, username="carol") -> User:
    user = User(sub=sub or f"kc-{uuid4().hex[:12]}", username=username, is_active=True)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


class TestOrgLifecycle:
    @pytest.mark.asyncio
    async def test_create_list_get(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme Corp"})
            assert r.status_code == 201, r.text
            created = r.json()
            assert created["slug"] == "acme"
            assert created["is_active"] is True

            r = await client.get("/orgs")
            assert r.status_code == 200
            slugs = [o["slug"] for o in r.json()["items"]]
            assert "acme" in slugs and "default" in slugs

            r = await client.get("/orgs/acme")
            assert r.status_code == 200
            assert r.json()["id"] == created["id"]

            r = await client.get(f"/orgs/{created['id']}")
            assert r.status_code == 200
            assert r.json()["slug"] == "acme"

    @pytest.mark.asyncio
    async def test_create_duplicate_slug_conflict(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "default", "name": "Clash"})
            assert r.status_code == 409

    @pytest.mark.asyncio
    async def test_invalid_slug_rejected(self, db_session):
        async with _client_with_db(db_session) as client:
            for bad in ("Bad_Slug", "-lead", "trail-", "UPPER", "a"):
                r = await client.post("/orgs", json={"slug": bad, "name": "X"})
                assert r.status_code == 422, bad

    @pytest.mark.asyncio
    async def test_update_fields_but_not_slug(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            org_id = r.json()["id"]

            r = await client.patch(f"/orgs/{org_id}", json={"name": "Acme Renamed"})
            assert r.status_code == 200
            assert r.json()["name"] == "Acme Renamed"

            # Slug is immutable: payload carrying slug is rejected outright
            r = await client.patch(f"/orgs/{org_id}", json={"slug": "acme2"})
            assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_delete_requires_deactivation(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "gone", "name": "Ephemeral"})
            org_id = r.json()["id"]

            r = await client.delete(f"/orgs/{org_id}")
            assert r.status_code == 409  # still active

            r = await client.patch(f"/orgs/{org_id}", json={"is_active": False})
            assert r.status_code == 200

            r = await client.delete(f"/orgs/{org_id}")
            assert r.status_code == 200

            r = await client.get(f"/orgs/{org_id}")
            assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_mutations_emit_audit_logs(self, db_session):
        async with _client_with_db(db_session) as client:
            resp = await client.post("/orgs", json={"slug": "audited", "name": "Audited"})
            created_id = resp.json()["id"]
        result = await db_session.execute(
            select(AuditLog).where(AuditLog.event_type == "org.created")
        )
        entries = result.scalars().all()
        assert len(entries) == 1
        assert entries[0].resource_type == "organization"
        # The lifecycle event attributes to the target org, not the acting
        # admin's active org.
        assert str(entries[0].org_id) == created_id


class TestOrgMembers:
    @pytest.mark.asyncio
    async def test_add_by_username_and_list(self, db_session, default_org):
        user = await _add_user(db_session, username="carol")
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/orgs/default/members", json={"username": "carol", "role": "operator"}
            )
            assert r.status_code == 201, r.text
            assert r.json()["user_id"] == str(user.id)
            assert r.json()["role"] == "operator"

            r = await client.get("/orgs/default/members")
            assert r.status_code == 200
            members = r.json()["items"]
            assert len(members) == 1
            assert members[0]["username"] == "carol"

    @pytest.mark.asyncio
    async def test_addable_users_excludes_members(self, db_session, default_org):
        await _add_user(db_session, username="carol")
        await _add_user(db_session, username="dave")
        async with _client_with_db(db_session) as client:
            # dave becomes a member; carol stays addable.
            await client.post("/orgs/default/members", json={"username": "dave", "role": "viewer"})

            r = await client.get("/orgs/default/addable-users")
            assert r.status_code == 200, r.text
            usernames = {u["username"] for u in r.json()["items"]}
            assert "carol" in usernames
            assert "dave" not in usernames

            # Search filters by username/email.
            r = await client.get("/orgs/default/addable-users", params={"q": "car"})
            assert r.status_code == 200
            assert [u["username"] for u in r.json()["items"]] == ["carol"]

    @pytest.mark.asyncio
    async def test_add_by_sub_preprovisions_user(self, db_session, default_org):
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/orgs/default/members", json={"sub": "kc-not-logged-in-yet", "role": "viewer"}
            )
            assert r.status_code == 201, r.text
        result = await db_session.execute(select(User).where(User.sub == "kc-not-logged-in-yet"))
        assert result.scalar_one() is not None

    @pytest.mark.asyncio
    async def test_add_unknown_username_404(self, db_session, default_org):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs/default/members", json={"username": "ghost"})
            assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_add_requires_exactly_one_identifier(self, db_session, default_org):
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/orgs/default/members", json={"username": "a", "sub": "b", "role": "viewer"}
            )
            assert r.status_code == 422
            r = await client.post("/orgs/default/members", json={"role": "viewer"})
            assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_duplicate_membership_conflict(self, db_session, default_org):
        await _add_user(db_session, username="carol")
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs/default/members", json={"username": "carol"})
            assert r.status_code == 201
            r = await client.post("/orgs/default/members", json={"username": "carol"})
            assert r.status_code == 409

    @pytest.mark.asyncio
    async def test_role_update_and_invalid_role(self, db_session, default_org):
        user = await _add_user(db_session, username="carol")
        async with _client_with_db(db_session) as client:
            await client.post("/orgs/default/members", json={"username": "carol", "role": "viewer"})

            r = await client.patch(f"/orgs/default/members/{user.id}", json={"role": "approver"})
            assert r.status_code == 200
            assert r.json()["role"] == "approver"

            r = await client.patch(f"/orgs/default/members/{user.id}", json={"role": "editor"})
            assert r.status_code == 200
            assert r.json()["role"] == "editor"

            r = await client.patch(f"/orgs/default/members/{user.id}", json={"role": "superuser"})
            assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_last_admin_guards(self, db_session, default_org):
        admin_user = await _add_user(db_session, username="only-admin")
        other = await _add_user(db_session, username="carol")
        async with _client_with_db(db_session) as client:
            await client.post(
                "/orgs/default/members", json={"username": "only-admin", "role": "admin"}
            )
            await client.post("/orgs/default/members", json={"username": "carol", "role": "viewer"})

            # Demoting or removing the only org admin is refused
            r = await client.patch(
                f"/orgs/default/members/{admin_user.id}", json={"role": "viewer"}
            )
            assert r.status_code == 409
            r = await client.delete(f"/orgs/default/members/{admin_user.id}")
            assert r.status_code == 409

            # A second admin unblocks both operations
            r = await client.patch(f"/orgs/default/members/{other.id}", json={"role": "admin"})
            assert r.status_code == 200
            r = await client.delete(f"/orgs/default/members/{admin_user.id}")
            assert r.status_code == 200

        result = await db_session.execute(
            select(OrgMembership).where(OrgMembership.user_id == admin_user.id)
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_remove_unknown_membership_404(self, db_session, default_org):
        async with _client_with_db(db_session) as client:
            r = await client.delete(f"/orgs/default/members/{uuid4()}")
            assert r.status_code == 404


class TestOrgAccessControl:
    """Real-auth path: non-admin callers are restricted by in-router checks."""

    @pytest.fixture(autouse=True)
    def _enable_auth(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "auth_disabled", False)

    async def _insert_pat(self, db_session, *, scopes: list[str]) -> str:
        plaintext, token_hash, display = pat_svc.generate_token()
        row = PersonalAccessToken(
            id=uuid4(),
            user_username="bob",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
        db_session.add(row)
        await db_session.commit()
        return plaintext

    @pytest.mark.asyncio
    async def test_non_member_viewer_cannot_read_org(self, db_session, default_org):
        token = await self._insert_pat(db_session, scopes=["viewer"])
        async with _client_with_db(db_session) as client:
            r = await client.get("/orgs/default", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_non_member_viewer_sees_empty_org_list(self, db_session, default_org):
        token = await self._insert_pat(db_session, scopes=["viewer"])
        async with _client_with_db(db_session) as client:
            r = await client.get("/orgs", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 200
            assert r.json()["items"] == []

    @pytest.mark.asyncio
    async def test_non_member_cannot_manage_members(self, db_session, default_org):
        token = await self._insert_pat(db_session, scopes=["viewer", "operator"])
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/orgs/default/members",
                json={"sub": "kc-x", "role": "viewer"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_pat_is_platform_admin(self, db_session, default_org):
        token = await self._insert_pat(db_session, scopes=["admin"])
        async with _client_with_db(db_session) as client:
            r = await client.get("/orgs/default", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_org_lifecycle_requires_platform_admin(self, db_session, default_org):
        token = await self._insert_pat(db_session, scopes=["operator"])
        async with _client_with_db(db_session) as client:
            r = await client.post(
                "/orgs",
                json={"slug": "rogue", "name": "Rogue"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 403


class TestIdpMappings:
    @pytest.mark.asyncio
    async def test_crud(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            assert r.status_code == 201, r.text

            r = await client.post(
                "/orgs/acme/idp-mappings",
                json={"value": "/orgs/acme", "role": "operator"},
            )
            assert r.status_code == 201, r.text
            mapping = r.json()
            assert mapping["value"] == "/orgs/acme"
            assert mapping["role"] == "operator"
            assert mapping["claim"] == "groups"
            assert mapping["is_active"] is True
            mid = mapping["id"]

            r = await client.get("/orgs/acme/idp-mappings")
            assert r.status_code == 200
            assert r.json()["total"] == 1

            r = await client.patch(
                f"/orgs/acme/idp-mappings/{mid}", json={"role": "admin", "is_active": False}
            )
            assert r.status_code == 200
            assert r.json()["role"] == "admin"
            assert r.json()["is_active"] is False

            r = await client.delete(f"/orgs/acme/idp-mappings/{mid}")
            assert r.status_code == 200
            r = await client.get("/orgs/acme/idp-mappings")
            assert r.json()["total"] == 0

    @pytest.mark.asyncio
    async def test_duplicate_value_conflicts(self, db_session):
        # In production each request is its own transaction, so the first
        # mapping persists and the duplicate 409s. (Asserted in isolation to
        # avoid the shared-session rollback artifact after a mid-test commit.)
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            assert r.status_code == 201
            r = await client.post(
                "/orgs/acme/idp-mappings", json={"value": "/orgs/acme", "role": "operator"}
            )
            assert r.status_code == 201
            r = await client.post(
                "/orgs/acme/idp-mappings", json={"value": "/orgs/acme", "role": "viewer"}
            )
            assert r.status_code == 409

    @pytest.mark.asyncio
    async def test_nonconfigured_claim_is_rejected(self, db_session):
        # Reconciliation only reads the configured group claim; a mapping on
        # any other claim would be stored but never grant membership.
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            assert r.status_code == 201
            r = await client.post(
                "/orgs/acme/idp-mappings",
                json={"value": "/orgs/acme", "role": "operator", "claim": "custom_claim"},
            )
            assert r.status_code == 422
            assert "HEGEMONY_ORG_IDP_GROUP_CLAIM" in r.text

    @pytest.mark.asyncio
    async def test_unknown_org_and_mapping_404(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.get("/orgs/nope/idp-mappings")
            assert r.status_code == 404
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            assert r.status_code == 201
            r = await client.patch(f"/orgs/acme/idp-mappings/{uuid4()}", json={"role": "admin"})
            assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_member_source_defaults_manual(self, db_session):
        async with _client_with_db(db_session) as client:
            r = await client.post("/orgs", json={"slug": "acme", "name": "Acme"})
            assert r.status_code == 201
            await _add_user(db_session, username="dave")
            r = await client.post("/orgs/acme/members", json={"username": "dave", "role": "viewer"})
            assert r.status_code == 201, r.text
            assert r.json()["source"] == "manual"
            r = await client.get("/orgs/acme/members")
            assert r.status_code == 200
            rec = next(m for m in r.json()["items"] if m["username"] == "dave")
            assert rec["source"] == "manual"


class TestTargetOrgAuthorization:
    """Middleware authorizes against the {org_ref} path param, not the active org.

    An admin of org A must administer A regardless of which org is active, and
    a mere membership in the active org must never grant another org's admin
    surface (the exact confusion the in-handler checks were replaced to avoid).
    """

    @pytest.fixture(autouse=True)
    def _enable_auth(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "auth_disabled", False)

    def _login_as(self, monkeypatch, sub: str, username: str) -> None:
        from apps.api.auth import Principal

        principal = Principal(
            sub=sub,
            username=username,
            email=None,
            realm_roles=["viewer"],  # not a platform admin
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        async def _fake_principal(_self, _request):
            return principal

        monkeypatch.setattr(rbac_mod.RBACMiddleware, "_get_principal_or_error", _fake_principal)

    @pytest.mark.asyncio
    async def test_org_admin_administers_target_org_and_only_it(
        self, db_session, default_org, second_org, monkeypatch
    ):
        carol = User(sub="kc-carol", username="carol", is_active=True)
        db_session.add(carol)
        await db_session.flush()
        # Admin of org B, plain viewer of the default org.
        db_session.add(OrgMembership(user_id=carol.id, org_id=second_org.id, role="admin"))
        db_session.add(OrgMembership(user_id=carol.id, org_id=default_org.id, role="viewer"))
        await db_session.commit()

        self._login_as(monkeypatch, "kc-carol", "carol")
        async with _client_with_db(db_session) as client:
            # Admin surface of the org she administers: allowed.
            r = await client.get(f"/orgs/{second_org.slug}/idp-mappings")
            assert r.status_code == 200
            # Same surface on an org where she is only a viewer: denied.
            r = await client.get("/orgs/default/idp-mappings")
            assert r.status_code == 403
            assert "admin role required" in r.json()["detail"]
            # Member-level read of the org she belongs to as viewer: allowed.
            r = await client.get("/orgs/default")
            assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_non_member_is_denied_and_unknown_org_stays_404(
        self, db_session, second_org, monkeypatch
    ):
        mallory = User(sub="kc-mallory", username="mallory", is_active=True)
        db_session.add(mallory)
        await db_session.commit()

        self._login_as(monkeypatch, "kc-mallory", "mallory")
        async with _client_with_db(db_session) as client:
            r = await client.get(f"/orgs/{second_org.slug}")
            assert r.status_code == 403
            assert "Not a member" in r.json()["detail"]
            # Unknown org falls through to the handler's 404 — the middleware
            # must not turn it into a membership-revealing 403.
            r = await client.get("/orgs/no-such-org")
            assert r.status_code == 404
