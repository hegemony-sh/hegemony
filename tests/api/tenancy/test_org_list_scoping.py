# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The org-management list shows non-platform-admins only the orgs they admin.

Being a mere member (operator/auditor/viewer) of an org must NOT surface it in
the tenant-management view — otherwise an admin-of-A / viewer-of-B user would
see (and appear able to manage) B.
"""

from uuid import uuid4

import pytest

from apps.api.auth.principal import Principal
from apps.api.models import OrgMembership, User
from apps.api.routers.orgs import list_organizations


def _principal(sub: str, *, realm_roles: list[str] | None = None) -> Principal:
    return Principal(
        sub=sub,
        username="carol",
        email=None,
        realm_roles=realm_roles or [],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


async def _member(db, user_id, org_id, role: str) -> None:
    db.add(OrgMembership(id=uuid4(), user_id=user_id, org_id=org_id, role=role))
    await db.commit()


class TestOrgListScoping:
    @pytest.mark.asyncio
    async def test_admin_of_one_member_of_another_sees_only_admin_org(
        self, db_session, default_org, second_org
    ):
        user = User(sub="kc-carol", username="carol", is_active=True)
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)

        await _member(db_session, user.id, default_org.id, "admin")
        await _member(db_session, user.id, second_org.id, "viewer")

        resp = await list_organizations(
            _principal("kc-carol"), include_inactive=False, db=db_session
        )
        assert {o.slug for o in resp.items} == {default_org.slug}

    @pytest.mark.asyncio
    async def test_non_admin_member_sees_nothing(self, db_session, default_org, second_org):
        user = User(sub="kc-view", username="view", is_active=True)
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)

        await _member(db_session, user.id, default_org.id, "operator")
        await _member(db_session, user.id, second_org.id, "viewer")

        resp = await list_organizations(
            _principal("kc-view"), include_inactive=False, db=db_session
        )
        assert resp.items == []

    @pytest.mark.asyncio
    async def test_platform_admin_sees_all(self, db_session, default_org, second_org):
        resp = await list_organizations(
            _principal("kc-admin", realm_roles=["admin"]),
            include_inactive=False,
            db=db_session,
        )
        assert {default_org.slug, second_org.slug} <= {o.slug for o in resp.items}
