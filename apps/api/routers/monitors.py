# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Monitor endpoints (public/viewer-facing).

These endpoints are for the UI to query monitor data.
Internal ingestion endpoints are in monitors_internal.py.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core import MonitorStatus

from ..auth import CurrentOrg
from ..auth.org_cache import authorize_org_resource_stream
from ..db import async_session_factory, get_db
from ..models import (
    Monitor as MonitorModel,
    MonitorSample as MonitorSampleModel,
    Run as RunModel,
)
from ..routers.bff import TicketPrincipal
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    Monitor,
    MonitorListResponse,
    MonitorSample,
    MonitorSamplesResponse,
)
from ..sse import (
    SSE_HEADERS,
    SSE_MEDIA_TYPE,
    SSE_RESPONSE_SCHEMA,
    format_sse_event,
    heartbeat_sse_event,
    stream_error_sse_event,
)
from ..tenancy import OrgContext
from ..tenancy_orm import org_read_filter

logger = logging.getLogger(__name__)

router = APIRouter(tags=["monitors"])


async def _require_readable_run(
    run_id: UUID,
    db: AsyncSession,
    org: OrgContext,
) -> None:
    """Require the monitor parent run to be visible in the active org."""
    visible_run_id = await db.scalar(
        select(RunModel.id).where(RunModel.id == run_id, org_read_filter(RunModel, org))
    )
    if visible_run_id is None:
        raise HTTPException(status_code=404, detail="Run not found")


# ============================================================
# Public Monitor Endpoints (for UI)
# ============================================================


@router.get(
    "/runs/{run_id}/monitors",
    response_model=MonitorListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_run_monitors(
    run_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> MonitorListResponse:
    """List all monitors for a run."""
    await _require_readable_run(run_id, db, org)
    result = await db.execute(
        select(MonitorModel)
        .where(MonitorModel.run_id == run_id)
        .order_by(MonitorModel.created_at.desc())
    )
    monitors = result.scalars().all()

    return MonitorListResponse(monitors=[Monitor.model_validate(m) for m in monitors])


@router.get(
    "/runs/{run_id}/monitors/{monitor_id}",
    response_model=Monitor,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_monitor(
    run_id: UUID,
    monitor_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Monitor:
    """Get a specific monitor by ID.

    Each pass of a monitor step in a loop starts its own monitor under the
    same ID; this returns the most recently started one.
    """
    await _require_readable_run(run_id, db, org)
    result = await db.execute(
        select(MonitorModel)
        .where(MonitorModel.run_id == run_id, MonitorModel.monitor_id == monitor_id)
        .order_by(MonitorModel.created_at.desc())
        .limit(1)
    )
    monitor = result.scalar_one_or_none()
    if not monitor:
        raise HTTPException(status_code=404, detail="Monitor not found")

    return Monitor.model_validate(monitor)


@router.get(
    "/runs/{run_id}/monitors/{monitor_id}/samples",
    response_model=MonitorSamplesResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_monitor_samples(
    run_id: UUID,
    monitor_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    limit: int = 500,
    offset: int = 0,
    target_instance_id: str | None = None,
    since: datetime | None = None,
) -> MonitorSamplesResponse:
    """Get samples for a specific monitor with pagination and filtering."""
    await _require_readable_run(run_id, db, org)
    # Build query
    query = select(MonitorSampleModel).where(
        MonitorSampleModel.run_id == run_id, MonitorSampleModel.monitor_id == monitor_id
    )

    if target_instance_id:
        query = query.where(MonitorSampleModel.target_instance_id == target_instance_id)
    if since:
        query = query.where(MonitorSampleModel.ts >= since)

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Get paginated samples
    query = query.order_by(MonitorSampleModel.ts.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    samples = result.scalars().all()

    return MonitorSamplesResponse(
        samples=[MonitorSample.model_validate(s) for s in samples],
        total=total,
        has_more=(offset + len(samples)) < total,
    )


@router.get(
    "/runs/{run_id}/monitors/stream",
    responses={200: SSE_RESPONSE_SCHEMA, **AUTH_ERROR_RESPONSES},
)
async def stream_monitor_samples(
    run_id: UUID,
    principal: TicketPrincipal,
    monitor_id: str | None = None,
    poll_interval: float = Query(default=1.0, ge=0.5, le=30.0),
) -> StreamingResponse:
    """Stream monitor samples as Server-Sent Events (SSE).

    This endpoint provides real-time streaming of new monitor samples.
    Uses monotonic seq column for reliable ordering (no missed samples).

    Authentication is via ticket query parameter (?ticket=xxx) since
    EventSource doesn't support Authorization headers.

    Query parameters:
        ticket: Required session ticket from /auth/bff/ticket
        monitor_id: Optional filter for specific monitor
        poll_interval: Seconds between polls (default: 1.0)
    """
    # Validate ticket auth
    if principal is None:
        raise HTTPException(status_code=401, detail="Missing or invalid ticket parameter")

    # Verify the run exists and the ticket holder may access its organization.
    # Cross-org access reads as 404 (custom ticket auth is outside the org net);
    # the helper also admits the shared-org read fallback so consumer orgs can
    # stream monitor samples for a shared run they already see.
    async with async_session_factory() as db:
        run_org_id = await db.scalar(select(RunModel.org_id).where(RunModel.id == run_id))
    if run_org_id is None:
        raise HTTPException(status_code=404, detail="Run not found")
    await authorize_org_resource_stream(principal, run_org_id, async_session_factory)

    async def event_generator() -> AsyncGenerator[str, None]:
        """Generate SSE events for new samples using seq for reliable ordering."""
        last_seq: int | None = None
        # Monitors (by database id: the passes of a loop share a monitor_id)
        # whose terminal status was sent.
        sent_terminal: set[UUID] = set()
        terminal_states = (
            MonitorStatus.STOPPED,
            MonitorStatus.COMPLETED,
            MonitorStatus.FAILED,
        )

        # Initial connection event
        yield format_sse_event("connected", {"run_id": str(run_id)})

        try:
            while True:
                try:
                    # Open a short-lived DB session for this poll iteration
                    async with async_session_factory() as db:
                        # Query for new samples since last seq (reliable ordering)
                        query = select(MonitorSampleModel).where(
                            MonitorSampleModel.run_id == run_id,
                            MonitorSampleModel.seq.is_not(None),  # Guard against NULL seq rows
                        )

                        if monitor_id:
                            query = query.where(MonitorSampleModel.monitor_id == monitor_id)
                        if last_seq is not None:
                            query = query.where(MonitorSampleModel.seq > last_seq)

                        # Order by seq for reliable streaming (no missed samples)
                        query = query.order_by(MonitorSampleModel.seq.asc()).limit(100)

                        result = await db.execute(query)
                        samples = result.scalars().all()

                        for sample in samples:
                            sample_data = MonitorSample.model_validate(sample).model_dump(
                                mode="json"
                            )
                            # Include seq in the event for client-side tracking
                            sample_data["seq"] = sample.seq
                            yield format_sse_event("sample", sample_data)
                            if sample.seq is not None:
                                last_seq = sample.seq

                        # Check for monitor status updates - filter terminal states in SQL
                        monitors_query = select(MonitorModel).where(
                            MonitorModel.run_id == run_id,
                            MonitorModel.status.in_(terminal_states),
                        )
                        if monitor_id:
                            monitors_query = monitors_query.where(
                                MonitorModel.monitor_id == monitor_id
                            )

                        monitors_result = await db.execute(monitors_query)
                        monitors = monitors_result.scalars().all()

                        # Send status updates for terminal states (only once per monitor)
                        for mon in monitors:
                            if mon.id in sent_terminal:
                                continue
                            status_data = {
                                "id": str(mon.id),
                                "monitor_id": mon.monitor_id,
                                "status": mon.status.value,
                                "total_samples": mon.total_samples,
                            }
                            yield format_sse_event("monitor_status", status_data)
                            sent_terminal.add(mon.id)
                except SQLAlchemyError as err:
                    logger.exception(
                        "Transient database error while streaming monitor samples",
                        extra={
                            "run_id": str(run_id),
                            "monitor_id": monitor_id,
                        },
                    )
                    yield stream_error_sse_event(
                        "DB transient error",
                        # Class only: the driver message carries the connection
                        # host and user, and the UI renders detail verbatim. The
                        # full error is in the logger.exception above.
                        detail=type(err).__name__,
                    )
                    await asyncio.sleep(poll_interval)
                    continue

                # Heartbeat to keep connection alive.
                yield heartbeat_sse_event()

                await asyncio.sleep(poll_interval)

        except asyncio.CancelledError:
            # Client disconnected - exit cleanly
            return

    return StreamingResponse(
        event_generator(),
        media_type=SSE_MEDIA_TYPE,
        headers=SSE_HEADERS,
    )
