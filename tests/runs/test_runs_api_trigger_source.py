# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for run trigger source metadata in run list responses."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    FlowDefinition,
    Run as RunModel,
    Schedule as ScheduleModel,
    Secret as SecretModel,
    StepRun as StepRunModel,
    WebhookDelivery,
    WebhookEndpoint,
)
from apps.api.routers.runs import get_run, list_runs
from packages.core import ScheduleStatus, ScheduleType
from packages.core.enums import RunStatus, StepStatus, WebhookAuthMode
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.mark.asyncio
async def test_list_runs_includes_webhook_trigger_source(db_session: AsyncSession) -> None:
    secret = SecretModel(
        id=uuid4(),
        name="Run Trigger Secret",
        folder="tests/run-trigger-secret",
    )
    run = RunModel(
        id=uuid4(),
        name="Webhook Triggered Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow A",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="webhook",
    )
    endpoint = WebhookEndpoint(
        id=uuid4(),
        name="Deploy Webhook",
        enabled=True,
        path_token="token-123",
        secret_id=secret.id,
        auth_mode=WebhookAuthMode.BEARER,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
    )
    delivery = WebhookDelivery(
        id=uuid4(),
        webhook_endpoint_id=endpoint.id,
        idempotency_key="idemp-1",
        signature_valid=True,
        source_ip="127.0.0.1",
        request_body_hash="a" * 64,
        response_status=202,
        run_ids=[str(run.id)],
        created_at=datetime.now(UTC),
    )
    db_session.add_all([secret, run, endpoint, delivery])
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, include_deleted=False
    )

    assert runs.total == 1
    assert runs.page == 1
    assert runs.per_page == 50
    assert len(runs.items) == 1
    assert runs.items[0].webhook_endpoint_id == endpoint.id
    assert runs.items[0].webhook_endpoint_name == endpoint.name


@pytest.mark.asyncio
async def test_list_runs_without_webhook_trigger_source_has_nulls(db_session: AsyncSession) -> None:
    run = RunModel(
        id=uuid4(),
        name="Manual Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow B",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, include_deleted=False
    )

    assert runs.total == 1
    assert len(runs.items) == 1
    assert runs.items[0].webhook_endpoint_id is None
    assert runs.items[0].webhook_endpoint_name is None


@pytest.mark.asyncio
async def test_list_runs_includes_schedule_trigger_source(db_session: AsyncSession) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="Flow With Schedule",
        description="Flow for schedule trigger provenance",
        definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}, "target_roles": []},
        committed_version=1,
    )
    schedule = ScheduleModel(
        id=uuid4(),
        name="Nightly Backup",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        interval_seconds=3600,
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add_all([flow, schedule])
    await db_session.commit()

    run = RunModel(
        id=uuid4(),
        name="Schedule Triggered Run",
        flow_id=flow.id,
        flow_version=1,
        flow_name=flow.name,
        flow_definition_version=1,
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        schedule_id=schedule.id,
        schedule_name=schedule.name,
        created_at=datetime.now(UTC),
        created_by="32be1a3c-7f46-49b8-b684-2acb570a8f3c",
    )
    db_session.add(run)
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, include_deleted=False
    )

    assert runs.total == 1
    assert len(runs.items) == 1
    assert runs.items[0].schedule_id == schedule.id
    assert runs.items[0].schedule_name == schedule.name
    assert runs.items[0].created_by == "32be1a3c-7f46-49b8-b684-2acb570a8f3c"


@pytest.mark.asyncio
async def test_get_run_includes_webhook_trigger_source(db_session: AsyncSession) -> None:
    secret = SecretModel(
        id=uuid4(),
        name="Run Detail Secret",
        folder="tests/run-detail-secret",
    )
    run = RunModel(
        id=uuid4(),
        name="Webhook Triggered Detail Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Detail",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="webhook",
    )
    endpoint = WebhookEndpoint(
        id=uuid4(),
        name="Deploy Webhook Detail",
        enabled=True,
        path_token="token-456",
        secret_id=secret.id,
        auth_mode=WebhookAuthMode.BEARER,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
    )
    delivery = WebhookDelivery(
        id=uuid4(),
        webhook_endpoint_id=endpoint.id,
        idempotency_key="idemp-2",
        signature_valid=True,
        source_ip="127.0.0.1",
        request_body_hash="b" * 64,
        response_status=202,
        run_ids=[str(run.id)],
        created_at=datetime.now(UTC),
    )
    db_session.add_all([secret, run, endpoint, delivery])
    await db_session.commit()

    run_detail = await get_run(org=DEFAULT_ORG_CTX, run_id=run.id, db=db_session)

    assert run_detail.run.webhook_endpoint_id == endpoint.id
    assert run_detail.run.webhook_endpoint_name == endpoint.name


@pytest.mark.asyncio
async def test_get_run_without_webhook_trigger_source_has_nulls(db_session: AsyncSession) -> None:
    run = RunModel(
        id=uuid4(),
        name="Manual Detail Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow C",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add(run)
    await db_session.commit()

    run_detail = await get_run(org=DEFAULT_ORG_CTX, run_id=run.id, db=db_session)

    assert run_detail.run.webhook_endpoint_id is None
    assert run_detail.run.webhook_endpoint_name is None


@pytest.mark.asyncio
async def test_get_run_includes_schedule_trigger_source(db_session: AsyncSession) -> None:
    flow = FlowDefinition(
        id=uuid4(),
        name="Flow With Schedule Detail",
        description="Flow for schedule detail provenance",
        definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}, "target_roles": []},
        committed_version=1,
    )
    schedule = ScheduleModel(
        id=uuid4(),
        name="Weekly Window",
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=1,
        schedule_type=ScheduleType.RECURRING,
        status=ScheduleStatus.ACTIVE,
        interval_seconds=3600,
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add_all([flow, schedule])
    await db_session.commit()

    run = RunModel(
        id=uuid4(),
        name="Schedule Triggered Detail Run",
        flow_id=flow.id,
        flow_version=1,
        flow_name=flow.name,
        flow_definition_version=1,
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        schedule_id=schedule.id,
        schedule_name=schedule.name,
        created_at=datetime.now(UTC),
        created_by="32be1a3c-7f46-49b8-b684-2acb570a8f3c",
    )
    db_session.add(run)
    await db_session.commit()

    run_detail = await get_run(org=DEFAULT_ORG_CTX, run_id=run.id, db=db_session)

    assert run_detail.run.schedule_id == schedule.id
    assert run_detail.run.schedule_name == schedule.name
    assert run_detail.run.created_by == "32be1a3c-7f46-49b8-b684-2acb570a8f3c"


@pytest.mark.asyncio
async def test_run_responses_include_parent_flow_trigger_source(
    db_session: AsyncSession,
) -> None:
    parent_flow = FlowDefinition(
        id=uuid4(),
        name="Parent Maintenance Flow",
        description="Parent flow for nested trigger provenance",
        definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}, "target_roles": []},
        committed_version=2,
    )
    child_flow = FlowDefinition(
        id=uuid4(),
        name="Child Maintenance Flow",
        description="Child flow for nested trigger provenance",
        definition_json={"graph": {"nodes": [], "edges": []}, "inputs": {}, "target_roles": []},
        committed_version=1,
    )
    parent_run = RunModel(
        id=uuid4(),
        name="Parent Run",
        flow_id=parent_flow.id,
        flow_version=1,
        flow_name=parent_flow.name,
        flow_definition_version=2,
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    parent_step_run = StepRunModel(
        id=uuid4(),
        run_id=parent_run.id,
        step_id="run-child-flow",
        name="Run child maintenance",
        tags_json={"phase": "IMPLEMENTATION", "kind": "ACTION"},
        handler="flow.run",
        sequence=1,
        status=StepStatus.SUCCESS,
        started_at=datetime.now(UTC),
        attempt=1,
        max_attempts=1,
    )
    child_run = RunModel(
        id=uuid4(),
        name="Child Run",
        flow_id=child_flow.id,
        flow_version=1,
        flow_name=child_flow.name,
        flow_definition_version=1,
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        parent_run_id=parent_run.id,
        parent_step_run_id=parent_step_run.id,
        created_at=datetime.now(UTC),
        created_by="flow",
    )
    db_session.add_all([parent_flow, child_flow, parent_run, parent_step_run])
    await db_session.flush()
    db_session.add(child_run)
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, include_deleted=False
    )
    child_item = next(item for item in runs.items if item.id == child_run.id)
    run_detail = await get_run(org=DEFAULT_ORG_CTX, run_id=child_run.id, db=db_session)
    parent_run_detail = await get_run(org=DEFAULT_ORG_CTX, run_id=parent_run.id, db=db_session)

    assert child_item.parent_run_id == parent_run.id
    assert child_item.parent_run_name == parent_run.name
    assert child_item.parent_run_status == parent_run.status
    assert child_item.parent_flow_id == parent_flow.id
    assert child_item.parent_flow_name == parent_flow.name
    assert child_item.parent_flow_definition_version == 2
    assert run_detail.run.parent_run_id == parent_run.id
    assert run_detail.run.parent_run_name == parent_run.name
    assert run_detail.run.parent_run_status == parent_run.status
    assert run_detail.run.parent_flow_id == parent_flow.id
    assert run_detail.run.parent_flow_name == parent_flow.name
    assert run_detail.run.parent_flow_definition_version == 2
    assert len(parent_run_detail.child_runs) == 1
    assert parent_run_detail.child_runs[0].id == child_run.id
    assert parent_run_detail.child_runs[0].status == child_run.status
    assert parent_run_detail.child_runs[0].flow_id == child_flow.id
    assert parent_run_detail.child_runs[0].flow_name == child_flow.name
    assert parent_run_detail.child_runs[0].parent_step_run_id == parent_step_run.id
    assert parent_run_detail.child_runs[0].parent_step_id == parent_step_run.step_id
    assert parent_run_detail.child_runs[0].parent_step_name == parent_step_run.name


@pytest.mark.asyncio
async def test_list_runs_first_page_is_limited_by_per_page(db_session: AsyncSession) -> None:
    runs_to_create = [
        RunModel(
            id=uuid4(),
            name=f"Bulk Run {idx}",
            flow_id=None,
            flow_version=1,
            flow_name="Flow Bulk",
            workflow_id=str(uuid4()),
            status=RunStatus.SUCCESS,
            related_targets_json={},
            display_targets_json={},
            resolved_inputs_json={},
            step_targets_resolved_json={},
            params_json={},
            created_at=datetime.now(UTC),
            created_by="tester",
        )
        for idx in range(55)
    ]
    db_session.add_all(runs_to_create)
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, include_deleted=False
    )

    assert runs.total == 55
    assert runs.per_page == 50
    assert runs.total_pages == 2
    assert len(runs.items) == 50


@pytest.mark.asyncio
async def test_list_runs_page_two_returns_remaining_items(db_session: AsyncSession) -> None:
    runs_to_create = [
        RunModel(
            id=uuid4(),
            name=f"Paged Run {idx}",
            flow_id=None,
            flow_version=1,
            flow_name="Flow Paged",
            workflow_id=str(uuid4()),
            status=RunStatus.SUCCESS,
            related_targets_json={},
            display_targets_json={},
            resolved_inputs_json={},
            step_targets_resolved_json={},
            params_json={},
            created_at=datetime.now(UTC),
            created_by="tester",
        )
        for idx in range(55)
    ]
    db_session.add_all(runs_to_create)
    await db_session.commit()

    runs = await list_runs(org=DEFAULT_ORG_CTX, db=db_session, page=2, per_page=50)

    assert runs.total == 55
    assert runs.page == 2
    assert runs.per_page == 50
    assert runs.total_pages == 2
    assert len(runs.items) == 5


@pytest.mark.asyncio
async def test_list_runs_filters_by_name(db_session: AsyncSession) -> None:
    target = RunModel(
        id=uuid4(),
        name="Targeted Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Filter",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    other = RunModel(
        id=uuid4(),
        name="Other Run",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Filter",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add_all([target, other])
    await db_session.commit()

    runs = await list_runs(org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, name="targeted")

    assert runs.total == 1
    assert len(runs.items) == 1
    assert runs.items[0].id == target.id


@pytest.mark.asyncio
async def test_list_runs_sorts_by_name_ascending(db_session: AsyncSession) -> None:
    first = RunModel(
        id=uuid4(),
        name="Alpha",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Sort",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    second = RunModel(
        id=uuid4(),
        name="Zulu",
        flow_id=None,
        flow_version=1,
        flow_name="Flow Sort",
        workflow_id=str(uuid4()),
        status=RunStatus.SUCCESS,
        related_targets_json={},
        display_targets_json={},
        resolved_inputs_json={},
        step_targets_resolved_json={},
        params_json={},
        created_at=datetime.now(UTC),
        created_by="tester",
    )
    db_session.add_all([second, first])
    await db_session.commit()

    runs = await list_runs(
        org=DEFAULT_ORG_CTX, db=db_session, page=1, per_page=50, sort_by="name", sort_dir="asc"
    )

    assert runs.total == 2
    assert [item.name for item in runs.items] == ["Alpha", "Zulu"]


@pytest.mark.asyncio
async def test_run_creation_snapshots_flow_triggers(db_session: AsyncSession) -> None:
    """A run records the triggers that could start its flow at creation time.

    Trigger configuration is live and unversioned, so without the snapshot a
    finished run would render whatever is configured when it is opened.
    """
    from apps.api.services.runs import _capture_triggers_snapshot

    flow = FlowDefinition(
        id=uuid4(),
        name="Snapshot Flow",
        version=1,
        committed_version=2,
        definition_json={"schema_version": 2, "graph": {"nodes": [], "edges": []}},
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    db_session.add_all(
        [
            ScheduleModel(
                id=uuid4(),
                name="Nightly",
                flow_id=flow.id,
                flow_name=flow.name,
                flow_definition_version=2,
                schedule_type=ScheduleType.RECURRING,
                status=ScheduleStatus.ACTIVE,
                cron_expression="0 2 * * *",
                created_at=datetime.now(UTC),
            ),
            ScheduleModel(
                id=uuid4(),
                name="Deleted one",
                flow_id=flow.id,
                flow_name=flow.name,
                schedule_type=ScheduleType.RECURRING,
                status=ScheduleStatus.ACTIVE,
                interval_seconds=600,
                created_at=datetime.now(UTC),
                deleted_at=datetime.now(UTC),
            ),
            WebhookEndpoint(
                id=uuid4(),
                name="Deploy hook",
                enabled=False,
                path_token=f"token-{uuid4().hex[:8]}",
                auth_mode=WebhookAuthMode.HMAC_SHA256,
                replay_window_seconds=300,
                rate_limit_per_minute=60,
                flow_id=flow.id,
                created_at=datetime.now(UTC),
            ),
        ]
    )
    await db_session.flush()

    snapshot = await _capture_triggers_snapshot(db_session, flow)

    # The committed version travels with the entries: an unpinned trigger
    # follows "latest committed", and that answer moves after the run.
    assert snapshot["committed_version"] == 2
    assert snapshot["captured_at"]

    triggers = snapshot["triggers"]
    assert [t["name"] for t in triggers] == ["Nightly", "Deploy hook"]

    schedule_entry = triggers[0]
    assert schedule_entry["kind"] == "schedule"
    assert schedule_entry["active"] is True
    assert schedule_entry["version_pin"] == 2
    assert schedule_entry["summary"] == "Cron (UTC): 0 2 * * *"

    webhook_entry = triggers[1]
    assert webhook_entry["kind"] == "webhook"
    assert webhook_entry["active"] is False
    assert webhook_entry["version_pin"] is None
    assert webhook_entry["summary"] == "Webhook · HMAC"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_mode", "summary"),
    [
        (WebhookAuthMode.HMAC_SHA256, "Webhook · HMAC"),
        (WebhookAuthMode.HMAC_SHA512, "Webhook · HMAC-SHA512"),
        (WebhookAuthMode.BEARER, "Webhook · Bearer"),
    ],
)
async def test_a_webhook_trigger_is_summarised_by_its_auth_mode(
    db_session: AsyncSession, auth_mode: WebhookAuthMode, summary: str
) -> None:
    from apps.api.services.runs import _capture_triggers_snapshot

    flow = FlowDefinition(
        id=uuid4(),
        name=f"Webhook Flow {auth_mode.value}",
        version=1,
        committed_version=1,
        definition_json={"schema_version": 2, "graph": {"nodes": [], "edges": []}},
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()
    db_session.add(
        WebhookEndpoint(
            id=uuid4(),
            name="Hook",
            enabled=True,
            path_token=f"token-{uuid4().hex[:8]}",
            auth_mode=auth_mode,
            replay_window_seconds=0,
            rate_limit_per_minute=60,
            flow_id=flow.id,
            created_at=datetime.now(UTC),
        )
    )
    await db_session.flush()

    snapshot = await _capture_triggers_snapshot(db_session, flow)

    assert [t["summary"] for t in snapshot["triggers"]] == [summary]
