# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A managed state's lock activity: what happened to its lock and hold, and when.

Every lock taken, released or refused on a state leaves a row in
``tf_state_events``, which the state's page lists for everyone who may view
the state. The same moment is appended to the events of the runs involved
(the run step that acted, and the run whose lock or hold was released), so the
run page shows it next to the step's output. The audit log, which is
admin-only, records the operations with their actor; the router writes those.

Refusals are throttled per state, caller and operation: Terraform and OpenTofu
retry a refused lock every few seconds until their lock timeout, and an entry
per retry would bury everything else. The first refusal in a window is
recorded; the ones that follow are counted, and the count travels with the
next entry about the same caller, which is the lock it finally took or the
next refusal once the window has passed. A refused request's transaction is
rolled back, so refusals are written through a session of their own.

Lock order: the state's transaction holds the state row and must not wait for
the run row (a run's end locks the run first, then the state). So the run
events of an entry are only noted here and appended by :func:`flush_run_notes`
once the caller is past its commit, or, on the run-end paths, once the caller
holds the run row anyway.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.enums import EventKind, TfStateEventKind, TfStateEventOperation
from packages.core.settings import get_settings

from ...models import TfState, TfStateEvent
from ..run_events import append_run_event

logger = logging.getLogger(__name__)

# ``kind``: what happened; ``operation``: what it happened to, or what was
# asked for. The enums in packages.core.enums are the vocabulary (the
# reference docs list them); the rows and the API carry their values.
LOCKED = TfStateEventKind.LOCKED
UNLOCKED = TfStateEventKind.UNLOCKED
RELEASED = TfStateEventKind.RELEASED
REFUSED = TfStateEventKind.REFUSED

LOCK = TfStateEventOperation.LOCK
HOLD = TfStateEventOperation.HOLD
UNLOCK = TfStateEventOperation.UNLOCK
WRITE = TfStateEventOperation.WRITE
READ = TfStateEventOperation.READ

_NOTES_KEY = "tf_state_run_notes"
_MAX_WINDOWS = 10_000


def operation_label(tool_operation: str | None) -> str | None:
    """``OperationTypeApply`` (what the tools send) as ``Apply``."""
    if not isinstance(tool_operation, str) or not tool_operation:
        return None
    return tool_operation.removeprefix("OperationType")


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunNote:
    """A line for a run's events, written once the state's transaction is past its commit."""

    run_id: UUID
    step_id: str | None
    message: str
    attrs: dict[str, Any]


def describe(event: TfStateEvent, state_name: str) -> str:
    """The sentence a run's events carry about ``event``."""
    kind = TfStateEventKind(event.kind)
    asked_for = TfStateEventOperation(event.operation)
    what = "hold on" if asked_for is HOLD else "lock on"
    operation = operation_label(event.tool_operation)
    op = f" ({operation})" if operation else ""
    name = repr(state_name)
    if kind is LOCKED:
        text = f"Locked state {name}{op}"
        if (event.details or {}).get("hold_taken"):
            text += " and held it for this run until it applies"
        refused_before = int((event.details or {}).get("refused_before") or 0)
        if refused_before:
            text += f", after {refused_before} refused attempt{'s' if refused_before != 1 else ''}"
        return text
    if kind is UNLOCKED:
        if event.forced:
            by = f" by {event.actor}" if event.actor else ""
            return f"{what.capitalize()} state {name}{op} force-unlocked{by}"
        # A run ending its own hold early says why (nothing to apply).
        reason = f": {event.reason}" if event.reason else ""
        text = f"Released the {what} state {name}{op}{reason}"
        # A lock's release says what became of the run's hold: an apply ends
        # it, a plan's release leaves it in place until the apply.
        details = event.details or {}
        if asked_for is LOCK and details.get("ends_hold") and details.get("applied"):
            text += " and ended this run's hold on it"
        elif asked_for is LOCK and details.get("keeps_hold"):
            text += "; the state stays held for this run until it applies"
        return text
    if kind is RELEASED:
        return f"{what.capitalize()} state {name}{op} released: {event.reason or 'released'}"
    # refused
    asked = {LOCK: "Lock", UNLOCK: "Unlock", WRITE: "Write", READ: "Read"}.get(
        asked_for, asked_for.value.capitalize()
    )
    text = f"{asked} of state {name} refused ({event.status_code}): {event.reason}"
    if event.holder:
        text += f"; held by {event.holder}"
    if event.suppressed_count:
        text += (
            f". {event.suppressed_count} more refusal"
            f"{'s' if event.suppressed_count != 1 else ''} since the last entry were not listed"
        )
    return text


async def record(
    db: AsyncSession,
    state: TfState,
    *,
    kind: TfStateEventKind,
    operation: TfStateEventOperation,
    actor: str | None = None,
    run_id: UUID | None = None,
    step_id: str | None = None,
    tool_operation: str | None = None,
    lock_id: str | None = None,
    forced: bool = False,
    status_code: int | None = None,
    reason: str | None = None,
    holder: str | None = None,
    holder_run_id: UUID | None = None,
    suppressed_count: int = 0,
    details: dict[str, Any] | None = None,
    notify_runs: Iterable[UUID | None] = (),
) -> TfStateEvent:
    """Add an entry to the state's activity; the caller commits.

    ``notify_runs`` are the runs whose events get the same line (the acting
    step's run, the holder's run): noted now, appended by
    :func:`flush_run_notes`. The state keeps its newest
    ``tf_state_keep_events`` entries.
    """
    event = TfStateEvent(
        state_id=state.id,
        ts=datetime.now(UTC),
        kind=TfStateEventKind(kind).value,
        operation=TfStateEventOperation(operation).value,
        tool_operation=tool_operation,
        actor=actor,
        run_id=run_id,
        step_id=step_id,
        lock_id=lock_id,
        forced=forced,
        status_code=status_code,
        reason=reason,
        holder=holder,
        holder_run_id=holder_run_id,
        suppressed_count=suppressed_count,
        details=details or {},
    )
    db.add(event)
    await db.flush()
    await _trim(db, state.id)
    message = describe(event, state.name)
    attrs = {
        "tf_state": state.name,
        "event": event.kind,
        "operation": event.operation,
        "lock_id": lock_id,
        "actor": actor,
    }
    notes: list[RunNote] = db.info.setdefault(_NOTES_KEY, [])
    seen: set[UUID] = set()
    for target in notify_runs:
        if target is None or target in seen:
            continue
        seen.add(target)
        notes.append(RunNote(target, step_id if target == run_id else None, message, dict(attrs)))
    return event


async def flush_run_notes(db: AsyncSession) -> int:
    """Append the run events noted by :func:`record` on this session; the caller commits.

    Call it once the session is past the commit of the state's transaction
    (the router), or while holding the run row anyway (a run's end). A run
    that no longer exists is skipped. Returns how many were written.
    """
    notes: list[RunNote] = db.info.pop(_NOTES_KEY, [])
    written = 0
    for note in notes:
        try:
            await append_run_event(
                db,
                note.run_id,
                kind=EventKind.LOG,
                message=note.message,
                step_id=note.step_id,
                attrs=note.attrs,
            )
            written += 1
        except ValueError:
            logger.info(
                "Run %s is gone; its event %r about a managed state was not written",
                note.run_id,
                note.message,
            )
    return written


def discard_run_notes(db: AsyncSession) -> None:
    """Drop the notes of a transaction that was rolled back."""
    db.info.pop(_NOTES_KEY, None)


async def _trim(db: AsyncSession, state_id: UUID) -> None:
    keep = get_settings().tf_state_keep_events
    if keep <= 0:
        return
    stale = (
        select(TfStateEvent.id)
        .where(TfStateEvent.state_id == state_id)
        .order_by(TfStateEvent.ts.desc(), TfStateEvent.id.desc())
        .offset(keep)
    )
    await db.execute(delete(TfStateEvent).where(TfStateEvent.id.in_(stale)))


# ---------------------------------------------------------------------------
# Refusals: throttled, through a session of their own
# ---------------------------------------------------------------------------

# (state key, actor, operation) -> (window start, refusals counted since)
_windows: dict[tuple[str, str, str], tuple[float, int]] = {}


def refusal_key(
    org_id: UUID, name: str, actor: str, operation: TfStateEventOperation
) -> tuple[str, str, str]:
    """What a refusal series is counted by: the state, the caller and what it asked."""
    return (f"{org_id}:{name}", actor, TfStateEventOperation(operation).value)


def admit_refusal(key: tuple[str, str, str], now: float | None = None) -> int | None:
    """Whether this refusal gets an entry.

    Returns the number of refusals counted since the last entry (0 when none)
    when one should be written, or None when the refusal falls inside the
    current window and is counted instead.
    """
    now = time.monotonic() if now is None else now
    window = float(get_settings().tf_state_refusal_window_seconds)
    if key not in _windows and len(_windows) >= _MAX_WINDOWS:
        _windows.clear()
    entry = _windows.get(key)
    if entry is not None:
        started, counted = entry
        if now - started < window:
            _windows[key] = (started, counted + 1)
            return None
        _windows[key] = (now, 0)
        return counted
    _windows[key] = (now, 0)
    return 0


def take_refusals(key: tuple[str, str, str]) -> int:
    """End a refusal series (the caller succeeded): the refusals counted since the last entry."""
    entry = _windows.pop(key, None)
    return entry[1] if entry else 0


def reset_refusal_windows_for_tests() -> None:
    """Forget every refusal window (test isolation)."""
    _windows.clear()


@dataclass(frozen=True)
class RefusalRecord:
    """What :func:`record_refusal` wrote: the state's id (None when it has no row) and the count."""

    state_id: UUID | None
    suppressed_count: int


async def record_refusal(
    db: AsyncSession,
    *,
    org_id: UUID,
    name: str,
    operation: TfStateEventOperation,
    actor: str,
    run_id: UUID | None,
    step_id: str | None,
    status_code: int,
    reason: str,
    lock_id: str | None = None,
    holder: str | None = None,
    holder_run_id: UUID | None = None,
    tool_operation: str | None = None,
    details: dict[str, Any] | None = None,
    session_factory: Any | None = None,
) -> RefusalRecord | None:
    """Record a refused lock, unlock, write or read, through an independent session.

    Throttled per state, caller and operation; returns None when this refusal
    was counted rather than recorded. ``db`` only lends its engine: the
    caller's rolled-back session is untouched. Never raises.
    """
    suppressed = admit_refusal(refusal_key(org_id, name, actor, operation))
    if suppressed is None:
        return None
    factory = session_factory or (
        async_sessionmaker(db.bind, expire_on_commit=False, class_=AsyncSession)
        if db.bind is not None
        else None
    )
    if factory is None:
        from ... import db as db_module

        factory = db_module.async_session_factory
    state_id: UUID | None = None
    try:
        async with factory() as session:
            state = (
                await session.execute(
                    select(TfState).where(TfState.org_id == org_id, TfState.name == name)
                )
            ).scalar_one_or_none()
            if state is None:
                # Nothing to hang the entry on: a refusal before the state's
                # first write (a token limited to another state, a malformed
                # lock); the audit log and the request log still have it.
                return RefusalRecord(None, suppressed)
            state_id = state.id
            event = TfStateEvent(
                state_id=state.id,
                ts=datetime.now(UTC),
                kind=REFUSED.value,
                operation=TfStateEventOperation(operation).value,
                tool_operation=tool_operation,
                actor=actor,
                run_id=run_id,
                step_id=step_id,
                lock_id=lock_id,
                status_code=status_code,
                reason=reason[:255],
                holder=holder,
                holder_run_id=holder_run_id,
                suppressed_count=suppressed,
                details=details or {},
            )
            message = describe(event, state.name)
            # The run row first, then the state's child row: the order a run's
            # end takes them in, so the two never wait for each other.
            if run_id is not None:
                try:
                    await append_run_event(
                        session,
                        run_id,
                        kind=EventKind.LOG,
                        message=message,
                        step_id=step_id,
                        attrs={
                            "tf_state": state.name,
                            "event": event.kind,
                            "operation": event.operation,
                            "status_code": status_code,
                            "lock_id": lock_id,
                            "holder": holder,
                            "suppressed_count": suppressed,
                        },
                    )
                except ValueError:
                    logger.info("Run %s is gone; its refusal event was not written", run_id)
            session.add(event)
            await session.flush()
            await _trim(session, state.id)
            await session.commit()
    except Exception:
        logger.exception("Could not record the refused %s of managed state %r", operation, name)
    return RefusalRecord(state_id, suppressed)


__all__ = [
    "HOLD",
    "LOCK",
    "LOCKED",
    "READ",
    "REFUSED",
    "RELEASED",
    "UNLOCK",
    "UNLOCKED",
    "WRITE",
    "RefusalRecord",
    "admit_refusal",
    "describe",
    "discard_run_notes",
    "flush_run_notes",
    "operation_label",
    "record",
    "record_refusal",
    "refusal_key",
    "reset_refusal_windows_for_tests",
    "take_refusals",
]
