# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the DB -> snapshot path of the permission override cache.

Covers:
- refresh_permission_overrides_cache loads route and action override rows
  from the database, keeps the compatible ones, counts orphaned/incompatible
  ones, and the resulting snapshot drives lookup_permission (route override >
  action override > action default);
- the pre-migration path: when ``permission_action_overrides`` does not exist
  yet the refresh still succeeds with the route layer intact, and the admin
  listing endpoints fall back to registry defaults after rolling the session
  back instead of raising;
- a database outage leaves the previous snapshot untouched.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.engine import Result
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from apps.api.auth import permissions as permissions_module
from apps.api.auth.permissions import (
    ADMIN_ROLES,
    OPERATOR_ROLES,
    PermissionOverridesSnapshot,
    get_yaml_policy_name,
    is_missing_table_error,
    lookup_permission,
    refresh_permission_overrides_cache,
)
from apps.api.models import PermissionActionOverride, PermissionOverride
from apps.api.routers.permissions import _load_override_rows, list_actions, list_permissions

ACTION_TABLE = PermissionActionOverride.__tablename__
ROUTE_TABLE = PermissionOverride.__tablename__

SessionFactory = Callable[[], AbstractAsyncContextManager[Any]]


# =============================================================================
# Fixtures / Helpers
# =============================================================================


@pytest.fixture(autouse=True)
def _isolate_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without a snapshot and restore the original afterwards.

    ``refresh_permission_overrides_cache`` assigns the module global directly;
    monkeypatch undoes that assignment at teardown, so whatever snapshot other
    test files (or none) left behind is exactly what they find again.
    """
    monkeypatch.setattr(permissions_module, "_overrides_snapshot", None)


def _current_snapshot() -> PermissionOverridesSnapshot:
    snapshot = permissions_module._overrides_snapshot
    assert snapshot is not None, "refresh did not store a snapshot"
    return snapshot


def _missing_table_error(table: str) -> ProgrammingError:
    """The error asyncpg surfaces when a migration has not been applied yet."""
    message = f'relation "{table}" does not exist'
    return ProgrammingError(message, None, Exception(message))


def _targets_table(statement: Executable, table: str) -> bool:
    """Whether ``statement`` selects from ``table`` (by compiled SQL text)."""
    return table in str(statement)


def _factory_for(session: object) -> SessionFactory:
    """Build the zero-argument async-context-manager factory the refresh expects."""

    @asynccontextmanager
    async def _open() -> AsyncIterator[Any]:
        yield session

    return _open


class _MissingTablesSession:
    """Session stand-in that pretends the given tables do not exist.

    Statements against any of ``missing`` raise ProgrammingError as the DBAPI
    would; everything else is served by the real session underneath.
    """

    def __init__(self, session: AsyncSession, missing: frozenset[str]) -> None:
        self._session = session
        self._missing = missing

    async def execute(self, statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
        for table in self._missing:
            if _targets_table(statement, table):
                raise _missing_table_error(table)
        return await self._session.execute(statement, *args, **kwargs)


class _UnavailableSession:
    """Session stand-in whose database is down for every statement."""

    async def execute(self, statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
        raise OperationalError("SELECT 1", None, Exception("connection refused"))


def _dropped_column_error() -> ProgrammingError:
    """A ProgrammingError that is NOT an undefined table (schema drift)."""
    message = "column permission_action_overrides.policy does not exist"
    return ProgrammingError(message, None, Exception(message))


class _BrokenSchemaSession:
    """Session stand-in whose action table exists but has drifted from the model."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def execute(self, statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
        if _targets_table(statement, ACTION_TABLE):
            raise _dropped_column_error()
        return await self._session.execute(statement, *args, **kwargs)


def _policy_of(method: str, path: str) -> str:
    rule = lookup_permission(method, path)
    assert rule is not None, (method, path)
    return get_yaml_policy_name(rule)


def _route_override(path: str, policy: str) -> PermissionOverride:
    return PermissionOverride(id=uuid4(), method="GET", path=path, policy=policy, updated_by="x")


def _action_override(action: str, policy: str) -> PermissionActionOverride:
    return PermissionActionOverride(id=uuid4(), action=action, policy=policy, updated_by="x")


async def _seed_overrides(db: AsyncSession) -> None:
    """One compatible route override plus one good and two bad action overrides.

    ``action`` is unique per row, so the incompatible row targets a sibling
    action (``flow:manage``) whose routes, like ``flow:view``'s, carry no
    ``{org_ref}`` parameter.
    """
    db.add_all(
        [
            _route_override("/flows", "admin"),
            # Compatible: role policies are interchangeable on an editable action.
            _action_override("flow:view", "operator"),
            # Orphaned: not in the action registry at all.
            _action_override("ghost:view", "admin"),
            # Incompatible: a target-org policy on an action without {org_ref} routes.
            _action_override("flow:manage", "org_member"),
        ]
    )
    await db.commit()


# =============================================================================
# DB -> snapshot
# =============================================================================


class TestRefreshFromDatabase:
    """refresh_permission_overrides_cache builds the snapshot from real rows."""

    async def test_snapshot_reflects_seeded_rows(self, db_session: AsyncSession):
        await _seed_overrides(db_session)

        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True

        snapshot = _current_snapshot()
        assert snapshot.overrides == {("GET", "/flows"): "admin"}
        assert snapshot.orphaned_count == 0
        assert snapshot.action_overrides == {"flow:view": "operator"}
        assert snapshot.orphaned_action_count == 2
        assert snapshot.expires_at_monotonic > snapshot.loaded_at_monotonic

    async def test_lookup_resolves_through_the_snapshot(self, db_session: AsyncSession):
        await _seed_overrides(db_session)
        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True

        # Sibling route of flow:view follows the action override.
        sibling = lookup_permission("GET", "/flows/abc")
        assert sibling is not None
        assert sibling.action == "flow:view"
        assert sibling.policy == "roles"
        assert sibling.required_roles == OPERATOR_ROLES
        assert get_yaml_policy_name(sibling) == "operator"

        # The pinned route wins over its action's override.
        pinned = lookup_permission("GET", "/flows")
        assert pinned is not None
        assert pinned.required_roles == ADMIN_ROLES
        assert get_yaml_policy_name(pinned) == "admin"

        # The incompatible and orphaned rows change nothing.
        assert _policy_of("POST", "/flows") == "editor"  # flow:manage default
        assert _policy_of("GET", "/runs") == "viewer"

    async def test_empty_tables_produce_an_empty_snapshot(self, db_session: AsyncSession):
        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True

        snapshot = _current_snapshot()
        assert snapshot.overrides == {}
        assert snapshot.action_overrides == {}
        assert snapshot.orphaned_count == 0
        assert snapshot.orphaned_action_count == 0
        assert _policy_of("GET", "/flows") == "viewer"

    async def test_orphaned_and_incompatible_route_rows_are_counted(self, db_session: AsyncSession):
        db_session.add_all(
            [
                _route_override("/flows/{flow_id}", "admin"),  # compatible
                _route_override("/ghost", "admin"),  # not in the registry
                _route_override("/flows", "org_member"),  # no {org_ref} on the route
                _route_override("/health", "admin"),  # public: never overridable
            ]
        )
        await db_session.commit()

        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True

        snapshot = _current_snapshot()
        assert snapshot.overrides == {("GET", "/flows/{flow_id}"): "admin"}
        assert snapshot.orphaned_count == 3
        assert _policy_of("GET", "/flows/abc") == "admin"
        assert _policy_of("GET", "/flows") == "viewer"
        assert _policy_of("GET", "/health") == "public"


# =============================================================================
# Pre-migration: the action table does not exist yet
# =============================================================================


class TestRefreshBeforeActionTableMigration:
    """A missing ``permission_action_overrides`` table is not a refresh failure."""

    async def test_route_layer_survives_missing_action_table(self, db_session: AsyncSession):
        await _seed_overrides(db_session)
        session = _MissingTablesSession(db_session, frozenset({ACTION_TABLE}))

        assert await refresh_permission_overrides_cache(_factory_for(session)) is True

        snapshot = _current_snapshot()
        assert snapshot.overrides == {("GET", "/flows"): "admin"}
        assert snapshot.orphaned_count == 0
        assert snapshot.action_overrides == {}
        assert snapshot.orphaned_action_count == 0
        # Route override still applies; the action layer reads as defaults.
        assert _policy_of("GET", "/flows") == "admin"
        assert _policy_of("GET", "/flows/abc") == "viewer"

    async def test_both_tables_missing_yields_defaults(self, db_session: AsyncSession):
        session = _MissingTablesSession(db_session, frozenset({ACTION_TABLE, ROUTE_TABLE}))

        assert await refresh_permission_overrides_cache(_factory_for(session)) is True

        snapshot = _current_snapshot()
        assert snapshot.overrides == {}
        assert snapshot.action_overrides == {}
        assert _policy_of("GET", "/flows") == "viewer"

    async def test_database_outage_keeps_previous_snapshot(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        await _seed_overrides(db_session)
        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True
        previous = _current_snapshot()

        assert (
            await refresh_permission_overrides_cache(_factory_for(_UnavailableSession())) is False
        )

        assert permissions_module._overrides_snapshot is previous
        assert _policy_of("GET", "/flows") == "admin"
        assert _policy_of("GET", "/flows/abc") == "operator"


# =============================================================================
# A failed refresh after a write never drops committed restrictions
# =============================================================================


class TestFailedRefreshKeepsRestrictions:
    async def test_write_with_failing_refresh_keeps_route_restriction(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        """GET /flows is pinned to admin; a later action-override write whose
        cache refresh fails must not fall back to the registry defaults."""
        from apps.api.auth.principal import Principal
        from apps.api.routers.permissions import upsert_action_override
        from apps.api.schemas import ActionOverrideUpsertRequest

        await _seed_overrides(db_session)
        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True
        assert _policy_of("GET", "/flows") == "admin"
        previous = _current_snapshot()

        async def _failing_refresh(factory: Any) -> bool:
            return False

        monkeypatch.setattr(
            "apps.api.routers.permissions.refresh_permission_overrides_cache", _failing_refresh
        )
        await upsert_action_override(
            request=ActionOverrideUpsertRequest(action="device:view", policy="operator"),
            principal=Principal(
                sub="admin-001",
                username="testadmin",
                email="admin@test.local",
                realm_roles=["admin"],
                client_roles=[],
            ),
            db=db_session,
        )

        assert permissions_module._overrides_snapshot is previous
        assert _policy_of("GET", "/flows") == "admin"


# =============================================================================
# Only an undefined table counts as "not migrated yet"
# =============================================================================


class TestMissingTableDetection:
    """is_missing_table_error separates SQLSTATE 42P01 from every other error."""

    def test_asyncpg_message_is_recognised(self):
        assert is_missing_table_error(_missing_table_error(ACTION_TABLE))

    @pytest.mark.parametrize("attribute", ["sqlstate", "pgcode"])
    def test_sqlstate_on_the_dbapi_error_is_recognised(self, attribute: str):
        origin = SimpleNamespace(**{attribute: "42P01"})
        error = ProgrammingError("SELECT 1", None, origin)  # type: ignore[arg-type]
        assert is_missing_table_error(error)

    @pytest.mark.parametrize(
        "message",
        [
            "column permission_action_overrides.policy does not exist",
            'permission denied for table "permission_overrides"',
            'syntax error at or near "SELEC"',
        ],
    )
    def test_other_programming_errors_are_not(self, message: str):
        assert not is_missing_table_error(ProgrammingError(message, None, Exception(message)))

    async def test_schema_drift_fails_the_refresh_and_keeps_the_snapshot(
        self, db_session: AsyncSession
    ):
        await _seed_overrides(db_session)
        assert await refresh_permission_overrides_cache(_factory_for(db_session)) is True
        previous = _current_snapshot()

        refreshed = await refresh_permission_overrides_cache(
            _factory_for(_BrokenSchemaSession(db_session))
        )

        assert refreshed is False
        assert permissions_module._overrides_snapshot is previous

    async def test_router_surfaces_schema_drift(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        real_execute = db_session.execute

        async def _execute(statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
            if _targets_table(statement, ACTION_TABLE):
                raise _dropped_column_error()
            return await real_execute(statement, *args, **kwargs)

        monkeypatch.setattr(db_session, "execute", _execute)
        with pytest.raises(ProgrammingError, match="policy does not exist"):
            await _load_override_rows(db_session, PermissionActionOverride)


# =============================================================================
# Pre-migration: the admin listing endpoints
# =============================================================================


class TestRouterBeforeActionTableMigration:
    """list_permissions / list_actions fall back to defaults and roll back."""

    @pytest.fixture
    def rollbacks(self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Make selects against the action table fail and count session rollbacks."""
        real_execute = db_session.execute
        real_rollback = db_session.rollback
        count: list[int] = []

        async def _execute(statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
            if _targets_table(statement, ACTION_TABLE):
                raise _missing_table_error(ACTION_TABLE)
            return await real_execute(statement, *args, **kwargs)

        async def _rollback() -> None:
            count.append(1)
            await real_rollback()

        monkeypatch.setattr(db_session, "execute", _execute)
        monkeypatch.setattr(db_session, "rollback", _rollback)
        return count

    async def test_list_permissions_returns_registry_defaults(
        self, db_session: AsyncSession, rollbacks: list[int]
    ):
        resp = await list_permissions(search=None, source="all", db=db_session)

        assert resp.total > 0
        assert resp.override_count == 0
        assert all(row.source == "default" for row in resp.items)
        assert all(row.policy == row.yaml_default_policy for row in resp.items)
        assert len(rollbacks) == 1

    async def test_list_actions_returns_registry_defaults(
        self, db_session: AsyncSession, rollbacks: list[int]
    ):
        resp = await list_actions(search=None, source="all", db=db_session)

        assert resp.total > 0
        assert resp.override_count == 0
        assert all(item.source == "default" for item in resp.items)
        assert all(item.policy == item.default_policy for item in resp.items)
        assert all(item.route_override_count == 0 for item in resp.items)
        assert len(rollbacks) == 1

    async def test_list_actions_still_serves_route_overrides(
        self, db_session: AsyncSession, rollbacks: list[int]
    ):
        # Seed through the real (unwrapped) path: add + commit do not go via execute.
        db_session.add(_route_override("/flows", "admin"))
        await db_session.commit()

        resp = await list_actions(search="flow:view", source="all", db=db_session)

        assert [item.action for item in resp.items] == ["flow:view"]
        assert resp.items[0].route_override_count == 1
        assert resp.items[0].is_overridden is False
        assert len(rollbacks) == 1

    async def test_list_permissions_still_serves_route_overrides(
        self, db_session: AsyncSession, rollbacks: list[int]
    ):
        db_session.add(_route_override("/flows", "admin"))
        await db_session.commit()

        resp = await list_permissions(search="/flows", source="override", db=db_session)

        assert [(row.method, row.path) for row in resp.items] == [("GET", "/flows")]
        assert resp.items[0].policy == "admin"
        assert resp.override_count == 1
        assert len(rollbacks) == 1
