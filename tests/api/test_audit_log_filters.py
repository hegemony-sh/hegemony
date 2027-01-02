# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for audit log list filters, sorting, and the filter-options facets."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.list_filters import MAX_LIST_FILTER_VALUES
from apps.api.models import AuditLog as AuditLogModel
from apps.api.routers.audit_log import get_audit_log_filter_options, list_audit_logs
from tests.tenancy_helpers import DEFAULT_ORG_CTX


def _build_entry(
    *,
    action: str = "create",
    outcome: str = "success",
    resource_type: str = "device",
    actor_username: str | None = "alice",
    actor_sub: str | None = "sub-alice",
    org_id: UUID | None = None,
    ts: datetime | None = None,
) -> AuditLogModel:
    return AuditLogModel(
        id=uuid4(),
        org_id=org_id,
        ts=ts or datetime.now(UTC),
        event_type="entity.change",
        actor_sub=actor_sub,
        actor_username=actor_username,
        resource_type=resource_type,
        resource_id=str(uuid4()),
        action=action,
        outcome=outcome,
        details_json={},
    )


@pytest.mark.asyncio
async def test_list_audit_logs_multi_value_filters(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            _build_entry(action="create", resource_type="device"),
            _build_entry(action="update", resource_type="flow"),
            _build_entry(action="delete", resource_type="site", outcome="denied"),
        ]
    )
    await db_session.commit()

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, actions=["create", "delete"]
    )
    assert response.total == 2
    assert {item.action for item in response.items} == {"create", "delete"}

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, outcomes=["denied"]
    )
    assert response.total == 1
    assert response.items[0].action == "delete"

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, resource_types=["device", "flow"]
    )
    assert response.total == 2
    assert {item.resource_type for item in response.items} == {"device", "flow"}


@pytest.mark.asyncio
async def test_list_audit_logs_org_ids_filter_with_platform_token(
    db_session: AsyncSession, second_org
) -> None:
    platform_entry = _build_entry(action="org_create")
    org_entry = _build_entry(action="update", org_id=second_org.id)
    db_session.add_all([platform_entry, org_entry])
    await db_session.commit()

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, org_ids=[second_org.id]
    )
    assert response.total == 1
    assert response.items[0].id == org_entry.id

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, org_ids=["platform"]
    )
    assert response.total == 1
    assert response.items[0].id == platform_entry.id

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, org_ids=[second_org.id, "platform"]
    )
    assert response.total == 2


@pytest.mark.asyncio
async def test_list_audit_logs_actor_and_resource_contains_filters(
    db_session: AsyncSession,
) -> None:
    alice = _build_entry(actor_username="Alice Smith", actor_sub="sub-1")
    bob = _build_entry(actor_username=None, actor_sub="bob@example.com", resource_type="flow")
    db_session.add_all([alice, bob])
    await db_session.commit()

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, actor="alice"
    )
    assert response.total == 1
    assert response.items[0].id == alice.id

    # Falls back to the subject when the username is empty.
    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, actor="bob@"
    )
    assert response.total == 1
    assert response.items[0].id == bob.id

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, resource="flo"
    )
    assert response.total == 1
    assert response.items[0].id == bob.id

    assert alice.resource_id is not None
    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, resource=alice.resource_id[:12]
    )
    assert response.total == 1
    assert response.items[0].id == alice.id


@pytest.mark.asyncio
async def test_list_audit_logs_sorting(db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    older = _build_entry(action="b-action", ts=now - timedelta(minutes=5))
    newer = _build_entry(action="a-action", ts=now)
    db_session.add_all([older, newer])
    await db_session.commit()

    response = await list_audit_logs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50)
    assert [item.id for item in response.items] == [newer.id, older.id]

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, sort_by="ts", sort_dir="asc"
    )
    assert [item.id for item in response.items] == [older.id, newer.id]

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, sort_by="action", sort_dir="asc"
    )
    assert [item.action for item in response.items] == ["a-action", "b-action"]


@pytest.mark.asyncio
async def test_audit_log_filter_options_facets(db_session: AsyncSession, second_org) -> None:
    db_session.add_all(
        [
            _build_entry(action="update", resource_type="flow", outcome="success"),
            _build_entry(
                action="create", resource_type="device", outcome="denied", org_id=second_org.id
            ),
        ]
    )
    await db_session.commit()

    options = await get_audit_log_filter_options(org=DEFAULT_ORG_CTX, db=db_session)

    assert options.actions == ["create", "update"]
    assert options.outcomes == ["denied", "success"]
    assert options.resource_types == ["device", "flow"]
    # Platform-level entries (no org) surface as the 'platform' token, first.
    assert options.org_ids == ["platform", str(second_org.id)]


@pytest.mark.asyncio
async def test_list_audit_logs_event_types_and_resource_name_filters(
    db_session: AsyncSession,
) -> None:
    started = _build_entry(action="start", resource_type="run")
    started.event_type = "run.started"
    started.resource_name = "Nightly backup"
    denied = _build_entry(action="access", resource_type="api_route", outcome="denied")
    denied.event_type = "authz.denied"
    denied.resource_id = "POST /variables"
    db_session.add_all([started, denied])
    await db_session.commit()

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, event_types=["run.started"]
    )
    assert response.total == 1
    assert response.items[0].id == started.id

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX,
        db=db_session,
        page=1,
        per_page=50,
        event_types=["run.started", "authz.denied"],
    )
    assert response.total == 2

    # Blank values are ignored rather than matching nothing.
    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, event_types=["", " "]
    )
    assert response.total == 2

    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, event_types=["nope"]
    )
    assert response.total == 0

    # The resource contains-match also reads the stored display name.
    response = await list_audit_logs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, resource="nightly"
    )
    assert response.total == 1
    assert response.items[0].id == started.id
    assert response.items[0].resource_name == "Nightly backup"

    options = await get_audit_log_filter_options(org=DEFAULT_ORG_CTX, db=db_session)
    assert options.event_types == ["authz.denied", "run.started"]


# Every repeatable list filter on the audit list, the audit export and the
# run list is capped, so a query string cannot grow the SQL IN (...) list
# without bound. org_ids values must be UUIDs and triggered_by values one of
# its literals, or validation would refuse them for the wrong reason.
_CAPPED_LIST_FILTERS = [
    ("/audit-logs", "actions", "create"),
    ("/audit-logs", "outcomes", "success"),
    ("/audit-logs", "resource_types", "device"),
    ("/audit-logs", "event_types", "entity.change"),
    ("/audit-logs", "org_ids", "11111111-1111-4111-8111-111111111111"),
    ("/audit-logs/export", "actions", "create"),
    ("/audit-logs/export", "outcomes", "success"),
    ("/audit-logs/export", "resource_types", "device"),
    ("/audit-logs/export", "event_types", "entity.change"),
    ("/audit-logs/export", "org_ids", "11111111-1111-4111-8111-111111111111"),
    ("/runs", "statuses", "COMPLETED"),
    ("/runs", "flow_names", "nightly"),
    ("/runs", "triggered_by", "manual"),
    ("/runs", "created_by", "alice"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("url", "param", "value"), _CAPPED_LIST_FILTERS)
async def test_repeatable_list_filters_are_capped(api_client, url, param, value) -> None:
    at_cap = await api_client.get(url, params=[(param, value)] * MAX_LIST_FILTER_VALUES)
    assert at_cap.status_code == 200, at_cap.text

    over_cap = await api_client.get(url, params=[(param, value)] * (MAX_LIST_FILTER_VALUES + 1))
    assert over_cap.status_code == 422, over_cap.text
