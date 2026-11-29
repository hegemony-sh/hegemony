# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The per-action switch for step-up authentication (Settings → Permissions).

An administrator can make an action ask for a recent sign-in, or stop it
asking, in place of what ``actions.yaml`` declares:

- the resolver: what an override does to each route of an action, and which
  actions may not be switched
- the endpoints: listing, switching on and off, clearing, the audit entries
"""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import apps.api.auth.permissions as permissions_module
from apps.api.auth.permissions import (
    PermissionOverridesSnapshot,
    get_action,
    get_action_routes,
    is_step_up_editable,
    lookup_permission,
    refresh_permission_overrides_cache,
    step_up_with_override,
)
from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, PermissionStepUpOverride
from apps.api.routers.permissions import (
    delete_action_step_up,
    list_actions,
    upsert_action_step_up,
)
from apps.api.schemas import ActionStepUpDeleteRequest, ActionStepUpUpsertRequest

BACKENDS = "/settings/secrets-backends"
BACKEND = "/settings/secrets-backends/b1"


def _admin() -> Principal:
    return Principal(sub="admin-001", username="testadmin", realm_roles=["admin"])


@pytest.fixture
def no_cache_refresh():
    with patch(
        "apps.api.routers.permissions.refresh_permission_overrides_cache",
        new_callable=AsyncMock,
        return_value=True,
    ) as refresh:
        yield refresh


@pytest.fixture
def snapshot(monkeypatch):
    """Put step-up overrides in force, as a cache refresh would."""

    def _set(step_up_overrides: dict[str, bool]) -> None:
        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            PermissionOverridesSnapshot(
                loaded_at_monotonic=0.0,
                expires_at_monotonic=float("inf"),
                overrides={},
                orphaned_count=0,
                step_up_overrides=step_up_overrides,
            ),
        )

    return _set


def _needs_step_up(method: str, path: str) -> bool:
    rule = lookup_permission(method, path)
    assert rule is not None, f"{method} {path}"
    return rule.step_up


# =============================================================================
# Resolver
# =============================================================================


class TestResolver:
    def test_no_override_leaves_the_registrys_marks(self, snapshot):
        snapshot({})
        assert _needs_step_up("DELETE", BACKEND)
        assert not _needs_step_up("POST", "/secrets")

    def test_on_asks_on_every_route_that_changes_something(self, snapshot):
        snapshot({"secret:manage": True})
        routes = get_action_routes("secret:manage")
        for rule in routes:
            for method in rule.methods or ():
                expected = method not in ("GET", "HEAD")
                assert step_up_with_override(rule, method, True) is expected, (
                    f"{method} {rule.path_pattern}"
                )
        assert _needs_step_up("POST", "/secrets")

    def test_on_leaves_reading_alone(self, snapshot):
        snapshot({"api_token:manage": True})
        assert not _needs_step_up("GET", "/api-tokens")
        # Revoking a token was not marked by the registry; now it asks.
        assert _needs_step_up("DELETE", "/api-tokens/00000000-0000-0000-0000-000000000000")

    def test_off_asks_on_no_route(self, snapshot):
        snapshot({"secret_backend:manage": False})
        assert not _needs_step_up("POST", BACKENDS)
        assert not _needs_step_up("DELETE", BACKEND)

    def test_one_actions_override_leaves_the_others(self, snapshot):
        snapshot({"secret_backend:manage": False})
        assert _needs_step_up("POST", "/api-tokens")

    def test_the_permission_editor_cannot_be_switched(self, snapshot):
        """It guards this very switch: a row for it is ignored."""
        action = get_action("permission:manage")
        assert action is not None and not is_step_up_editable(action)

        snapshot({"permission:manage": False})
        assert _needs_step_up("PUT", "/settings/permissions/actions/step-up")
        assert _needs_step_up("DELETE", "/settings/permissions/actions/step-up")
        assert _needs_step_up("PUT", "/settings/permissions/override")

    @pytest.mark.parametrize("key", ["system:health", "internal:run_callbacks"])
    def test_an_action_that_signs_nobody_in_cannot_be_switched(self, snapshot, key):
        action = get_action(key)
        assert action is not None, key
        assert not is_step_up_editable(action)

        snapshot({key: True})
        for rule in get_action_routes(key):
            for method in rule.methods or ():
                path = rule.path_pattern.replace("{", "").replace("}", "")
                assert not _needs_step_up(method, path), f"{method} {path}"

    @pytest.mark.asyncio
    async def test_the_cache_refresh_loads_the_rows(self, db_session: AsyncSession, monkeypatch):
        from contextlib import asynccontextmanager

        db_session.add_all(
            [
                PermissionStepUpOverride(id=uuid4(), action="secret:manage", required=True),
                PermissionStepUpOverride(
                    id=uuid4(), action="secret_backend:manage", required=False
                ),
                # Ignored: pinned, and unknown to the registry.
                PermissionStepUpOverride(id=uuid4(), action="permission:manage", required=False),
                PermissionStepUpOverride(id=uuid4(), action="gone:action", required=True),
            ]
        )
        await db_session.commit()
        monkeypatch.setattr(permissions_module, "_overrides_snapshot", None)

        @asynccontextmanager
        async def _factory():
            yield db_session

        assert await refresh_permission_overrides_cache(_factory)
        loaded = permissions_module._overrides_snapshot
        assert loaded is not None
        assert loaded.step_up_overrides == {
            "secret:manage": True,
            "secret_backend:manage": False,
        }


# =============================================================================
# Endpoints
# =============================================================================


async def _rows(db: AsyncSession) -> dict[str, bool]:
    rows = (await db.execute(select(PermissionStepUpOverride))).scalars().all()
    return {row.action: row.required for row in rows}


async def _audit_events(db: AsyncSession) -> list[str]:
    rows = (
        await db.execute(
            select(AuditLog).where(AuditLog.resource_type == "permission_step_up_override")
        )
    ).scalars()
    return sorted(row.event_type for row in rows)


@pytest.mark.asyncio
class TestListing:
    async def test_the_registrys_marks_are_listed(self, db_session: AsyncSession):
        resp = await list_actions(search=None, source="all", db=db_session)
        by_key = {item.action: item for item in resp.items}

        tokens = by_key["api_token:manage"]
        assert tokens.step_up_routes == ["POST /api-tokens"]
        assert tokens.step_up_default_routes == ["POST /api-tokens"]
        assert tokens.step_up_override is None
        assert tokens.step_up_editable

        secrets = by_key["secret:manage"]
        assert secrets.step_up_routes == []
        assert secrets.step_up_editable

        assert not by_key["permission:manage"].step_up_editable
        assert not by_key["system:health"].step_up_editable

    async def test_an_override_is_listed_with_what_it_does(self, db_session: AsyncSession):
        db_session.add(
            PermissionStepUpOverride(
                id=uuid4(), action="api_token:manage", required=True, updated_by="prev_admin"
            )
        )
        await db_session.commit()

        resp = await list_actions(search="api_token", source="all", db=db_session)
        [tokens] = [item for item in resp.items if item.action == "api_token:manage"]

        assert tokens.step_up_override is True
        assert tokens.step_up_updated_by == "prev_admin"
        assert "GET /api-tokens" not in tokens.step_up_routes
        assert set(tokens.step_up_routes) == {
            "POST /api-tokens",
            "DELETE /api-tokens/{token_id}",
            "DELETE /api-tokens/by-user/{username}",
        }
        # What the registry declares is still shown beside it.
        assert tokens.step_up_default_routes == ["POST /api-tokens"]


@pytest.mark.asyncio
class TestSwitching:
    async def test_switching_on_stores_a_row_and_audits_it(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        resp = await upsert_action_step_up(
            ActionStepUpUpsertRequest(action="secret:manage", required=True),
            principal=_admin(),
            db=db_session,
        )

        assert resp.step_up_override is True
        assert resp.previous_step_up_routes == []
        assert "POST /secrets" in resp.step_up_routes
        assert await _rows(db_session) == {"secret:manage": True}
        assert await _audit_events(db_session) == ["permission.step_up_override.created"]
        no_cache_refresh.assert_awaited_once()

    async def test_switching_off_what_the_registry_marks(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        resp = await upsert_action_step_up(
            ActionStepUpUpsertRequest(action="secret_backend:manage", required=False),
            principal=_admin(),
            db=db_session,
        )

        assert resp.step_up_override is False
        assert resp.step_up_routes == []
        assert f"POST {BACKENDS}" in resp.previous_step_up_routes
        assert await _rows(db_session) == {"secret_backend:manage": False}

    async def test_changing_an_override_updates_its_row(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        for required in (True, False):
            await upsert_action_step_up(
                ActionStepUpUpsertRequest(action="secret:manage", required=required),
                principal=_admin(),
                db=db_session,
            )

        assert await _rows(db_session) == {"secret:manage": False}
        assert await _audit_events(db_session) == [
            "permission.step_up_override.created",
            "permission.step_up_override.updated",
        ]

    async def test_setting_what_is_already_set_changes_nothing(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        request = ActionStepUpUpsertRequest(action="secret:manage", required=True)
        await upsert_action_step_up(request, principal=_admin(), db=db_session)
        await upsert_action_step_up(request, principal=_admin(), db=db_session)

        assert await _audit_events(db_session) == ["permission.step_up_override.created"]
        no_cache_refresh.assert_awaited_once()

    @pytest.mark.parametrize(
        "action", ["permission:manage", "system:health", "internal:run_callbacks"]
    )
    async def test_an_action_that_may_not_be_switched_is_refused(
        self, db_session: AsyncSession, no_cache_refresh, action
    ):
        with pytest.raises(HTTPException) as refused:
            await upsert_action_step_up(
                ActionStepUpUpsertRequest(action=action, required=False),
                principal=_admin(),
                db=db_session,
            )

        assert refused.value.status_code == 400
        assert await _rows(db_session) == {}

    async def test_an_unknown_action_is_refused(self, db_session: AsyncSession, no_cache_refresh):
        with pytest.raises(HTTPException) as refused:
            await upsert_action_step_up(
                ActionStepUpUpsertRequest(action="no_such:action", required=True),
                principal=_admin(),
                db=db_session,
            )
        assert refused.value.status_code == 400


@pytest.mark.asyncio
class TestClearing:
    async def test_clearing_brings_the_registrys_marks_back(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        await upsert_action_step_up(
            ActionStepUpUpsertRequest(action="secret_backend:manage", required=False),
            principal=_admin(),
            db=db_session,
        )

        resp = await delete_action_step_up(
            ActionStepUpDeleteRequest(action="secret_backend:manage"),
            principal=_admin(),
            db=db_session,
        )

        assert resp.step_up_override is None
        assert resp.previous_step_up_routes == []
        assert f"POST {BACKENDS}" in resp.step_up_routes
        assert await _rows(db_session) == {}
        assert await _audit_events(db_session) == [
            "permission.step_up_override.created",
            "permission.step_up_override.deleted",
        ]

    async def test_clearing_what_is_not_set_changes_nothing(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        resp = await delete_action_step_up(
            ActionStepUpDeleteRequest(action="secret:manage"), principal=_admin(), db=db_session
        )

        assert resp.step_up_override is None
        assert await _audit_events(db_session) == []
        no_cache_refresh.assert_not_awaited()

    async def test_a_row_the_registry_no_longer_knows_can_be_cleared(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        db_session.add(PermissionStepUpOverride(id=uuid4(), action="gone:action", required=True))
        await db_session.commit()

        await delete_action_step_up(
            ActionStepUpDeleteRequest(action="gone:action"), principal=_admin(), db=db_session
        )
        assert await _rows(db_session) == {}

    async def test_an_unknown_action_without_a_row_is_refused(
        self, db_session: AsyncSession, no_cache_refresh
    ):
        with pytest.raises(HTTPException) as refused:
            await delete_action_step_up(
                ActionStepUpDeleteRequest(action="no_such:action"),
                principal=_admin(),
                db=db_session,
            )
        assert refused.value.status_code == 400
