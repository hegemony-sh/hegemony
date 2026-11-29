# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Provider-driven inventory sync engine.

Runs the same code path for manual ("Sync now") and scheduled (maintenance
tick) syncs against an inventory provider, materializing identity rows,
tombstoning devices that disappear, restoring those that come back, and
persisting per-run status to ``inventory_provider_configs`` and
``inventory_sync_history``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryProviderConfig, InventorySyncHistory, Site
from apps.api.tenancy import current_org_id
from hegemony_inventory_sdk import (
    ObjectDescriptor,
    ObjectFieldMapping,
    ProviderErrorCode,
    ResourceType,
)
from packages.core.settings import get_settings

from .discovery import (
    discovered_object_types,
    effective_object_types,
    ensure_provider_discovery,
    provider_bindings,
)
from .errors import InventoryProviderError, ProviderErrorEnvelope
from .materialization import materialize_device_descriptors
from .object_store import (
    mark_object_types_stale,
    mark_objects_stale,
    materialize_objects,
    restore_objects,
)
from .paging import key_pages
from .projection import mark_unbacked_sites_stale, project_bound_families
from .provider import InventoryProvider, ProviderCallContext
from .registry import get_provider
from .watermarks import ReadPlan, highest_marker, plan_reads, record_pass

logger = logging.getLogger(__name__)

TriggerSource = Literal["manual", "tick", "startup", "flow"]
SyncStatus = Literal["running", "ok", "partial", "error"]
INTERRUPTED_SYNC_ERROR = (
    f"{ProviderErrorCode.UNAVAILABLE.value}: sync interrupted before completion"
)
#: Added to the deadline when leasing the claim: the bookkeeping after the last
#: provider call has to land before the lease expires too.
SYNC_LEASE_GRACE = timedelta(seconds=60)
#: Lease length when the deadline is disabled. A claim still has to expire, or
#: a process killed mid-sync would block its provider until the next restart.
SYNC_LEASE_WITHOUT_DEADLINE = timedelta(minutes=15)
#: First retry delay after a failed sync. It doubles per consecutive failure
#: and is never longer than the provider's own interval.
SYNC_RETRY_BACKOFF_BASE = timedelta(seconds=60)
SYNC_RETRY_BACKOFF_MAX_EXPONENT = 20

T = TypeVar("T")


class SyncSupersededError(RuntimeError):
    """Configuration or claim changed while source data was being read."""


async def _guard_sync(
    db: AsyncSession, provider_id: str, config_version: int, claim_token: str | None
) -> None:
    if claim_token is None:
        return
    # Acquire only after network reads. The lock serializes checkpoint writes with
    # configuration/discovery invalidation through the ensuing commit.
    row = (
        await db.execute(
            select(
                InventoryProviderConfig.config_version,
                InventoryProviderConfig.sync_claim_token,
                InventoryProviderConfig.deleted_at,
            )
            .where(InventoryProviderConfig.id == provider_id)
            .with_for_update()
        )
    ).one_or_none()
    if (
        row is None
        or row.config_version != config_version
        or row.sync_claim_token != claim_token
        or row.deleted_at is not None
    ):
        raise SyncSupersededError(
            "Inventory configuration changed during sync; retry with current scope"
        )


class SyncConflictError(RuntimeError):
    """Another sync is already in progress for this provider."""


class SyncProviderNotFoundError(LookupError):
    """Provider config does not exist or has been deleted."""


class SyncProviderDisabledError(SyncProviderNotFoundError):
    """The provider exists but is disabled, so nothing may claim it for a sync.

    A subclass, so every caller that treats "not found" as "skip" keeps doing
    so; the manual route tells the two apart because an operator who can see
    the provider deserves "enable it first", not "no such provider".
    """


class SyncDeadlineExceeded(TimeoutError):
    """The sync's cumulative budget for provider calls ran out."""

    def __init__(self, budget_seconds: float) -> None:
        super().__init__(f"sync exceeded {int(budget_seconds)}s deadline")
        self.budget_seconds = budget_seconds


@dataclass(slots=True)
class SyncDeadline:
    """A cumulative time budget for one sync's calls to its provider.

    Wraps the provider calls (listing sites, devices and objects) and nothing
    else. The database work between them stays outside the budget on purpose:
    a cancellation landing inside an asyncpg statement can poison the session's
    connection, and the bookkeeping that records the timeout needs that session
    afterwards. The budget is shared across the calls rather than reset per
    call, so a provider that answers each page slowly cannot stretch a sync
    past the deadline. ``budget_seconds=None`` disables it.
    """

    budget_seconds: float | None
    _started: float = field(default_factory=time.monotonic)

    @classmethod
    def from_settings(cls) -> SyncDeadline:
        """The deadline ``HEGEMONY_INVENTORY_SYNC_DEADLINE_SECONDS`` configures; 0 disables it."""
        seconds = int(get_settings().inventory_sync_deadline_seconds)
        return cls(budget_seconds=float(seconds) if seconds > 0 else None)

    def remaining(self) -> float | None:
        """Seconds left in the budget (negative once spent), or ``None`` when disabled."""
        if self.budget_seconds is None:
            return None
        return self.budget_seconds - (time.monotonic() - self._started)

    def lease(self) -> timedelta:
        """How long a claim taken for a sync under this deadline stays valid."""
        if self.budget_seconds is None:
            return SYNC_LEASE_WITHOUT_DEADLINE
        return timedelta(seconds=self.budget_seconds) + SYNC_LEASE_GRACE

    async def run(self, call: Coroutine[Any, Any, T]) -> T:
        """Await ``call`` under what is left of the budget."""
        remaining = self.remaining()
        if remaining is None:
            return await call
        if remaining <= 0:
            call.close()
            raise SyncDeadlineExceeded(self.budget_seconds or 0)
        scope = asyncio.timeout(remaining)
        try:
            async with scope:
                return await call
        except TimeoutError as exc:
            # Only the scope's own expiry is the deadline; a TimeoutError the
            # provider raised itself is its failure and is reported as such.
            if scope.expired():
                raise SyncDeadlineExceeded(self.budget_seconds or 0) from exc
            raise


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(slots=True)
class SyncCounts:
    """What one provider sync did, counted by outcome.

    ``items_stale`` counts records the provider stopped reporting: they are marked
    rather than deleted, because a provider being briefly unable to see a device is
    not the same as the device being gone.

    Sites are counted separately from ``items_*`` throughout. A stale site and a
    stale device mean different things to an operator — a stale site can relabel
    every device beneath it — so folding them into one number would leave the audit
    entry unable to say which happened.
    """

    items_added: int = 0
    items_updated: int = 0
    items_unchanged: int = 0
    items_stale: int = 0
    items_restored: int = 0
    sites_added: int = 0
    sites_updated: int = 0
    sites_stale: int = 0
    sites_restored: int = 0

    # Existing devices whose lifecycle state the provider moved. A device that
    # arrives already disabled is an addition, not a transition, and is counted
    # in ``items_added`` -- this number is only the rows that were one thing
    # before the sync and another after it.
    #
    # Audit-only, unlike every field above: reported in the ``entity.synced``
    # entry but not written to ``inventory_sync_history``. Persisting it would
    # widen the sync-history API response models and the migration for a number
    # nothing reads back yet.
    devices_maintenance_changed: int = 0
    # The same figure split by target state, e.g. {"disabled": 2, "maintenance": 1}.
    # Reported in the entity.synced audit entry: "3 devices changed" cannot answer
    # whether any of them was flipped to disabled by the upstream system, which is
    # the change an auditor is looking for. Not persisted, for the reason above.
    devices_maintenance_by_state: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class SyncResult:
    """One completed sync run: its identity, status, counts, timing, and any error."""

    history_id: str
    provider_id: str
    status: SyncStatus
    counts: SyncCounts
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    error_message: str | None
    #: For a partial run, one failure envelope per object type that failed.
    error_detail: dict[str, Any] | None = None


@dataclass(slots=True)
class GenericSyncOutcome:
    """What syncing the non-device/site object types did, type by type."""

    added: int = 0
    updated: int = 0
    unchanged: int = 0
    restored: int = 0
    stale: int = 0
    #: Object types whose sync failed, with the failure as a plain envelope
    changed_external_ids: dict[str, set[str]] = field(default_factory=dict)
    #: Families read in full; only these may declare projected target rows missing.
    full_object_types: set[str] = field(default_factory=set)
    pending_checkpoints: dict[str, tuple[ReadPlan, str | None]] = field(default_factory=dict)

    #: (code, message, retryable, cause_chain, safe_details). Each such type's
    #: rows are exactly as the previous sync left them: not rewritten, not
    #: stale-marked.
    failures: dict[str, dict[str, Any]] = field(default_factory=dict)


def _failure_detail(envelope: ProviderErrorEnvelope) -> dict[str, Any]:
    payload = envelope.to_dict()
    return {
        "code": payload["code"],
        "message": payload["message"],
        "retryable": payload["retryable"],
        "cause_chain": payload["cause_chain"],
        "safe_details": payload["safe_details"],
    }


def _lease_expired_predicate(now: datetime) -> Any:
    """A ``running`` claim whose lease has run out: free to take over."""
    return and_(
        InventoryProviderConfig.last_sync_status == "running",
        InventoryProviderConfig.sync_lease_expires_at.is_not(None),
        InventoryProviderConfig.sync_lease_expires_at <= now,
    )


async def _claim_provider(
    db: AsyncSession,
    provider_id: str,
    *,
    now: datetime | None = None,
    lease: timedelta = SYNC_LEASE_WITHOUT_DEADLINE,
) -> tuple[InventoryProviderConfig, str]:
    """Atomically claim the provider for a sync run; returns the row and the claim token.

    Marks ``last_sync_status='running'`` if the config is enabled and no other
    run holds a live claim: either it is not running, or it is running under a
    lease that has expired, which means the process that took it is gone. The
    token is what the run presents on its final bookkeeping, so a run whose
    claim was taken over cannot overwrite the successor's state. Raises
    ``SyncConflictError`` on contention and ``SyncProviderNotFoundError`` when
    the row is missing or soft-deleted.
    """
    claimed_at = _as_utc(now or datetime.now(UTC))
    token = str(uuid4())
    not_running = or_(
        InventoryProviderConfig.last_sync_status.is_(None),
        InventoryProviderConfig.last_sync_status != "running",
    )
    stmt = (
        update(InventoryProviderConfig)
        .where(InventoryProviderConfig.id == provider_id)
        .where(InventoryProviderConfig.deleted_at.is_(None))
        .where(InventoryProviderConfig.enabled.is_(True))
        .where(or_(not_running, _lease_expired_predicate(claimed_at)))
        .values(
            last_sync_status="running",
            last_sync_error=None,
            sync_claim_token=token,
            sync_lease_expires_at=claimed_at + lease,
        )
        .returning(InventoryProviderConfig)
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is not None:
        return row, token

    # Determine why the claim failed.
    existing = (
        await db.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == provider_id)
        )
    ).scalar_one_or_none()
    if existing is None or existing.deleted_at is not None:
        raise SyncProviderNotFoundError(provider_id)
    if not existing.enabled:
        raise SyncProviderDisabledError(provider_id)
    raise SyncConflictError(provider_id)


async def _stored_object_types(db: AsyncSession, provider_id: str) -> list[str] | None:
    """The provider's ``object_types`` selection as the database holds it now.

    Read rather than taken from the claimed row, which a session may hand back
    from before a concurrent edit. ``None`` (every served type) is a value of its
    own, so comparing two reads tells "unchanged" from "edited under this run".
    """
    stored = (
        await db.execute(
            select(InventoryProviderConfig.object_types).where(
                InventoryProviderConfig.id == provider_id
            )
        )
    ).scalar_one_or_none()
    return None if stored is None else list(stored)


async def _create_history_row(
    db: AsyncSession,
    *,
    provider_config_id: str,
    trigger_source: TriggerSource,
    started_at: datetime,
) -> InventorySyncHistory:
    row = InventorySyncHistory(
        id=uuid4(),
        provider_config_id=provider_config_id,
        trigger_source=trigger_source,
        status="running",
        started_at=started_at,
    )
    db.add(row)
    await db.flush()
    return row


def _mark_history_interrupted(history: InventorySyncHistory, at: datetime) -> None:
    history.status = "error"
    history.finished_at = at
    history.duration_ms = max(0, int((at - _as_utc(history.started_at)).total_seconds() * 1000))
    history.error_message = INTERRUPTED_SYNC_ERROR


async def _close_orphaned_history(
    db: AsyncSession, provider_id: str, *, now: datetime, keep: UUID
) -> int:
    """Close the ``running`` history rows of runs this claim took over.

    A claim taken over an expired lease means its previous holder never got to
    its bookkeeping; the row it opened would otherwise read ``running`` forever.
    """
    rows = (
        (
            await db.execute(
                select(InventorySyncHistory).where(
                    InventorySyncHistory.provider_config_id == provider_id,
                    InventorySyncHistory.status == "running",
                    InventorySyncHistory.id != keep,
                )
            )
        )
        .scalars()
        .all()
    )
    for history in rows:
        _mark_history_interrupted(history, now)
    return len(rows)


def _next_sync_at(finished_at: datetime, interval_seconds: int, failures: int) -> datetime | None:
    """When the next automatic sync is due, given how many runs in a row have failed.

    A failed sync retries on a short exponential schedule (60s, 120s, 240s, ...)
    rather than parking the provider for its whole interval: a token that was
    rotated or a source of truth that was briefly down should be back within
    minutes, not half an hour. The interval remains the ceiling, so a provider
    synced every 90 seconds never retries slower than that.
    """
    if interval_seconds <= 0:
        return None
    interval = timedelta(seconds=interval_seconds)
    if failures <= 0:
        return finished_at + interval
    backoff = SYNC_RETRY_BACKOFF_BASE * (2 ** min(failures - 1, SYNC_RETRY_BACKOFF_MAX_EXPONENT))
    return finished_at + min(interval, backoff)


async def _mark_missing_stale(db: AsyncSession, provider_id: str, seen_at: datetime) -> int:
    """Mark every active provider device not seen during this sync as stale."""
    stmt = (
        update(Device)
        .where(Device.provider_id == provider_id)
        .where(Device.sync_status == "active")
        .where((Device.last_seen_at.is_(None)) | (Device.last_seen_at < seen_at))
        .values(sync_status="stale")
    )
    result = await db.execute(stmt)
    rowcount = getattr(result, "rowcount", 0) or 0
    return int(rowcount)


async def _restore_and_touch(
    db: AsyncSession, provider_id: str, device_ids: set, seen_at: datetime
) -> int:
    """Set ``last_seen_at`` for every device we just materialized and clear
    any prior ``stale`` mark. Returns the number restored from stale.

    Scoped by ``provider_id`` as well as row id, like the site pass: the ids
    come from what the provider reported, and a provider must not be able to
    reactivate or touch another provider's rows.
    """
    restored = 0
    for page in key_pages(device_ids):
        owned = (Device.id.in_(page), Device.provider_id == provider_id)
        # Count stale-to-active transitions before flipping.
        stale_rows = (
            await db.execute(select(Device.id).where(*owned, Device.sync_status == "stale"))
        ).all()
        restored += len(stale_rows)
        await db.execute(
            update(Device).where(*owned).values(sync_status="active", last_seen_at=seen_at)
        )
    return restored


def _resource_object_type(resource: object) -> str:
    """Normalize a ``supported_resources`` entry to its object-type string.

    Providers may declare ``supported_resources`` as ``ResourceType`` enum members
    (as the bundled providers do) or, per the SDK's open object-type contract, as
    plain strings. Both must resolve to the same wire identifier.
    """
    return resource.value if isinstance(resource, ResourceType) else str(resource)


def _supported_object_types(provider: InventoryProvider) -> set[str]:
    return {
        _resource_object_type(resource)
        for resource in getattr(provider, "supported_resources", frozenset())
    }


async def _legacy_object_pages(
    provider: InventoryProvider,
    object_type: str,
    context: ProviderCallContext,
) -> AsyncIterator[list[ObjectDescriptor]]:
    """Adapt providers that structurally implement only the pre-streaming contract."""
    yield await provider.list_objects(object_type, context=context)


async def _next_object_page(
    iterator: AsyncIterator[list[ObjectDescriptor]],
) -> list[ObjectDescriptor]:
    return await iterator.__anext__()


def _provider_error_log_extra(
    envelope: ProviderErrorEnvelope,
    *,
    trigger_source: TriggerSource,
) -> dict[str, object]:
    payload = envelope.to_dict()
    return {
        "provider_id": payload["provider_id"],
        "provider_type": payload["provider_type"],
        "trigger_source": trigger_source,
        "operation": payload["operation"],
        "resource_type": payload["resource_type"],
        "code": payload["code"],
        "error_message": payload["message"],
        "retryable": payload["retryable"],
        "cause_chain": payload["cause_chain"],
        "safe_details": payload["safe_details"],
    }


async def _mark_missing_sites_stale(db: AsyncSession, provider_id: str, seen_at: datetime) -> int:
    """Mark every active provider site not seen during this sync as stale.

    The ``provider_id`` filter is what protects hand-created sites: a provider id
    is never ``"local"``, so a local site can never be stale-marked.
    """
    stmt = (
        update(Site)
        .where(Site.provider_id == provider_id)
        .where(Site.sync_status == "active")
        .where((Site.last_seen_at.is_(None)) | (Site.last_seen_at < seen_at))
        .values(sync_status="stale")
    )
    result = await db.execute(stmt)
    rowcount = getattr(result, "rowcount", 0) or 0
    return int(rowcount)


async def _restore_and_touch_sites(
    db: AsyncSession, provider_id: str, site_ids: set, seen_at: datetime
) -> int:
    """Touch ``last_seen_at`` for every site we just materialized, clearing any
    prior ``stale`` mark. Returns the number restored from stale.

    Scoped by ``provider_id`` as well as row id: the ids come from descriptors the
    provider supplied, and a provider that reports a ``SiteRef`` carrying another
    provider's id must not be able to reactivate that provider's row.
    """
    restored = 0
    for page in key_pages(site_ids):
        owned = (Site.id.in_(page), Site.provider_id == provider_id)
        stale_rows = (
            await db.execute(select(Site.id).where(*owned, Site.sync_status == "stale"))
        ).all()
        restored += len(stale_rows)
        await db.execute(
            update(Site).where(*owned).values(sync_status="active", last_seen_at=seen_at)
        )
    return restored


async def _sync_generic_object_types(
    provider: InventoryProvider,
    db: AsyncSession,
    *,
    provider_id: str,
    config_version: int,
    seen_at: datetime,
    query_hash: str,
    deadline: SyncDeadline | None = None,
    provider_type: str = "",
    trigger_source: TriggerSource = "tick",
    enabled_object_types: list[str] | None = None,
    available_types: set[str] | None = None,
    discovered: Mapping[str, ObjectFieldMapping] | None = None,
    query_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    projected: frozenset[str] = frozenset(),
    read_plans: Mapping[str, ReadPlan] | None = None,
    org_id: object = None,
    claim_token: str | None = None,
) -> GenericSyncOutcome:
    """Sync provider object types beyond device/site into ``inventory_objects``.

    Built-in providers only support device/site, so this is a no-op for them. Plugins
    that declare additional object types get those materialized generically.

    A provider also syncs what it *discovered*, which is the point of discovering it: a
    NetBox with plugins installed serves families no shipped catalogue could name. Those
    are absent from ``supported_resources`` -- that is a property of the provider type,
    identical for every instance of it. After discovery, availability comes from that
    instance; before discovery, the catalogue remains the fallback. The mapping
    the instance returned when it described itself travels back on the call context.
    Nothing else can carry it: the provider is built fresh per operation, and the family
    is not in the catalogue it shipped.

    That mapping travels for families the plugin *does* know as well. It is not there to
    replace the plugin's own -- how a provider reaches a family and what key its rows are
    stored under are the plugin's to decide -- but a custom field, or a property a later
    release added, exists on one instance and not the next, and only the instance can say
    so. The platform already merges both halves into the object type it publishes; this
    is the same union on the read side, and the provider settles any disagreement.

    ``projected`` names the families a binding writes the platform's devices and sites
    from. Those are read here even though device and site normally are not, and even
    where the provider config's selection does not list them -- because a projecting
    provider has no other read, and the selection cannot name device or site in the
    first place. For every other provider the two stay out, exactly as before: they were
    already read through the platform's own contract, and reading them twice is the
    defect projection exists to remove.

    Each type runs in its own transaction, committed when it succeeds and rolled
    back when it fails, so one failing type leaves the others fresh and its own
    rows exactly as the previous sync left them (never stale-marked on the
    strength of a listing that did not complete). The caller must have
    committed the device/site work before this runs, for the same reason. A
    provider error or a descriptor the provider does not own is recorded per
    type in the outcome's ``failures``; the sync deadline is not, because a
    budget that ran out is the whole run's failure, not one type's.
    """
    outcome = GenericSyncOutcome()
    mappings = discovered or {}
    schemas = query_schemas or {}
    # Sorted: a stable order makes the partial message and the logs repeatable.
    plans = read_plans or {}
    object_types = (
        _supported_object_types(provider) | set(mappings)
        if available_types is None
        else available_types
    ) | projected
    if enabled_object_types is not None:
        deselected = {
            object_type
            for object_type in object_types
            if (
                object_type not in projected
                and object_type not in enabled_object_types
                and object_type not in {"device", "site"}
            )
        }
        if deselected:
            await _guard_sync(db, provider_id, config_version, claim_token)
            outcome.stale += await mark_object_types_stale(db, provider_id, deselected, seen_at)
            await db.commit()
            object_types.difference_update(deselected)
    for object_type in sorted(object_types):
        plan = plans.get(object_type) or ReadPlan(
            object_type=object_type, since=None, marks_stale=True
        )
        if object_type in ("device", "site") and object_type not in projected:
            # A provider that answers for its devices and sites separately has already
            # had them read, through the platform's own contract. Reading them here too
            # would store each one a second time, which is the defect projection exists
            # to remove -- so they are skipped unless a binding says this *is* the read.
            continue
        ctx = ProviderCallContext(
            provider_id=provider_id,
            operation=f"auto_sync_objects:{object_type}",
            query_hash=query_hash,
            config_version=config_version,
            # For every family this instance described, catalogue family or not. A
            # family the plugin never knew can only be read from this; a family it does
            # know still gains what only the instance can say -- its custom fields, and
            # whatever its release added to a family the plugin's catalogue predates.
            # The platform does not decide which half wins: the provider does, and it
            # keeps its own paths where the two disagree.
            object_mapping=mappings.get(object_type),
            object_query_schema=schemas.get(object_type, {}),
            # Where this family's last pass got to, when the platform is entitled to
            # resume from it. `None` is a full read, which is what every provider that
            # cannot answer "what changed" does and what every provider does on the
            # schedule that catches deletions.
            since=plan.since,
        )
        family_added = 0
        family_updated = 0
        family_unchanged = 0
        family_restored = 0
        family_stale = 0
        try:
            # Third-party providers compiled against the previous SDK contract may
            # implement ``list_objects`` without inheriting the SDK base class. Keep
            # those structural implementations working while allowing newer providers
            # to stream a family page by page.
            page_reader = getattr(provider, "iter_object_pages", None)
            if page_reader is None:
                pages = _legacy_object_pages(provider, object_type, ctx)
            else:
                pages = page_reader(object_type, context=ctx)
            iterator = pages.__aiter__()
            seen_external_ids: set[str] = set()
            marker: str | None = None
            while True:
                try:
                    next_page = _next_object_page(iterator)
                    objects = await (deadline.run(next_page) if deadline is not None else next_page)
                except StopAsyncIteration:
                    break
                for obj in objects:
                    if obj.provider_id != provider_id:
                        raise ValueError(
                            f"provider returned {object_type} descriptor for a different provider_id"
                        )
                    external_id = (obj.external_id or "").strip()
                    if not external_id:
                        raise ValueError("provider object missing stable external_id")
                    if external_id in seen_external_ids:
                        raise ValueError("provider response contains duplicate external ids")
                    seen_external_ids.add(external_id)
                page_marker = highest_marker(objects)
                if page_marker is not None and (marker is None or page_marker > marker):
                    marker = page_marker
                result = await materialize_objects(object_type, objects, db)
                restored = await restore_objects(db, result.object_ids, seen_at)
                family_added += result.created_count
                family_updated += result.updated_count
                family_unchanged += result.unchanged_count
                family_restored += restored
            await _guard_sync(db, provider_id, config_version, claim_token)
            if plan.marks_stale:
                # Only a read that saw everything may conclude a row has gone. Absence
                # from a delta listing means "did not change", so staling on one would
                # mark the whole family except the handful of records that moved.
                stale = await mark_objects_stale(db, provider_id, object_type, seen_at)
                if object_type not in projected:
                    family_stale += stale
            if object_type in projected:
                # Stored source rows may commit independently, but their checkpoint
                # must wait for projection. A retry then replays every unprojected row.
                outcome.pending_checkpoints[object_type] = (plan, marker)
            else:
                await record_pass(
                    db,
                    provider_id=provider_id,
                    org_id=org_id,
                    plan=plan,
                    marker=marker,
                    now=seen_at,
                )
            await db.commit()
            outcome.changed_external_ids[object_type] = seen_external_ids
            if plan.marks_stale:
                outcome.full_object_types.add(object_type)
            if object_type not in projected:
                outcome.added += family_added
                outcome.updated += family_updated
                outcome.unchanged += family_unchanged
                outcome.restored += family_restored
                outcome.stale += family_stale
        except SyncDeadlineExceeded:
            await db.rollback()
            raise
        except InventoryProviderError as exc:
            await db.rollback()
            outcome.failures[object_type] = _failure_detail(exc.envelope)
            logger.warning(
                "inventory_provider_sync_object_type_failed",
                extra={
                    **_provider_error_log_extra(exc.envelope, trigger_source=trigger_source),
                    "object_type": object_type,
                },
            )
        except ValueError as exc:
            await db.rollback()
            outcome.failures[object_type] = {
                "code": ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value,
                "message": str(exc),
                "retryable": False,
                "cause_chain": [type(exc).__name__],
                "safe_details": {},
            }
            logger.warning(
                "inventory_provider_sync_object_type_validation_failed",
                extra={
                    "provider_id": provider_id,
                    "provider_type": provider_type,
                    "trigger_source": trigger_source,
                    "operation": f"auto_sync_objects:{object_type}",
                    "object_type": object_type,
                    "code": ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value,
                    "error_message": str(exc),
                    "retryable": False,
                    "cause_chain": [type(exc).__name__],
                },
            )
    return outcome


async def release_expired_sync_claims(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    include_unleased: bool = False,
) -> list[str]:
    """Release sync claims whose lease has expired; returns the provider ids released.

    Inventory provider syncs run inside API request and maintenance-job code
    paths, so a process that dies mid-sync leaves its claim held. The lease is
    the release: once it has expired, the holder is gone, and the provider is
    marked failed with ``next_sync_at = now`` so the next tick retries it at
    once instead of parking it for an interval. Its open history rows are closed
    as interrupted.

    ``include_unleased`` also releases ``running`` rows that carry no lease at
    all. Those predate the lease column; startup passes it, because no process
    can hold a claim across a restart, and the tick never does, because a
    running row without a lease could be a live run from an older replica.
    """
    released_at = _as_utc(now or datetime.now(UTC))
    predicate = _lease_expired_predicate(released_at)
    if include_unleased:
        predicate = or_(
            predicate,
            and_(
                InventoryProviderConfig.last_sync_status == "running",
                InventoryProviderConfig.sync_lease_expires_at.is_(None),
            ),
        )
    provider_rows = (
        (await db.execute(select(InventoryProviderConfig).where(predicate))).scalars().all()
    )
    if not provider_rows:
        return []

    released_ids = sorted(row.id for row in provider_rows)
    history_rows = (
        (
            await db.execute(
                select(InventorySyncHistory).where(
                    InventorySyncHistory.provider_config_id.in_(released_ids),
                    InventorySyncHistory.status == "running",
                )
            )
        )
        .scalars()
        .all()
    )
    for history in history_rows:
        _mark_history_interrupted(history, released_at)

    for row in provider_rows:
        interval_seconds = int(getattr(row, "sync_interval_seconds", 0) or 0)
        row.last_sync_at = released_at
        row.last_sync_status = "error"
        row.last_sync_error = INTERRUPTED_SYNC_ERROR
        row.next_sync_at = released_at if interval_seconds > 0 else None
        row.sync_lease_expires_at = None
        row.sync_claim_token = None
        row.updated_at = released_at

    await db.commit()
    logger.warning(
        "inventory_provider_sync_claims_released",
        extra={
            "provider_ids": released_ids,
            "count": len(released_ids),
            "released_at": released_at.isoformat(),
            "include_unleased": include_unleased,
        },
    )
    return released_ids


async def run_provider_sync(
    db: AsyncSession,
    *,
    provider_id: str,
    trigger_source: TriggerSource,
    deadline: SyncDeadline | None = None,
) -> SyncResult:
    """Run a full provider sync, persisting status and history.

    On success, ``inventory_provider_configs`` is updated with
    ``last_sync_at``, ``last_sync_status='ok'``, ``last_sync_error=NULL``,
    and ``next_sync_at = now() + sync_interval_seconds`` when the interval
    is positive.

    On failure, identity-row changes are rolled back; the history row and
    config error fields are written in a separate transaction, and
    ``next_sync_at`` follows the retry backoff (see :func:`_next_sync_at`).

    The provider calls run under ``deadline`` (from settings when not given);
    the claim is leased for that long plus a grace, so a run that dies holds
    its provider for at most one deadline.
    """
    started_at = datetime.now(UTC)
    deadline = deadline if deadline is not None else SyncDeadline.from_settings()

    config, claim_token = await _claim_provider(
        db, provider_id, now=started_at, lease=deadline.lease()
    )

    # Everything this sync materializes (sites, devices, inventory objects,
    # history) belongs to the provider's destination organization. Syncs run
    # outside any request, so activate that org for the tenancy flush guard
    # instead of threading org_id through every constructor below.
    org_token = current_org_id.set(config.org_id)
    try:
        return await _run_provider_sync_scoped(
            db,
            config=config,
            provider_id=provider_id,
            trigger_source=trigger_source,
            started_at=started_at,
            claim_token=claim_token,
            deadline=deadline,
        )
    finally:
        current_org_id.reset(org_token)


async def _run_provider_sync_scoped(
    db: AsyncSession,
    *,
    config: InventoryProviderConfig,
    provider_id: str,
    trigger_source: TriggerSource,
    started_at: datetime,
    claim_token: str,
    deadline: SyncDeadline,
) -> SyncResult:
    history = await _create_history_row(
        db,
        provider_config_id=provider_id,
        trigger_source=trigger_source,
        started_at=started_at,
    )
    history_pk = history.id
    history_id = str(history_pk)
    provider_type = str(getattr(config, "provider_type", ""))
    config_version = int(getattr(config, "config_version", 1) or 1)
    interval_seconds = int(getattr(config, "sync_interval_seconds", 0) or 0)
    failures_before = int(getattr(config, "sync_failure_count", 0) or 0)
    # Read here with the rest, while the claimed row is still attached: the commit below
    # detaches it, and reading these afterwards would either raise or silently refresh.
    delta_enabled = bool(getattr(config, "delta_sync_enabled", False))
    # No `or` fallback: zero is a meaningful value here -- "reconcile every pass" -- and
    # the usual `x or default` idiom would silently turn it into a day.
    configured_reconcile = getattr(config, "full_reconcile_interval_seconds", None)
    full_reconcile_interval = timedelta(
        seconds=86400 if configured_reconcile is None else int(configured_reconcile)
    )
    org_id = getattr(config, "org_id", None)
    # The object-type selection this run applies: what it claimed, replaced by a
    # fresh read right before the generic pass so an edit committed during the
    # device/site work is applied rather than missed for a whole run. An edit
    # that lands after that read is caught by the final bookkeeping, which
    # leaves the provider due instead of scheduling it an interval out. Read
    # here, while the claimed row is still loaded, not after the commit below.
    claimed_object_types = getattr(config, "object_types", None)
    object_types_applied: list[str] | None = (
        None if claimed_object_types is None else list(claimed_object_types)
    )
    await _close_orphaned_history(db, provider_id, now=started_at, keep=history_pk)
    await db.commit()

    counts = SyncCounts()
    error_message: str | None = None
    error_detail: dict[str, Any] | None = None
    error_code: str | None = None
    retryable: bool | None = None
    status: SyncStatus = "running"

    try:
        provider = await get_provider(db, provider_id)
        discovered_version = await ensure_provider_discovery(
            db,
            provider_id=provider_id,
            provider=provider,
            expected_config_version=config_version,
        )
        if discovered_version is not None:
            config_version = discovered_version
        query_hash = hashlib.sha256(b"").hexdigest()
        site_ctx = ProviderCallContext(
            provider_id=provider_id,
            operation="auto_sync_sites",
            query_hash=query_hash,
            config_version=config_version,
        )
        device_ctx = ProviderCallContext(
            provider_id=provider_id,
            operation="auto_sync_devices",
            query_hash=query_hash,
            config_version=config_version,
        )
        # Providers declare which resources they serve. Generic-only providers
        # correctly raise "not supported" for device/site, so
        # only drive those paths when declared. Providers that omit
        # ``supported_resources`` keep the legacy device + site behavior.
        supported_types = _supported_object_types(provider)
        discovered = await discovered_object_types(db, provider_id=provider_id)
        discovered_mappings = {
            object_type: mapping for object_type, (_spec, mapping) in discovered.items()
        }
        checked_at = await db.scalar(
            select(InventoryProviderConfig.discovery_checked_at).where(
                InventoryProviderConfig.id == provider_id
            )
        )
        available_types = effective_object_types(
            supported_types,
            set(discovered_mappings),
            discovered=checked_at is not None or bool(discovered),
        )
        discovered_query_schemas = {
            object_type: dict(spec.query_schema)
            for object_type, (spec, _mapping) in discovered.items()
        }

        # A provider that has bound families onto devices and sites does not answer for
        # them separately: they arrive as object families and are projected from the
        # stored rows afterwards. Asking twice is what let one NetBox site become two
        # platform rows, so the second read goes rather than being reconciled.
        bindings = await provider_bindings(db, provider_id=provider_id)
        configured_bindings = getattr(provider, "configured_projection_bindings", None)
        if bindings and callable(configured_bindings):
            # Discovery says which families the instance serves; mutable provider
            # settings still come from the provider built for this sync. NetBox uses
            # this hook so editing its tree, status, tags, or credentials takes effect
            # without another expensive schema discovery.
            refreshed_bindings = configured_bindings(discovered_mappings)
            if refreshed_bindings is not None:
                bindings = list(refreshed_bindings)

        # Per target, not per provider. A binding says "this table is written from stored
        # rows"; it says nothing about the other table. Reading `any binding at all` would
        # switch off the device read for a provider that only bound its sites -- and then
        # stale every device it has, on the strength of a listing that never ran.
        projects_devices = any(binding.target == "device" for binding in bindings)
        projects_sites = any(binding.target == "site" for binding in bindings)
        projects = projects_devices or projects_sites
        syncs_devices = not projects_devices and (
            not supported_types or "device" in supported_types
        )
        syncs_sites = not projects_sites and (not supported_types or "site" in supported_types)
        seen_at = datetime.now(UTC)
        if syncs_devices or syncs_sites:
            sites = await deadline.run(provider.list_sites(context=site_ctx)) if syncs_sites else []
            descriptors = (
                await deadline.run(provider.query_devices(expr="", context=device_ctx))
                if syncs_devices
                else []
            )
            await _guard_sync(db, provider_id, config_version, claim_token)
            materialized = await materialize_device_descriptors(
                descriptors,
                db,
                sites=sites,
                selector_type="provider_auto_sync",
                selector_index=0,
                provider_id=provider_id,
            )
            counts.items_added = materialized.created_count
            counts.items_updated = materialized.updated_count
            counts.items_unchanged = materialized.unchanged_count
            counts.sites_added = materialized.site_created_count
            counts.sites_updated = materialized.site_updated_count
            counts.devices_maintenance_changed = materialized.devices_maintenance_changed
            counts.devices_maintenance_by_state = materialized.devices_maintenance_by_state
            if syncs_devices:
                counts.items_restored = await _restore_and_touch(
                    db, provider_id, materialized.device_ids, seen_at
                )
                counts.items_stale = await _mark_missing_stale(db, provider_id, seen_at)
            # Sites are materialized from the site listing AND from every device's
            # nested site, so a device-only provider still touches sites and its
            # rows must not go stale. Touching is therefore driven by what was
            # materialized; only a provider that actually enumerates sites has the
            # authority to declare one missing.
            counts.sites_restored = await _restore_and_touch_sites(
                db, provider_id, materialized.site_ids, seen_at
            )
            if syncs_sites:
                counts.sites_stale = await _mark_missing_sites_stale(db, provider_id, seen_at)
        # Devices and sites are one unit of work and commit on their own; every
        # object type after them is its own transaction, so a type that fails
        # cannot roll back devices that already materialized.
        await db.commit()
        object_types_applied = await _stored_object_types(db, provider_id)
        # Decided once, before any family is read, so the log and the outcome describe
        # one coherent decision rather than each type deciding for itself mid-pass.
        read_plans = await plan_reads(
            db,
            provider,
            provider_id=provider_id,
            object_types=sorted(
                available_types | frozenset(binding.object_type for binding in bindings)
            ),
            delta_enabled=delta_enabled,
            full_reconcile_interval=full_reconcile_interval,
            now=seen_at,
        )
        objects = await _sync_generic_object_types(
            provider,
            db,
            provider_id=provider_id,
            config_version=config_version,
            seen_at=seen_at,
            query_hash=query_hash,
            deadline=deadline,
            provider_type=provider_type,
            trigger_source=trigger_source,
            enabled_object_types=object_types_applied,
            discovered=discovered_mappings,
            available_types=available_types,
            query_schemas=discovered_query_schemas,
            projected=frozenset(binding.object_type for binding in bindings),
            read_plans=read_plans,
            org_id=org_id,
            claim_token=claim_token,
        )
        counts.items_added += objects.added
        counts.items_updated += objects.updated
        counts.items_unchanged += objects.unchanged
        counts.items_restored += objects.restored
        counts.items_stale += objects.stale
        projection_failures: dict[str, dict[str, Any]] = {}
        projects_devices_full = projects_devices and all(
            binding.object_type in objects.full_object_types
            for binding in bindings
            if binding.target == "device"
        )
        projects_sites_full = projects_sites and any(
            binding.object_type in objects.full_object_types
            for binding in bindings
            if binding.target == "site"
        )
        if projects:
            await _guard_sync(db, provider_id, config_version, claim_token)
            # Last, and from the rows the loop above just committed: a device names its
            # site, so both tables are written in one pass from one set of objects.
            projected = await project_bound_families(
                db,
                provider_id=provider_id,
                bindings=bindings,
                seen_at=seen_at,
                object_external_ids=objects.changed_external_ids,
            )
            # Skipped rows are not failures. An object with no management address is
            # the source being accurate about something that is not a device, and one
            # such row must not report every run as partial for as long as it exists.
            # They are counted in the projection log; only rows that should have
            # projected and could not reach the run's status.
            for object_type, failures in projected.failed.items():
                sample = ", ".join(failures.external_ids)
                more = failures.count - len(failures.external_ids)
                projection_failures[f"projection:{object_type}"] = {
                    "code": ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value,
                    "message": (
                        f"{failures.count} {object_type} object(s) could not be projected: "
                        f"{sample}{f' and {more} more' if more > 0 else ''}"
                    ),
                    "retryable": False,
                    "cause_chain": [],
                    "safe_details": {
                        "failed": failures.count,
                        "external_ids": list(failures.external_ids),
                    },
                }
            counts.items_stale += projected.stale
            if projected.result is not None:
                counts.items_added += projected.result.created_count
                counts.items_updated += projected.result.updated_count
                counts.items_unchanged += projected.result.unchanged_count
                counts.sites_added += projected.result.site_created_count
                counts.sites_updated += projected.result.site_updated_count
                counts.devices_maintenance_changed += projected.result.devices_maintenance_changed
                for state, changed in projected.result.devices_maintenance_by_state.items():
                    counts.devices_maintenance_by_state[state] = (
                        counts.devices_maintenance_by_state.get(state, 0) + changed
                    )
                counts.items_restored += await _restore_and_touch(
                    db, provider_id, projected.result.device_ids, seen_at
                )
                # Only the table this pass actually enumerated. Declaring a row missing
                # is a claim that the source no longer has it, and a provider that bound
                # only its sites has said nothing at all about its devices.
                if projects_devices_full:
                    counts.items_stale += await _mark_missing_stale(db, provider_id, seen_at)
                counts.sites_restored += await _restore_and_touch_sites(
                    db, provider_id, projected.result.site_ids, seen_at
                )
                if projects_sites_full:
                    counts.sites_stale += await mark_unbacked_sites_stale(
                        db, provider_id=provider_id, bindings=bindings
                    )
            for object_type, (plan, marker) in objects.pending_checkpoints.items():
                # A family with a failed row keeps its old checkpoint, so the next
                # pass reads that row again and projects it once it is repaired. A
                # skipped row is not retried: nothing about it will change on a
                # re-read, and withholding the checkpoint for it would leave a delta
                # provider reading in full for ever over one PDU without an address.
                if object_type not in projected.failed:
                    await record_pass(
                        db,
                        provider_id=provider_id,
                        org_id=org_id,
                        plan=plan,
                        marker=marker,
                        now=seen_at,
                    )
            await db.commit()
        failures = {**objects.failures, **projection_failures}
        if failures:
            status = "partial"
            error_detail = failures
            error_code = "partial"
            retryable = any(bool(detail.get("retryable")) for detail in failures.values())
            error_message = "partial: " + "; ".join(
                f"{object_type}: {detail['code']}"
                for object_type, detail in sorted(failures.items())
            )
        else:
            status = "ok"
    except SyncSupersededError as exc:
        await db.rollback()
        status = "error"
        error_code = ProviderErrorCode.UNAVAILABLE.value
        error_message = f"{error_code}: {exc}"
        retryable = True
        logger.info(
            "inventory_provider_sync_configuration_changed", extra={"provider_id": provider_id}
        )
    except InventoryProviderError as exc:
        await db.rollback()
        status = "error"
        envelope_payload = exc.envelope.to_dict()
        error_message = f"{envelope_payload['code']}: {envelope_payload['message']}"
        error_code = str(envelope_payload["code"])
        retryable = bool(envelope_payload["retryable"])
        logger.warning(
            "inventory_provider_sync_failed",
            extra=_provider_error_log_extra(exc.envelope, trigger_source=trigger_source),
        )
    except ValueError as exc:
        await db.rollback()
        status = "error"
        error_message = f"{ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value}: {exc}"
        error_code = ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value
        retryable = False
        logger.warning(
            "inventory_provider_sync_validation_failed",
            extra={
                "provider_id": provider_id,
                "provider_type": provider_type,
                "trigger_source": trigger_source,
                "operation": "sync_validation",
                "code": ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value,
                "error_message": str(exc),
                "retryable": False,
                "cause_chain": [type(exc).__name__],
            },
        )
    except SyncDeadlineExceeded as exc:
        await db.rollback()
        status = "error"
        error_message = f"timeout: {exc}"
        error_code = "timeout"
        retryable = True
        logger.warning(
            "inventory_provider_sync_timed_out",
            extra={
                "provider_id": provider_id,
                "provider_type": provider_type,
                "trigger_source": trigger_source,
                "operation": "provider_sync",
                "deadline_seconds": int(exc.budget_seconds),
            },
        )
    except Exception as exc:
        await db.rollback()
        status = "error"
        # The type name and nothing else: the message of an arbitrary exception
        # can carry a URL or a token, and this string lands on the provider page.
        # The type alone is what turns "INTERNAL_ERROR" into a diagnosable
        # failure (asyncpg's bind-limit error read as exactly that literal).
        error_message = f"INTERNAL_ERROR: {type(exc).__name__}"
        error_code = "internal_error"
        retryable = False
        logger.exception(
            "inventory_provider_sync_unexpected_error",
            extra={
                "provider_id": provider_id,
                "provider_type": provider_type,
                "trigger_source": trigger_source,
                "operation": "provider_sync",
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            },
        )

    finished_at = datetime.now(UTC)
    duration_ms = int((finished_at - started_at).total_seconds() * 1000)

    # Update history + config status in a final transaction.
    failures = 0 if status == "ok" else failures_before + 1
    next_sync_at = _next_sync_at(finished_at, interval_seconds, failures)
    current = (
        await db.execute(
            select(
                InventoryProviderConfig.config_version,
                InventoryProviderConfig.object_types,
            )
            .where(InventoryProviderConfig.id == provider_id)
            .with_for_update()
        )
    ).one_or_none()
    if (
        current is None
        or current.config_version != config_version
        or current.object_types != object_types_applied
    ):
        # The config was edited under this run: the types it just applied are
        # not the ones the provider is now configured for. The update route
        # cleared ``next_sync_at`` to have that reconciled at once, and this
        # run's own schedule must not swallow that.
        next_sync_at = None
    await db.execute(
        update(InventorySyncHistory)
        .where(InventorySyncHistory.id == history_pk)
        .values(
            status=status,
            finished_at=finished_at,
            duration_ms=duration_ms,
            items_added=counts.items_added,
            items_updated=counts.items_updated,
            items_unchanged=counts.items_unchanged,
            items_stale=counts.items_stale,
            items_restored=counts.items_restored,
            sites_added=counts.sites_added,
            sites_updated=counts.sites_updated,
            sites_stale=counts.sites_stale,
            sites_restored=counts.sites_restored,
            error_message=error_message,
            error_detail=error_detail,
            error_code=error_code,
            retryable=retryable,
        )
    )
    # Guarded by the claim token: if the lease expired and another run took the
    # provider over, this run's data was already superseded, and its status
    # must not overwrite the successor's. The history row above is still ours.
    config_update = await db.execute(
        update(InventoryProviderConfig)
        .where(InventoryProviderConfig.id == provider_id)
        .where(InventoryProviderConfig.sync_claim_token == claim_token)
        .values(
            last_sync_at=finished_at,
            last_sync_status=status,
            last_sync_error=error_message,
            next_sync_at=next_sync_at,
            sync_failure_count=failures,
            sync_lease_expires_at=None,
            sync_claim_token=None,
        )
    )
    if int(getattr(config_update, "rowcount", 0) or 0) == 0:
        logger.warning(
            "inventory_provider_sync_superseded",
            extra={
                "provider_id": provider_id,
                "provider_type": provider_type,
                "trigger_source": trigger_source,
                "history_id": history_id,
                "status": status,
            },
        )
    await db.commit()

    return SyncResult(
        history_id=history_id,
        provider_id=provider_id,
        status=status,
        counts=counts,
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
        error_message=error_message,
        error_detail=error_detail,
    )
