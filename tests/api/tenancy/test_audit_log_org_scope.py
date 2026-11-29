# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Who may read the audit log, and which entries they see.

``audit_log:view`` carries the ``auditor`` policy on organization-scoped
routes: a member whose role includes ``auditor`` (auditor, operator, admin)
reads the active organization's entries, read-only. Only a platform admin
reads every organization's entries and the platform's own, and retention
cleanup stays a platform-admin operation.

The HTTP tests sign in members through the real middleware (a stub JWT
validator hands it the principal), so classification, org resolution and the
effective-role check all run; the handler tests pin the row-level scoping.
"""

import time
import types
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import apps.api.auth.rbac_middleware as rbac_mod
import apps.api.routers.permissions as permissions_router
from apps.api.auth.principal import Principal
from apps.api.models import AuditLog as AuditLogModel, OrgMembership, User
from apps.api.routers.audit_log import (
    get_audit_log,
    get_audit_log_filter_options,
    get_audit_log_stats,
    get_resource_audit_history,
    list_audit_logs,
)
from apps.api.routers.auth import get_capabilities
from apps.api.tenancy import OrgContext
from packages.core import get_settings
from tests.tenancy_helpers import DEFAULT_ORG_CTX

SHARED_RESOURCE_ID = "shared-resource"


def _entry(*, org_id: UUID | None, action: str, ts: datetime | None = None) -> AuditLogModel:
    return AuditLogModel(
        id=uuid4(),
        org_id=org_id,
        ts=ts or datetime.now(UTC),
        event_type="entity.updated",
        actor_sub="sub-actor",
        actor_username="actor",
        resource_type="variable",
        resource_id=SHARED_RESOURCE_ID,
        action=action,
        outcome="success",
        details_json={},
    )


async def _seed(db: AsyncSession, org_a: UUID, org_b: UUID) -> dict[str, AuditLogModel]:
    """One entry per organization and one platform-level entry, all about one object."""
    entries = {
        "a": _entry(org_id=org_a, action="update", ts=datetime.now(UTC) - timedelta(days=1)),
        "b": _entry(org_id=org_b, action="delete"),
        "platform": _entry(org_id=None, action="create"),
    }
    db.add_all(entries.values())
    await db.commit()
    return entries


def _member_ctx(org_id: UUID, role: str) -> OrgContext:
    return OrgContext(
        org_id=org_id, org_slug="org", org_name="Org", role=role, is_platform_admin=False
    )


# ---------------------------------------------------------------------------
# Row-level scoping in the handlers
# ---------------------------------------------------------------------------


class TestHandlersConfineMembersToTheirOrganization:
    @pytest.mark.asyncio
    async def test_list_shows_only_the_active_organizations_entries(
        self, db_session, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        auditor = _member_ctx(default_org.id, "auditor")

        response = await list_audit_logs(org=auditor, db=db_session, page=1, per_page=50)
        assert [item.id for item in response.items] == [entries["a"].id]
        assert response.total == 1

        # Asking for another organization, or for platform entries, narrows
        # within the caller's own entries rather than widening past them.
        for org_ids in ([second_org.id], ["platform"], [second_org.id, "platform"]):
            response = await list_audit_logs(
                org=auditor, db=db_session, page=1, per_page=50, org_ids=org_ids
            )
            assert response.total == 0, org_ids
        response = await list_audit_logs(
            org=auditor, db=db_session, page=1, per_page=50, org_id=second_org.id
        )
        assert response.total == 0

    @pytest.mark.asyncio
    async def test_platform_admin_still_sees_every_organization_and_the_platform(
        self, db_session, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)

        response = await list_audit_logs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50)
        assert {item.id for item in response.items} == {e.id for e in entries.values()}

    @pytest.mark.asyncio
    async def test_single_entry_of_another_organization_is_not_found(
        self, db_session, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        auditor = _member_ctx(default_org.id, "auditor")

        own = await get_audit_log(audit_id=entries["a"].id, org=auditor, db=db_session)
        assert own.id == entries["a"].id
        for other in ("b", "platform"):
            with pytest.raises(HTTPException) as excinfo:
                await get_audit_log(audit_id=entries[other].id, org=auditor, db=db_session)
            assert excinfo.value.status_code == 404, other

    @pytest.mark.asyncio
    async def test_object_history_lists_only_the_organizations_entries(
        self, db_session, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)

        history = await get_resource_audit_history(
            resource_type="variable",
            resource_id=SHARED_RESOURCE_ID,
            org=_member_ctx(second_org.id, "auditor"),
            db=db_session,
            limit=50,
        )
        assert [item.id for item in history] == [entries["b"].id]

    @pytest.mark.asyncio
    async def test_filter_options_and_stats_count_only_the_organizations_entries(
        self, db_session, default_org, second_org, monkeypatch
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        monkeypatch.setattr(get_settings(), "audit_retention_days", 1)
        auditor = _member_ctx(default_org.id, "auditor")

        options = await get_audit_log_filter_options(org=auditor, db=db_session)
        assert options.actions == ["update"]
        assert options.org_ids == [str(default_org.id)]

        stats = await get_audit_log_stats(org=auditor, db=db_session)
        assert stats.total_entries == 1
        assert stats.entries_eligible_for_cleanup == 1
        assert stats.newest_entry is not None
        assert stats.newest_entry.replace(tzinfo=None) == entries["a"].ts.replace(tzinfo=None)

        stats = await get_audit_log_stats(org=DEFAULT_ORG_CTX, db=db_session)
        assert stats.total_entries == 3


class TestEntriesWrittenBeforeMigration081:
    """An older entry's organization cannot be trusted, so only platform admins read it.

    Before migration 081 an entry written on a platform route took the
    organization the web app had open: a permission override changed with
    organization A open was recorded under A. The migration marks every
    existing entry ``org_visible = False``.
    """

    @staticmethod
    async def _seed_with_legacy(db, org_a: UUID, org_b: UUID) -> dict[str, AuditLogModel]:
        entries = await _seed(db, org_a, org_b)
        legacy = _entry(org_id=org_a, action="create")
        legacy.org_visible = False
        db.add(legacy)
        await db.commit()
        return {**entries, "legacy": legacy}

    @pytest.mark.asyncio
    async def test_members_of_its_organization_do_not_see_it(
        self, db_session, default_org, second_org, monkeypatch
    ):
        entries = await self._seed_with_legacy(db_session, default_org.id, second_org.id)
        monkeypatch.setattr(get_settings(), "audit_retention_days", 1)
        auditor = _member_ctx(default_org.id, "auditor")

        listed = await list_audit_logs(org=auditor, db=db_session, page=1, per_page=50)
        assert [item.id for item in listed.items] == [entries["a"].id]
        with pytest.raises(HTTPException) as excinfo:
            await get_audit_log(audit_id=entries["legacy"].id, org=auditor, db=db_session)
        assert excinfo.value.status_code == 404
        history = await get_resource_audit_history(
            resource_type="variable",
            resource_id=SHARED_RESOURCE_ID,
            org=auditor,
            db=db_session,
            limit=50,
        )
        assert [item.id for item in history] == [entries["a"].id]
        options = await get_audit_log_filter_options(org=auditor, db=db_session)
        assert options.actions == ["update"]
        stats = await get_audit_log_stats(org=auditor, db=db_session)
        assert stats.total_entries == 1

    @pytest.mark.asyncio
    async def test_a_platform_admin_still_reads_it(self, db_session, default_org, second_org):
        entries = await self._seed_with_legacy(db_session, default_org.id, second_org.id)

        listed = await list_audit_logs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50)
        assert entries["legacy"].id in {item.id for item in listed.items}
        entry = await get_audit_log(
            audit_id=entries["legacy"].id, org=DEFAULT_ORG_CTX, db=db_session
        )
        assert entry.id == entries["legacy"].id

    @pytest.mark.asyncio
    async def test_a_new_entry_is_visible_to_its_organization(self, db_session, default_org):
        entry = _entry(org_id=default_org.id, action="update")
        db_session.add(entry)
        await db_session.commit()

        stored = await db_session.scalar(
            select(AuditLogModel.org_visible).where(AuditLogModel.id == entry.id)
        )
        assert stored is True


# ---------------------------------------------------------------------------
# The role decision, through the middleware
# ---------------------------------------------------------------------------


@pytest.fixture
def sign_in(db_session, monkeypatch) -> Callable[..., Any]:
    """Return an async helper that adds a member and yields their request headers.

    Each call creates a user with a fresh subject (so the membership cache
    never answers for an earlier test) and registers a bearer token the stub
    validator maps to that user's principal.
    """
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    monkeypatch.setattr(rbac_mod, "should_attempt_provisioning", lambda _sub: False)
    principals: dict[str, Principal] = {}
    validator = types.SimpleNamespace(validate_token=lambda token: principals[token])
    monkeypatch.setattr(rbac_mod, "get_jwt_validator", lambda: validator)

    async def _sign_in(
        *, memberships: dict[UUID, str], realm_roles: list[str] | None = None
    ) -> dict[str, str]:
        sub = f"kc-{uuid4().hex}"
        user = User(id=uuid4(), sub=sub, username=f"user-{sub[-8:]}")
        db_session.add(user)
        await db_session.flush()
        for org_id, role in memberships.items():
            db_session.add(OrgMembership(user_id=user.id, org_id=org_id, role=role))
        await db_session.commit()
        token = f"jwt-{sub}"
        principals[token] = Principal(
            sub=sub,
            username=user.username,
            realm_roles=list(realm_roles or []),
            # Just signed in, as step-up authentication asks of some routes.
            auth_time=int(time.time()),
        )
        return {"Authorization": f"Bearer {token}"}

    return _sign_in


def _org_header(headers: dict[str, str], org_id: UUID) -> dict[str, str]:
    return {**headers, "X-Org-Id": str(org_id)}


class TestWhoMayReadTheAuditLog:
    @pytest.mark.asyncio
    async def test_auditor_reads_their_organizations_log(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={default_org.id: "auditor"})

        response = await api_client.get("/audit-logs", headers=headers)
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["items"]] == [str(entries["a"].id)]

        for path in (
            "/audit-logs/filter-options",
            "/audit-logs/stats",
            f"/audit-logs/{entries['a'].id}",
            f"/audit-logs/resource/variable/{SHARED_RESOURCE_ID}",
        ):
            response = await api_client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.text)

        history = await api_client.get(
            f"/audit-logs/resource/variable/{SHARED_RESOURCE_ID}", headers=headers
        )
        assert [item["id"] for item in history.json()] == [str(entries["a"].id)]

    @pytest.mark.asyncio
    async def test_auditor_of_one_organization_cannot_read_anothers(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={default_org.id: "auditor"})

        response = await api_client.get(f"/audit-logs/{entries['b'].id}", headers=headers)
        assert response.status_code == 404, response.text

        response = await api_client.get(
            "/audit-logs", params={"org_ids": [str(second_org.id)]}, headers=headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 0

        # Selecting the other organization as the active one is refused outright.
        response = await api_client.get("/audit-logs", headers=_org_header(headers, second_org.id))
        assert response.status_code == 403, response.text

    @pytest.mark.asyncio
    async def test_auditor_of_two_organizations_sees_the_active_one(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={default_org.id: "auditor", second_org.id: "auditor"})

        response = await api_client.get("/audit-logs", headers=_org_header(headers, second_org.id))
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["items"]] == [str(entries["b"].id)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["viewer", "approver"])
    async def test_roles_without_audit_visibility_are_refused(
        self, api_client, db_session, sign_in, default_org, role
    ):
        headers = await sign_in(memberships={default_org.id: role})

        for path in ("/audit-logs", "/audit-logs/stats", "/audit-logs/filter-options"):
            response = await api_client.get(path, headers=headers)
            assert response.status_code == 403, (role, path, response.text)

    @pytest.mark.asyncio
    async def test_operator_inherits_audit_visibility_from_the_role_hierarchy(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        """``operator`` includes ``auditor`` (admin > operator > auditor > viewer)."""
        entries = await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={default_org.id: "operator"})

        response = await api_client.get("/audit-logs", headers=headers)
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["items"]] == [str(entries["a"].id)]

    @pytest.mark.asyncio
    async def test_realm_auditor_role_without_membership_reads_nothing(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        """The identity provider's ``auditor`` role is not a platform-wide grant."""
        await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={}, realm_roles=["auditor"])

        response = await api_client.get("/audit-logs", headers=headers)
        assert response.status_code == 403, response.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["auditor", "admin"])
    async def test_cleanup_stays_with_the_platform_admin(
        self, api_client, db_session, sign_in, default_org, role
    ):
        headers = await sign_in(memberships={default_org.id: role})

        response = await api_client.post("/audit-logs/cleanup", headers=headers)
        assert response.status_code == 403, (role, response.text)

    @pytest.mark.asyncio
    async def test_platform_admin_reads_every_organization(
        self, api_client, db_session, sign_in, default_org, second_org
    ):
        entries = await _seed(db_session, default_org.id, second_org.id)
        headers = await sign_in(memberships={}, realm_roles=["admin"])

        response = await api_client.get("/audit-logs", headers=headers)
        assert response.status_code == 200, response.text
        ids = {item["id"] for item in response.json()["items"]}
        assert {str(e.id) for e in entries.values()} <= ids

        response = await api_client.get(f"/audit-logs/{entries['b'].id}", headers=headers)
        assert response.status_code == 200, response.text


class TestWhichOrganizationAnEntryCarries:
    """The web app names its open organization on every request, platform routes included.

    A platform-wide operation records no organization, so only a platform
    admin reads it; an operation on an organization's objects records that
    organization, so its auditors read it.
    """

    @pytest.mark.asyncio
    async def test_platform_wide_operation_carries_no_organization(
        self, api_client, db_session, sign_in, second_org, monkeypatch
    ):
        monkeypatch.setattr(
            permissions_router,
            "refresh_permission_overrides_cache",
            AsyncMock(return_value=True),
        )
        admin = await sign_in(memberships={}, realm_roles=["admin"])
        auditor = await sign_in(memberships={second_org.id: "auditor"})

        response = await api_client.put(
            "/settings/permissions/override",
            json={"method": "GET", "path": "/devices", "policy": "admin"},
            headers=_org_header(admin, second_org.id),
        )
        assert response.status_code == 200, response.text

        entry = (
            await db_session.execute(
                select(AuditLogModel).where(AuditLogModel.resource_type == "permission_override")
            )
        ).scalar_one()
        assert entry.org_id is None

        response = await api_client.get("/audit-logs", headers=_org_header(auditor, second_org.id))
        assert response.status_code == 200, response.text
        assert str(entry.id) not in {item["id"] for item in response.json()["items"]}

        response = await api_client.get("/audit-logs", headers=admin)
        assert response.status_code == 200, response.text
        assert str(entry.id) in {item["id"] for item in response.json()["items"]}

    @pytest.mark.asyncio
    async def test_operation_on_an_organizations_object_carries_that_organization(
        self, api_client, db_session, sign_in, second_org
    ):
        admin = await sign_in(memberships={}, realm_roles=["admin"])
        auditor = await sign_in(memberships={second_org.id: "auditor"})

        response = await api_client.post(
            "/inventory/providers",
            json={
                "provider_type": "netbox",
                "name": "edge",
                "config": {"url": "https://netbox.example", "token_ref": "vault://netbox/token"},
            },
            headers=_org_header(admin, second_org.id),
        )
        assert response.status_code == 200, response.text

        entry = (
            await db_session.execute(
                select(AuditLogModel).where(
                    AuditLogModel.resource_type == "inventory_provider_config"
                )
            )
        ).scalar_one()
        assert entry.org_id == second_org.id

        response = await api_client.get("/audit-logs", headers=_org_header(auditor, second_org.id))
        assert response.status_code == 200, response.text
        assert str(entry.id) in {item["id"] for item in response.json()["items"]}


# ---------------------------------------------------------------------------
# What the web app is told
# ---------------------------------------------------------------------------


def _capability(items, method: str, path: str):
    for item in items:
        if item.method == method and item.path == path:
            return item
    raise AssertionError(f"route {method} {path} not in capabilities")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "may_view"),
    [
        ("auditor", True),
        ("operator", True),
        ("admin", True),
        ("approver", False),
        ("viewer", False),
    ],
)
async def test_capabilities_open_the_audit_log_to_auditors_only_for_reading(role, may_view):
    request = types.SimpleNamespace(state=types.SimpleNamespace(org=_member_ctx(uuid4(), role)))
    principal = Principal(sub="kc-user", username="u")

    body = await get_capabilities(request, principal)

    view = _capability(body.items, "GET", "/audit-logs")
    assert (view.policy, view.scope, view.allowed) == ("auditor", "org", may_view)
    for path in ("/audit-logs/{audit_id}", "/audit-logs/resource/{resource_type}/{resource_id}"):
        assert _capability(body.items, "GET", path).allowed is may_view
    cleanup = _capability(body.items, "POST", "/audit-logs/cleanup")
    assert (cleanup.policy, cleanup.scope, cleanup.allowed) == ("admin", "platform", False)
