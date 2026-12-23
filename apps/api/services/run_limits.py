# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Admission control for flow runs.

A flow can declare limits in ``definition_json["run_limits"]`` (authored under
Advanced Options in the flow settings): how many runs may be in flight at once,
how many may start within a rolling window, and how long to wait between runs.
Every limit defaults to off, so flows without them are unaffected.

The checks live here rather than in a router because *every* trigger has to
obey them — the interactive API, schedules, webhooks and nested runs all create
runs through ``create_run_from_request``, which is the single place this is
called from.

Deliberate scoping decisions:

* **Child runs are exempt.** A ``flow.run`` step creates a nested run of
  (possibly) the same flow. Counting those against the parent's own limit would
  let a fan-out flow deadlock: the parent waits for a child that can never be
  admitted while the parent itself occupies the only slot.
* **Counts are per consumer organization.** A flow published by the shared org
  is executed by many tenants; a global count would let one tenant starve the
  others, so each org gets its own budget.
* **Soft-deleted runs still count.** A soft delete hides a run, it does not
  stop it, so a deleted run can still be doing work. Ignoring them would also
  turn "delete a run" into a way to clear a cooldown or refill a rate window.
* **The check is serialized per flow.** Concurrent creates take a row lock on
  the flow first, otherwise two requests could both observe "one slot left" and
  both take it. SQLite (tests) has no row locks and simply ignores the clause;
  the counting logic is identical either way.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import RunStatus
from packages.core.retry_after import retry_after_headers

from ..models import FlowDefinition, Run
from ..schemas import FlowRunLimits

logger = logging.getLogger(__name__)

#: Statuses that still occupy a concurrency slot. A run awaiting approval has
#: not finished its work, so it keeps its slot until it is resolved.
ACTIVE_RUN_STATUSES = (
    RunStatus.PENDING,
    RunStatus.RUNNING,
    RunStatus.PAUSED,
    RunStatus.WAITING_APPROVAL,
)

#: Statuses of a run that has not finished: the active ones, plus a run a
#: wait-for-window node holds until its maintenance window opens. That run
#: holds no concurrency slot while it waits (a window can be days away), so it
#: is left out of :data:`ACTIVE_RUN_STATUSES`; it takes part in the count
#: again once the window opens and it runs. It is still in flight, which is
#: what counts on the dashboard.
IN_FLIGHT_RUN_STATUSES = (*ACTIVE_RUN_STATUSES, RunStatus.WAITING_WINDOW)


def parse_run_limits(definition: dict[str, Any] | None) -> FlowRunLimits | None:
    """Read run limits out of a flow definition, or ``None`` when unset.

    Malformed limits are ignored (and logged) rather than blocking the run: a
    definition that predates this feature, or one hand-edited into an invalid
    shape, should not make a flow unrunnable.
    """
    if not isinstance(definition, dict):
        return None
    raw = definition.get("run_limits")
    if not isinstance(raw, dict):
        return None
    try:
        limits = FlowRunLimits.model_validate(raw)
    except Exception:
        logger.warning("Ignoring malformed run_limits on flow definition", exc_info=True)
        return None
    if not (limits.max_concurrent_runs or limits.max_runs_per_window or limits.cooldown_seconds):
        return None
    return limits


async def enforce_run_limits(
    db: AsyncSession,
    *,
    flow_id: UUID,
    org_id: UUID,
    definition: dict[str, Any] | None,
    parent_run_id: UUID | None = None,
    now: datetime | None = None,
) -> None:
    """Reject the run when the flow's authored admission limits are exceeded.

    Raises ``HTTPException`` 429 with a message naming the limit that was hit,
    and ``Retry-After`` when the wait is known (rolling window and cooldown).
    Returns silently when the flow declares no limits, or when this is a nested
    child run (see the module docstring).
    """
    if parent_run_id is not None:
        return
    limits = parse_run_limits(definition)
    if limits is None:
        return

    # Serialize concurrent admissions for this flow so two requests cannot both
    # claim the last slot. Held until the caller's transaction ends.
    await db.execute(
        select(FlowDefinition.id).where(FlowDefinition.id == flow_id).with_for_update()
    )

    moment = now or datetime.now(UTC)
    # Soft-deleted runs are counted, deliberately. Deleting a run is a
    # bookkeeping action — it hides the record, it does not cancel the
    # workflow — so a deleted run may still be executing against the very
    # devices these limits protect. Excluding them would also make deletion a
    # one-click way to clear a cooldown or refill a rate window.
    scope = (Run.flow_id == flow_id, Run.org_id == org_id, Run.parent_run_id.is_(None))

    if limits.max_concurrent_runs:
        in_flight = await db.scalar(
            select(func.count()).select_from(Run).where(*scope, Run.status.in_(ACTIVE_RUN_STATUSES))
        )
        if (in_flight or 0) >= limits.max_concurrent_runs:
            _reject(
                flow_id,
                "max_concurrent_runs",
                f"This flow allows {limits.max_concurrent_runs} concurrent "
                f"run(s) and {in_flight} are already in progress",
            )

    if limits.max_runs_per_window:
        window_start = moment - timedelta(seconds=limits.window_seconds)
        started = await db.scalar(
            select(func.count()).select_from(Run).where(*scope, Run.created_at >= window_start)
        )
        if (started or 0) >= limits.max_runs_per_window:
            _reject(
                flow_id,
                "max_runs_per_window",
                f"This flow allows {limits.max_runs_per_window} run(s) per "
                f"{limits.window_seconds}s and {started} have started in that window",
                retry_after=await _seconds_until_window_slot(
                    db, scope, limits, started=started or 0, moment=moment
                ),
            )

    if limits.cooldown_seconds:
        last_started = await db.scalar(
            select(func.max(Run.created_at)).select_from(Run).where(*scope)
        )
        if last_started is not None:
            # Runs created before the timezone-aware era (or by SQLite, which
            # returns naive datetimes) are normalized so the delta is valid.
            if last_started.tzinfo is None:
                last_started = last_started.replace(tzinfo=UTC)
            elapsed = (moment - last_started).total_seconds()
            if elapsed < limits.cooldown_seconds:
                remaining = int(limits.cooldown_seconds - elapsed) + 1
                _reject(
                    flow_id,
                    "cooldown_seconds",
                    f"This flow enforces a {limits.cooldown_seconds}s cooldown "
                    f"between runs; try again in {remaining}s",
                    retry_after=remaining,
                )


async def _seconds_until_window_slot(
    db: AsyncSession,
    scope: tuple[ColumnElement[bool], ...],
    limits: FlowRunLimits,
    *,
    started: int,
    moment: datetime,
) -> float | None:
    """Seconds until enough runs have left the rolling window to admit one more."""
    window = timedelta(seconds=limits.window_seconds)
    # Usually the oldest run; a later one when the limit was lowered since.
    leaves = await db.scalar(
        select(Run.created_at)
        .where(*scope, Run.created_at >= moment - window)
        .order_by(Run.created_at)
        .offset(max(started - limits.max_runs_per_window, 0))
        .limit(1)
    )
    if leaves is None:
        return None
    if leaves.tzinfo is None:
        leaves = leaves.replace(tzinfo=UTC)
    # The window includes its first instant, so round past it.
    return int((leaves + window - moment).total_seconds()) + 1


def _reject(flow_id: UUID, limit: str, detail: str, *, retry_after: float | None = None) -> None:
    """Raise the 429. ``retry_after`` is None when nobody knows when a slot frees up."""
    logger.info(
        json.dumps({"action": "run_limit_rejected", "flow_id": str(flow_id), "limit": limit})
    )
    # 429 (not 400): the payload is fine, the flow is simply at capacity, so
    # the caller may retry later. Schedules and webhooks surface it as a
    # skipped trigger rather than a failure.
    raise HTTPException(
        status_code=429,
        detail=f"Run limit reached: {detail}",
        headers=None if retry_after is None else retry_after_headers(retry_after),
    )
