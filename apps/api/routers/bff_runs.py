# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""BFF run-focused endpoints (SSE streaming for run events).

Module boundary: this module owns the *data-streaming* half of the BFF
pattern. Ticket issuance/validation and the ticket store live in ``bff.py``;
this module only consumes tickets (via ``TicketPrincipal``) to authenticate
EventSource connections, which cannot send Authorization headers.

Provides a Server-Sent Events endpoint for UI to stream run events in real-time
using the same ticket-based auth pattern as other BFF endpoints.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.core import RunStatus

from ..auth.org_cache import authorize_org_resource_stream
from ..db import async_session_factory
from ..models import Run as RunModel, RunEvent as RunEventModel
from ..routers.bff import TICKET_STORE_ERROR_RESPONSES, TicketPrincipal
from ..schemas import AUTH_ERROR_RESPONSES, RunEvent as RunEventSchema
from ..sse import (
    SSE_HEADERS,
    SSE_MEDIA_TYPE,
    SSE_RESPONSE_SCHEMA,
    format_sse_event,
    heartbeat_sse_event,
    stream_error_sse_event,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bff", tags=["bff"])


TERMINAL_STATUSES = {
    RunStatus.SUCCESS,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
}

# Rows fetched per poll iteration. A full page means more rows may be
# pending, so the generator refetches promptly instead of waiting a full
# poll interval — and must not declare the stream complete until a short
# page proves the backlog is drained.
PAGE_LIMIT = 200

# Pause between backlog pages. Keeps a client catching up on a large run
# from hammering the database in a tight query loop (a producer sustaining
# full pages would otherwise drive back-to-back queries), while still
# draining a 5000-event backlog in about a second.
FAST_DRAIN_PAUSE_SECONDS = 0.05


@router.get(
    "/runs/{run_id}/events/stream",
    responses={
        200: SSE_RESPONSE_SCHEMA,
        **AUTH_ERROR_RESPONSES,
        **TICKET_STORE_ERROR_RESPONSES,
    },
)
async def stream_run_events(
    run_id: UUID,
    principal: TicketPrincipal,
    step_run_id: UUID | None = None,
    after_seq: int | None = None,
    poll_interval: float = Query(default=1.0, ge=0.5, le=30.0),
) -> StreamingResponse:
    """Stream run events as Server-Sent Events (SSE) for the UI.

    Authentication via ticket query parameter is required (TicketPrincipal).
    Optional filtering by step_run_id and starting seq (after_seq).
    """
    # Validate ticket auth
    if principal is None:
        raise HTTPException(status_code=401, detail="Missing or invalid ticket parameter")

    # Verify run exists and the ticket holder may access its organization
    # before entering the SSE loop. Cross-org access reads as 404 (this route
    # uses custom ticket auth, so it is outside the middleware's org net); the
    # helper also admits the shared-org read fallback so consumer orgs can
    # stream a shared run they already see in their runs list.
    async with async_session_factory() as db:
        run_org_id = await db.scalar(select(RunModel.org_id).where(RunModel.id == run_id))
        if run_org_id is None:
            raise HTTPException(status_code=404, detail="Run not found")
    await authorize_org_resource_stream(principal, run_org_id, async_session_factory)

    async def event_generator() -> AsyncGenerator[str, None]:
        last_seq: int | None = after_seq

        # Initial connected event
        yield format_sse_event("connected", {"run_id": str(run_id)})

        try:
            while True:
                try:
                    async with async_session_factory() as db:
                        query = select(RunEventModel).where(
                            RunEventModel.run_id == run_id, RunEventModel.seq.is_not(None)
                        )
                        if step_run_id is not None:
                            query = query.where(RunEventModel.step_run_id == step_run_id)
                        if last_seq is not None:
                            query = query.where(RunEventModel.seq > last_seq)

                        query = query.order_by(RunEventModel.seq.asc()).limit(PAGE_LIMIT)

                        result = await db.execute(query)
                        events = result.scalars().all()

                        for ev in events:
                            ev_data = RunEventSchema.model_validate(ev).model_dump(mode="json")
                            ev_data["seq"] = ev.seq
                            yield format_sse_event("run_event", ev_data)
                            if ev.seq is not None:
                                last_seq = ev.seq

                        if len(events) == PAGE_LIMIT:
                            # Backlog not drained — refetch after a short pause
                            # (not a full poll interval). Checking terminal
                            # status on a full page would truncate a finished
                            # run's replay to its first page.
                            await asyncio.sleep(FAST_DRAIN_PAUSE_SECONDS)
                            continue

                        # Check run terminal status
                        run_q = select(RunModel).where(RunModel.id == run_id)
                        run_res = await db.execute(run_q)
                        run = run_res.scalar_one_or_none()
                        if run is not None and run.status in TERMINAL_STATUSES:
                            yield format_sse_event(
                                "complete",
                                {
                                    "run_id": str(run_id),
                                    "status": run.status.value,
                                    "last_seq": last_seq,
                                },
                            )
                            return
                except SQLAlchemyError as err:
                    logger.exception(
                        "Transient database error while streaming run events",
                        extra={
                            "run_id": str(run_id),
                            "step_run_id": str(step_run_id) if step_run_id else None,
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

                # Heartbeat
                yield heartbeat_sse_event()
                await asyncio.sleep(poll_interval)

        except asyncio.CancelledError:
            return

    return StreamingResponse(
        event_generator(),
        media_type=SSE_MEDIA_TYPE,
        headers=SSE_HEADERS,
    )
