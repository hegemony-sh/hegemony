# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The inventory provider sync tick releases expired leases and syncs them in the same pass."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryProviderConfig, InventorySyncHistory
from apps.api.services.maintenance.jobs.inventory_provider_sync import run
from hegemony_inventory_sdk import Capability, DeviceDescriptor, ResourceType

pytest_plugins = ["tests.conftest_db"]

INTERRUPTED = "unavailable: sync interrupted before completion"


class _OneDeviceProvider:
    capabilities = frozenset({Capability.READ, Capability.QUERY})
    supported_resources = frozenset({ResourceType.DEVICE, ResourceType.SITE})

    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id

    async def list_sites(self, *, limit: int | None = None, context: object) -> list:
        return []

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: object
    ) -> list[DeviceDescriptor]:
        return [
            DeviceDescriptor(
                provider_id=self.provider_id, external_id="d1", name="d1", mgmt_host="192.0.2.1"
            )
        ]


def _config(
    provider_id: str,
    *,
    lease_expires_at: datetime | None,
    next_sync_at: datetime | None = None,
) -> InventoryProviderConfig:
    return InventoryProviderConfig(
        id=provider_id,
        provider_type="git",
        name=provider_id.split(":", 1)[1],
        enabled=True,
        config={"url": "https://git.example", "token_ref": "vault://token"},
        config_version=1,
        sync_interval_seconds=300,
        last_sync_status="running",
        sync_claim_token="old-run",
        sync_lease_expires_at=lease_expires_at,
        next_sync_at=next_sync_at,
    )


async def _history(db: AsyncSession, provider_id: str) -> list[InventorySyncHistory]:
    return list(
        (
            await db.execute(
                select(InventorySyncHistory)
                .where(InventorySyncHistory.provider_config_id == provider_id)
                .order_by(InventorySyncHistory.started_at.asc())
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_tick_releases_an_expired_lease_and_syncs_the_provider_in_the_same_pass(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    expired = "git:expired"
    live = "git:live"
    db_session.add(_config(expired, lease_expires_at=now - timedelta(seconds=1)))
    db_session.add(
        InventorySyncHistory(
            provider_config_id=expired,
            trigger_source="tick",
            status="running",
            started_at=now - timedelta(minutes=20),
        )
    )
    # Ten minutes of lease left: a live run elsewhere, not a candidate.
    db_session.add(
        _config(
            live,
            lease_expires_at=now + timedelta(minutes=10),
            next_sync_at=now - timedelta(minutes=1),
        )
    )
    db_session.add(
        InventorySyncHistory(
            provider_config_id=live,
            trigger_source="tick",
            status="running",
            started_at=now - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    async def fake_get_provider(_db: object, provider_id: str) -> _OneDeviceProvider:
        return _OneDeviceProvider(provider_id)

    monkeypatch.setattr("apps.api.services.inventory.sync.get_provider", fake_get_provider)

    result = await run(db_session, now)

    assert result.notes["released"] == 1
    assert result.notes["candidates"] == 1
    assert result.notes["success"] == 1
    assert result.notes["skipped"] == 0

    expired_rows = await _history(db_session, expired)
    assert [row.status for row in expired_rows] == ["error", "ok"]
    assert expired_rows[0].error_message == INTERRUPTED
    expired_config = await db_session.get(InventoryProviderConfig, expired)
    assert expired_config is not None
    await db_session.refresh(expired_config)
    assert expired_config.last_sync_status == "ok"
    assert expired_config.sync_claim_token is None

    live_rows = await _history(db_session, live)
    assert [row.status for row in live_rows] == ["running"]
    live_config = await db_session.get(InventoryProviderConfig, live)
    assert live_config is not None
    await db_session.refresh(live_config)
    assert live_config.last_sync_status == "running"
    assert live_config.sync_claim_token == "old-run"
