# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How far through a provider's family the last sync got, and when to stop trusting it.

A sync reads everything a provider serves, every time. For fifty thousand devices on a
thirty-minute cadence that is the whole table pulled forty-eight times a day to learn
that almost none of it moved. A provider that can answer *what changed since X* can be
asked that instead.

The reason this is more than a stored string is that **a delta read cannot see a
deletion**. It returns what changed; a record someone deleted is in no answer at all, so
a platform reading only deltas would keep a decommissioned device for ever and go on
letting runs target it. The pass that notices a deletion is the one that reads the whole
set and finds a row missing.

So the two halves here are inseparable: the marker says where to resume, and
``full_sync_at`` says when resuming is no longer allowed. A provider whose full pass is
overdue reads in full whatever its marker says, and the interval that decides is the
operator's answer to "how long may a deleted device linger?".

The second rule follows from the first: **a delta pass must never mark anything stale.**
Staleness is decided by absence from a listing, and absence from a delta listing means
"did not change", not "is gone". Marking on a delta pass would stale the entire estate
except the handful of records that moved -- which is the exact failure delta is supposed
to avoid being worth risking.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventorySyncWatermark
from hegemony_inventory_sdk import Capability, InventoryProvider, ObjectDescriptor

__all__ = [
    "ReadPlan",
    "highest_marker",
    "plan_reads",
    "record_pass",
]

#: How long a provider may go without reading a family in full.
#:
#: Deletions are invisible to a delta read, so this is how long a deleted record may
#: linger before the platform notices. A day is short enough that nobody targets a
#: decommissioned device for a working week, and long enough that the expensive read is
#: rare rather than routine.
DEFAULT_FULL_RECONCILE_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class ReadPlan:
    """How one family is to be read this pass.

    ``since`` and ``marks_stale`` are two statements of one decision and must never
    disagree: a read narrowed by a marker has not seen the whole set, so it is in no
    position to conclude that anything is missing.
    """

    object_type: str
    #: The marker to resume from, or ``None`` to read everything.
    since: str | None
    #: Whether this read is entitled to conclude a row has gone.
    marks_stale: bool

    @property
    def is_delta(self) -> bool:
        """Whether this read was narrowed, and so saw only part of the family."""
        return self.since is not None


def highest_marker(objects: Iterable[ObjectDescriptor]) -> str | None:
    """The greatest marker across a listing, or ``None`` if none carried one.

    Compared as strings and never parsed: only the source knows how its own ordering
    works, and the platform's job is to hand back the furthest point the provider itself
    reported reaching. This is correct for any marker format that sorts lexicographically
    in its own order -- an ISO-8601 timestamp does, a zero-padded revision does -- which
    is the condition a provider accepts by declaring the capability.

    A record carrying no marker simply does not raise the watermark, so it is read again
    next pass. Re-reading costs an upsert that changes nothing; skipping past it would
    lose it until the next full read.
    """
    markers = [
        marker
        for obj in objects
        if isinstance(marker := obj.source_version.get("marker"), str) and marker
    ]
    return max(markers) if markers else None


async def plan_reads(
    db: AsyncSession,
    provider: InventoryProvider,
    *,
    provider_id: str,
    object_types: Sequence[str],
    delta_enabled: bool,
    full_reconcile_interval: timedelta = DEFAULT_FULL_RECONCILE_INTERVAL,
    now: datetime | None = None,
) -> dict[str, ReadPlan]:
    """Decide, per family, whether this pass reads a delta or the whole set.

    Every path that is not unambiguously safe reads in full. That is the cheap failure:
    a full read costs time and returns the truth, while a delta read taken when it should
    not have been leaves the platform confidently wrong. So a family reads in full when
    the operator has not enabled delta, when the provider does not declare the
    capability, when nothing was ever recorded for it, and when its last full pass is
    older than the interval.
    """
    moment = now or datetime.now(UTC)
    if not delta_enabled or Capability.DELTA not in provider.capabilities:
        return {
            object_type: ReadPlan(object_type=object_type, since=None, marks_stale=True)
            for object_type in object_types
        }

    stored = {
        row.object_type: row
        for row in (
            await db.execute(
                select(InventorySyncWatermark).where(
                    InventorySyncWatermark.provider_config_id == provider_id,
                    InventorySyncWatermark.object_type.in_(list(object_types)),
                )
            )
        ).scalars()
    }

    plans: dict[str, ReadPlan] = {}
    for object_type in object_types:
        row = stored.get(object_type)
        due = row is None or _as_utc(row.full_sync_at) + full_reconcile_interval <= moment
        plans[object_type] = ReadPlan(
            object_type=object_type,
            since=None if due else row.marker if row else None,
            # The invariant: only a read that saw everything may conclude anything is
            # missing. `due` and `marks_stale` are the same fact said twice on purpose --
            # a future edit that separates them would silently stale a whole estate.
            marks_stale=due,
        )
    return plans


async def record_pass(
    db: AsyncSession,
    *,
    provider_id: str,
    org_id: object,
    plan: ReadPlan,
    objects: Sequence[ObjectDescriptor] = (),
    marker: str | None = None,
    now: datetime | None = None,
) -> None:
    """Record how far this pass got, so the next one can resume from it.

    The watermark only ever moves forward. A delta pass that returned nothing leaves it
    where it was rather than clearing it, because "nothing changed" is not "start again",
    and a pass whose highest marker is *lower* than the stored one -- which a source with
    clock skew can produce -- must not drag the resume point backwards into records
    already seen.

    ``full_sync_at`` is stamped only by a pass that actually read everything. A delta
    pass leaves it alone, which is what eventually forces the next full read.
    """
    moment = now or datetime.now(UTC)
    observed = highest_marker(objects)
    if observed is not None and (marker is None or observed > marker):
        marker = observed
    row = (
        await db.execute(
            select(InventorySyncWatermark).where(
                InventorySyncWatermark.provider_config_id == provider_id,
                InventorySyncWatermark.object_type == plan.object_type,
            )
        )
    ).scalar_one_or_none()

    if row is None:
        if marker is None:
            # Nothing to resume from. A provider that reports no markers reads in full
            # for ever, which is the behaviour it had before any of this existed.
            return
        db.add(
            InventorySyncWatermark(
                provider_config_id=provider_id,
                object_type=plan.object_type,
                marker=marker,
                updated_at=moment,
                full_sync_at=moment,
                org_id=org_id,
            )
        )
        return

    if marker is not None and marker > row.marker:
        row.marker = marker
        row.updated_at = moment
    if plan.marks_stale:
        row.full_sync_at = moment


async def forget_watermarks(
    db: AsyncSession, *, provider_id: str, object_types: Iterable[str] | None = None
) -> None:
    """Drop what was recorded, so the next pass reads in full.

    The repair for any doubt about what the platform holds. Deleting a watermark can
    only ever cost a slower sync, which is why it is the answer to every "is this
    right?" question rather than something to reason carefully about.
    """
    from sqlalchemy import delete

    statement = delete(InventorySyncWatermark).where(
        InventorySyncWatermark.provider_config_id == provider_id
    )
    if object_types is not None:
        statement = statement.where(InventorySyncWatermark.object_type.in_(list(object_types)))
    await db.execute(statement)


def _as_utc(value: datetime) -> datetime:
    """A stored timestamp as an aware one; SQLite hands back naive datetimes."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def describe_plans(plans: Mapping[str, ReadPlan]) -> dict[str, str]:
    """One word per family for the sync log: what kind of read this was."""
    return {
        object_type: "delta" if plan.is_delta else "full" for object_type, plan in plans.items()
    }
