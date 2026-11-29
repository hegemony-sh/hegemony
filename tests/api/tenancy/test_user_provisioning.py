# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for login-time user provisioning and default-org auto-join."""

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import Organization, OrgMembership, User
from apps.api.services.org_provisioning import (
    ensure_user_provisioned,
    map_realm_roles_to_org_role,
    maybe_auto_join_default_org,
)
from packages.core import get_settings


def make_principal(**overrides: Any) -> Principal:
    defaults: dict[str, Any] = dict(
        sub=f"kc-{uuid4().hex[:12]}",
        username="alice",
        email="alice@example.com",
        realm_roles=["viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )
    defaults.update(overrides)
    return Principal(**defaults)


class TestRoleMapping:
    def test_admin_wins(self):
        assert map_realm_roles_to_org_role(["viewer", "admin", "operator"]) == "admin"

    def test_admin_beats_editor(self):
        assert map_realm_roles_to_org_role(["editor", "admin"]) == "admin"

    def test_editor_beats_operator(self):
        assert map_realm_roles_to_org_role(["operator", "editor", "approver"]) == "editor"

    def test_operator_beats_approver(self):
        assert map_realm_roles_to_org_role(["approver", "operator"]) == "operator"

    def test_approver_beats_auditor(self):
        assert map_realm_roles_to_org_role(["auditor", "approver"]) == "approver"

    def test_auditor(self):
        assert map_realm_roles_to_org_role(["auditor"]) == "auditor"

    def test_unknown_roles_become_viewer(self):
        assert map_realm_roles_to_org_role(["something-custom"]) == "viewer"

    def test_empty_becomes_viewer(self):
        assert map_realm_roles_to_org_role([]) == "viewer"


class TestEnsureUserProvisioned:
    @pytest.mark.asyncio
    async def test_creates_user_on_first_login(self, db_session):
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        await db_session.commit()

        result = await db_session.execute(select(User).where(User.sub == principal.sub))
        stored = result.scalar_one()
        assert stored.id == user.id
        assert stored.username == "alice"
        assert stored.email == "alice@example.com"
        assert stored.last_login_at is not None

    @pytest.mark.asyncio
    async def test_updates_profile_on_subsequent_login(self, db_session):
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        await db_session.commit()
        first_login = user.last_login_at
        assert first_login is not None

        updated = make_principal(
            sub=principal.sub, username="alice-renamed", email="new@example.com"
        )
        user2 = await ensure_user_provisioned(db_session, updated)
        await db_session.commit()

        assert user2.id == user.id
        assert user2.username == "alice-renamed"
        assert user2.email == "new@example.com"
        assert user2.last_login_at is not None
        assert user2.last_login_at >= first_login

    @pytest.mark.asyncio
    async def test_no_duplicate_rows_for_same_sub(self, db_session):
        principal = make_principal()
        await ensure_user_provisioned(db_session, principal)
        await ensure_user_provisioned(db_session, principal)
        await db_session.commit()

        result = await db_session.execute(select(User).where(User.sub == principal.sub))
        assert len(result.scalars().all()) == 1


class TestAutoJoinDefaultOrg:
    @pytest.mark.asyncio
    async def test_joins_default_org_with_mapped_role(self, db_session, default_org):
        principal = make_principal(realm_roles=["operator"])
        user = await ensure_user_provisioned(db_session, principal)
        membership = await maybe_auto_join_default_org(db_session, user, principal)
        await db_session.commit()

        assert membership is not None
        assert membership.org_id == default_org.id
        assert membership.role == "operator"

    @pytest.mark.asyncio
    async def test_noop_when_membership_exists(self, db_session, default_org):
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        first = await maybe_auto_join_default_org(db_session, user, principal)
        await db_session.commit()
        assert first is not None

        second = await maybe_auto_join_default_org(db_session, user, principal)
        assert second is None

        result = await db_session.execute(
            select(OrgMembership).where(OrgMembership.user_id == user.id)
        )
        assert len(result.scalars().all()) == 1

    @pytest.mark.asyncio
    async def test_noop_when_member_of_another_org(self, db_session, second_org):
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        db_session.add(OrgMembership(user_id=user.id, org_id=second_org.id, role="viewer"))
        await db_session.commit()

        membership = await maybe_auto_join_default_org(db_session, user, principal)
        assert membership is None

    @pytest.mark.asyncio
    async def test_respects_auto_join_disabled(self, db_session, default_org, monkeypatch):
        monkeypatch.setattr(get_settings(), "org_auto_join", False)
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        membership = await maybe_auto_join_default_org(db_session, user, principal)
        assert membership is None

    @pytest.mark.asyncio
    async def test_skips_when_default_org_missing(self, db_session, monkeypatch):
        monkeypatch.setattr(get_settings(), "default_org_slug", "does-not-exist")
        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        membership = await maybe_auto_join_default_org(db_session, user, principal)
        assert membership is None

    @pytest.mark.asyncio
    async def test_skips_when_default_org_is_deactivated(self, db_session, default_org):
        default_org.is_active = False
        await db_session.commit()

        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        membership = await maybe_auto_join_default_org(db_session, user, principal)
        assert membership is None

    @pytest.mark.asyncio
    async def test_ignores_inactive_default_org_slug_mismatch(self, db_session):
        # Renamed-default scenario: another org with a different slug exists
        org = Organization(id=uuid4(), slug="acme", name="Acme", is_active=True)
        db_session.add(org)
        await db_session.commit()

        principal = make_principal()
        user = await ensure_user_provisioned(db_session, principal)
        membership = await maybe_auto_join_default_org(db_session, user, principal)
        await db_session.commit()

        assert membership is not None
        result = await db_session.execute(
            select(Organization).where(Organization.id == membership.org_id)
        )
        assert result.scalar_one().slug == "default"
