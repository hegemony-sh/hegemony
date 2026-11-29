# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the action-level permission override endpoints.

Covers:
- list_actions: every registry action is listed with routes, default and
  effective policy; search/source filters; action overrides from the DB
- upsert_action_override: create/update, idempotent no-op, editable and
  compatibility guards, unknown action
- delete_action_override: delete existing, idempotent on missing
- list_permissions: routes report ``source=action_override`` when their action
  is reallocated, and a route override still wins
- the ``disabled`` kill switch through both override layers
"""

from contextlib import nullcontext
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.permissions import (
    get_action,
    get_action_routes,
    get_all_actions,
    get_registered_permission,
    is_action_override_compatible,
    is_permission_override_compatible,
)
from apps.api.auth.principal import Principal
from apps.api.models import PermissionActionOverride, PermissionOverride
from apps.api.routers.permissions import (
    delete_action_override,
    list_actions,
    list_permissions,
    upsert_action_override,
    upsert_permission_override,
)
from apps.api.schemas import (
    ActionOverrideDeleteRequest,
    ActionOverrideUpsertRequest,
    PermissionOverrideUpsertRequest,
)

# =============================================================================
# Fixtures / Helpers
# =============================================================================


def _admin_principal() -> Principal:
    return Principal(
        sub="admin-001",
        username="testadmin",
        email="admin@test.local",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def _patch_cache():
    """Patch cache invalidation/refresh so tests don't hit the real session factory."""
    # A failed refresh keeps the previous snapshot; there is nothing to invalidate.
    inv = nullcontext()
    ref = patch(
        "apps.api.routers.permissions.refresh_permission_overrides_cache",
        new_callable=AsyncMock,
        return_value=True,
    )
    return inv, ref


async def _seed_action_override(
    db: AsyncSession, action: str, policy: str, updated_by: str = "prev_admin"
) -> PermissionActionOverride:
    row = PermissionActionOverride(id=uuid4(), action=action, policy=policy, updated_by=updated_by)
    db.add(row)
    await db.commit()
    return row


# =============================================================================
# list_actions
# =============================================================================


class TestListActions:
    """Tests for GET /settings/permissions/actions."""

    @pytest.mark.asyncio
    async def test_lists_every_registry_action_with_routes(self, db_session: AsyncSession):
        resp = await list_actions(search=None, source="all", db=db_session)

        assert resp.total == len(get_all_actions())
        assert resp.override_count == 0
        by_key = {item.action: item for item in resp.items}
        flow_view = by_key["flow:view"]
        assert flow_view.resource == "flow"
        assert flow_view.verb == "view"
        assert flow_view.default_policy == "viewer"
        assert flow_view.policy == "viewer"
        assert flow_view.source == "default"
        assert flow_view.is_overridden is False
        assert flow_view.editable is True
        assert "GET /flows" in flow_view.routes
        assert len(flow_view.routes) == sum(
            len(r.methods or ()) for r in get_action_routes("flow:view")
        )

    @pytest.mark.asyncio
    async def test_structural_actions_are_not_editable(self, db_session: AsyncSession):
        resp = await list_actions(search=None, source="all", db=db_session)
        by_key = {item.action: item for item in resp.items}
        assert by_key["system:health"].editable is False
        assert by_key["internal:run_callbacks"].editable is False
        assert by_key["run:stream"].editable is False
        # Pinned: editable default policy, but never reallocatable.
        assert by_key["permission:manage"].editable is False
        assert by_key["permission:manage"].default_policy == "admin"

    @pytest.mark.asyncio
    async def test_search_matches_key_description_and_routes(self, db_session: AsyncSession):
        by_key = await list_actions(search="flow:vi", source="all", db=db_session)
        assert {i.action for i in by_key.items} == {"flow:view"}

        by_route = await list_actions(search="/audit-logs/cleanup", source="all", db=db_session)
        assert {i.action for i in by_route.items} == {"audit_log:cleanup"}

        by_desc = await list_actions(search="Liveness", source="all", db=db_session)
        assert {i.action for i in by_desc.items} == {"system:health"}

    @pytest.mark.asyncio
    async def test_override_from_db_is_reflected(self, db_session: AsyncSession):
        row = await _seed_action_override(db_session, "flow:view", "operator")

        resp = await list_actions(search=None, source="all", db=db_session)
        item = next(i for i in resp.items if i.action == "flow:view")
        assert item.policy == "operator"
        assert item.default_policy == "viewer"
        assert item.source == "override"
        assert item.is_overridden is True
        assert item.override_id == row.id
        assert item.updated_by == "prev_admin"
        assert resp.override_count == 1

        only_overrides = await list_actions(search=None, source="override", db=db_session)
        assert [i.action for i in only_overrides.items] == ["flow:view"]

        only_defaults = await list_actions(search=None, source="default", db=db_session)
        assert "flow:view" not in {i.action for i in only_defaults.items}

    @pytest.mark.asyncio
    async def test_incompatible_override_row_is_ignored(self, db_session: AsyncSession):
        # A target-org policy on an action whose routes have no {org_ref}.
        await _seed_action_override(db_session, "flow:view", "org_member")
        # An override for an action that does not exist.
        await _seed_action_override(db_session, "ghost:view", "admin")

        resp = await list_actions(search=None, source="all", db=db_session)
        item = next(i for i in resp.items if i.action == "flow:view")
        assert item.policy == "viewer"
        assert item.is_overridden is False
        assert resp.override_count == 0

    @pytest.mark.asyncio
    async def test_route_override_count(self, db_session: AsyncSession):
        db_session.add(
            PermissionOverride(
                id=uuid4(), method="GET", path="/flows", policy="admin", updated_by="x"
            )
        )
        await db_session.commit()

        resp = await list_actions(search=None, source="all", db=db_session)
        item = next(i for i in resp.items if i.action == "flow:view")
        assert item.route_override_count == 1
        assert item.is_overridden is False  # route overrides do not reallocate the action


# =============================================================================
# upsert_action_override
# =============================================================================


class TestUpsertActionOverride:
    """Tests for PUT /settings/permissions/actions/override."""

    @pytest.mark.asyncio
    async def test_create_happy_path(self, db_session: AsyncSession):
        req = ActionOverrideUpsertRequest(action="flow:view", policy="operator")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p as ref_mock:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.action == "flow:view"
        assert resp.policy == "operator"
        assert resp.previous_policy == "viewer"
        assert resp.override_id is not None
        ref_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_existing(self, db_session: AsyncSession):
        await _seed_action_override(db_session, "flow:view", "operator")

        req = ActionOverrideUpsertRequest(action="flow:view", policy="admin")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.policy == "admin"
        assert resp.previous_policy == "operator"

    @pytest.mark.asyncio
    async def test_same_policy_is_idempotent_noop(self, db_session: AsyncSession):
        row = await _seed_action_override(db_session, "flow:view", "operator")

        req = ActionOverrideUpsertRequest(action="flow:view", policy="operator")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p as ref_mock:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.override_id == row.id
        assert resp.previous_policy == "operator"
        ref_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_target_org_policy_allowed_when_every_route_has_org_ref(
        self, db_session: AsyncSession
    ):
        req = ActionOverrideUpsertRequest(action="org:view", policy="org_admin")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )
        assert resp.policy == "org_admin"
        assert resp.previous_policy == "org_member"

    @pytest.mark.asyncio
    async def test_rejects_unknown_action(self, db_session: AsyncSession):
        req = ActionOverrideUpsertRequest(action="ghost:view", policy="admin")
        with pytest.raises(HTTPException) as exc:
            await upsert_action_override(request=req, principal=_admin_principal(), db=db_session)
        assert exc.value.status_code == 400
        assert "Unknown action" in exc.value.detail

    @pytest.mark.asyncio
    async def test_rejects_non_editable_action(self, db_session: AsyncSession):
        req = ActionOverrideUpsertRequest(action="internal:run_callbacks", policy="admin")
        with pytest.raises(HTTPException) as exc:
            await upsert_action_override(request=req, principal=_admin_principal(), db=db_session)
        assert exc.value.status_code == 400
        assert "not editable" in exc.value.detail

    @pytest.mark.asyncio
    async def test_rejects_pinned_action(self, db_session: AsyncSession):
        """permission:manage cannot be handed to a lower role, even by an admin."""
        req = ActionOverrideUpsertRequest(action="permission:manage", policy="operator")
        with pytest.raises(HTTPException) as exc:
            await upsert_action_override(request=req, principal=_admin_principal(), db=db_session)
        assert exc.value.status_code == 400
        assert "not editable" in exc.value.detail

    @pytest.mark.asyncio
    async def test_rejects_incompatible_policy(self, db_session: AsyncSession):
        req = ActionOverrideUpsertRequest(action="flow:view", policy="org_member")
        with pytest.raises(HTTPException) as exc:
            await upsert_action_override(request=req, principal=_admin_principal(), db=db_session)
        assert exc.value.status_code == 400
        assert "incompatible" in exc.value.detail

    def test_request_rejects_malformed_action_key(self):
        with pytest.raises(ValidationError):
            ActionOverrideUpsertRequest(action="Flow:View", policy="admin")
        with pytest.raises(ValidationError):
            ActionOverrideUpsertRequest(action="flow", policy="admin")

    def test_request_rejects_structural_policy(self):
        with pytest.raises(ValidationError):
            ActionOverrideUpsertRequest(action="flow:view", policy="service")  # type: ignore[arg-type]


# =============================================================================
# delete_action_override
# =============================================================================


class TestDeleteActionOverride:
    """Tests for DELETE /settings/permissions/actions/override."""

    @pytest.mark.asyncio
    async def test_delete_existing(self, db_session: AsyncSession):
        await _seed_action_override(db_session, "flow:view", "admin")

        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p as ref_mock:
            resp = await delete_action_override(
                request=ActionOverrideDeleteRequest(action="flow:view"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.action == "flow:view"
        assert resp.reverted_to_policy == "viewer"
        ref_mock.assert_awaited_once()

        listing = await list_actions(search=None, source="override", db=db_session)
        assert listing.total == 0

    @pytest.mark.asyncio
    async def test_delete_missing_is_idempotent(self, db_session: AsyncSession):
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p as ref_mock:
            resp = await delete_action_override(
                request=ActionOverrideDeleteRequest(action="flow:view"),
                principal=_admin_principal(),
                db=db_session,
            )
        assert resp.reverted_to_policy == "viewer"
        ref_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_unknown_action_without_a_row_is_rejected(self, db_session: AsyncSession):
        """Consistent with the upsert: nothing to revert, so it is a client error."""
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p, pytest.raises(HTTPException) as exc:
            await delete_action_override(
                request=ActionOverrideDeleteRequest(action="ghost:view"),
                principal=_admin_principal(),
                db=db_session,
            )
        assert exc.value.status_code == 400
        assert "Unknown action" in exc.value.detail

    @pytest.mark.asyncio
    async def test_delete_removes_an_orphaned_row(self, db_session: AsyncSession):
        """A row for an action the registry no longer knows can still be cleaned
        up; there is no default policy to report for it."""
        await _seed_action_override(db_session, "ghost:view", "admin")

        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p as ref_mock:
            resp = await delete_action_override(
                request=ActionOverrideDeleteRequest(action="ghost:view"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.action == "ghost:view"
        assert resp.reverted_to_policy is None
        ref_mock.assert_awaited_once()
        remaining = (
            await db_session.execute(
                select(PermissionActionOverride).where(
                    PermissionActionOverride.action == "ghost:view"
                )
            )
        ).scalar_one_or_none()
        assert remaining is None


# =============================================================================
# list_permissions reflects the action layer
# =============================================================================


class TestRoutesReflectActionOverrides:
    """The Routes listing shows the action layer and route-override precedence."""

    @pytest.mark.asyncio
    async def test_routes_carry_their_action(self, db_session: AsyncSession):
        resp = await list_permissions(search="/flows", source="all", db=db_session)
        row = next(r for r in resp.items if r.method == "GET" and r.path == "/flows")
        assert row.action == "flow:view"
        assert row.source == "default"

    @pytest.mark.asyncio
    async def test_action_override_shows_on_every_route_of_the_action(
        self, db_session: AsyncSession
    ):
        await _seed_action_override(db_session, "flow:view", "operator")

        resp = await list_permissions(search=None, source="all", db=db_session)
        rows = [r for r in resp.items if r.action == "flow:view"]
        assert rows
        for row in rows:
            assert row.policy == "operator", row
            assert row.yaml_default_policy == "viewer"
            # The action layer is what the route now inherits.
            assert row.inherited_policy == "operator"
            assert row.source == "action_override"
            assert row.is_overridden is False  # nothing to reset at the route layer
            assert row.updated_by == "prev_admin"
        # The action override never counts as a route override.
        assert resp.override_count == 0

    @pytest.mark.asyncio
    async def test_route_override_wins_over_action_override(self, db_session: AsyncSession):
        await _seed_action_override(db_session, "flow:view", "operator")
        db_session.add(
            PermissionOverride(
                id=uuid4(), method="GET", path="/flows", policy="admin", updated_by="route_admin"
            )
        )
        await db_session.commit()

        resp = await list_permissions(search=None, source="all", db=db_session)
        pinned = next(r for r in resp.items if r.method == "GET" and r.path == "/flows")
        assert pinned.policy == "admin"
        assert pinned.source == "override"
        assert pinned.is_overridden is True
        # The pin hides, but does not change, what the action hands down — this
        # is the policy a reset would restore.
        assert pinned.inherited_policy == "operator"
        assert pinned.yaml_default_policy == "viewer"

        sibling = next(r for r in resp.items if r.method == "GET" and r.path == "/flows/{flow_id}")
        assert sibling.policy == "operator"
        assert sibling.source == "action_override"
        assert get_action("flow:view") is not None

    @pytest.mark.asyncio
    async def test_source_filter_follows_the_expanded_source_values(self, db_session: AsyncSession):
        await _seed_action_override(db_session, "flow:view", "operator")
        db_session.add(
            PermissionOverride(
                id=uuid4(), method="GET", path="/runs", policy="admin", updated_by="route_admin"
            )
        )
        await db_session.commit()

        overrides = await list_permissions(search=None, source="override", db=db_session)
        sources = {(r.method, r.path): r.source for r in overrides.items}
        assert sources[("GET", "/runs")] == "override"
        assert sources[("GET", "/flows")] == "action_override"
        assert all(src != "default" for src in sources.values())
        # The badge still counts route-level overrides only.
        assert overrides.override_count == 1

        defaults = await list_permissions(search=None, source="default", db=db_session)
        default_keys = {(r.method, r.path) for r in defaults.items}
        assert ("GET", "/runs") not in default_keys
        assert ("GET", "/flows") not in default_keys
        assert all(r.source == "default" for r in defaults.items)


class TestRouteOverrideCountHonoursCompatibility:
    """Only overrides the resolver would apply count as pinning a route."""

    @pytest.mark.asyncio
    async def test_incompatible_and_orphaned_route_overrides_are_not_counted(
        self, db_session: AsyncSession
    ):
        db_session.add_all(
            [
                # Target-org policy on a route without {org_ref}: incompatible.
                PermissionOverride(
                    id=uuid4(), method="GET", path="/flows", policy="org_member", updated_by="x"
                ),
                # A route that is not in the registry at all: orphaned.
                PermissionOverride(
                    id=uuid4(), method="GET", path="/ghost", policy="admin", updated_by="x"
                ),
                # A compatible override on a sibling route of the same action.
                PermissionOverride(
                    id=uuid4(),
                    method="GET",
                    path="/flows/{flow_id}",
                    policy="admin",
                    updated_by="x",
                ),
            ]
        )
        await db_session.commit()

        resp = await list_actions(search=None, source="all", db=db_session)
        item = next(i for i in resp.items if i.action == "flow:view")
        assert item.route_override_count == 1


# =============================================================================
# The "disabled" kill switch through the endpoints
# =============================================================================


class TestDisableThroughTheEndpoints:
    """An administrator can switch an action or route off, and back on."""

    @pytest.mark.asyncio
    async def test_disabling_an_action_switches_off_all_its_routes(self, db_session: AsyncSession):
        req = ActionOverrideUpsertRequest(action="flow:view", policy="disabled")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )
        assert resp.policy == "disabled"
        assert resp.previous_policy == "viewer"

        listing = await list_permissions(search=None, source="all", db=db_session)
        rows = [r for r in listing.items if r.action == "flow:view"]
        assert rows
        for row in rows:
            assert row.policy == "disabled", row
            assert row.inherited_policy == "disabled"
            assert row.source == "action_override"
            # Still resettable: the registry default is untouched.
            assert row.yaml_default_policy == "viewer"

    @pytest.mark.asyncio
    async def test_disabling_a_single_route_leaves_its_siblings_alone(
        self, db_session: AsyncSession
    ):
        req = PermissionOverrideUpsertRequest(method="GET", path="/flows", policy="disabled")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )
        assert resp.policy == "disabled"

        listing = await list_permissions(search=None, source="all", db=db_session)
        pinned = next(r for r in listing.items if r.method == "GET" and r.path == "/flows")
        assert pinned.policy == "disabled"
        assert pinned.source == "override"
        assert pinned.is_overridden is True
        # What a reset would restore.
        assert pinned.inherited_policy == "viewer"
        sibling = next(
            r for r in listing.items if r.method == "GET" and r.path == "/flows/{flow_id}"
        )
        assert sibling.policy == "viewer"

    @pytest.mark.asyncio
    async def test_reassigning_a_policy_switches_the_action_back_on(self, db_session: AsyncSession):
        await _seed_action_override(db_session, "flow:view", "disabled")

        req = ActionOverrideUpsertRequest(action="flow:view", policy="viewer")
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_action_override(
                request=req, principal=_admin_principal(), db=db_session
            )
        assert resp.previous_policy == "disabled"
        assert resp.policy == "viewer"

        listing = await list_permissions(search=None, source="all", db=db_session)
        rows = [r for r in listing.items if r.action == "flow:view"]
        assert rows and all(r.policy == "viewer" for r in rows)

    @pytest.mark.asyncio
    async def test_the_permission_editor_cannot_be_disabled(self, db_session: AsyncSession):
        """The escape hatch: the editor itself is pinned at both layers."""
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            with pytest.raises(HTTPException) as action_exc:
                await upsert_action_override(
                    request=ActionOverrideUpsertRequest(
                        action="permission:manage", policy="disabled"
                    ),
                    principal=_admin_principal(),
                    db=db_session,
                )
            assert action_exc.value.status_code == 400

            with pytest.raises(HTTPException) as route_exc:
                await upsert_permission_override(
                    request=PermissionOverrideUpsertRequest(
                        method="GET", path="/settings/permissions", policy="disabled"
                    ),
                    principal=_admin_principal(),
                    db=db_session,
                )
            assert route_exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_the_console_identity_lookup_cannot_be_disabled(self, db_session: AsyncSession):
        """auth:me stays reallocatable but never switchable off, and says why."""
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            with pytest.raises(HTTPException) as exc:
                await upsert_action_override(
                    request=ActionOverrideUpsertRequest(action="auth:me", policy="disabled"),
                    principal=_admin_principal(),
                    db=db_session,
                )
            assert exc.value.status_code == 400
            assert "no way back to this editor" in exc.value.detail

            with pytest.raises(HTTPException) as route_exc:
                await upsert_permission_override(
                    request=PermissionOverrideUpsertRequest(
                        method="GET", path="/auth/me", policy="disabled"
                    ),
                    principal=_admin_principal(),
                    db=db_session,
                )
            assert route_exc.value.status_code == 400
            assert "no way back to this editor" in route_exc.value.detail

            # A different incompatibility on the same action keeps its own
            # message: /auth/me carries no {org_ref} to authorize against.
            with pytest.raises(HTTPException) as org_exc:
                await upsert_permission_override(
                    request=PermissionOverrideUpsertRequest(
                        method="GET", path="/auth/me", policy="org_member"
                    ),
                    principal=_admin_principal(),
                    db=db_session,
                )
            assert org_exc.value.detail == "Policy is incompatible with this route"

            # Reallocating it to another policy is still allowed.
            resp = await upsert_action_override(
                request=ActionOverrideUpsertRequest(action="auth:me", policy="admin"),
                principal=_admin_principal(),
                db=db_session,
            )
        assert resp.policy == "admin"

    @pytest.mark.asyncio
    async def test_rows_offer_exactly_the_policies_the_endpoints_accept(
        self, db_session: AsyncSession
    ):
        """The editor never renders an option whose save would 400."""
        actions = await list_actions(search=None, source="all", db=db_session)
        for row in actions.items:
            for policy in row.assignable_policies:
                action = get_action(row.action)
                assert action is not None
                assert is_action_override_compatible(action, policy), (row.action, policy)
            if not row.editable:
                assert row.assignable_policies == []

        by_key = {row.action: row for row in actions.items}
        # An ordinary action offers the kill switch; the console's does not.
        assert "disabled" in by_key["flow:view"].assignable_policies
        assert "disabled" not in by_key["auth:me"].assignable_policies
        assert "viewer" in by_key["auth:me"].assignable_policies
        assert by_key["permission:manage"].assignable_policies == []
        # A target-org policy only where every route carries {org_ref}.
        assert "org_admin" not in by_key["flow:view"].assignable_policies

        routes = await list_permissions(search=None, source="all", db=db_session)
        for row in routes.items:
            rule = get_registered_permission(row.method, row.path)
            assert rule is not None
            for policy in row.assignable_policies:
                assert is_permission_override_compatible(rule, policy), (row.path, policy)
            if not row.editable:
                assert row.assignable_policies == []
        me = next(r for r in routes.items if r.path == "/auth/me")
        assert "disabled" not in me.assignable_policies
        assert "admin" in me.assignable_policies

    @pytest.mark.asyncio
    async def test_structural_routes_cannot_be_disabled(self, db_session: AsyncSession):
        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            with pytest.raises(HTTPException) as exc:
                await upsert_permission_override(
                    request=PermissionOverrideUpsertRequest(
                        method="GET", path="/health", policy="disabled"
                    ),
                    principal=_admin_principal(),
                    db=db_session,
                )
        assert exc.value.status_code == 400
