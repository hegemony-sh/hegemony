# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit log sequencer: numbers committed entries 1, 2, 3, ... with no gaps.

An entry's ``ts`` is set when it is written, but its transaction may commit
later than one written after it. A reader that resumes from the last ``ts`` it
saw can therefore miss an entry for good. ``seq`` closes that hole: it is given
only to entries that have committed, under one lock, each pass continuing from
the highest number already given. Once a reader has seen ``seq`` N, every entry
numbered N or lower is already there, so resuming after N misses nothing.

The highest number given is kept in ``audit_log_sequence``, not derived from
the entries: retention may delete the highest-numbered ones, and a number
must never be given twice. Locking that row is also what makes passes take
turns.

The order of ``seq`` is the order entries were numbered, which is close to
commit order; ``ts`` may go backwards by the length of a slow transaction.

The export API runs a pass before it reads. The push stream will run the same
pass from its own loop.
"""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AuditLog, AuditLogSequence

#: The id of the one row of ``audit_log_sequence``.
SEQUENCE_ROW_ID = 1

#: How many entries one pass numbers at most, so a backlog never holds the lock long.
SEQUENCE_BATCH_SIZE = 10_000


async def _lock_highest(db: AsyncSession) -> int:
    """Lock the high-water mark row and return the highest number given so far.

    Under READ COMMITTED a ``FOR UPDATE`` that waited reads the row as the
    pass before it committed it, and each later statement sees that pass's
    numbers. The row is created on first use where the migration did not
    (the SQLite test schema), from the entries numbered so far.
    """
    statement = (
        select(AuditLogSequence.last_seq)
        .where(AuditLogSequence.id == SEQUENCE_ROW_ID)
        .with_for_update()
    )
    highest = (await db.execute(statement)).scalar_one_or_none()
    if highest is None:
        start = (await db.execute(select(func.coalesce(func.max(AuditLog.seq), 0)))).scalar_one()
        db.add(AuditLogSequence(id=SEQUENCE_ROW_ID, last_seq=start))
        await db.flush()
        highest = (await db.execute(statement)).scalar_one()
    return highest


async def highest_audit_seq(db: AsyncSession) -> int:
    """The highest number given so far, without the lock; 0 before the first."""
    highest = (
        await db.execute(
            select(AuditLogSequence.last_seq).where(AuditLogSequence.id == SEQUENCE_ROW_ID)
        )
    ).scalar_one_or_none()
    return highest or 0


async def sequence_audit_entries(db: AsyncSession, *, batch_size: int = SEQUENCE_BATCH_SIZE) -> int:
    """Number up to ``batch_size`` committed entries that have no ``seq`` yet.

    Oldest first, by (ts, id). Returns how many were numbered; a full batch
    means more may be waiting. Nothing is committed here: the caller commits,
    which also releases the lock. The new numbers are visible to other
    readers only after that commit.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    highest = await _lock_highest(db)
    ids = (
        (
            await db.execute(
                select(AuditLog.id)
                .where(AuditLog.seq.is_(None))
                .order_by(AuditLog.ts.asc(), AuditLog.id.asc())
                .limit(batch_size)
            )
        )
        .scalars()
        .all()
    )
    if ids:
        await db.execute(
            update(AuditLog),
            [{"id": entry_id, "seq": highest + n} for n, entry_id in enumerate(ids, start=1)],
        )
        await db.execute(
            update(AuditLogSequence)
            .where(AuditLogSequence.id == SEQUENCE_ROW_ID)
            .values(last_seq=highest + len(ids))
        )
    return len(ids)


async def lock_audit_sequence(db: AsyncSession) -> None:
    """Take the sequencer's row lock until the transaction ends.

    Besides numbering, the lock orders retention against audit stream sinks:
    retention takes it before it reads the sinks' checkpoints and holds it
    while it deletes, and adding or enabling a sink takes it too. So a sink
    enabled while a retention pass runs waits for the pass, and the next pass
    sees it.
    """
    await _lock_highest(db)


async def sequence_all_audit_entries(
    db: AsyncSession, *, batch_size: int = SEQUENCE_BATCH_SIZE
) -> int:
    """Number every committed entry that has none yet, in passes of ``batch_size``.

    For the few places that must know every entry committed so far has a
    number (starting a sink from now, retention). The caller commits.
    """
    total = 0
    while True:
        numbered = await sequence_audit_entries(db, batch_size=batch_size)
        total += numbered
        if numbered < batch_size:
            return total
