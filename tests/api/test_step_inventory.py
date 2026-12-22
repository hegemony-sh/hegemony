# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory syncs that steps start through the internal API (``inventory.sync``).

The internal route runs in the real app (internal token, shared test session).
The sync itself is a fake that records what it was asked for: the provider
machinery has its own tests, and here what matters is who may start a sync,
of which provider, and what is recorded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    AuditLog,
    InventoryProviderConfig,
    InventorySyncHistory,
    Organization,
    Run,
    StepRun,
)
from apps.api.services import step_inventory as service
from apps.api.services.inventory.sync import (
    SyncConflictError,
    SyncCounts,
    SyncResult,
    SyncStatus,
)
from packages.core.enums import RunStatus, StepStatus
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"
HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
SYNCER = "inventory.sync"
PROVIDER_ID = "netbox:primary"


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


@pytest.fixture(autouse=True)
def _syncers(monkeypatch):
    """Only ``inventory.sync`` declares syncs_inventory (its wheel is opt-in here)."""
    monkeypatch.setattr(service, "syncs_inventory", lambda handler: handler == SYNCER)


class FakeSync:
    """Stands in for ``run_provider_sync`` and records each call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.busy = False
        self.status: SyncStatus = "ok"

    async def __call__(self, db, *, provider_id: str, trigger_source: str, deadline=None):
        self.calls.append({"provider_id": provider_id, "trigger_source": trigger_source})
        if self.busy:
            raise SyncConflictError(provider_id)
        if self.status == "error":
            # The real sync undoes its changes, which expires every row the
            # caller loaded before.
            await db.rollback()
        now = datetime.now(UTC)
        row = await db.get(InventoryProviderConfig, provider_id)
        row.last_sync_at = now
        row.last_sync_status = self.status
        await db.flush()
        return SyncResult(
            history_id=str(uuid4()),
            provider_id=provider_id,
            status=self.status,
            counts=SyncCounts(
                items_added=2,
                items_updated=1,
                items_unchanged=40,
                devices_maintenance_changed=1,
                devices_maintenance_by_state={"maintenance": 1},
            ),
            started_at=now - timedelta(seconds=3),
            finished_at=now,
            duration_ms=3000,
            error_message="provider timed out" if self.status == "error" else None,
        )


@pytest.fixture
def fake_sync(monkeypatch) -> FakeSync:
    fake = FakeSync()
    monkeypatch.setattr(service, "run_provider_sync", fake)
    return fake


async def _provider(
    db: AsyncSession,
    org_id: UUID,
    *,
    provider_id: str = PROVIDER_ID,
    name: str = "primary",
    enabled: bool = True,
    step_sync_enabled: bool = True,
    last_sync_at: datetime | None = None,
    last_sync_status: str | None = None,
) -> InventoryProviderConfig:
    row = InventoryProviderConfig(
        id=provider_id,
        provider_type=provider_id.split(":", 1)[0],
        name=name,
        enabled=enabled,
        config={},
        config_version=1,
        step_sync_enabled=step_sync_enabled,
        last_sync_at=last_sync_at,
        last_sync_status=last_sync_status,
        org_id=org_id,
    )
    db.add(row)
    await db.commit()
    return row


async def _step(
    db: AsyncSession,
    org_id: UUID,
    *,
    handler: str = SYNCER,
    run_status: RunStatus = RunStatus.RUNNING,
    step_status: StepStatus = StepStatus.RUNNING,
) -> tuple[Run, StepRun]:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="provision",
        flow_version=1,
        flow_name="provision/new-device",
        workflow_id=f"run-{run_id}",
        status=run_status,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id="refresh",
        name="Refresh inventory",
        handler=handler,
        sequence=1,
        status=step_status,
    )
    db.add_all([run, step_run])
    await db.commit()
    return run, step_run


async def _sync(client, run: Run, step_run: StepRun, **body: Any):
    return await client.post(
        f"/internal/runs/{run.id}/inventory/sync",
        json={"step_run_id": str(step_run.id), **body},
        headers=HEADERS,
    )


async def _audits(db: AsyncSession) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == "entity.synced"))
    return list(rows.scalars())


@pytest.mark.asyncio
async def test_a_step_syncs_a_provider_an_admin_opened_to_flows_and_it_is_audited(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["provider_id"] == PROVIDER_ID
    assert body["provider_name"] == "primary"
    assert body["counts"]["items_added"] == 2
    assert body["history_id"] and body["last_sync_at"]
    assert fake_sync.calls == [{"provider_id": PROVIDER_ID, "trigger_source": "flow"}]
    [audit] = await _audits(db_session)
    assert audit.actor_sub == f"run:{run.id}"
    assert audit.actor_username == f"run:{run.id}/refresh"
    assert audit.resource_id == PROVIDER_ID
    assert audit.org_id == default_org.id
    # The same snapshot as a manual sync, maintenance changes included.
    after = audit.details_json["after"]
    assert after["trigger_source"] == "flow"
    assert after["items_added"] == 2
    assert after["devices_maintenance_changed"] == 1
    assert after["devices_maintenance_by_state"] == {"maintenance": 1}


@pytest.mark.asyncio
async def test_a_provider_is_found_by_its_name_too(api_client, db_session, default_org, fake_sync):
    await _provider(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider="primary")

    assert response.status_code == 200, response.text
    assert fake_sync.calls[0]["provider_id"] == PROVIDER_ID


@pytest.mark.asyncio
async def test_a_name_two_provider_types_share_must_be_given_as_an_id(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id)
    await _provider(db_session, default_org.id, provider_id="git:primary")
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider="primary")

    assert response.status_code == 422
    assert "git:primary" in response.json()["detail"]
    assert fake_sync.calls == []


@pytest.mark.asyncio
async def test_a_provider_flows_may_not_sync_is_refused(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id, step_sync_enabled=False)
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)

    assert response.status_code == 403
    assert "Flows may sync this provider" in response.json()["detail"]
    assert fake_sync.calls == []
    assert await _audits(db_session) == []


@pytest.mark.asyncio
async def test_a_disabled_provider_is_refused(api_client, db_session, default_org, fake_sync):
    await _provider(db_session, default_org.id, enabled=False)
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)

    assert response.status_code == 409
    assert fake_sync.calls == []


@pytest.mark.asyncio
async def test_another_organizations_provider_is_not_found(
    api_client, db_session, default_org, fake_sync
):
    other = Organization(id=uuid4(), name="Other", slug="other")
    db_session.add(other)
    await db_session.commit()
    await _provider(db_session, other.id, provider_id=f"netbox:primary:{other.id}")
    run, step_run = await _step(db_session, default_org.id)

    for provider in (f"netbox:primary:{other.id}", "primary"):
        response = await _sync(api_client, run, step_run, provider=provider)
        assert response.status_code == 404, provider
    assert fake_sync.calls == []


@pytest.mark.asyncio
async def test_a_recent_successful_sync_is_fresh_enough_and_none_runs(
    api_client, db_session, default_org, fake_sync
):
    synced_at = datetime.now(UTC) - timedelta(seconds=30)
    await _provider(db_session, default_org.id, last_sync_at=synced_at, last_sync_status="ok")
    run, step_run = await _step(db_session, default_org.id)

    fresh = await _sync(api_client, run, step_run, provider=PROVIDER_ID, max_age_seconds=60)
    stale = await _sync(api_client, run, step_run, provider=PROVIDER_ID, max_age_seconds=10)

    assert fresh.status_code == 200 and fresh.json()["status"] == "fresh"
    assert fresh.json()["history_id"] is None and fresh.json()["counts"] is None
    assert stale.status_code == 200 and stale.json()["status"] == "ok"
    assert len(fake_sync.calls) == 1


@pytest.mark.asyncio
async def test_a_failed_last_sync_is_never_fresh(api_client, db_session, default_org, fake_sync):
    synced_at = datetime.now(UTC) - timedelta(seconds=5)
    await _provider(db_session, default_org.id, last_sync_at=synced_at, last_sync_status="error")
    run, step_run = await _step(db_session, default_org.id)

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID, max_age_seconds=600)

    assert response.json()["status"] == "ok"
    assert len(fake_sync.calls) == 1


@pytest.mark.asyncio
async def test_a_provider_already_syncing_answers_busy(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    fake_sync.busy = True

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "busy"
    assert await _audits(db_session) == []


@pytest.mark.asyncio
async def test_a_failed_sync_is_reported_and_audited_as_a_failure(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id)
    run, step_run = await _step(db_session, default_org.id)
    run_id = run.id
    fake_sync.status = "error"

    response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "error"
    assert response.json()["error_message"] == "provider timed out"
    [audit] = await _audits(db_session)
    assert audit.outcome == "failure"
    assert audit.actor_username == f"run:{run_id}/refresh"


@pytest.mark.asyncio
async def test_only_a_running_step_of_a_syncing_handler_may_call(
    api_client, db_session, default_org, fake_sync
):
    await _provider(db_session, default_org.id)
    another_handler = await _step(db_session, default_org.id, handler="shell.execute")
    finished_step = await _step(db_session, default_org.id, step_status=StepStatus.SUCCESS)
    ended_run = await _step(db_session, default_org.id, run_status=RunStatus.FAILED)
    for (run, step_run), expected in (
        (another_handler, 403),
        (finished_step, 409),
        (ended_run, 409),
    ):
        response = await _sync(api_client, run, step_run, provider=PROVIDER_ID)
        assert response.status_code == expected, response.text
    assert fake_sync.calls == []


@pytest.mark.asyncio
async def test_sync_history_accepts_a_sync_a_flow_started(db_session, default_org):
    await _provider(db_session, default_org.id)
    db_session.add(
        InventorySyncHistory(
            id=uuid4(),
            provider_config_id=PROVIDER_ID,
            trigger_source="flow",
            status="ok",
            started_at=datetime.now(UTC),
            org_id=default_org.id,
        )
    )
    await db_session.commit()
