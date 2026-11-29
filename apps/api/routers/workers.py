# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read-only worker registry endpoints.

Exposes the workers known to the heartbeat registry so the UI can offer
existing worker ids (e.g. for 'explicit' execution affinity) instead of
requiring the user to type a worker name by hand.
"""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import get_settings

from ..auth import CurrentPrincipal
from ..db import get_db
from ..models import WorkerHeartbeat
from ..schemas import AUTH_ERROR_RESPONSES, WorkerInfo
from ..services.worker_build import api_handler_ids, worker_build_status

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workers", tags=["workers"])


@router.get(
    "",
    response_model=list[WorkerInfo],
    responses={**AUTH_ERROR_RESPONSES},
    summary="List registered workers",
)
async def list_workers(
    _principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    include_stale: bool = True,
) -> list[WorkerInfo]:
    """Return workers from the heartbeat registry.

    Each entry carries a ``stale`` flag (last heartbeat older than the
    configured threshold). Stale workers are included by default so the UI can
    still surface a previously-seen worker for explicit pinning.

    Each entry also says whether the worker is in step with this API: the
    build it reported, and the step handlers the API offers that it lacks.
    """
    settings = get_settings()
    stale_cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_heartbeat_stale_seconds)

    result = await db.execute(select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_id))
    rows = result.scalars().all()

    offered = api_handler_ids()
    workers: list[WorkerInfo] = []
    for row in rows:
        last_seen = row.last_seen_at
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        is_stale = last_seen < stale_cutoff
        if is_stale and not include_stale:
            continue
        status = worker_build_status(
            row.version, row.build_commit, row.handlers_json, offered=offered
        )
        workers.append(
            WorkerInfo(
                worker_id=row.worker_id,
                host_task_queue=row.host_task_queue,
                capabilities=list(row.capabilities_json or []),
                assigned_runs=row.assigned_runs,
                last_seen_at=row.last_seen_at,
                stale=is_stale,
                version=row.version,
                build_commit=row.build_commit,
                build_matches=status.build_matches,
                missing_handlers=status.missing_handlers,
                in_step=status.in_step,
            )
        )
    return workers
