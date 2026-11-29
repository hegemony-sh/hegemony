# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory sync service regression coverage."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from apps.api.models import InventoryProviderConfig, InventorySyncHistory
from apps.api.services.inventory.errors import InventoryProviderError, ProviderErrorEnvelope
from apps.api.services.inventory.sync import (
    SYNC_LEASE_GRACE,
    SyncConflictError,
    SyncDeadline,
    _next_sync_at,
    _run_provider_sync_scoped,
    release_expired_sync_claims,
    run_provider_sync,
)
from apps.api.tenancy import current_org_id
from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    ProviderErrorCode,
    ResourceType,
    SiteRef,
)

_EXPECTED_ERROR = "schema_validation_failed: invalid provider config"
_EXPECTED_INTERRUPTED_ERROR = "unavailable: sync interrupted before completion"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _provider(
    provider_id: str = "git:demo",
    *,
    interval: int = 300,
    last_sync_status: str | None = None,
    lease_expires_at: datetime | None = None,
    claim_token: str | None = None,
    failure_count: int = 0,
) -> InventoryProviderConfig:
    return InventoryProviderConfig(
        id=provider_id,
        provider_type="git",
        name=provider_id.split(":", 1)[1],
        enabled=True,
        config={"url": "https://git.example", "token_ref": "vault://token"},
        config_version=1,
        sync_interval_seconds=interval,
        last_sync_status=last_sync_status,
        sync_lease_expires_at=lease_expires_at,
        sync_claim_token=claim_token,
        sync_failure_count=failure_count,
    )


class _FakeProvider:
    """Just enough of a provider for ``run_provider_sync``: devices, sites, or a failure."""

    capabilities = frozenset({Capability.READ, Capability.QUERY})
    supported_resources = frozenset({ResourceType.DEVICE, ResourceType.SITE})

    def __init__(
        self,
        *,
        provider_id: str = "git:demo",
        devices: int = 1,
        sleep_seconds: float = 0.0,
        fail_with: BaseException | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.devices = devices
        self.sleep_seconds = sleep_seconds
        self.fail_with = fail_with

    async def list_sites(self, *, limit: int | None = None, context: object) -> list[SiteRef]:
        return []

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: object
    ) -> list[DeviceDescriptor]:
        if self.sleep_seconds:
            await asyncio.sleep(self.sleep_seconds)
        if self.fail_with is not None:
            raise self.fail_with
        return [
            DeviceDescriptor(
                provider_id=self.provider_id,
                external_id=f"dev-{index}",
                name=f"dev-{index}",
                mgmt_host="192.0.2.1",
            )
            for index in range(self.devices)
        ]


def _unavailable(provider_id: str = "git:demo") -> InventoryProviderError:
    return InventoryProviderError(
        ProviderErrorEnvelope(
            provider_id=provider_id,
            provider_type="git",
            operation="auto_sync_devices",
            code=ProviderErrorCode.UNAVAILABLE,
            message="Provider unavailable",
            retryable=True,
            cause_chain=["ConnectError"],
        )
    )


def _install_provider(monkeypatch: pytest.MonkeyPatch, provider: _FakeProvider) -> None:
    async def fake_get_provider(*args: object, **kwargs: object) -> object:
        return provider

    monkeypatch.setattr("apps.api.services.inventory.sync.get_provider", fake_get_provider)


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
async def test_release_expired_sync_claims_marks_running_rows_error(
    db_session: AsyncSession,
) -> None:
    """An expired lease is released: the run is recorded as interrupted and retried at once."""
    now = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    provider_id = "git:demo"
    history = InventorySyncHistory(
        provider_config_id=provider_id,
        trigger_source="tick",
        status="running",
        started_at=now - timedelta(minutes=20),
    )
    db_session.add(
        _provider(
            provider_id,
            last_sync_status="running",
            lease_expires_at=now - timedelta(seconds=1),
            claim_token="dead-run",
        )
    )
    db_session.add(history)
    await db_session.commit()

    released = await release_expired_sync_claims(db_session, now=now)

    assert released == [provider_id]

    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "error"
    assert provider.last_sync_error == _EXPECTED_INTERRUPTED_ERROR
    assert _as_utc(provider.last_sync_at) == now
    # Retried on the next tick, not parked for a whole interval.
    assert _as_utc(provider.next_sync_at) == now
    assert provider.sync_lease_expires_at is None
    assert provider.sync_claim_token is None

    released_history = await db_session.get(InventorySyncHistory, history.id)
    assert released_history is not None
    assert released_history.status == "error"
    assert released_history.error_message == _EXPECTED_INTERRUPTED_ERROR
    assert _as_utc(released_history.finished_at) == now
    assert released_history.duration_ms == 1200000


@pytest.mark.asyncio
async def test_release_expired_sync_claims_leaves_a_live_lease_alone(
    db_session: AsyncSession,
) -> None:
    """A lease still ahead of now belongs to a live run, however old the row looks."""
    now = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    provider_id = "git:recent"
    history = InventorySyncHistory(
        provider_config_id=provider_id,
        trigger_source="tick",
        status="running",
        started_at=now - timedelta(hours=2),
    )
    db_session.add(
        _provider(
            provider_id,
            last_sync_status="running",
            lease_expires_at=now + timedelta(minutes=10),
            claim_token="live-run",
        )
    )
    db_session.add(history)
    await db_session.commit()

    assert await release_expired_sync_claims(db_session, now=now) == []

    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "running"
    assert provider.sync_claim_token == "live-run"
    live_history = await db_session.get(InventorySyncHistory, history.id)
    assert live_history is not None
    assert live_history.status == "running"


@pytest.mark.asyncio
async def test_release_expired_sync_claims_takes_unleased_rows_only_at_startup(
    db_session: AsyncSession,
) -> None:
    """A ``running`` row with no lease predates the lease column.

    The tick leaves it alone (it could be a live run on an older replica); startup
    releases it regardless of age, because no run survives a restart.
    """
    now = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    provider_id = "git:legacy"
    db_session.add(_provider(provider_id, last_sync_status="running"))
    db_session.add(
        InventorySyncHistory(
            provider_config_id=provider_id,
            trigger_source="manual",
            status="running",
            started_at=now - timedelta(seconds=30),
        )
    )
    await db_session.commit()

    assert await release_expired_sync_claims(db_session, now=now) == []
    assert await release_expired_sync_claims(db_session, now=now, include_unleased=True) == [
        provider_id
    ]

    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "error"
    assert [row.status for row in await _history(db_session, provider_id)] == ["error"]


@pytest.mark.asyncio
async def test_run_provider_sync_takes_over_an_expired_lease_and_closes_its_history(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = "git:demo"
    now = datetime.now(UTC)
    db_session.add(
        _provider(
            provider_id,
            last_sync_status="running",
            lease_expires_at=now - timedelta(seconds=1),
            claim_token="dead-run",
        )
    )
    db_session.add(
        InventorySyncHistory(
            provider_config_id=provider_id,
            trigger_source="tick",
            status="running",
            started_at=now - timedelta(minutes=20),
        )
    )
    await db_session.commit()
    _install_provider(monkeypatch, _FakeProvider(devices=2))

    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    assert result.status == "ok"
    rows = await _history(db_session, provider_id)
    assert [row.status for row in rows] == ["error", "ok"]
    assert rows[0].error_message == _EXPECTED_INTERRUPTED_ERROR
    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "ok"
    assert provider.sync_claim_token is None
    assert provider.sync_lease_expires_at is None
    assert provider.sync_failure_count == 0


@pytest.mark.asyncio
async def test_run_provider_sync_refuses_a_live_lease(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = "git:demo"
    db_session.add(
        _provider(
            provider_id,
            last_sync_status="running",
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
            claim_token="live-run",
        )
    )
    await db_session.commit()
    _install_provider(monkeypatch, _FakeProvider())

    with pytest.raises(SyncConflictError):
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    assert await _history(db_session, provider_id) == []


@pytest.mark.asyncio
async def test_run_provider_sync_leases_the_claim_for_the_deadline_plus_grace(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = "git:demo"
    db_session.add(_provider(provider_id))
    await db_session.commit()

    seen: dict[str, object] = {}

    class _Observing(_FakeProvider):
        async def query_devices(self, expr, *, limit=None, context):
            row = await db_session.get(InventoryProviderConfig, provider_id)
            assert row is not None
            await db_session.refresh(row)
            seen["lease"] = _as_utc(row.sync_lease_expires_at)
            seen["token"] = row.sync_claim_token
            seen["status"] = row.last_sync_status
            return await super().query_devices(expr, limit=limit, context=context)

    _install_provider(monkeypatch, _Observing())
    before = datetime.now(UTC)
    result = await run_provider_sync(
        db_session,
        provider_id=provider_id,
        trigger_source="tick",
        deadline=SyncDeadline(budget_seconds=120.0),
    )

    assert result.status == "ok"
    assert seen["status"] == "running"
    assert seen["token"]
    lease = seen["lease"]
    assert isinstance(lease, datetime)
    expected = timedelta(seconds=120) + SYNC_LEASE_GRACE
    assert before + expected <= lease <= before + expected + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_run_provider_sync_times_out_the_provider_calls_and_still_records_the_run(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline wraps the provider calls only, so the session survives it.

    The bookkeeping transaction that records the timeout runs on the same session
    after the cancellation, which is exactly what a cancelled database statement
    would have broken.
    """
    provider_id = "git:demo"
    db_session.add(_provider(provider_id, interval=1800))
    await db_session.commit()
    _install_provider(monkeypatch, _FakeProvider(sleep_seconds=1.0))

    result = await run_provider_sync(
        db_session,
        provider_id=provider_id,
        trigger_source="tick",
        deadline=SyncDeadline(budget_seconds=0.2),
    )

    assert result.status == "error"
    assert result.error_message == "timeout: sync exceeded 0s deadline"
    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "error"
    assert provider.last_sync_error == result.error_message
    assert provider.sync_lease_expires_at is None
    assert provider.sync_claim_token is None
    assert provider.sync_failure_count == 1
    rows = await _history(db_session, provider_id)
    assert [row.status for row in rows] == ["error"]
    assert rows[0].error_message == result.error_message


def _utc(value: datetime | None) -> datetime:
    assert value is not None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _delay(at: datetime, interval_seconds: int, failures: int) -> float:
    due = _next_sync_at(at, interval_seconds, failures)
    assert due is not None
    return (due - at).total_seconds()


@pytest.mark.asyncio
async def test_run_provider_sync_backs_off_after_failures_bounded_by_the_interval(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = "git:demo"
    db_session.add(_provider(provider_id, interval=1800))
    await db_session.commit()
    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    _install_provider(monkeypatch, _FakeProvider(fail_with=_unavailable()))

    delays: list[int] = []
    for _ in range(3):
        result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")
        assert result.status == "error"
        await db_session.refresh(provider)
        delays.append(int((_utc(provider.next_sync_at) - _utc(result.finished_at)).total_seconds()))
    assert delays == [60, 120, 240]
    assert provider.sync_failure_count == 3

    _install_provider(monkeypatch, _FakeProvider())
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")
    assert result.status == "ok"
    await db_session.refresh(provider)
    assert provider.sync_failure_count == 0
    assert int((_utc(provider.next_sync_at) - _utc(result.finished_at)).total_seconds()) == 1800


@pytest.mark.asyncio
async def test_an_object_type_selection_edited_mid_sync_is_applied_or_stays_due(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object-type edit committed during a run must not wait a whole interval.

    An edit that lands before the generic pass is applied by that pass. One that
    lands after it is not, so the run leaves the provider due — the update route
    cleared ``next_sync_at`` to have the new selection reconciled at once, and
    this run's own schedule must not swallow that. Otherwise a deselected type
    keeps reading active for up to an interval, and a newly selected one stays
    missing just as long.
    """
    provider_id = "git:demo"
    db_session.add(_provider(provider_id, interval=1800))
    await db_session.commit()
    row = await db_session.get(InventoryProviderConfig, provider_id)
    assert row is not None and row.object_types is None

    # The edit arrives on its own session, as the update route's request would:
    # what this pins is that the run sees a selection committed outside it.
    editor = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)

    async def deselect_everything() -> None:
        """Stands in for the update route committing a new selection."""
        async with editor() as other:
            await other.execute(
                update(InventoryProviderConfig)
                .where(InventoryProviderConfig.id == provider_id)
                .values(object_types=[], next_sync_at=None)
            )
            await other.commit()

    class _EditingProvider(_FakeProvider):
        """Serves one generic type and edits the selection at a chosen point."""

        supported_resources = frozenset({ResourceType.DEVICE, ResourceType.SITE, "widget"})

        def __init__(self, *, edit_during: str) -> None:
            super().__init__(provider_id=provider_id, devices=0)
            self.edit_during = edit_during
            self.listed: list[str] = []

        async def query_devices(
            self, expr: str, *, limit: int | None = None, context: object
        ) -> list[DeviceDescriptor]:
            if self.edit_during == "devices":
                await deselect_everything()
            return await super().query_devices(expr, limit=limit, context=context)

        async def list_objects(
            self,
            object_type: str,
            query: object = None,
            *,
            limit: int | None = None,
            cursor: str | None = None,
            context: object,
        ) -> list[object]:
            self.listed.append(object_type)
            if self.edit_during == "objects":
                await deselect_everything()
            return []

    # Edited before the generic pass: that pass reads the new selection and
    # honours it, so nothing of the deselected type is fetched at all.
    early = _EditingProvider(edit_during="devices")
    _install_provider(monkeypatch, early)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")
    assert result.status == "ok"
    assert early.listed == []
    await db_session.refresh(row)
    assert row.object_types == []
    # Nothing left to reconcile, so this schedules normally.
    assert int((_utc(row.next_sync_at) - _utc(result.finished_at)).total_seconds()) == 1800

    # Edited after that read: this run applied the old selection, so it must
    # leave the provider due rather than park it for the interval.
    await db_session.execute(
        update(InventoryProviderConfig)
        .where(InventoryProviderConfig.id == provider_id)
        .values(object_types=["widget"])
    )
    await db_session.commit()
    late = _EditingProvider(edit_during="objects")
    _install_provider(monkeypatch, late)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")
    assert result.status == "ok"
    assert late.listed == ["widget"]
    await db_session.refresh(row)
    assert row.object_types == []
    assert row.last_sync_status == "ok"  # the run still records itself
    assert row.next_sync_at is None  # still due: the next tick applies the edit

    # An unchanged selection schedules normally, so this is not a stuck provider.
    steady = _EditingProvider(edit_during="never")
    _install_provider(monkeypatch, steady)
    again = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")
    assert again.status == "ok"
    await db_session.refresh(row)
    assert int((_utc(row.next_sync_at) - _utc(again.finished_at)).total_seconds()) == 1800


def test_next_sync_at_never_waits_longer_than_the_interval() -> None:
    at = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    assert [_delay(at, 90, failures) for failures in (1, 2, 3)] == [60, 90, 90]
    assert _next_sync_at(at, 0, 1) is None
    assert _next_sync_at(at, 0, 0) is None
    assert _delay(at, 1800, 0) == 1800
    # The exponent is capped, so a provider failing for months cannot overflow.
    assert _delay(at, 1800, 10_000) == 1800


@pytest.mark.asyncio
async def test_a_superseded_run_does_not_overwrite_the_successor_claim(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run A lost its lease and run B took the provider over; A's bookkeeping is a no-op.

    A's own history row still closes, so the record says what A did; the
    provider's status, lease and token stay B's.
    """
    provider_id = "git:demo"
    now = datetime.now(UTC)
    config = _provider(
        provider_id,
        last_sync_status="running",
        lease_expires_at=now + timedelta(minutes=10),
        claim_token="token-b",
    )
    db_session.add(config)
    await db_session.commit()
    _install_provider(monkeypatch, _FakeProvider())

    org_token = current_org_id.set(config.org_id)
    try:
        result = await _run_provider_sync_scoped(
            db_session,
            config=config,
            provider_id=provider_id,
            trigger_source="tick",
            started_at=now,
            claim_token="token-a",
            deadline=SyncDeadline(budget_seconds=None),
        )
    finally:
        current_org_id.reset(org_token)

    assert result.status == "error"
    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    await db_session.refresh(provider)
    assert provider.last_sync_status == "running"
    assert provider.sync_claim_token == "token-b"
    assert _as_utc(provider.sync_lease_expires_at) == now + timedelta(minutes=10)
    rows = await _history(db_session, provider_id)
    assert [(row.status, row.trigger_source) for row in rows] == [("error", "tick")]


@pytest.mark.asyncio
async def test_run_provider_sync_records_error_after_rollback_without_missing_greenlet(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_id = "git:demo"
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type="git",
            name="demo",
            enabled=True,
            config={"url": "https://git.example", "token_ref": "vault://token"},
            config_version=1,
            sync_interval_seconds=300,
        )
    )
    await db_session.commit()

    async def fail_get_provider(*args: object, **kwargs: object) -> object:
        raise ValueError("invalid provider config")

    monkeypatch.setattr(
        "apps.api.services.inventory.sync.get_provider",
        fail_get_provider,
    )

    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")

    assert result.status == "error"
    assert result.error_message == _EXPECTED_ERROR

    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_status == "error"
    assert provider.last_sync_error == _EXPECTED_ERROR

    history_rows = (
        (
            await db_session.execute(
                select(InventorySyncHistory).where(
                    InventorySyncHistory.provider_config_id == provider_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(history_rows) == 1
    assert history_rows[0].status == "error"
    assert history_rows[0].error_message == _EXPECTED_ERROR
    assert str(history_rows[0].id) == result.history_id


@pytest.mark.asyncio
async def test_run_provider_sync_logs_safe_provider_failure_details(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider_id = "git:demo"
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type="git",
            name="demo",
            enabled=True,
            config={"url": "https://git.example", "token_ref": "vault://token"},
            config_version=1,
            sync_interval_seconds=300,
        )
    )
    await db_session.commit()

    class StubProvider:
        capabilities = frozenset({Capability.READ, Capability.QUERY})

        async def list_sites(self, *, limit: int | None = None, context):
            return []

        async def query_devices(self, expr: str, *, limit: int | None = None, context):
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=provider_id,
                    provider_type="git",
                    operation="auto_sync_devices",
                    code=ProviderErrorCode.UNAVAILABLE,
                    message="Provider unavailable",
                    retryable=True,
                    cause_chain=["ConnectError"],
                    safe_details={
                        "host": "git.example",
                        "status_code": 503,
                    },
                )
            )

    async def fail_get_provider(*args: object, **kwargs: object) -> object:
        return StubProvider()

    monkeypatch.setattr(
        "apps.api.services.inventory.sync.get_provider",
        fail_get_provider,
    )
    caplog.set_level(logging.WARNING, logger="apps.api.services.inventory.sync")

    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")

    assert result.status == "error"
    assert result.error_message == "unavailable: Provider unavailable"

    record = next(r for r in caplog.records if r.msg == "inventory_provider_sync_failed")
    assert getattr(record, "provider_id", None) == provider_id
    assert getattr(record, "provider_type", None) == "git"
    assert getattr(record, "trigger_source", None) == "tick"
    assert getattr(record, "operation", None) == "auto_sync_devices"
    assert getattr(record, "code", None) == ProviderErrorCode.UNAVAILABLE.value
    assert getattr(record, "error_message", None) == "Provider unavailable"
    assert getattr(record, "retryable", None) is True
    assert getattr(record, "cause_chain", None) == ["ConnectError"]
    assert getattr(record, "safe_details", None) == {
        "host": "git.example",
        "status_code": 503,
    }


@pytest.mark.asyncio
async def test_run_provider_sync_names_the_exception_type_on_an_unexpected_error(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure outside the provider contract is stored with its type, not a bare literal.

    asyncpg's bind-limit error used to land on the provider page as exactly
    ``INTERNAL_ERROR``, which said nothing. The type name is enough to tell an
    operator what class of failure to look for, and unlike the message it
    cannot carry a URL or a token.
    """
    provider_id = "git:demo"
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type="git",
            name="demo",
            enabled=True,
            config={"url": "https://git.example", "token_ref": "vault://token"},
            config_version=1,
            sync_interval_seconds=300,
        )
    )
    await db_session.commit()

    async def explode(*args: object, **kwargs: object) -> object:
        raise RuntimeError("secret-bearing detail that must not be stored")

    monkeypatch.setattr("apps.api.services.inventory.sync.get_provider", explode)

    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="tick")

    assert result.status == "error"
    assert result.error_message == "INTERNAL_ERROR: RuntimeError"
    provider = await db_session.get(InventoryProviderConfig, provider_id)
    assert provider is not None
    assert provider.last_sync_error == "INTERNAL_ERROR: RuntimeError"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_during", [None, "construction", "discovery", "objects"])
async def test_sync_adopts_its_own_discovery_version_but_rejects_other_edits(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, edit_during: str | None
) -> None:
    from apps.api.models import InventoryObject, InventorySchemaCache
    from apps.api.services.inventory.schema_cache import SchemaCache
    from hegemony_inventory_sdk import (
        Capability,
        DiscoveryResult,
        ObjectDescriptor,
        ObjectFieldMapping,
        ObjectTypeSpec,
    )

    provider_id = "netbox:first-sync"
    row = _provider(provider_id)
    row.provider_type = "netbox"
    row.object_types = ["widget"]
    db_session.add(row)
    await db_session.commit()
    reads = []
    schema_revision = 1

    async def edit_configuration():
        await db_session.execute(
            update(InventoryProviderConfig)
            .where(InventoryProviderConfig.id == provider_id)
            .values(config_version=InventoryProviderConfig.config_version + 1)
        )
        await db_session.commit()

    class DiscoveringProvider:
        id = provider_id
        capabilities = frozenset({Capability.READ, Capability.DISCOVER})
        supported_resources = frozenset({"widget"})
        discovery_cache_key = "c" * 64

        async def discover(self, *, context):
            if edit_during == "discovery":
                await edit_configuration()
            await SchemaCache(db_session).put(self.discovery_cache_key, {"openapi": "3.0.3"})
            return DiscoveryResult(
                object_types=(
                    ObjectTypeSpec(id="widget", display_name=f"Widget {schema_revision}"),
                ),
                mappings={
                    "widget": ObjectFieldMapping(
                        object_type="widget", identity="id", name_field="name"
                    )
                },
            )

        async def list_objects(self, object_type, *, context, **kwargs):
            reads.append(context.config_version)
            if edit_during == "objects":
                await edit_configuration()
            return [
                ObjectDescriptor(
                    provider_id=provider_id, object_type="widget", external_id="1", name="One"
                )
            ]

    async def get_provider(*args, **kwargs):
        if edit_during == "construction":
            await edit_configuration()
        return DiscoveringProvider()

    monkeypatch.setattr("apps.api.services.inventory.sync.get_provider", get_provider)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    objects = list(
        await db_session.scalars(
            select(InventoryObject).where(InventoryObject.provider_id == provider_id)
        )
    )
    if edit_during:
        assert result.status == "error"
        assert result.error_message and result.error_message.startswith("unavailable:")
        assert objects == []
        assert reads == ([2] if edit_during == "objects" else [])
    else:
        assert result.status == "ok"
        assert reads == [2]
        assert [obj.external_id for obj in objects] == ["1"]
        await db_session.refresh(row)
        assert row.config_version == row.discovery_config_version == 2
        assert row.last_sync_status == "ok"
        assert row.sync_failure_count == 0
        assert row.sync_claim_token is None
        # With the schema adopted, another sync keeps the same version.
        again = await run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
        assert again.status == "ok"
        assert reads == [2, 2]
        # A refreshed schema that changes mappings/specs must also finish in one run.
        schema_revision = 2
        cached = await db_session.get(InventorySchemaCache, DiscoveringProvider.discovery_cache_key)
        assert cached is not None
        cached.updated_at = datetime.now(UTC) - timedelta(days=2)
        await db_session.commit()
        refreshed = await run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
        assert refreshed.status == "ok"
        assert reads == [2, 2, 3]


@pytest.mark.asyncio
async def test_each_sync_builds_a_fresh_provider_and_discovers_before_reads(
    db_session, monkeypatch
):
    """Cached discovery snapshots belong to one sync, never to a pooled provider."""
    from dataclasses import replace

    from apps.api.services.inventory import registry as registry_mod
    from hegemony_inventory_sdk import DiscoveryResult
    from tests.inventory_fakes import registered_discovering_provider_type

    instances = []
    reads = []
    revision = 1

    class SnapshotProvider(_FakeProvider):
        capabilities = frozenset({Capability.READ, Capability.QUERY, Capability.DISCOVER})

        def __init__(self, provider_id):
            super().__init__(provider_id=provider_id)
            self.snapshot = None
            instances.append(self)

        async def discover(self, *, context):
            assert context.operation == "discover_cached"
            assert self.snapshot is None, "a sync reused a previous provider instance"
            self.snapshot = revision
            return DiscoveryResult(source_version=str(revision))

        async def list_sites(self, *, limit=None, context):
            assert self.snapshot == revision, "sync read before refreshing discovery"
            reads.append((self, "sites", self.snapshot))
            return []

        async def query_devices(self, expr, *, limit=None, context):
            assert self.snapshot == revision, "sync read a previous snapshot"
            reads.append((self, "devices", self.snapshot))
            return await super().query_devices(expr, limit=limit, context=context)

    row = _provider()
    db_session.add(row)
    await db_session.commit()
    with (
        registered_discovering_provider_type("git", DiscoveryResult()),
        monkeypatch.context() as patch,
    ):
        info = registry_mod._PROVIDER_TYPES["git"]
        patch.setitem(
            registry_mod._PROVIDER_TYPES,
            "git",
            replace(info, factory=lambda **kwargs: SnapshotProvider(kwargs["provider_id"])),
        )
        for revision in (1, 2):
            result = await run_provider_sync(
                db_session, provider_id=row.id, trigger_source="manual"
            )
            assert result.status == "ok", result
            assert instances[-1].snapshot == revision

    assert len(instances) == 2
    assert instances[0] is not instances[1]
    assert reads == [
        (instances[0], "sites", 1),
        (instances[0], "devices", 1),
        (instances[1], "sites", 2),
        (instances[1], "devices", 2),
    ]
