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

The order of ``seq`` is the order entries were numbered, which is close to
commit order; ``ts`` may go backwards by the length of a slow transaction.

The export API runs a pass before it reads. The push stream will run the same
pass from its own loop.
"""

from __future__ import annotations

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AuditLog

# One lock for every API process: two passes at once would hand out the same numbers.
SEQUENCE_LOCK_KEY = "hegemony.audit_log.sequence"

#: How many entries one pass numbers at most, so a backlog never holds the lock long.
SEQUENCE_BATCH_SIZE = 10_000


async def sequence_audit_entries(db: AsyncSession, *, batch_size: int = SEQUENCE_BATCH_SIZE) -> int:
    """Number up to ``batch_size`` committed entries that have no ``seq`` yet.

    Oldest first, by (ts, id). Returns how many were numbered. Nothing is
    committed here: the caller commits, which also releases the lock. The new
    numbers are visible to other readers only after that commit.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    bind = db.bind
    if bind is not None and bind.dialect.name == "postgresql":
        # Under READ COMMITTED each statement after this one sees the commit of
        # the pass that held the lock before, so max(seq) below is current.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": SEQUENCE_LOCK_KEY},
        )
    highest = (await db.execute(select(func.coalesce(func.max(AuditLog.seq), 0)))).scalar_one()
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
    return len(ids)
