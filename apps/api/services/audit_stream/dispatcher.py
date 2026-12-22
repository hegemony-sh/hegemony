# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit stream dispatcher: sends the audit log to every enabled sink, in order.

Every API instance runs :func:`run_dispatcher_loop`; only the instance holding
the lease in ``audit_stream_lease`` sends. Each pass it:

1. renews (or takes over) the lease, and stops if another instance holds it;
   passes come at least every third of the lease, so it is renewed while
   sends are in flight;
2. numbers newly committed entries (the sequencer the export uses too);
3. for each enabled sink that is due and has no send in flight, starts a
   task that reads the entries after its checkpoint (``delivered_seq``),
   formats them and hands one batch to the sink's transport. Each sink runs
   on its own, so a slow receiver holds up no other sink: a sink whose batch
   left entries behind wakes the loop for its next one.

Delivery is at least once. The checkpoint moves only by what the receiver
confirmed (``BatchAck.accepted``, or ``accepted`` on a delivery error), so a
crash between sending and recording resends a batch, never skips one. Events
carry the entry's ``id`` for the receiver to drop duplicates by, and ``seq``.

A failure that may pass (``RetryableDeliveryError``, a timeout, any other
exception) puts the sink in ``retrying`` and waits an exponential backoff, at
least what the receiver asked for. A ``PermanentDeliveryError`` puts it in
``failing``: the dispatcher stops sending to it until an administrator changes
the sink, and records an ``audit_stream.sink_failing`` entry. When retention
has deleted entries a sink never received (past
``HEGEMONY_AUDIT_STREAM_MAX_HOLD_DAYS``), the dispatcher records an
``audit_stream.gap`` entry naming the missing range and moves on.

Sending happens outside any database transaction; the checkpoint update is
conditional on the checkpoint not having moved meanwhile, so an edit an
administrator saved during a send is never overwritten.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from hegemony_audit_sink_sdk import (
    AuditEvent,
    AuditEventBatch,
    AuditSinkContext,
    AuditSinkServices,
    BatchAck,
    PermanentDeliveryError,
    RetryableDeliveryError,
)
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core import get_settings
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType, AuditSinkStatus

from ...audit import emit_audit_log
from ...audit_context import bind_audit_context, system_audit_context
from ...models import AuditLog, AuditSink, AuditStreamLease
from ..audit_sequence import highest_audit_seq, sequence_audit_entries
from ..maintenance import get_rowcount
from . import metrics, registry
from .events import CONTENT_TYPES, build_event
from .services import PlatformSinkServices

logger = logging.getLogger(__name__)

LEASE_ROW_ID = 1
#: The actor of the entries the dispatcher writes itself (``system:audit_stream``).
SYSTEM_ACTOR_KIND = "audit_stream"
#: First retry delay in seconds; each further failure doubles it, up to the maximum.
BASE_BACKOFF_SECONDS = 2.0
#: Longest error text kept on a sink.
MAX_ERROR_CHARS = 500
#: Longest the shutdown waits to give the lease up; it expires on its own after that.
LEASE_RELEASE_TIMEOUT_SECONDS = 5.0
#: Longest a pass waits for the metrics read; the figures then stay as they were.
METRICS_READ_TIMEOUT_SECONDS = 5.0


def default_holder() -> str:
    """This process's name in the lease: host name, process id and a random part."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


def lease_renew_interval() -> float:
    """Longest wait between passes, which renew the lease: a third of it."""
    return get_settings().audit_stream_lease_seconds / 3


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def backoff_seconds(failures: int, *, retry_after: float | None = None) -> float:
    """Delay before the next attempt after ``failures`` failures in a row.

    Exponential from :data:`BASE_BACKOFF_SECONDS`, capped at
    ``HEGEMONY_AUDIT_STREAM_MAX_BACKOFF_SECONDS``, with up to 20% jitter so
    many sinks failing together do not retry in step; never shorter than
    ``retry_after``.
    """
    cap = float(get_settings().audit_stream_max_backoff_seconds)
    # Clamp the exponent: 2.0 ** 1024 overflows a float long before the cap applies.
    exponent = min(max(0, failures - 1), 32)
    delay = min(cap, BASE_BACKOFF_SECONDS * (2.0**exponent))
    delay *= 1 + random.uniform(-0.2, 0.2)  # noqa: S311 - jitter, not security
    if retry_after is not None:
        delay = max(delay, retry_after)
    return max(0.0, delay)


async def acquire_lease(db: AsyncSession, holder: str, *, now: datetime | None = None) -> bool:
    """Take or renew the dispatcher lease for ``holder``; ``False`` when another holds it.

    The caller commits. The row is created on first use.
    """
    now = now or _now()
    expires = now + timedelta(seconds=get_settings().audit_stream_lease_seconds)
    row = (
        await db.execute(
            select(AuditStreamLease).where(AuditStreamLease.id == LEASE_ROW_ID).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(AuditStreamLease(id=LEASE_ROW_ID, holder=holder, expires_at=expires))
        await db.flush()
        return True
    current_expiry = _aware(row.expires_at)
    if row.holder not in (None, holder) and current_expiry is not None and current_expiry > now:
        return False
    row.holder = holder
    row.expires_at = expires
    return True


async def release_lease(db: AsyncSession, holder: str) -> None:
    """Give the lease up at shutdown so another instance takes over at once."""
    await db.execute(
        update(AuditStreamLease)
        .where(AuditStreamLease.id == LEASE_ROW_ID, AuditStreamLease.holder == holder)
        .values(holder=None, expires_at=None)
    )


@dataclass(frozen=True, slots=True)
class _SinkSnapshot:
    id: UUID
    name: str
    sink_type: str
    event_format: str
    config: dict[str, Any]
    delivered_seq: int
    status: str
    consecutive_failures: int
    revision: int

    @classmethod
    def of(cls, sink: AuditSink) -> _SinkSnapshot:
        return cls(
            id=sink.id,
            name=sink.name,
            sink_type=sink.sink_type,
            event_format=sink.event_format,
            config=dict(sink.config or {}),
            delivered_seq=sink.delivered_seq,
            status=sink.status,
            consecutive_failures=sink.consecutive_failures,
            revision=sink.revision,
        )


def _unchanged(sink: _SinkSnapshot) -> tuple[Any, ...]:
    """The sink still has the checkpoint and the administrator revision it was read with.

    Every update the dispatcher makes is conditional on this: an instance that
    lost the lease cannot move the checkpoint back, and the outcome of a send
    started before an administrator's change (which raises ``revision``)
    cannot overwrite that change.
    """
    return (
        AuditSink.id == sink.id,
        AuditSink.delivered_seq == sink.delivered_seq,
        AuditSink.revision == sink.revision,
    )


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """What one delivery attempt did, for the loop and for tests."""

    sink_id: UUID
    sent: int = 0
    accepted: int = 0
    more: bool = False
    gap: tuple[int, int] | None = None
    error: str | None = None
    permanent: bool = False


def _short(message: str) -> str:
    message = " ".join(message.split())
    return message if len(message) <= MAX_ERROR_CHARS else message[: MAX_ERROR_CHARS - 1] + "…"


class AuditStreamDispatcher:
    """One pass at a time of the audit stream; see the module docstring."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        holder: str | None = None,
        services: AuditSinkServices | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.holder = holder or default_holder()
        self._services: AuditSinkServices = services or PlatformSinkServices(session_factory)
        self._in_flight: dict[UUID, asyncio.Task[DeliveryResult]] = {}
        #: Set by a send that left entries behind, so the loop does not wait.
        self.wake = asyncio.Event()
        #: When the metrics' sink snapshot was last read (``time.monotonic``).
        self._status_read_at: float | None = None

    async def run_once(self) -> bool:
        """One pass: renew the lease, number new entries, start sends for due sinks.

        Each due sink without a send in flight gets its own task, so a slow
        receiver holds up only its own sink: the others start their next batch
        as soon as their last one is recorded (the task sets :attr:`wake` when
        it has more to send). Returns ``True`` when entries were numbered, so
        the loop runs again at once. :meth:`wait_idle` awaits the sends.
        """
        async with self._session_factory() as db:
            leader = await acquire_lease(db, self.holder)
            await db.commit()
        if not leader:
            self.publish_follower()
            if self._in_flight:
                # Another instance sends now; stop ours to keep duplicates rare.
                logger.warning("The audit stream lease passed to another instance")
                await self.cancel_sends()
            return False

        async with self._session_factory() as db:
            query = select(AuditSink).where(
                AuditSink.enabled.is_(True),
                AuditSink.status != AuditSinkStatus.FAILING.value,
                or_(
                    AuditSink.next_attempt_at.is_(None),
                    AuditSink.next_attempt_at <= _now(),
                ),
            )
            if self._in_flight:
                query = query.where(AuditSink.id.not_in(list(self._in_flight)))
            sinks = (await db.execute(query.order_by(AuditSink.name))).scalars().all()
            snapshots = [_SinkSnapshot.of(sink) for sink in sinks]
            numbered = 0
            if snapshots or self._in_flight:
                numbered = await sequence_audit_entries(db)
                # Numbering may have waited on the sequencer lock (an export, a
                # retention pass) past the lease; send only while still holding it.
                leader = await acquire_lease(db, self.holder)
            await db.commit()
        if not leader:
            self.publish_follower()
            logger.warning("The audit stream lease passed to another instance while numbering")
            await self.cancel_sends()
            return False
        metrics.confirm_leader(get_settings().audit_stream_lease_seconds)
        # Start the sends while the lease just confirmed still holds; the
        # metrics read comes after them and is bounded, so it can neither let
        # the lease pass before a send starts nor stall the next renewal.
        for snapshot in snapshots:
            self._in_flight[snapshot.id] = asyncio.create_task(
                self._send(snapshot), name=f"audit-sink-{snapshot.name}"
            )
        await self._refresh_metrics()
        return numbered > 0

    def publish_follower(self) -> None:
        """Stop reporting this instance as lease holder."""
        metrics.publish(leader=False)
        self._status_read_at = None

    async def _refresh_metrics(self, *, force: bool = False) -> None:
        """Hand the gauges this lease holder's view of every sink, at most every 15 s."""
        now = time.monotonic()
        if (
            not force
            and self._status_read_at is not None
            and now - self._status_read_at < metrics.STATUS_REFRESH_SECONDS
        ):
            return
        try:
            async with asyncio.timeout(METRICS_READ_TIMEOUT_SECONDS), self._session_factory() as db:
                highest = await highest_audit_seq(db)
                # Entries are numbered only while some sink is due, so a sink
                # that is failing or backing off would otherwise hide newer
                # ones; every unnumbered entry is newer than the highest seq.
                unnumbered = (
                    await db.execute(
                        select(func.count()).select_from(AuditLog).where(AuditLog.seq.is_(None))
                    )
                ).scalar_one()
                rows = (
                    await db.execute(
                        select(
                            AuditSink.name,
                            AuditSink.sink_type,
                            AuditSink.enabled,
                            AuditSink.status,
                            AuditSink.delivered_seq,
                        ).order_by(AuditSink.name)
                    )
                ).all()
        except Exception:
            # Metrics never stop delivery; the next pass tries again, and the
            # last figures expire if it keeps failing.
            logger.warning("Could not read the audit sinks for metrics", exc_info=True)
            return
        self._status_read_at = now
        metrics.publish(
            leader=True,
            valid_for=max(
                get_settings().audit_stream_lease_seconds, 2 * metrics.STATUS_REFRESH_SECONDS
            ),
            sinks=[
                metrics.SinkStatus(
                    name=row.name,
                    sink_type=row.sink_type,
                    enabled=row.enabled,
                    status=row.status,
                    lag=max(0, highest - row.delivered_seq) + unnumbered,
                )
                for row in rows
            ],
        )

    async def _send(self, sink: _SinkSnapshot) -> DeliveryResult:
        try:
            result = await self.deliver(sink)
        except Exception:
            logger.exception("Audit stream delivery to %s failed", sink.name)
            result = DeliveryResult(sink_id=sink.id, error="delivery failed")
        finally:
            self._in_flight.pop(sink.id, None)
        if result.more:
            self.wake.set()
        return result

    async def wait_idle(self) -> list[DeliveryResult]:
        """Wait for every send in flight; their results, in no particular order."""
        results: list[DeliveryResult] = []
        while self._in_flight:
            results.extend(await asyncio.gather(*list(self._in_flight.values())))
        return results

    async def cancel_sends(self) -> None:
        """Stop every send in flight; their batches are sent again later."""
        tasks = list(self._in_flight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._in_flight.clear()

    async def deliver(self, sink: _SinkSnapshot) -> DeliveryResult:
        """Send the next batch to one sink and record the outcome."""
        try:
            resolved = registry.resolve(sink.sink_type, sink.config)
        except registry.SinkTypeNotInstalled as exc:
            return await self._record_failure(sink, str(exc), permanent=True)
        except ValueError as exc:  # a preset's build_config refused the config
            return await self._record_failure(sink, f"Configuration refused: {exc}", permanent=True)
        except Exception as exc:
            # Not the documented refusal: the message may carry the config it was
            # handed, so only the type is kept, as for an unexpected send error.
            logger.warning("Audit sink %s preset raised %s", sink.name, type(exc).__name__)
            return await self._record_failure(
                sink, f"Unexpected {type(exc).__name__} from the sink type", permanent=True
            )
        transport = resolved.transport
        if sink.event_format not in transport.formats:
            return await self._record_failure(
                sink,
                f"Sink type '{transport.sink_type}' cannot carry format '{sink.event_format}'",
                permanent=True,
            )

        async with self._session_factory() as db:
            entries = (
                (
                    await db.execute(
                        select(AuditLog)
                        .where(AuditLog.seq > sink.delivered_seq)
                        .order_by(AuditLog.seq.asc())
                        .limit(transport.max_batch_events)
                    )
                )
                .scalars()
                .all()
            )
            if not entries:
                return DeliveryResult(sink_id=sink.id)
            gap: tuple[int, int] | None = None
            first_seq = entries[0].seq or 0
            if first_seq > sink.delivered_seq + 1:
                gap = (sink.delivered_seq + 1, first_seq - 1)
                moved = await self._record_gap(db, sink, gap)
                await db.commit()
                if not moved:
                    return DeliveryResult(sink_id=sink.id)
                # Counted once the checkpoint is committed, so a pass that
                # rolls back and finds the same gap again counts it once.
                metrics.record_missed(sink.name, sink.sink_type, gap[1] - gap[0] + 1)
                sink = dataclasses.replace(sink, delivered_seq=first_seq - 1)
            settings = get_settings()
            events: list[AuditEvent] = []
            size = 0
            for entry in entries:
                if events and entry.seq != events[-1].seq + 1:
                    break  # a hole further on; the next pass records it as a gap
                event = build_event(
                    entry, sink.event_format, instance_id=settings.audit_stream_instance_id
                )
                if events and size + len(event.body) > transport.max_batch_bytes:
                    break
                events.append(event)
                size += len(event.body)
            full = len(entries) == transport.max_batch_events or len(events) < len(entries)

        batch = AuditEventBatch(
            events=tuple(events),
            format=sink.event_format,
            content_type=CONTENT_TYPES[sink.event_format],
        )
        context = AuditSinkContext(
            sink_id=str(sink.id),
            instance_id=settings.audit_stream_instance_id,
            config=resolved.config,
            services=self._services,
        )
        assert transport.send_batch is not None
        try:
            async with asyncio.timeout(settings.audit_stream_send_timeout_seconds):
                ack = await transport.send_batch(context, batch)
        except PermanentDeliveryError as exc:
            return await self._record_failure(
                sink, str(exc), permanent=True, accepted=exc.accepted, sent=len(events), gap=gap
            )
        except RetryableDeliveryError as exc:
            return await self._record_failure(
                sink,
                str(exc),
                accepted=exc.accepted,
                retry_after=exc.retry_after,
                sent=len(events),
                gap=gap,
            )
        except TimeoutError:
            return await self._record_failure(
                sink,
                f"No answer within {settings.audit_stream_send_timeout_seconds:g} seconds",
                sent=len(events),
                gap=gap,
            )
        except Exception as exc:
            # A sink should raise a DeliveryError; anything else may carry what it
            # was handed, so only the exception's type is kept.
            logger.warning("Audit sink %s raised %s", sink.name, type(exc).__name__, exc_info=False)
            return await self._record_failure(
                sink, f"Unexpected {type(exc).__name__} from the sink", sent=len(events), gap=gap
            )
        accepted = ack.accepted if isinstance(ack, BatchAck) else 0
        if accepted <= 0:
            return await self._record_failure(
                sink, "The receiver accepted no events", sent=len(events), gap=gap
            )
        accepted = min(accepted, len(events))
        await self._record_success(sink, accepted, last_seq=events[accepted - 1].seq)
        return DeliveryResult(
            sink_id=sink.id,
            sent=len(events),
            accepted=accepted,
            more=full or accepted < len(events),
            gap=gap,
        )

    async def _record_gap(
        self, db: AsyncSession, sink: _SinkSnapshot, gap: tuple[int, int]
    ) -> bool:
        result = await db.execute(
            update(AuditSink).where(*_unchanged(sink)).values(delivered_seq=gap[1])
        )
        if not get_rowcount(result):
            return False
        with bind_audit_context(system_audit_context(SYSTEM_ACTOR_KIND)):
            await emit_audit_log(
                db,
                event_type="audit_stream.gap",
                action=AuditAction.PRUNE,
                outcome=AuditOutcome.FAILURE,
                resource_type=AuditResourceType.AUDIT_SINK,
                resource_id=str(sink.id),
                resource_name=sink.name,
                org_id=None,
                extra_details={
                    "first_missing_seq": gap[0],
                    "last_missing_seq": gap[1],
                    "missing_count": gap[1] - gap[0] + 1,
                    "reason": "retention deleted entries the sink had not received",
                },
            )
        logger.warning(
            "Audit sink %s missed entries %d-%d: retention deleted them", sink.name, *gap
        )
        return True

    async def _record_success(self, sink: _SinkSnapshot, accepted: int, *, last_seq: int) -> None:
        now = _now()
        async with self._session_factory() as db:
            result = await db.execute(
                update(AuditSink)
                .where(*_unchanged(sink))
                .values(
                    delivered_seq=last_seq,
                    status=AuditSinkStatus.HEALTHY.value,
                    consecutive_failures=0,
                    next_attempt_at=None,
                    last_delivered_at=now,
                )
            )
            await db.commit()
        if get_rowcount(result):
            metrics.record_delivered(sink.name, sink.sink_type, accepted)

    async def _record_failure(
        self,
        sink: _SinkSnapshot,
        message: str,
        *,
        permanent: bool = False,
        accepted: int = 0,
        retry_after: float | None = None,
        sent: int = 0,
        gap: tuple[int, int] | None = None,
    ) -> DeliveryResult:
        now = _now()
        message = _short(message or "Delivery failed")
        failures = sink.consecutive_failures + 1
        accepted = max(0, min(accepted, sent))
        values: dict[str, Any] = {
            "consecutive_failures": failures,
            "last_error": message,
            "last_error_at": now,
        }
        if accepted:
            values["delivered_seq"] = sink.delivered_seq + accepted
            values["last_delivered_at"] = now
        if permanent:
            values["status"] = AuditSinkStatus.FAILING.value
            values["next_attempt_at"] = None
        else:
            values["status"] = AuditSinkStatus.RETRYING.value
            values["next_attempt_at"] = now + timedelta(
                seconds=backoff_seconds(failures, retry_after=retry_after)
            )
        async with self._session_factory() as db:
            result = await db.execute(update(AuditSink).where(*_unchanged(sink)).values(**values))
            if get_rowcount(result) and permanent and sink.status != AuditSinkStatus.FAILING.value:
                with bind_audit_context(system_audit_context(SYSTEM_ACTOR_KIND)):
                    await emit_audit_log(
                        db,
                        event_type="audit_stream.sink_failing",
                        action=AuditAction.UPDATE,
                        outcome=AuditOutcome.FAILURE,
                        resource_type=AuditResourceType.AUDIT_SINK,
                        resource_id=str(sink.id),
                        resource_name=sink.name,
                        org_id=None,
                        extra_details={
                            "error": message,
                            "delivered_seq": values.get("delivered_seq", sink.delivered_seq),
                        },
                    )
            await db.commit()
        # "permanent" means the failure stopped the sink; a sink an admin saved
        # meanwhile was not changed, so the attempt counts as an ordinary one.
        metrics.record_failure(
            sink.name, sink.sink_type, permanent=permanent and bool(get_rowcount(result))
        )
        if accepted and get_rowcount(result):
            metrics.record_delivered(sink.name, sink.sink_type, accepted)
        log = logger.error if permanent else logger.warning
        log(
            "Audit sink %s %s: %s",
            sink.name,
            "is failing" if permanent else f"will retry (failure {failures})",
            message,
        )
        return DeliveryResult(
            sink_id=sink.id,
            sent=sent,
            accepted=accepted,
            gap=gap,
            error=message,
            permanent=permanent,
        )


async def run_dispatcher_loop(
    session_factory: async_sessionmaker[AsyncSession],
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run passes until cancelled (or ``stop_event`` is set), waiting when idle.

    The wait between passes is at most a third of the lease, so the lease is
    renewed while sends are still in flight.
    """
    dispatcher = AuditStreamDispatcher(session_factory)
    stop_event = stop_event or asyncio.Event()
    logger.info("Audit stream dispatcher started as %s", dispatcher.holder)
    try:
        while not stop_event.is_set():
            try:
                more = await dispatcher.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Audit stream pass failed")
                # Whether this instance still holds the lease is unknown, so
                # stop claiming it; the next pass that confirms it says so again.
                dispatcher.publish_follower()
                more = False
            if not more:
                timeout = min(get_settings().audit_stream_poll_seconds, lease_renew_interval())
                await _wait_any(stop_event, dispatcher.wake, timeout=timeout)
            dispatcher.wake.clear()
    finally:
        await dispatcher.cancel_sends()
        metrics.publish(leader=False)
        try:
            # Bounded: a locked row or a stalled connection must not hold up the
            # API's shutdown. The lease then simply expires.
            async with asyncio.timeout(LEASE_RELEASE_TIMEOUT_SECONDS):
                async with session_factory() as db:
                    await release_lease(db, dispatcher.holder)
                    await db.commit()
        except Exception:
            logger.warning("Could not release the audit stream lease", exc_info=True)


async def _wait_any(*events: asyncio.Event, timeout: float) -> None:
    """Return when any of ``events`` is set, or after ``timeout`` seconds."""
    waiters = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
