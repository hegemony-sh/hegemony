# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sign-in provisioning is audited: the user row, the auto-join, and IdP-driven memberships."""

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, OrgIdpMapping, OrgMembership
from apps.api.services.org_provisioning import (
    ensure_user_provisioned,
    maybe_auto_join_default_org,
    reconcile_idp_memberships,
)
from packages.core import get_settings


def _principal(**overrides: Any) -> Principal:
    values: dict[str, Any] = dict(
        sub=f"kc-{uuid4().hex[:12]}",
        username="alice",
        email="alice@example.com",
        realm_roles=["operator"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )
    values.update(overrides)
    return Principal(**values)


async def _rows(db_session, event_type: str) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.event_type == event_type).order_by(AuditLog.ts)
    )
    return list(result.scalars().all())


async def _mapping(db_session, org_id, value, role, *, active=True) -> OrgIdpMapping:
    mapping = OrgIdpMapping(
        id=uuid4(), org_id=org_id, claim="groups", value=value, role=role, is_active=active
    )
    db_session.add(mapping)
    await db_session.flush()
    return mapping


@pytest.fixture
def _idp_sync_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "org_idp_sync", True)
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "groups")
    monkeypatch.setattr(get_settings(), "org_idp_sync_authoritative", True)


class TestUserProvisioning:
    @pytest.mark.asyncio
    async def test_first_login_records_the_user_and_later_logins_do_not(self, db_session):
        principal = _principal()

        user = await ensure_user_provisioned(db_session, principal)
        await db_session.commit()

        rows = await _rows(db_session, "user.provisioned")
        assert len(rows) == 1
        row = rows[0]
        assert row.action == "provision"
        assert row.outcome == "success"
        assert row.resource_type == "user"
        assert row.resource_id == str(user.id)
        assert row.resource_name == "alice"
        assert row.org_id is None
        assert row.actor_sub == principal.sub
        assert row.actor_username == "alice"
        after = row.details_json["after"]
        assert after["sub"] == principal.sub
        assert after["username"] == "alice"
        assert after["email"] == "alice@example.com"
        assert after["is_active"] is True
        assert row.details_json["source"] == "login"

        await ensure_user_provisioned(db_session, _principal(sub=principal.sub, username="al"))
        await db_session.commit()
        assert len(await _rows(db_session, "user.provisioned")) == 1


class TestAutoJoin:
    @pytest.mark.asyncio
    async def test_auto_join_records_the_membership_under_the_default_org(
        self, db_session, default_org
    ):
        principal = _principal(realm_roles=["operator"])
        user = await ensure_user_provisioned(db_session, principal)

        membership = await maybe_auto_join_default_org(db_session, user, principal)
        await db_session.commit()
        assert membership is not None

        rows = await _rows(db_session, "org.member_added")
        assert len(rows) == 1
        row = rows[0]
        assert row.action == "create"
        assert row.resource_type == "org_membership"
        assert row.resource_id == str(membership.id)
        assert row.resource_name == "alice"
        assert row.org_id == default_org.id
        assert row.actor_sub == principal.sub
        details = row.details_json
        assert details["source"] == "auto_join"
        assert details["user_sub"] == principal.sub
        assert details["after"]["role"] == "operator"
        assert details["after"]["org_slug"] == default_org.slug
        assert details["after"]["user_id"] == str(user.id)

    @pytest.mark.asyncio
    async def test_no_entry_when_nothing_joined(self, db_session, default_org, monkeypatch):
        monkeypatch.setattr(get_settings(), "org_auto_join", False)
        principal = _principal()
        user = await ensure_user_provisioned(db_session, principal)

        assert await maybe_auto_join_default_org(db_session, user, principal) is None
        await db_session.commit()
        assert await _rows(db_session, "org.member_added") == []


class TestIdpMembershipEvents:
    @pytest.mark.asyncio
    async def test_grant_change_and_removal_each_leave_an_entry(
        self, db_session, default_org, second_org, _idp_sync_on
    ):
        principal = _principal(groups=["/team/a"])
        user = await ensure_user_provisioned(db_session, principal)
        mapping = await _mapping(db_session, default_org.id, "/team/a", "viewer")

        # Grant.
        assert await reconcile_idp_memberships(db_session, user, principal) is True
        await db_session.commit()
        added = await _rows(db_session, "org.member_added")
        assert len(added) == 1
        membership = (
            await db_session.execute(select(OrgMembership).where(OrgMembership.user_id == user.id))
        ).scalar_one()
        assert added[0].resource_id == str(membership.id)
        assert added[0].org_id == default_org.id
        assert added[0].resource_name == "alice"
        assert added[0].actor_sub == principal.sub
        assert added[0].details_json["source"] == "idp"
        assert added[0].details_json["after"] == {
            "id": str(membership.id),
            "org_id": str(default_org.id),
            "user_id": str(user.id),
            "role": "viewer",
            "source": "idp",
        }

        # Role change: the mapping now grants a stronger role.
        mapping.role = "admin"
        await db_session.flush()
        assert await reconcile_idp_memberships(db_session, user, principal) is True
        await db_session.commit()
        changed = await _rows(db_session, "org.member_role_changed")
        assert len(changed) == 1
        assert changed[0].action == "update"
        assert changed[0].resource_id == str(membership.id)
        assert changed[0].details_json["before"]["role"] == "viewer"
        assert changed[0].details_json["after"]["role"] == "admin"
        assert changed[0].details_json["changes"] == {"role": {"from": "viewer", "to": "admin"}}

        # Removal: the group claim is gone and the IdP is authoritative.
        mapping.is_active = False
        await db_session.flush()
        gone = _principal(sub=principal.sub, groups=[])
        assert await reconcile_idp_memberships(db_session, user, gone) is True
        await db_session.commit()
        removed = await _rows(db_session, "org.member_removed")
        assert len(removed) == 1
        assert removed[0].action == "delete"
        assert removed[0].resource_id == str(membership.id)
        assert removed[0].org_id == default_org.id
        assert removed[0].details_json["before"]["role"] == "admin"
        assert "after" not in removed[0].details_json
        assert len(await _rows(db_session, "org.member_added")) == 1

    @pytest.mark.asyncio
    async def test_manual_membership_is_never_touched_or_recorded(
        self, db_session, default_org, _idp_sync_on
    ):
        principal = _principal(groups=["/team/a"])
        user = await ensure_user_provisioned(db_session, principal)
        db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="admin"))
        await db_session.flush()
        await _mapping(db_session, default_org.id, "/team/a", "viewer")

        assert await reconcile_idp_memberships(db_session, user, principal) is False
        await db_session.commit()
        assert await _rows(db_session, "org.member_added") == []
        assert await _rows(db_session, "org.member_role_changed") == []
        assert await _rows(db_session, "org.member_removed") == []
