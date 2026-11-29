# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a run's end, and a run step's end, do to managed state.

A run's end shortens its step tokens to the grace period (the platform's
part, see ``run_tokens.end_run_access``), and its locks stay, because a step
may still be running. Its holds (a state held from its plan until its apply)
end at once: no apply of it can follow. A step's end, reported by the worker
once the step's container is gone, revokes its token and releases the locks
that token took. A run whose apply has nothing to apply ends its hold on that
state there and then.

All are called inside the caller's transaction. A missed call is not fatal:
a token of a run that ended longer ago than the grace period is refused, a
lock of such a run is taken over by the next locker, and a hold lasts until
its run ends.
"""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ..run_tokens import revoke_run_token
from .events import discard_run_notes, flush_run_notes
from .store import (
    lock_row,
    lock_run_row,
    release_run_hold,
    release_run_holds,
    release_token_locks,
)

logger = logging.getLogger(__name__)


async def end_run_holds(db: AsyncSession, run_id: UUID) -> None:
    """End the run's holds: managed state's part of a run's end. The caller commits.

    ``run_tokens.end_run_access`` calls it in a savepoint, once it has
    shortened the run's tokens.
    """
    # The run row before the states' rows: the order every path that touches
    # both takes, so none of them wait for each other (see events.py).
    await lock_run_row(db, run_id)
    try:
        released = await release_run_holds(db, run_id)
        if released:
            logger.info(
                "Run %s ended: released its hold on %s",
                run_id,
                ", ".join(released),
                extra={"run_id": str(run_id), "tf_states": released},
            )
        await flush_run_notes(db)
    except Exception:
        # A failed attempt's notes must not reach a later flush.
        discard_run_notes(db)
        raise


async def end_step_state_access(db: AsyncSession, run_id: UUID, token_id: UUID) -> list[str]:
    """Revoke a finished step attempt's token and release the locks it took.

    Returns the names of the states whose lock was released. Idempotent, and
    scoped to that one token: a repeated or late call never touches the locks
    of another attempt of the same step. The caller commits.
    """
    await lock_run_row(db, run_id)
    step_id = await revoke_run_token(db, run_id, token_id)
    released = await release_token_locks(db, run_id, token_id)
    if released:
        # Semgrep FP: logs the token's row id, never the token.
        logger.info(  # nosemgrep: python-logger-credential-disclosure
            "Released the lock(s) of %s held by step %s of run %s (token %s)",
            ", ".join(released),
            step_id,
            run_id,
            token_id,
            extra={
                "run_id": str(run_id),
                "step_id": step_id,
                "token_id": str(token_id),
                "tf_states": released,
            },
        )
    await flush_run_notes(db)
    return released


async def end_hold_early(
    db: AsyncSession,
    run_id: UUID,
    org_id: UUID,
    name: str,
    step_id: str,
    *,
    taken_by: str | None = None,
) -> bool:
    """End the run's hold on its organization's state ``name`` before it applies.

    Returns whether the hold ended; another run's hold, one a step other than
    ``taken_by`` (when given) took, or a state not held, is left alone.
    Idempotent. The caller commits.
    """
    await lock_run_row(db, run_id)
    state = await lock_row(db, org_id, name)
    released = state is not None and await release_run_hold(
        db, run_id, state, step_id, taken_by=taken_by
    )
    if released:
        logger.info(
            "Run %s ended its hold on %r early: its step %s has nothing to apply",
            run_id,
            name,
            step_id,
            extra={"run_id": str(run_id), "step_id": step_id, "tf_state": name},
        )
    await flush_run_notes(db)
    return released
