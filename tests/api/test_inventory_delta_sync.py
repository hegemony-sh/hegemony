# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Reading only what changed, and the rules that keep it honest.

Two failures make delta reading dangerous rather than merely faster, and both are silent:

* **A delta read cannot see a deletion.** A deleted record is in no answer, so a platform
  that only ever read deltas would keep a decommissioned device for ever and go on
  letting runs target it. Full passes are what notice, so they are forced on a cadence.
* **A delta read must never mark anything stale.** Staleness is decided by absence from a
  listing, and absence from a *delta* listing means "did not change". Marking on one
  would stale the whole family except the handful of records that moved.

Everything here is about those two.
"""

from __future__ import annotations

import builtins
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryObject, InventoryProviderConfig, InventorySyncWatermark
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.registry import PluginRegistry
from apps.api.services.inventory.sync import run_provider_sync
from apps.api.services.inventory.watermarks import (
    ReadPlan,
    highest_marker,
    plan_reads,
    record_pass,
)
from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    InventoryProvider,
    ObjectDescriptor,
    ProviderCallContext,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
    not_supported,
)

_PROVIDER_TYPE = "deltasource"
_OBJECT_TYPE = "widget"

#: Every `since` the provider was handed, in order. The plainest way to assert what the
#: platform actually asked for rather than what it meant to ask for.
SEEN_SINCE: list[str | None] = []
#: What the provider returns next. A test sets it to model "two records changed".
NEXT_RECORDS: list[ObjectDescriptor] = []


class _DeltaConfig(BaseModel):
    model_config = ConfigDict(extra="allow")


class _DeltaProvider(InventoryProvider):
    """Answers what changed since a marker, and stamps one on everything it returns."""

    provider_type = _PROVIDER_TYPE
    supported_resources = frozenset({_OBJECT_TYPE})
    capabilities = frozenset({Capability.READ, Capability.DELTA})
    config_schema: dict[str, Any] = {}

    def __init__(self, *, provider_id: str, config: dict[str, Any], services: object) -> None:
        self.id = provider_id

    async def list(
        self,
        resource_type: ResourceType,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ResourceRef]:
        return []

    async def get(
        self, resource_type: ResourceType, external_id: str, *, context: ProviderCallContext
    ) -> DeviceDescriptor | SiteRef | ResourceRef:
        raise not_supported(self.id, self.provider_type, "get")

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        raise not_supported(self.id, self.provider_type, "query_devices")

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        raise not_supported(self.id, self.provider_type, "list_sites")

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        return ProviderTestResult(ok=True, provider_id=self.id, provider_type=self.provider_type)

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        if object_type != _OBJECT_TYPE:
            raise not_supported(self.id, self.provider_type, f"list_objects:{object_type}")
        SEEN_SINCE.append(context.since)
        return [
            ObjectDescriptor(
                provider_id=self.id,
                object_type=obj.object_type,
                external_id=obj.external_id,
                name=obj.name,
                attributes=dict(obj.attributes),
                source_version=dict(obj.source_version),
            )
            for obj in NEXT_RECORDS
        ]


def _record(external_id: str, marker: str | None = None) -> ObjectDescriptor:
    return ObjectDescriptor(
        provider_id=f"{_PROVIDER_TYPE}:demo",
        object_type=_OBJECT_TYPE,
        external_id=external_id,
        name=f"Widget {external_id}",
        source_version={"marker": marker} if marker else {},
    )


@pytest.fixture
def delta_provider_type() -> Iterator[None]:
    SEEN_SINCE.clear()
    NEXT_RECORDS.clear()
    previous = registry_mod._PROVIDER_TYPES.get(_PROVIDER_TYPE)
    PluginRegistry().register_provider_type(
        provider_type=_PROVIDER_TYPE,
        display_name="Delta-capable plugin",
        description="Answers what changed since a marker",
        capabilities=["read", "delta"],
        supported_resources=[_OBJECT_TYPE],
        factory=_DeltaProvider,
        config_model=_DeltaConfig,
    )
    try:
        yield
    finally:
        if previous is None:
            registry_mod._PROVIDER_TYPES.pop(_PROVIDER_TYPE, None)
        else:
            registry_mod._PROVIDER_TYPES[_PROVIDER_TYPE] = previous


async def _provider_config(
    db: AsyncSession, *, delta: bool = True, reconcile_seconds: int = 86400
) -> str:
    provider_id = f"{_PROVIDER_TYPE}:demo"
    db.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=_PROVIDER_TYPE,
            name="demo",
            enabled=True,
            config={},
            config_version=1,
            delta_sync_enabled=delta,
            full_reconcile_interval_seconds=reconcile_seconds,
        )
    )
    await db.commit()
    return provider_id


# --- the marker itself -------------------------------------------------------------


def test_the_highest_marker_is_what_the_next_read_resumes_from() -> None:
    assert highest_marker([_record("a", "2026-01-01"), _record("b", "2026-06-01")]) == "2026-06-01"


def test_a_record_with_no_marker_does_not_raise_the_watermark() -> None:
    """It is read again next pass, which costs an upsert and loses nothing."""
    assert highest_marker([_record("a", "2026-06-01"), _record("b")]) == "2026-06-01"


def test_a_listing_where_nothing_carries_a_marker_yields_none() -> None:
    """A provider that reports no markers reads in full for ever, which is safe."""
    assert highest_marker([_record("a"), _record("b")]) is None


# --- deciding how to read ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_the_first_pass_reads_everything_because_there_is_no_marker(
    db_session: AsyncSession,
) -> None:
    provider_id = await _provider_config(db_session)
    from apps.api.services.inventory.registry import get_provider

    plans = await plan_reads(
        db_session,
        await get_provider(db_session, provider_id),
        provider_id=provider_id,
        object_types=[_OBJECT_TYPE],
        delta_enabled=True,
    )

    assert plans[_OBJECT_TYPE] == ReadPlan(object_type=_OBJECT_TYPE, since=None, marks_stale=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_recent_full_pass_lets_the_next_one_read_only_what_changed(
    db_session: AsyncSession,
) -> None:
    provider_id = await _provider_config(db_session)
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T12:00:00Z",
            updated_at=now,
            full_sync_at=now - timedelta(hours=1),
        )
    )
    await db_session.commit()
    from apps.api.services.inventory.registry import get_provider

    plans = await plan_reads(
        db_session,
        await get_provider(db_session, provider_id),
        provider_id=provider_id,
        object_types=[_OBJECT_TYPE],
        delta_enabled=True,
        full_reconcile_interval=timedelta(hours=24),
        now=now,
    )

    plan = plans[_OBJECT_TYPE]
    assert plan.since == "2026-09-15T12:00:00Z"
    assert plan.is_delta
    # The invariant that keeps a delta pass from emptying the estate.
    assert plan.marks_stale is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_an_overdue_full_pass_reads_everything_again(db_session: AsyncSession) -> None:
    """Deletions are invisible to a delta read, so the full pass is not optional.

    This is what bounds how long a deleted record can linger: the interval, and nothing
    else. Without it a provider would resume from its marker for ever and never notice.
    """
    provider_id = await _provider_config(db_session)
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T12:00:00Z",
            updated_at=now,
            full_sync_at=now - timedelta(hours=25),
        )
    )
    await db_session.commit()
    from apps.api.services.inventory.registry import get_provider

    plans = await plan_reads(
        db_session,
        await get_provider(db_session, provider_id),
        provider_id=provider_id,
        object_types=[_OBJECT_TYPE],
        delta_enabled=True,
        full_reconcile_interval=timedelta(hours=24),
        now=now,
    )

    plan = plans[_OBJECT_TYPE]
    assert plan.since is None
    assert plan.marks_stale is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_stored_marker_is_ignored_while_the_operator_has_delta_switched_off(
    db_session: AsyncSession,
) -> None:
    """Switching it off has to take effect at once, not once the marker expires."""
    provider_id = await _provider_config(db_session, delta=False)
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T12:00:00Z",
            updated_at=now,
            full_sync_at=now,
        )
    )
    await db_session.commit()
    from apps.api.services.inventory.registry import get_provider

    plans = await plan_reads(
        db_session,
        await get_provider(db_session, provider_id),
        provider_id=provider_id,
        object_types=[_OBJECT_TYPE],
        delta_enabled=False,
        now=now,
    )

    assert plans[_OBJECT_TYPE].since is None
    assert plans[_OBJECT_TYPE].marks_stale is True


# --- recording what a pass reached -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_watermark_only_ever_moves_forward(db_session: AsyncSession) -> None:
    """A source with clock skew can report a marker lower than one already seen.

    Taking it would drag the resume point backwards into records the platform has
    already read, and it would do so quietly.
    """
    provider_id = await _provider_config(db_session)
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T12:00:00Z",
            updated_at=now,
            full_sync_at=now,
        )
    )
    await db_session.commit()

    await record_pass(
        db_session,
        provider_id=provider_id,
        org_id=None,
        plan=ReadPlan(object_type=_OBJECT_TYPE, since="2026-09-15T12:00:00Z", marks_stale=False),
        objects=[_record("a", "2026-09-15T09:00:00Z")],
        now=now,
    )
    await db_session.commit()

    row = (
        await db_session.execute(
            select(InventorySyncWatermark).where(InventorySyncWatermark.object_type == _OBJECT_TYPE)
        )
    ).scalar_one()
    assert row.marker == "2026-09-15T12:00:00Z"


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_only_a_full_pass_stamps_when_everything_was_last_seen(
    db_session: AsyncSession,
) -> None:
    """A delta pass leaving full_sync_at alone is what eventually forces the full read.

    Stamping it on a delta pass would push the deadline out for ever, and the platform
    would never look at the whole set again.
    """
    provider_id = await _provider_config(db_session)
    first = datetime.now(UTC) - timedelta(hours=5)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T10:00:00Z",
            updated_at=first,
            full_sync_at=first,
        )
    )
    await db_session.commit()

    later = datetime.now(UTC)
    await record_pass(
        db_session,
        provider_id=provider_id,
        org_id=None,
        plan=ReadPlan(object_type=_OBJECT_TYPE, since="2026-09-15T10:00:00Z", marks_stale=False),
        objects=[_record("a", "2026-09-15T14:00:00Z")],
        now=later,
    )
    await db_session.commit()

    row = (
        await db_session.execute(
            select(InventorySyncWatermark).where(InventorySyncWatermark.object_type == _OBJECT_TYPE)
        )
    ).scalar_one()
    assert row.marker == "2026-09-15T14:00:00Z", "the resume point moved"
    stored_full = row.full_sync_at
    stored_full = stored_full if stored_full.tzinfo else stored_full.replace(tzinfo=UTC)
    assert stored_full == first, "but the deadline for a full read did not"


# --- the whole loop ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_delta_pass_does_not_stale_the_rows_it_did_not_ask_about(
    db_session: AsyncSession,
) -> None:
    """The failure this whole design exists to prevent.

    A full pass stores three widgets. A delta pass then returns one, because only one
    changed. If staleness were decided the usual way -- absence from the listing -- the
    other two would be marked gone, and a provider would empty its own estate every
    thirty minutes while reporting success.
    """
    provider_id = await _provider_config(db_session)

    NEXT_RECORDS[:] = [
        _record("w1", "2026-09-15T10:00:00Z"),
        _record("w2", "2026-09-15T10:00:00Z"),
        _record("w3", "2026-09-15T10:00:00Z"),
    ]
    first = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert first.status == "ok"
    assert SEEN_SINCE == [None], "a first pass has nothing to resume from"

    # Only w2 moved. The source says nothing about w1 and w3, which is not the same as
    # saying they are gone.
    NEXT_RECORDS[:] = [_record("w2", "2026-09-15T11:00:00Z")]
    second = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert second.status == "ok"
    assert SEEN_SINCE[-1] == "2026-09-15T10:00:00Z", "the second pass resumed"

    rows = (
        (
            await db_session.execute(
                select(InventoryObject).where(InventoryObject.provider_id == provider_id)
            )
        )
        .scalars()
        .all()
    )
    assert {row.external_id: row.sync_status for row in rows} == {
        "w1": "active",
        "w2": "active",
        "w3": "active",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_the_full_pass_that_follows_does_notice_a_deletion(
    db_session: AsyncSession,
) -> None:
    """Deletions are found by the full pass, which is the whole reason it is forced.

    Reconcile interval of zero: every pass is overdue, so every pass reads in full, which
    is exactly the behaviour a provider has when delta is switched off.
    """
    provider_id = await _provider_config(db_session, reconcile_seconds=0)

    NEXT_RECORDS[:] = [
        _record("w1", "2026-09-15T10:00:00Z"),
        _record("w2", "2026-09-15T10:00:00Z"),
    ]
    await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    # w2 was deleted at the source: it appears in no answer at all.
    NEXT_RECORDS[:] = [_record("w1", "2026-09-15T11:00:00Z")]
    await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    assert SEEN_SINCE == [None, None], "an overdue provider reads everything"
    rows = (
        (
            await db_session.execute(
                select(InventoryObject).where(InventoryObject.provider_id == provider_id)
            )
        )
        .scalars()
        .all()
    )
    assert {row.external_id: row.sync_status for row in rows} == {
        "w1": "active",
        "w2": "stale",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_provider_with_delta_switched_off_never_resumes(
    db_session: AsyncSession,
) -> None:
    """Off is off: the provider is asked for everything, every time, as before."""
    provider_id = await _provider_config(db_session, delta=False)

    NEXT_RECORDS[:] = [_record("w1", "2026-09-15T10:00:00Z")]
    await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    assert SEEN_SINCE == [None, None]


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_switching_delta_off_forgets_what_was_recorded(
    db_session: AsyncSession,
) -> None:
    """Off has to mean off now, not once the markers happen to expire.

    An operator who switches delta off is usually doing it because they suspect what the
    platform holds. Leaving the markers in place would answer that suspicion with "we
    will resume from them if you ever switch it back on", which is the opposite of the
    reassurance being asked for. Forgetting one can only ever cost a slower sync.
    """
    from apps.api.services.inventory.watermarks import forget_watermarks

    provider_id = await _provider_config(db_session)
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=provider_id,
            object_type=_OBJECT_TYPE,
            marker="2026-09-15T12:00:00Z",
            updated_at=now,
            full_sync_at=now,
        )
    )
    await db_session.commit()

    await forget_watermarks(db_session, provider_id=provider_id)
    await db_session.commit()

    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("delta_provider_type")
async def test_a_families_marker_is_its_own(db_session: AsyncSession) -> None:
    """Families move at different rates, and one failing must not reset another.

    A single marker for the whole provider would mean a family that failed to read
    dragged every other family's resume point back with it.
    """
    provider_id = await _provider_config(db_session)
    now = datetime.now(UTC)

    await record_pass(
        db_session,
        provider_id=provider_id,
        org_id=None,
        plan=ReadPlan(object_type="widget", since=None, marks_stale=True),
        objects=[_record("a", "2026-09-15T10:00:00Z")],
        now=now,
    )
    await record_pass(
        db_session,
        provider_id=provider_id,
        org_id=None,
        plan=ReadPlan(object_type="gadget", since=None, marks_stale=True),
        objects=[_record("b", "2026-01-01T00:00:00Z")],
        now=now,
    )
    await db_session.commit()

    rows = (await db_session.execute(select(InventorySyncWatermark))).scalars().all()
    assert {row.object_type: row.marker for row in rows} == {
        "widget": "2026-09-15T10:00:00Z",
        "gadget": "2026-01-01T00:00:00Z",
    }
