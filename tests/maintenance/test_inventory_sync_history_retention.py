# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The inventory sync history retention job: window, protected tail, running rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryProviderConfig, InventorySyncHistory
from apps.api.services.maintenance.jobs.inventory_sync_history_retention import run
from packages.core.settings import get_settings

pytest_plugins = ["tests.conftest_db"]

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=UTC)


def _config(provider_id: str) -> InventoryProviderConfig:
    return InventoryProviderConfig(
        id=provider_id,
        provider_type="git",
        name=provider_id.split(":", 1)[1],
        enabled=True,
        config={"url": "https://git.example", "token_ref": "vault://token"},
        config_version=1,
        sync_interval_seconds=300,
    )


def _row(provider_id: str, age: timedelta, status: str = "ok") -> InventorySyncHistory:
    started = NOW - age
    return InventorySyncHistory(
        provider_config_id=provider_id,
        trigger_source="tick",
        status=status,
        started_at=started,
        finished_at=None if status == "running" else started + timedelta(seconds=5),
    )


async def _ages(db: AsyncSession, provider_id: str) -> list[timedelta]:
    rows = (
        (
            await db.execute(
                select(InventorySyncHistory.started_at)
                .where(InventorySyncHistory.provider_config_id == provider_id)
                .order_by(InventorySyncHistory.started_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [NOW - (value.replace(tzinfo=UTC) if value.tzinfo is None else value) for value in rows]


@pytest.fixture
def retention(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "inventory_sync_history_retention_days", 30)
    monkeypatch.setattr(settings, "inventory_sync_history_keep_last", 20)
    monkeypatch.setattr(settings, "maintenance_inventory_sync_history_retention_batch_size", 7)
    monkeypatch.setattr(settings, "maintenance_inventory_sync_history_retention_max_batches", 50)


@pytest.mark.asyncio
@pytest.mark.usefixtures("retention")
async def test_rows_past_the_window_go_except_a_running_one(db_session: AsyncSession) -> None:
    """100 runs spread over 60 days: those inside 30 days stay, plus the running row."""
    db_session.add(_config("git:busy"))
    # One run every 14.4 hours, oldest first; the newest is 0 days old.
    rows = [_row("git:busy", timedelta(hours=14.4 * index)) for index in range(100)]
    running = _row("git:busy", timedelta(days=45), status="running")
    db_session.add_all([*rows, running])
    await db_session.commit()

    result = await run(db_session, NOW)
    await db_session.commit()

    ages = await _ages(db_session, "git:busy")
    expired = [row for row in rows if NOW - row.started_at > timedelta(days=30)]
    assert result.affected == len(expired)
    assert result.scanned == len(expired)
    assert result.notes["batches"] == -(-len(expired) // 7)
    assert len(ages) == 100 - len(expired) + 1
    # Everything left is inside the window, except the running row.
    assert sum(1 for age in ages if age > timedelta(days=30)) == 1
    assert timedelta(days=45) in ages


@pytest.mark.asyncio
@pytest.mark.usefixtures("retention")
async def test_each_provider_keeps_its_newest_runs_however_old(db_session: AsyncSession) -> None:
    """A provider that has not synced in months keeps the record of its last runs."""
    db_session.add(_config("git:idle"))
    db_session.add(_config("git:busy"))
    idle_rows = [_row("git:idle", timedelta(days=100 + index)) for index in range(25)]
    busy_rows = [_row("git:busy", timedelta(days=31 + index)) for index in range(5)]
    db_session.add_all([*idle_rows, *busy_rows])
    await db_session.commit()

    result = await run(db_session, NOW)
    await db_session.commit()

    # idle: 25 expired rows, the newest 20 protected -> 5 deleted, the oldest 5.
    # busy: 5 expired rows, all within its newest 20 -> none deleted.
    assert result.affected == 5
    idle_ages = await _ages(db_session, "git:idle")
    assert len(idle_ages) == 20
    assert max(idle_ages) == timedelta(days=119)
    assert len(await _ages(db_session, "git:busy")) == 5


@pytest.mark.asyncio
async def test_retention_zero_keeps_everything(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "inventory_sync_history_retention_days", 0)
    db_session.add(_config("git:old"))
    db_session.add(_row("git:old", timedelta(days=400)))
    await db_session.commit()

    result = await run(db_session, NOW)

    assert result.affected == 0
    assert result.notes["skipped"] == "retention disabled"
    assert len(await _ages(db_session, "git:old")) == 1
