# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for permission overrides API endpoints.

Covers:
- list_permissions: happy-path listing + search/source filtering
- upsert_permission_override: create/update overrides, editable guard, concurrent first-write
- delete_permission_override: delete existing, idempotent on missing
"""

from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.permissions import VIEWER_ROLES, RoutePermission
from apps.api.auth.principal import Principal
from apps.api.models import PermissionActionOverride, PermissionOverride
from apps.api.routers.permissions import (
    delete_permission_override,
    list_permissions,
    upsert_permission_override,
)
from apps.api.schemas import (
    PermissionOverrideDeleteRequest,
    PermissionOverrideUpsertRequest,
)

# =============================================================================
# Fixtures / Helpers
# =============================================================================

# Carries a real registry action so inherited_policy exercises the action
# layer rather than falling through to the registry default every time.
_MOCK_ROUTE = RoutePermission(
    path_pattern="/api/v1/devices",
    policy="roles",
    methods=frozenset({"GET"}),
    required_roles=VIEWER_ROLES,
    name="devices:list",
    priority=100,
    action="device:view",
)

_MOCK_TARGET_ORG_ROUTE = RoutePermission(
    path_pattern="/orgs/{org_ref}/members",
    policy="target_org_roles",
    methods=frozenset({"POST"}),
    required_roles=frozenset({"admin"}),
    name="org-members:add",
    priority=100,
)

_MOCK_PUBLIC_ROUTE = RoutePermission(
    path_pattern="/health",
    policy="public",
    methods=frozenset({"GET"}),
    required_roles=frozenset(),
    name="health",
    priority=100,
)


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


def _patch_permissions(routes: list[RoutePermission]):
    """Patch get_all_permissions and yaml helpers to use the given routes."""
    return patch(
        "apps.api.routers.permissions.get_all_permissions",
        return_value=routes,
    )


def _patch_yaml_keys(keys: set[tuple[str, str]]):
    return patch(
        "apps.api.routers.permissions.get_yaml_route_keys",
        return_value=keys,
    )


def _patch_yaml_policy(policy_name: str):
    return patch(
        "apps.api.routers.permissions.get_yaml_policy_name",
        return_value=policy_name,
    )


def _patch_cache():
    """Patch cache invalidation/refresh so tests don't hit real DB."""
    # A failed refresh keeps the previous snapshot; there is nothing to invalidate.
    inv = nullcontext()
    ref = patch(
        "apps.api.routers.permissions.refresh_permission_overrides_cache",
        new_callable=AsyncMock,
        return_value=True,
    )
    return inv, ref


class _ScalarResult:
    """Minimal scalar result helper for mocked AsyncSession.execute calls.

    ``rows`` backs ``scalars().all()``, which the handler uses to read the
    action-override table; ``value`` backs the single-row accessors.
    """

    def __init__(self, value, rows=()):
        self._value = value
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._value

    def scalar_one(self):
        if self._value is None:
            raise AssertionError("Expected a value for scalar_one()")
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._rows


# =============================================================================
# list_permissions
# =============================================================================


class TestListPermissions:
    """Tests for GET /settings/permissions."""

    @pytest.mark.asyncio
    async def test_list_returns_all_routes(self, db_session: AsyncSession):
        """Happy path: returns merged permissions for all YAML routes."""
        with _patch_permissions([_MOCK_ROUTE]), _patch_yaml_policy("viewer"):
            resp = await list_permissions(search=None, source="all", db=db_session)

        assert resp.total == 1
        methods = {r.method for r in resp.items}
        assert "GET" in methods
        match = next(r for r in resp.items if r.path == "/api/v1/devices")
        assert match.yaml_default_policy == "viewer"
        assert match.action == "device:view"
        # Nothing reallocated: the route inherits its action's default.
        assert match.inherited_policy == "viewer"
        assert match.source == "default"
        assert match.is_overridden is False

    @pytest.mark.asyncio
    async def test_list_inherits_a_stored_action_override(self, db_session: AsyncSession):
        """The action layer, not the registry default, is what the route inherits."""
        db_session.add(
            PermissionActionOverride(
                id=uuid4(), action="device:view", policy="operator", updated_by="a"
            )
        )
        await db_session.commit()

        with _patch_permissions([_MOCK_ROUTE]), _patch_yaml_policy("viewer"):
            resp = await list_permissions(search=None, source="all", db=db_session)

        match = next(r for r in resp.items if r.path == "/api/v1/devices")
        assert match.inherited_policy == "operator"
        assert match.policy == "operator"
        assert match.yaml_default_policy == "viewer"
        assert match.source == "action_override"

    @pytest.mark.asyncio
    async def test_list_target_org_policy_is_renderable_and_editable(
        self, db_session: AsyncSession
    ):
        with _patch_permissions([_MOCK_TARGET_ORG_ROUTE]):
            resp = await list_permissions(search=None, source="all", db=db_session)

        assert resp.total == 1
        assert resp.items[0].policy == "org_admin"
        assert resp.items[0].yaml_default_policy == "org_admin"
        assert resp.items[0].editable is True

    @pytest.mark.asyncio
    async def test_list_with_search_filter(self, db_session: AsyncSession):
        """Search filter narrows results by method+path substring."""
        with _patch_permissions([_MOCK_ROUTE]), _patch_yaml_policy("viewer"):
            resp = await list_permissions(search="devices", source="all", db=db_session)

        assert resp.total == 1
        assert all("devices" in r.path.lower() for r in resp.items)

    @pytest.mark.asyncio
    async def test_list_source_override_filter(self, db_session: AsyncSession):
        """Source=override returns only overridden rows."""
        with _patch_permissions([_MOCK_ROUTE]), _patch_yaml_policy("viewer"):
            resp = await list_permissions(search=None, source="override", db=db_session)

        # No overrides in DB → empty
        assert resp.total == 0

    @pytest.mark.asyncio
    async def test_list_includes_overrides_from_db(self, db_session: AsyncSession):
        """DB overrides appear in the listing with source=override."""
        override = PermissionOverride(
            id=uuid4(),
            method="GET",
            path="/api/v1/devices",
            policy="admin",
            updated_by="testadmin",
        )
        db_session.add(override)
        await db_session.commit()

        with _patch_permissions([_MOCK_ROUTE]), _patch_yaml_policy("viewer"):
            resp = await list_permissions(search=None, source="all", db=db_session)

        match = next(r for r in resp.items if r.path == "/api/v1/devices")
        assert match.is_overridden is True
        assert match.policy == "admin"
        assert match.source == "override"


# =============================================================================
# upsert_permission_override
# =============================================================================


class TestUpsertPermissionOverride:
    """Tests for PUT /settings/permissions/override."""

    @pytest.mark.asyncio
    async def test_create_override_happy_path(self, db_session: AsyncSession):
        """Creating a new override returns the new policy and previous default."""
        req = PermissionOverrideUpsertRequest(method="GET", path="/api/v1/devices", policy="admin")
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_keys({("GET", "/api/v1/devices")}),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p as ref_mock,
        ):
            resp = await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.method == "GET"
        assert resp.path == "/api/v1/devices"
        assert resp.policy == "admin"
        assert resp.previous_policy == "viewer"
        assert resp.override_id is not None
        ref_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_existing_override(self, db_session: AsyncSession):
        """Updating an existing override changes policy and records previous."""
        override = PermissionOverride(
            id=uuid4(),
            method="GET",
            path="/api/v1/devices",
            policy="operator",
            updated_by="prev_admin",
        )
        db_session.add(override)
        await db_session.commit()

        req = PermissionOverrideUpsertRequest(method="GET", path="/api/v1/devices", policy="admin")
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_keys({("GET", "/api/v1/devices")}),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p,
        ):
            resp = await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.policy == "admin"
        assert resp.previous_policy == "operator"

    @pytest.mark.asyncio
    async def test_create_target_org_override(self, db_session: AsyncSession):
        req = PermissionOverrideUpsertRequest(
            method="POST", path="/orgs/{org_ref}/members", policy="org_member"
        )
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_TARGET_ORG_ROUTE]),
            _patch_yaml_keys({("POST", "/orgs/{org_ref}/members")}),
            inv_p,
            ref_p,
        ):
            resp = await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert resp.policy == "org_member"
        assert resp.previous_policy == "org_admin"

    @pytest.mark.asyncio
    async def test_upsert_rejects_non_editable_policy(self, db_session: AsyncSession):
        """Upsert rejects routes whose YAML policy is public/internal/custom."""
        req = PermissionOverrideUpsertRequest(method="GET", path="/health", policy="admin")
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_PUBLIC_ROUTE]),
            _patch_yaml_keys({("GET", "/health")}),
            _patch_yaml_policy("public"),
            inv_p,
            ref_p,
            pytest.raises(HTTPException) as exc_info,
        ):
            await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert exc_info.value.status_code == 400
        assert "not editable" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_upsert_rejects_unknown_route(self, db_session: AsyncSession):
        """Upsert rejects routes not found in YAML."""
        req = PermissionOverrideUpsertRequest(method="GET", path="/nonexistent", policy="admin")
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_keys({("GET", "/api/v1/devices")}),
            inv_p,
            ref_p,
            pytest.raises(HTTPException) as exc_info,
        ):
            await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db_session
            )

        assert exc_info.value.status_code == 400
        assert "not found" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_create_override_recovers_from_concurrent_insert(self):
        """Concurrent first-write conflicts are recovered as updates instead of 500s."""
        req = PermissionOverrideUpsertRequest(method="GET", path="/api/v1/devices", policy="admin")
        concurrent_override = PermissionOverride(
            id=uuid4(),
            method="GET",
            path="/api/v1/devices",
            policy="operator",
            updated_by="other-admin",
        )
        concurrent_override.updated_at = datetime.now(UTC)

        db = MagicMock()
        db.execute = AsyncMock(
            side_effect=[
                # No route override yet, then the empty action-override table
                # the handler reads to report the real previous policy, then
                # the concurrent row the retry finds.
                _ScalarResult(None),
                _ScalarResult(None, rows=[]),
                _ScalarResult(concurrent_override),
            ]
        )
        db.flush = AsyncMock(
            side_effect=[IntegrityError("INSERT", {}, Exception("duplicate")), None]
        )
        db.rollback = AsyncMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        db.add = MagicMock()

        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_keys({("GET", "/api/v1/devices")}),
            _patch_yaml_policy("viewer"),
            patch(
                "apps.api.routers.permissions.emit_audit_log", new_callable=AsyncMock
            ) as audit_mock,
            inv_p,
            ref_p as ref_mock,
        ):
            resp = await upsert_permission_override(
                request=req, principal=_admin_principal(), db=db
            )

        assert resp.method == "GET"
        assert resp.path == "/api/v1/devices"
        assert resp.policy == "admin"
        assert resp.previous_policy == "operator"
        db.rollback.assert_awaited_once()
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(concurrent_override)
        audit_mock.assert_awaited_once()
        ref_mock.assert_awaited_once()


# =============================================================================
# delete_permission_override
# =============================================================================


class TestDeletePermissionOverride:
    """Tests for DELETE /settings/permissions/override."""

    @pytest.mark.asyncio
    async def test_delete_reports_the_action_override_it_falls_back_to(
        self, db_session: AsyncSession
    ):
        """Not the registry default: the route lands on its action override."""
        db_session.add(
            PermissionActionOverride(
                id=uuid4(), action="flow:view", policy="operator", updated_by="prev_admin"
            )
        )
        db_session.add(
            PermissionOverride(
                id=uuid4(), method="GET", path="/flows", policy="admin", updated_by="a"
            )
        )
        await db_session.commit()

        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await delete_permission_override(
                request=PermissionOverrideDeleteRequest(method="GET", path="/flows"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.reverted_to_policy == "operator"

    @pytest.mark.asyncio
    async def test_upsert_reports_the_action_override_as_the_previous_policy(
        self, db_session: AsyncSession
    ):
        """What was in force before the pin, not the registry default."""
        db_session.add(
            PermissionActionOverride(
                id=uuid4(), action="flow:view", policy="operator", updated_by="prev_admin"
            )
        )
        await db_session.commit()

        inv_p, ref_p = _patch_cache()
        with inv_p, ref_p:
            resp = await upsert_permission_override(
                request=PermissionOverrideUpsertRequest(
                    method="GET", path="/flows", policy="admin"
                ),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.previous_policy == "operator"
        assert resp.policy == "admin"

    @pytest.mark.asyncio
    async def test_delete_existing_override(self, db_session: AsyncSession):
        """Deleting an existing override reverts to YAML default."""
        override = PermissionOverride(
            id=uuid4(),
            method="GET",
            path="/api/v1/devices",
            policy="admin",
            updated_by="testadmin",
        )
        db_session.add(override)
        await db_session.commit()

        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p as ref_mock,
        ):
            resp = await delete_permission_override(
                request=PermissionOverrideDeleteRequest(method="GET", path="/api/v1/devices"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.method == "GET"
        assert resp.path == "/api/v1/devices"
        assert resp.reverted_to_policy == "viewer"
        ref_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_nonexistent_is_idempotent(self, db_session: AsyncSession):
        """Deleting a non-existent override returns success (idempotent)."""
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p,
        ):
            resp = await delete_permission_override(
                request=PermissionOverrideDeleteRequest(method="GET", path="/api/v1/devices"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.method == "GET"
        assert resp.reverted_to_policy == "viewer"

    @pytest.mark.asyncio
    async def test_delete_unknown_route_returns_custom(self, db_session: AsyncSession):
        """Deleting an override for a route not in YAML returns 'custom' as fallback."""
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p,
        ):
            resp = await delete_permission_override(
                request=PermissionOverrideDeleteRequest(method="GET", path="/api/v1/unknown_route"),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.method == "GET"
        assert resp.reverted_to_policy == "custom"

    def test_delete_request_rejects_invalid_path(self):
        """Delete request validation rejects paths without a leading slash."""
        with pytest.raises(ValidationError):
            PermissionOverrideDeleteRequest(method="GET", path="api/v1/devices")

    @pytest.mark.asyncio
    async def test_delete_request_normalizes_method(self, db_session: AsyncSession):
        """Delete request model normalizes lowercase methods before handler logic runs."""
        inv_p, ref_p = _patch_cache()
        with (
            _patch_permissions([_MOCK_ROUTE]),
            _patch_yaml_policy("viewer"),
            inv_p,
            ref_p,
        ):
            resp = await delete_permission_override(
                request=PermissionOverrideDeleteRequest.model_validate(
                    {"method": "get", "path": "/api/v1/devices"}
                ),
                principal=_admin_principal(),
                db=db_session,
            )

        assert resp.method == "GET"
        assert resp.reverted_to_policy == "viewer"
