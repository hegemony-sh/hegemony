# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for active-org resolution, effective roles, and the org caches."""

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.org_cache import (
    get_membership_role,
    get_org_by_ref,
    invalidate_org_caches,
)
from apps.api.auth.org_resolution import (
    ORG_ROLE_EXPANSION,
    OrgResolutionError,
    effective_org_roles,
    resolve_org_context,
)
from apps.api.auth.principal import Principal
from apps.api.models import Organization, OrgMembership, User
from apps.api.tenancy import DEFAULT_ORG_ID, OrgContext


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


async def add_member(db_session, org, *, role="viewer", sub=None) -> User:
    sub = sub or f"kc-{uuid4().hex[:12]}"
    user = User(sub=sub, username=f"user-{sub[-4:]}")
    db_session.add(user)
    await db_session.flush()
    db_session.add(OrgMembership(user_id=user.id, org_id=org.id, role=role))
    await db_session.commit()
    return user


class TestOrgCache:
    @pytest.mark.asyncio
    async def test_lookup_by_slug_and_uuid(self, db_session, default_org, session_factory):
        by_slug = await get_org_by_ref("default", session_factory)
        assert by_slug is not None and by_slug.id == DEFAULT_ORG_ID

        by_uuid = await get_org_by_ref(str(DEFAULT_ORG_ID), session_factory)
        assert by_uuid is not None and by_uuid.slug == "default"

    @pytest.mark.asyncio
    async def test_unknown_ref_returns_none_and_is_negative_cached(
        self, db_session, session_factory
    ):
        assert await get_org_by_ref("missing-org", session_factory) is None

        # Create the org after the negative cache entry: still None within TTL
        org = Organization(id=uuid4(), slug="missing-org", name="Now Exists", is_active=True)
        db_session.add(org)
        await db_session.commit()
        assert await get_org_by_ref("missing-org", session_factory) is None

        # After invalidation the fresh row is visible
        invalidate_org_caches()
        found = await get_org_by_ref("missing-org", session_factory)
        assert found is not None and found.name == "Now Exists"

    @pytest.mark.asyncio
    async def test_membership_role_cached_until_invalidated(
        self, db_session, default_org, session_factory
    ):
        user = await add_member(db_session, default_org, role="viewer")

        role = await get_membership_role(user.sub, default_org.id, session_factory)
        assert role == "viewer"

        # Change the role in the DB; cache still serves the old value
        result = await db_session.execute(
            select(OrgMembership).where(OrgMembership.user_id == user.id)
        )
        membership = result.scalar_one()
        membership.role = "admin"
        await db_session.commit()

        assert await get_membership_role(user.sub, default_org.id, session_factory) == "viewer"

        invalidate_org_caches()
        assert await get_membership_role(user.sub, default_org.id, session_factory) == "admin"


class TestResolveOrgContext:
    @pytest.mark.asyncio
    async def test_header_slug_with_membership(self, db_session, default_org, session_factory):
        user = await add_member(db_session, default_org, role="operator")
        principal = make_principal(sub=user.sub)

        ctx = await resolve_org_context(
            principal, org_ref="default", pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_id == default_org.id
        assert ctx.role == "operator"
        assert ctx.is_platform_admin is False

    @pytest.mark.asyncio
    async def test_header_uuid_with_membership(self, db_session, default_org, session_factory):
        user = await add_member(db_session, default_org, role="viewer")
        principal = make_principal(sub=user.sub)

        ctx = await resolve_org_context(
            principal,
            org_ref=str(default_org.id),
            pat_org_id=None,
            session_factory=session_factory,
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_slug == "default"

    @pytest.mark.asyncio
    async def test_unknown_org_is_404(self, db_session, session_factory):
        principal = make_principal()
        err = await resolve_org_context(
            principal, org_ref="nope", pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 404

    @pytest.mark.asyncio
    async def test_non_member_is_403(self, db_session, default_org, session_factory):
        principal = make_principal()  # no membership rows
        err = await resolve_org_context(
            principal, org_ref="default", pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 403

    @pytest.mark.asyncio
    async def test_platform_admin_without_membership_passes_header(
        self, db_session, second_org, session_factory
    ):
        principal = make_principal(realm_roles=["admin"])
        ctx = await resolve_org_context(
            principal, org_ref="org-b", pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_id == second_org.id
        assert ctx.role is None
        assert ctx.is_platform_admin is True

    @pytest.mark.asyncio
    async def test_inactive_org_is_403(self, db_session, session_factory):
        org = Organization(id=uuid4(), slug="dormant", name="Dormant", is_active=False)
        db_session.add(org)
        await db_session.commit()
        user = await add_member(db_session, org)
        principal = make_principal(sub=user.sub)

        err = await resolve_org_context(
            principal, org_ref="dormant", pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 403

    @pytest.mark.asyncio
    async def test_sole_membership_fallback_without_header(
        self, db_session, second_org, session_factory
    ):
        user = await add_member(db_session, second_org, role="auditor")
        principal = make_principal(sub=user.sub)

        ctx = await resolve_org_context(
            principal, org_ref=None, pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_id == second_org.id
        assert ctx.role == "auditor"

    @pytest.mark.asyncio
    async def test_multiple_memberships_require_header(
        self, db_session, default_org, second_org, session_factory
    ):
        user = await add_member(db_session, default_org, role="viewer")
        result = await db_session.execute(select(User).where(User.id == user.id))
        user = result.scalar_one()
        db_session.add(OrgMembership(user_id=user.id, org_id=second_org.id, role="viewer"))
        await db_session.commit()
        principal = make_principal(sub=user.sub)

        err = await resolve_org_context(
            principal, org_ref=None, pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 400

    @pytest.mark.asyncio
    async def test_no_memberships_is_403(
        self, db_session, default_org, second_org, session_factory
    ):
        # Two orgs exist so the sole-membership path cannot trigger
        principal = make_principal()
        err = await resolve_org_context(
            principal, org_ref=None, pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 403

    @pytest.mark.asyncio
    async def test_platform_admin_defaults_to_default_org(
        self, db_session, default_org, second_org, session_factory
    ):
        principal = make_principal(realm_roles=["admin"])
        ctx = await resolve_org_context(
            principal, org_ref=None, pat_org_id=None, session_factory=session_factory
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_id == default_org.id
        assert ctx.is_platform_admin is True

    @pytest.mark.asyncio
    async def test_pat_binding_wins_and_conflicting_header_rejected(
        self, db_session, default_org, second_org, session_factory
    ):
        principal = make_principal(sub="pat:1234", realm_roles=["operator"])

        ctx = await resolve_org_context(
            principal,
            org_ref=None,
            pat_org_id=second_org.id,
            session_factory=session_factory,
        )
        assert isinstance(ctx, OrgContext)
        assert ctx.org_id == second_org.id

        # Matching header is fine
        ctx2 = await resolve_org_context(
            principal,
            org_ref="org-b",
            pat_org_id=second_org.id,
            session_factory=session_factory,
        )
        assert isinstance(ctx2, OrgContext)

        # Conflicting header is a 403
        err = await resolve_org_context(
            principal,
            org_ref="default",
            pat_org_id=second_org.id,
            session_factory=session_factory,
        )
        assert isinstance(err, OrgResolutionError)
        assert err.status_code == 403


class TestEffectiveOrgRoles:
    def _ctx(self, role=None, platform=False) -> OrgContext:
        return OrgContext(
            org_id=DEFAULT_ORG_ID,
            org_slug="default",
            org_name="Default Organization",
            role=role,
            is_platform_admin=platform,
        )

    def test_platform_admin_gets_all_roles(self):
        principal = make_principal(realm_roles=["admin"])
        roles = effective_org_roles(principal, self._ctx(platform=True))
        assert roles == ORG_ROLE_EXPANSION["admin"]

    def test_member_role_expansion(self):
        principal = make_principal()
        assert effective_org_roles(principal, self._ctx(role="editor")) == frozenset(
            {"editor", "operator", "auditor", "viewer"}
        )
        assert effective_org_roles(principal, self._ctx(role="operator")) == frozenset(
            {"operator", "auditor", "viewer"}
        )
        assert effective_org_roles(principal, self._ctx(role="approver")) == frozenset(
            {"approver", "viewer"}
        )
        assert effective_org_roles(principal, self._ctx(role="viewer")) == frozenset({"viewer"})

    def test_no_role_no_access(self):
        principal = make_principal()
        assert effective_org_roles(principal, self._ctx(role=None)) == frozenset()

    def test_pat_scopes_expand(self):
        principal = make_principal(sub="pat:abc", realm_roles=["operator"])
        assert effective_org_roles(principal, self._ctx(role=None)) == frozenset(
            {"operator", "auditor", "viewer"}
        )
        principal = make_principal(sub="pat:abc", realm_roles=["editor"])
        assert effective_org_roles(principal, self._ctx(role=None)) == frozenset(
            {"editor", "operator", "auditor", "viewer"}
        )

    def test_admin_includes_editor_but_neither_editor_nor_operator_approves(self):
        assert "editor" in ORG_ROLE_EXPANSION["admin"]
        assert "approver" not in ORG_ROLE_EXPANSION["editor"]
        assert "approver" not in ORG_ROLE_EXPANSION["operator"]
        assert "editor" not in ORG_ROLE_EXPANSION["operator"]
        assert "editor" not in ORG_ROLE_EXPANSION["approver"]

    def test_run_token_acts_as_editor(self):
        """A tf.* step's run token carries the editor role tf_state:read/write need."""
        principal = make_principal(sub="run:abc", realm_roles=["editor"])
        assert effective_org_roles(principal, self._ctx(role=None)) == frozenset(
            {"editor", "operator", "auditor", "viewer"}
        )
