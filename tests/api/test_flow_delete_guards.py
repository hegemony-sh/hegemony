# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow delete guards when schedules or webhooks still reference a flow."""

import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth.principal import Principal
from apps.api.models import (
    Base,
    ConfigExchangeLock,
    FlowDefinition,
    GitRepository,
    Schedule as ScheduleModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from apps.api.routers.flows import delete_flow, permanent_delete_flow
from packages.core.enums import ScheduleStatus, ScheduleType, WebhookAuthMode


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def mock_principal() -> Principal:
    """Create a mock principal for testing."""
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin", "operator", "viewer"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest_asyncio.fixture
async def sample_flow(db_session: AsyncSession) -> FlowDefinition:
    """Create a sample committed flow for testing."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Delete Guard Flow",
        description="Flow used in delete guard tests",
        definition_json={
            "graph": {"nodes": [], "edges": []},
            "target_roles": [],
            "inputs": {},
        },
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


async def _create_schedule(
    db_session: AsyncSession,
    flow: FlowDefinition,
    *,
    name: str,
    deleted: bool = False,
) -> ScheduleModel:
    schedule = ScheduleModel(
        id=uuid4(),
        name=name,
        flow_id=flow.id,
        flow_name=flow.name,
        flow_definition_version=flow.committed_version,
        schedule_type=ScheduleType.ONE_TIME,
        status=ScheduleStatus.ACTIVE,
        run_at=datetime.now(UTC) + timedelta(hours=1),
        next_run_at=datetime.now(UTC) + timedelta(hours=1),
        related_targets_json={},
        params_json={},
        created_at=datetime.now(UTC),
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    db_session.add(schedule)
    await db_session.commit()
    await db_session.refresh(schedule)
    return schedule


async def _create_webhook(
    db_session: AsyncSession,
    flow: FlowDefinition,
    *,
    name: str,
    deleted: bool = False,
) -> WebhookEndpointModel:
    webhook = WebhookEndpointModel(
        id=uuid4(),
        name=name,
        description="Delete guard webhook",
        enabled=True,
        path_token=f"hook-{uuid4().hex}",
        auth_mode=WebhookAuthMode.HMAC_SHA256,
        replay_window_seconds=300,
        rate_limit_per_minute=60,
        flow_id=flow.id,
        created_at=datetime.now(UTC),
        created_by="fixture",
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    db_session.add(webhook)
    await db_session.commit()
    await db_session.refresh(webhook)
    return webhook


class TestDeleteFlowGuards:
    """Tests for soft and permanent flow delete guards."""

    @pytest.mark.asyncio
    async def test_delete_flow_succeeds_without_references(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ) -> None:
        result = await delete_flow(flow_id=sample_flow.id, principal=mock_principal, db=db_session)

        assert result is None
        await db_session.refresh(sample_flow)
        assert sample_flow.deleted_at is not None

    @pytest.mark.asyncio
    async def test_delete_flow_returns_conflict_with_schedule_and_webhook_references(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ) -> None:
        schedule = await _create_schedule(db_session, sample_flow, name="Nightly Backup")
        webhook = await _create_webhook(db_session, sample_flow, name="Deploy Trigger")

        with pytest.raises(HTTPException) as exc:
            await delete_flow(flow_id=sample_flow.id, principal=mock_principal, db=db_session)

        assert exc.value.status_code == 409

        payload = json.loads(json.dumps(exc.value.detail))
        assert payload["code"] == "flow_delete_blocked_by_references"
        assert payload["flow_id"] == str(sample_flow.id)
        assert payload["flow_name"] == sample_flow.name
        assert payload["detail"].startswith(f'Flow "{sample_flow.name}" cannot be deleted')
        assert payload["schedules"] == [
            {
                "kind": "schedule",
                "id": str(schedule.id),
                "name": schedule.name,
                "route": f"/schedules/{schedule.id}",
            }
        ]
        assert payload["webhooks"] == [
            {
                "kind": "webhook",
                "id": str(webhook.id),
                "name": webhook.name,
                "route": f"/webhooks/{webhook.id}",
            }
        ]

        await db_session.refresh(sample_flow)
        assert sample_flow.deleted_at is None

    @pytest.mark.asyncio
    async def test_delete_flow_ignores_soft_deleted_references(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ) -> None:
        await _create_schedule(db_session, sample_flow, name="Deleted Schedule", deleted=True)
        await _create_webhook(db_session, sample_flow, name="Deleted Webhook", deleted=True)

        result = await delete_flow(flow_id=sample_flow.id, principal=mock_principal, db=db_session)

        assert result is None
        await db_session.refresh(sample_flow)
        assert sample_flow.deleted_at is not None

    @pytest.mark.asyncio
    async def test_permanent_delete_flow_returns_conflict_when_referenced(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ) -> None:
        await _create_schedule(db_session, sample_flow, name="Maintenance Window")
        await _create_webhook(db_session, sample_flow, name="Ops Hook")
        sample_flow.deleted_at = datetime.now(UTC)
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await permanent_delete_flow(
                flow_id=sample_flow.id,
                principal=mock_principal,
                db=db_session,
            )

        assert exc.value.status_code == 409

        payload = json.loads(json.dumps(exc.value.detail))
        assert payload["code"] == "flow_delete_blocked_by_references"
        assert len(payload["schedules"]) == 1
        assert len(payload["webhooks"]) == 1

        still_exists = await db_session.get(FlowDefinition, sample_flow.id)
        assert still_exists is not None

    @pytest.mark.asyncio
    async def test_permanent_delete_flow_removes_layout_owner(
        self,
        db_session: AsyncSession,
        sample_flow: FlowDefinition,
        mock_principal: Principal,
    ) -> None:
        repo = GitRepository(
            id=uuid4(),
            name="layout-repo",
            url="https://example.com/layout.git",
            branch="main",
        )
        sample_flow.deleted_at = datetime.now(UTC)
        lock = ConfigExchangeLock(
            id=uuid4(),
            git_repo_id=repo.id,
            branch="main",
            base_path="flows/delete-guard-flow",
            owner_kind="FLOW",
            owner_id=sample_flow.id,
        )
        db_session.add_all([repo, lock])
        await db_session.commit()

        await permanent_delete_flow(
            flow_id=sample_flow.id,
            principal=mock_principal,
            db=db_session,
        )

        assert await db_session.get(FlowDefinition, sample_flow.id) is None
        lock_rows = (
            (
                await db_session.execute(
                    select(ConfigExchangeLock).where(ConfigExchangeLock.owner_id == sample_flow.id)
                )
            )
            .scalars()
            .all()
        )
        assert lock_rows == []
