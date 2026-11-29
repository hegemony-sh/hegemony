# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""IdP-driven org membership sync (federated multi-tenancy).

``reconcile_idp_memberships`` derives ``idp``-sourced memberships from the
caller's group claim against the ``org_idp_mappings`` table, while leaving
``manual`` grants untouched. Sync is opt-in via ``HEGEMONY_ORG_IDP_SYNC``.
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import OrgIdpMapping, OrgMembership, User
from apps.api.services.org_provisioning import reconcile_idp_memberships
from packages.core import get_settings


def _principal(groups: list[str], sub: str = "kc-user") -> Principal:
    return Principal(
        sub=sub,
        username="alice",
        email="alice@example.com",
        realm_roles=["viewer"],
        client_roles=[],
        groups=groups,
        is_service_account=False,
    )


async def _user(db_session, sub: str = "kc-user") -> User:
    user = User(id=uuid4(), sub=sub, username="alice", is_active=True)
    db_session.add(user)
    await db_session.flush()
    return user


async def _mapping(db_session, org_id, value, role, *, claim="groups", active=True):
    m = OrgIdpMapping(
        id=uuid4(), org_id=org_id, claim=claim, value=value, role=role, is_active=active
    )
    db_session.add(m)
    await db_session.flush()
    return m


async def _memberships(db_session, user_id):
    result = await db_session.execute(select(OrgMembership).where(OrgMembership.user_id == user_id))
    return {m.org_id: m for m in result.scalars().all()}


@pytest.fixture
def _sync_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "org_idp_sync", True)
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "groups")
    monkeypatch.setattr(get_settings(), "org_idp_sync_authoritative", True)


class TestIdpMembershipSync:
    @pytest.mark.asyncio
    async def test_disabled_is_noop(self, db_session, default_org, monkeypatch):
        monkeypatch.setattr(get_settings(), "org_idp_sync", False)
        user = await _user(db_session)
        await _mapping(db_session, default_org.id, "/orgs/default", "operator")

        changed = await reconcile_idp_memberships(db_session, user, _principal(["/orgs/default"]))
        assert changed is False
        assert await _memberships(db_session, user.id) == {}

    @pytest.mark.asyncio
    async def test_matching_group_grants_idp_membership(self, db_session, default_org, _sync_on):
        user = await _user(db_session)
        await _mapping(db_session, default_org.id, "/orgs/default", "operator")

        changed = await reconcile_idp_memberships(db_session, user, _principal(["/orgs/default"]))
        assert changed is True
        mems = await _memberships(db_session, user.id)
        assert set(mems) == {default_org.id}
        assert mems[default_org.id].role == "operator"
        assert mems[default_org.id].source == "idp"

    @pytest.mark.asyncio
    async def test_strongest_role_wins_for_one_org(self, db_session, default_org, _sync_on):
        user = await _user(db_session)
        await _mapping(db_session, default_org.id, "/team/a", "viewer")
        await _mapping(db_session, default_org.id, "/team/b", "admin")

        await reconcile_idp_memberships(db_session, user, _principal(["/team/a", "/team/b"]))
        mems = await _memberships(db_session, user.id)
        assert mems[default_org.id].role == "admin"

    @pytest.mark.asyncio
    async def test_manual_membership_is_preserved(self, db_session, default_org, _sync_on):
        user = await _user(db_session)
        db_session.add(
            OrgMembership(user_id=user.id, org_id=default_org.id, role="admin", source="manual")
        )
        await db_session.flush()
        # A mapping targets the same org with a weaker role.
        await _mapping(db_session, default_org.id, "/orgs/default", "viewer")

        await reconcile_idp_memberships(db_session, user, _principal(["/orgs/default"]))
        mems = await _memberships(db_session, user.id)
        # Manual grant stands (role unchanged, still one row, still manual).
        assert len(mems) == 1
        assert mems[default_org.id].role == "admin"
        assert mems[default_org.id].source == "manual"

    @pytest.mark.asyncio
    async def test_authoritative_removes_stale_idp_membership(
        self, db_session, default_org, _sync_on
    ):
        user = await _user(db_session)
        db_session.add(
            OrgMembership(user_id=user.id, org_id=default_org.id, role="operator", source="idp")
        )
        await db_session.flush()
        # No mapping matches the (now empty) group claim.
        changed = await reconcile_idp_memberships(db_session, user, _principal([]))
        assert changed is True
        assert await _memberships(db_session, user.id) == {}

    @pytest.mark.asyncio
    async def test_additive_mode_keeps_stale_idp_membership(
        self, db_session, default_org, monkeypatch, _sync_on
    ):
        monkeypatch.setattr(get_settings(), "org_idp_sync_authoritative", False)
        user = await _user(db_session)
        db_session.add(
            OrgMembership(user_id=user.id, org_id=default_org.id, role="operator", source="idp")
        )
        await db_session.flush()
        changed = await reconcile_idp_memberships(db_session, user, _principal([]))
        assert changed is False
        assert set(await _memberships(db_session, user.id)) == {default_org.id}

    @pytest.mark.asyncio
    async def test_multiple_orgs_from_multiple_groups(
        self, db_session, default_org, second_org, _sync_on
    ):
        user = await _user(db_session)
        await _mapping(db_session, default_org.id, "/g-a", "operator")
        await _mapping(db_session, second_org.id, "/g-b", "viewer")

        await reconcile_idp_memberships(db_session, user, _principal(["/g-a", "/g-b"]))
        mems = await _memberships(db_session, user.id)
        assert set(mems) == {default_org.id, second_org.id}
        assert mems[default_org.id].role == "operator"
        assert mems[second_org.id].role == "viewer"
