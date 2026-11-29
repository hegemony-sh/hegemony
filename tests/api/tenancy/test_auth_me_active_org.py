# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``/auth/me`` must always hand the UI a usable active org.

The active-org header is a single per-browser value, so a stale or invalid
``X-Org-Id`` (a previous user on a shared browser, or a membership that was
revoked) makes the middleware resolve ``request.state.org = None``. ``/auth/me``
is the identity bootstrap endpoint — not an org-scoped data route — so it must
fall back to one of the caller's memberships instead of returning a null active
org, otherwise the UI cannot self-correct its header and 403s every subsequent
call.
"""

import types
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import OrgMembership, User
from apps.api.routers.auth import get_current_user
from apps.api.tenancy import OrgContext


def _principal(sub: str) -> Principal:
    return Principal(
        sub=sub,
        username="alice",
        email="alice@example.com",
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def _request_with_org(org_ctx: OrgContext | None):
    """Minimal stand-in Request exposing only ``request.state.org``."""
    return types.SimpleNamespace(state=types.SimpleNamespace(org=org_ctx))


async def _add_member(db_session, *, org_id, role: str) -> Principal:
    sub = f"kc-{uuid4().hex[:12]}"
    user = User(id=uuid4(), sub=sub, username="alice", email="alice@example.com")
    db_session.add(user)
    await db_session.flush()
    db_session.add(OrgMembership(user_id=user.id, org_id=org_id, role=role))
    await db_session.commit()
    return _principal(sub)


@pytest.mark.asyncio
async def test_falls_back_to_membership_when_no_active_org(db_session, second_org):
    """Unresolved active org → /auth/me returns the caller's membership org."""
    principal = await _add_member(db_session, org_id=second_org.id, role="operator")

    body = await get_current_user(_request_with_org(None), principal, db_session)

    assert body["active_org"] is not None
    assert body["active_org"]["id"] == str(second_org.id)
    assert body["active_org"]["slug"] == second_org.slug
    assert body["active_org"]["role"] == "operator"
    # Effective roles are computed for the fallback org, not left empty.
    assert "operator" in body["effective_roles"]
    assert {o["id"] for o in body["orgs"]} == {str(second_org.id)}


@pytest.mark.asyncio
async def test_fallback_prefers_default_org(db_session, default_org, second_org):
    """A member of several orgs falls back to the default org when present."""
    principal = await _add_member(db_session, org_id=second_org.id, role="viewer")
    # Same user is also a member of the default org.
    result = await db_session.execute(select(User).where(User.sub == principal.sub))
    user = result.scalar_one()
    db_session.add(OrgMembership(user_id=user.id, org_id=default_org.id, role="auditor"))
    await db_session.commit()

    body = await get_current_user(_request_with_org(None), principal, db_session)

    assert body["active_org"]["id"] == str(default_org.id)
    assert body["active_org"]["role"] == "auditor"


@pytest.mark.asyncio
async def test_resolved_org_is_used_as_is(db_session, second_org):
    """When the middleware resolved an org, /auth/me reports it unchanged."""
    principal = await _add_member(db_session, org_id=second_org.id, role="admin")
    org_ctx = OrgContext(
        org_id=second_org.id,
        org_slug=second_org.slug,
        org_name=second_org.name,
        role="admin",
        is_platform_admin=False,
    )

    body = await get_current_user(_request_with_org(org_ctx), principal, db_session)

    assert body["active_org"]["id"] == str(second_org.id)
    assert body["active_org"]["role"] == "admin"
    assert "admin" in body["effective_roles"]


@pytest.mark.asyncio
async def test_platform_admin_sees_all_active_orgs(db_session, default_org, second_org):
    """A platform admin sees every active org — even ones they never joined."""
    principal = Principal(
        sub="kc-platform-admin",
        username="root",
        email=None,
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )

    body = await get_current_user(_request_with_org(None), principal, db_session)

    slugs = {o["slug"] for o in body["orgs"]}
    assert {default_org.slug, second_org.slug} <= slugs
    # No membership in second_org → role is null (but still switchable).
    entry = next(o for o in body["orgs"] if o["slug"] == second_org.slug)
    assert entry["role"] is None
    assert body["is_platform_admin"] is True


@pytest.mark.asyncio
async def test_no_memberships_stays_null(db_session):
    """A caller with no memberships gets a null active org (nothing to pick)."""
    principal = _principal(f"kc-{uuid4().hex[:12]}")

    body = await get_current_user(_request_with_org(None), principal, db_session)

    assert body["orgs"] == []
    assert body["active_org"] is None
    assert body["effective_roles"] == []
