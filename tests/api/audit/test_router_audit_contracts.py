# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route contract tests: the entry a route records is the one the registry promises.

The static gates prove a handler *can* reach an emitter; these drive the
route through the real app and check the entry it left: resource type and
action from ``audit_coverage.yaml``, the snapshots its ``snapshot`` policy
promises, a field-level diff for updates, the actor, the org, and the
request. A failing request (404) must leave no entry at all.
"""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.api.audit_coverage import RouteAuditPolicy, get_route_policy
from apps.api.models import (
    AuditLog,
    FlowDefinitionVersion,
    FlowNotificationSubscription,
    NotificationDestination,
)
from packages.core.enums import NotificationDestinationType, NotificationEvent

DEV_ACTOR_SUB = "dev-user"


async def _rows(db_session, resource_type: str) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == resource_type).order_by(AuditLog.ts)
    )
    return list(result.scalars().all())


def _policy(method: str, path: str) -> RouteAuditPolicy:
    policy = get_route_policy(method, path)
    assert policy is not None, f"{method} {path} is not in the registry"
    assert policy.status == "audited", f"{method} {path} is {policy.status}"
    assert policy.resource_type is not None
    return policy


def _assert_contract(row: AuditLog, policy: RouteAuditPolicy, *, resource_id: str, org_id) -> None:
    assert row.resource_type == policy.resource_type
    assert row.action in policy.actions, (row.action, policy.actions)
    assert row.outcome == "success"
    assert row.resource_id == resource_id
    assert row.org_id == org_id
    assert row.actor_sub == DEV_ACTOR_SUB
    assert row.actor_auth_method == "dev_bypass"
    assert row.client_ip is not None
    details = row.details_json
    assert details["request"]["method"] == policy.method
    if policy.snapshot == "before":
        assert "before" in details
        assert "after" not in details
    elif policy.snapshot == "after":
        assert "after" in details
        assert "before" not in details
    elif policy.snapshot == "both":
        assert "before" in details and "after" in details
        assert details["changes"], "an update entry must list what changed"
    else:
        assert policy.snapshot == "none"


def _new_definition(sample_flow) -> dict:
    definition = dict(sample_flow.definition_json)
    definition["description"] = f"edited {uuid4().hex[:6]}"
    return definition


async def _version_row(db_session, sample_flow, version: int = 1) -> FlowDefinitionVersion:
    row = FlowDefinitionVersion(
        id=uuid4(),
        flow_id=sample_flow.id,
        version=version,
        definition_json=_new_definition(sample_flow),
        schema_version=2,
    )
    db_session.add(row)
    await db_session.commit()
    return row


class TestFlowVersions:
    @pytest.mark.asyncio
    async def test_save_draft(self, api_client, db_session, sample_flow, default_org):
        policy = _policy("POST", "/flows/{flow_id}/draft")
        response = await api_client.post(
            f"/flows/{sample_flow.id}/draft",
            json={"definition_json": _new_definition(sample_flow), "schema_version": 2},
        )
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "flow")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(sample_flow.id), org_id=default_org.id)
        details = rows[0].details_json
        assert rows[0].resource_name == sample_flow.name
        assert details["operation"] == "save_draft"
        assert "definition_json" in details["changes"]
        assert set(details["after"]["definition_json"]) == {"sha256", "bytes"}

    @pytest.mark.asyncio
    async def test_restore_version(self, api_client, db_session, sample_flow, default_org):
        policy = _policy("POST", "/flows/{flow_id}/restore/{version}")
        await _version_row(db_session, sample_flow, version=1)

        response = await api_client.post(f"/flows/{sample_flow.id}/restore/1")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "flow")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(sample_flow.id), org_id=default_org.id)
        assert rows[0].details_json["operation"] == "restore_version"
        assert rows[0].details_json["from_version"] == 1

    @pytest.mark.asyncio
    async def test_revert_draft(self, api_client, db_session, sample_flow, default_org):
        policy = _policy("POST", "/flows/{flow_id}/revert-draft")
        await _version_row(db_session, sample_flow, version=1)
        sample_flow.committed_version = 1
        await db_session.commit()

        response = await api_client.post(f"/flows/{sample_flow.id}/revert-draft")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, "flow")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(sample_flow.id), org_id=default_org.id)
        assert rows[0].details_json["operation"] == "revert_draft"
        assert rows[0].details_json["to_version"] == 1

    @pytest.mark.asyncio
    async def test_unknown_flow_leaves_no_entry(self, api_client, db_session):
        for path in (f"/flows/{uuid4()}/draft", f"/flows/{uuid4()}/revert-draft"):
            response = await api_client.post(
                path, json={"definition_json": {}, "schema_version": 2}
            )
            assert response.status_code == 404, response.text
        assert await _rows(db_session, "flow") == []


class TestDuplicateFlow:
    @pytest.mark.asyncio
    async def test_duplicate(self, api_client, db_session, sample_flow, default_org):
        policy = _policy("POST", "/flows/{flow_id}/duplicate")
        response = await api_client.post(f"/flows/{sample_flow.id}/duplicate")
        assert response.status_code in (200, 201), response.text
        new_id = response.json()["id"]
        assert new_id != str(sample_flow.id)

        rows = await _rows(db_session, "flow")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=new_id, org_id=default_org.id)
        assert rows[0].resource_name == response.json()["name"]
        assert rows[0].details_json["source_flow_id"] == str(sample_flow.id)
        assert rows[0].details_json["source_flow_name"] == sample_flow.name

    @pytest.mark.asyncio
    async def test_unknown_flow_leaves_no_entry(self, api_client, db_session):
        response = await api_client.post(f"/flows/{uuid4()}/duplicate")
        assert response.status_code == 404, response.text
        assert await _rows(db_session, "flow") == []


class TestFlowManualRuns:
    @pytest.mark.asyncio
    async def test_turning_manual_runs_off(self, api_client, db_session, sample_flow, default_org):
        policy = _policy("PATCH", "/flows/{flow_id}/manual-runs")
        response = await api_client.patch(
            f"/flows/{sample_flow.id}/manual-runs",
            json={"manual_runs_enabled": False},
        )
        assert response.status_code == 200, response.text
        assert response.json()["manual_runs_enabled"] is False

        rows = await _rows(db_session, "flow")
        assert len(rows) == 1
        _assert_contract(rows[0], policy, resource_id=str(sample_flow.id), org_id=default_org.id)
        # snapshot: both - closing a trigger has to be legible as a change, not
        # just as "the flow was updated".
        details = rows[0].details_json
        assert details["before"]["manual_runs_enabled"] is True
        assert details["after"]["manual_runs_enabled"] is False
        assert "manual_runs_enabled" in details["changes"]

    @pytest.mark.asyncio
    async def test_unknown_flow_leaves_no_entry(self, api_client, db_session):
        response = await api_client.patch(
            f"/flows/{uuid4()}/manual-runs",
            json={"manual_runs_enabled": False},
        )
        assert response.status_code == 404, response.text
        assert await _rows(db_session, "flow") == []


class TestFlowSubscriptions:
    @pytest.fixture
    async def destination(self, db_session) -> NotificationDestination:
        row = NotificationDestination(
            id=uuid4(),
            name="ops-channel",
            type=next(iter(NotificationDestinationType)).value,
            enabled=True,
            config_json={"url": "https://example.invalid/hook"},
        )
        db_session.add(row)
        await db_session.commit()
        return row

    @pytest.mark.asyncio
    async def test_create_update_delete(
        self, api_client, db_session, sample_flow, default_org, destination
    ):
        resource_type = "flow_notification_subscription"
        base = f"/flows/{sample_flow.id}/notifications/subscriptions"

        create_policy = _policy("POST", "/flows/{flow_id}/notifications/subscriptions")
        response = await api_client.post(
            base,
            json={
                "destination_id": str(destination.id),
                "event": NotificationEvent.RUN_STARTED.value,
                "enabled": True,
            },
        )
        assert response.status_code == 201, response.text
        subscription_id = response.json()["id"]

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 1
        _assert_contract(rows[0], create_policy, resource_id=subscription_id, org_id=default_org.id)
        assert rows[0].resource_name == NotificationEvent.RUN_STARTED.value
        assert rows[0].details_json["after"]["event"] == NotificationEvent.RUN_STARTED.value
        assert rows[0].details_json["after"]["destination_id"] == str(destination.id)
        assert rows[0].details_json["destination_name"] == "ops-channel"

        update_policy = _policy(
            "PATCH", "/flows/{flow_id}/notifications/subscriptions/{subscription_id}"
        )
        response = await api_client.patch(f"{base}/{subscription_id}", json={"enabled": False})
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 2
        _assert_contract(rows[1], update_policy, resource_id=subscription_id, org_id=default_org.id)
        assert rows[1].details_json["changes"] == {"enabled": {"from": True, "to": False}}

        delete_policy = _policy(
            "DELETE", "/flows/{flow_id}/notifications/subscriptions/{subscription_id}"
        )
        response = await api_client.delete(f"{base}/{subscription_id}")
        assert response.status_code == 200, response.text

        rows = await _rows(db_session, resource_type)
        assert len(rows) == 3
        _assert_contract(rows[2], delete_policy, resource_id=subscription_id, org_id=default_org.id)
        assert rows[2].details_json["before"]["event"] == NotificationEvent.RUN_STARTED.value
        remaining = await db_session.execute(
            select(FlowNotificationSubscription).where(
                FlowNotificationSubscription.id == UUID(subscription_id)
            )
        )
        assert remaining.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_rejected_create_leaves_no_entry(
        self, api_client, db_session, sample_flow, destination
    ):
        destination.enabled = False
        await db_session.commit()
        response = await api_client.post(
            f"/flows/{sample_flow.id}/notifications/subscriptions",
            json={"destination_id": str(destination.id), "event": "run.started"},
        )
        assert response.status_code == 400, response.text
        assert await _rows(db_session, "flow_notification_subscription") == []


class TestGitSyncAuditIsSafeInFinally:
    """The helper runs from a ``finally``; raising there would replace the real failure."""

    @pytest.mark.asyncio
    async def test_an_unknown_operation_is_dropped_rather_than_raised(
        self, db_session, sample_flow, caplog
    ):
        import logging
        from uuid import uuid4

        from apps.api.models import GitSyncHistory
        from apps.api.services.sync.flow_git.audit import record_git_sync_audit

        history = GitSyncHistory(
            id=uuid4(),
            flow_id=sample_flow.id,
            git_repo_id=uuid4(),
            operation="teleport",  # not pull, not push
            status="succeeded",
        )
        with caplog.at_level(logging.WARNING):
            await record_git_sync_audit(
                db_session,
                flow=sample_flow,
                history=history,
                requested_by="dev-user",
                trigger_source="manual",
            )
        assert await _rows(db_session, "flow") == []
        assert any("unknown operation" in r.message for r in caplog.records)
