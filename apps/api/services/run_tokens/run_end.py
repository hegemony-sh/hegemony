# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a run's end does to the access its steps were given.

The worker's status report, a parent run's cancel, a person's cancel and the
status sync end a run in a transaction that calls end_run_access: the run's
live tokens now expire within the run-end grace period (a step may still be
stopping), then managed state ends the run's holds. That clean-up runs in a
savepoint, scoped to the run's organization: if it fails, it is rolled back
alone and logged, and the run still ends. It is eager, not load-bearing: the
next lock, write, unlock, roll back or delete of a state also releases the
hold of a run that has ended.

A run whose workflow fails to start ends without it: it ran no step, so it
has no tokens or holds.

Lock order: the run row first, then managed state's rows, then run events.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ...models import Run
from ...tenancy import current_org_id, shared_org_id
from .tokens import limit_run_tokens

logger = logging.getLogger(__name__)


@contextmanager
def _org_scope(org_id: UUID) -> Iterator[None]:
    """Scope the session to the run's organization, without the shared-org read fallback.

    A run's end may come from the worker's routes or a maintenance job, which
    have no organization, or from a person's request, whose shared-organization
    read fallback may be on. The clean-up acts for the run's organization only.
    """
    org_token = current_org_id.set(org_id)
    shared_token = shared_org_id.set(None)
    try:
        yield
    finally:
        shared_org_id.reset(shared_token)
        current_org_id.reset(org_token)


async def end_run_access(db: AsyncSession, run_id: UUID) -> None:
    """End the access a run's steps were given. The caller commits."""
    # Imported here, not at the top: managed state's modules import this package.
    from ..tf_state.lifecycle import end_run_holds

    org_id = await db.scalar(select(Run.org_id).where(Run.id == run_id).with_for_update())
    grace = get_settings().run_token_end_grace_seconds
    limited = await limit_run_tokens(db, run_id, grace)
    if limited:
        logger.info(
            "Run %s ended: %d run token(s) now expire within %ds",
            run_id,
            limited,
            grace,
            extra={"run_id": str(run_id), "tokens": limited, "grace_seconds": grace},
        )
    if org_id is None:
        return
    # The caller's own changes are flushed outside the clean-up's savepoint, so
    # an error in them still reaches the caller instead of being taken for the
    # clean-up's.
    await db.flush()
    try:
        with _org_scope(org_id):
            async with db.begin_nested():
                await end_run_holds(db, run_id)
    except Exception:
        logger.exception(
            "Managed state could not clean up after run %s",
            run_id,
            extra={"run_id": str(run_id)},
        )
