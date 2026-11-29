# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's call for a step's inventory sync (``services.sync_inventory``).

A running step whose handler declares ``syncs_inventory`` (``inventory.sync``)
asks for a sync of one of its run organization's inventory providers, where an
admin has let flows sync it. :mod:`apps.api.services.step_inventory` decides
and does the work.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..schemas import DateTimeUTC
from ..services import step_inventory as service

internal_router = APIRouter(prefix="/internal", tags=["internal"])

_STEP_INVENTORY_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"description": "The step may not sync this provider"},
    404: {"description": "Run, step run or provider not found"},
    409: {"description": "The run or the step has ended, or the provider is disabled"},
    422: {"description": "Malformed request, or a provider name that matches several"},
}


class StepInventorySyncRequest(BaseModel):
    """A step's sync request: the step run calling, the provider and how fresh is enough."""

    step_run_id: UUID
    provider: str = Field(
        min_length=1,
        max_length=255,
        description="The provider's id (netbox:primary) or its name (primary)",
    )
    max_age_seconds: int | None = Field(
        default=None,
        ge=0,
        le=service.MAX_AGE_SECONDS,
        description="Run no sync when the provider's last sync succeeded no longer ago than "
        "this; null always syncs",
    )


class StepInventorySyncCounts(BaseModel):
    """What the sync changed."""

    items_added: int = 0
    items_updated: int = 0
    items_unchanged: int = 0
    items_stale: int = 0
    items_restored: int = 0
    sites_added: int = 0
    sites_updated: int = 0
    sites_stale: int = 0
    sites_restored: int = 0


class StepInventorySyncResponse(BaseModel):
    """What a step's sync request did.

    ``status`` is the sync's own (``ok``, ``partial``, ``error``), ``fresh``
    when the last sync was recent enough and none ran, or ``busy`` when
    another sync of the provider was running and none was started.
    """

    provider_id: str
    provider_name: str
    provider_type: str
    status: service.StepSyncStatus
    history_id: UUID | None = None
    started_at: DateTimeUTC | None = None
    finished_at: DateTimeUTC | None = None
    duration_ms: int | None = None
    counts: StepInventorySyncCounts | None = None
    error_message: str | None = None
    last_sync_at: DateTimeUTC | None = Field(
        default=None, description="When the provider's last sync ended, after this request"
    )


def _response(outcome: service.StepSyncOutcome) -> StepInventorySyncResponse:
    result = outcome.result
    started_at: datetime | None = result.started_at if result else None
    return StepInventorySyncResponse(
        provider_id=outcome.provider_id,
        provider_name=outcome.provider_name,
        provider_type=outcome.provider_type,
        status=outcome.status,
        history_id=UUID(result.history_id) if result else None,
        started_at=started_at,
        finished_at=result.finished_at if result else None,
        duration_ms=result.duration_ms if result else None,
        counts=(
            StepInventorySyncCounts(
                items_added=result.counts.items_added,
                items_updated=result.counts.items_updated,
                items_unchanged=result.counts.items_unchanged,
                items_stale=result.counts.items_stale,
                items_restored=result.counts.items_restored,
                sites_added=result.counts.sites_added,
                sites_updated=result.counts.sites_updated,
                sites_stale=result.counts.sites_stale,
                sites_restored=result.counts.sites_restored,
            )
            if result
            else None
        ),
        error_message=result.error_message if result else None,
        last_sync_at=outcome.last_sync_at,
    )


@internal_router.post(
    "/runs/{run_id}/inventory/sync",
    response_model=StepInventorySyncResponse,
    responses=_STEP_INVENTORY_RESPONSES,
)
async def sync_step_inventory(
    run_id: UUID, payload: StepInventorySyncRequest, db: AsyncSession = Depends(get_db)
) -> StepInventorySyncResponse:
    """Sync an inventory provider for a running step (``services.sync_inventory``).

    Holds the request while the sync runs, up to the sync deadline
    (``HEGEMONY_INVENTORY_SYNC_DEADLINE_SECONDS``), like the manual sync route.
    """
    try:
        outcome = await service.sync_provider(
            db,
            run_id,
            payload.step_run_id,
            payload.provider,
            max_age_seconds=payload.max_age_seconds,
        )
    except service.StepInventoryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _response(outcome)
