# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Internal runtime endpoints for worker self-registration.

Workers POST their environment-variable *names* (no values) on startup and on
API reconnect, and DELETE their entry on graceful shutdown. The API keeps
this data in memory and exposes it via ``/variable-contexts`` (picker) and
``/settings/environment-variables`` (admin browser).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from ..services import env_registry

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/runtime", tags=["internal"])


class WorkerEnvKeysReport(BaseModel):
    """Worker-reported env var *names* (no values)."""

    worker_id: str = Field(..., min_length=1, description="Stable per-process worker identifier")
    keys: list[str] = Field(..., description="Environment variable names only (send [] to clear)")


@router.post(
    "/env-keys",
    status_code=204,
    response_class=Response,
    responses={
        204: {"description": "Worker env keys recorded"},
    },
)
async def report_env_keys(payload: WorkerEnvKeysReport) -> Response:
    """Record (or replace) the env var names known to a worker."""
    env_registry.record_worker_report(payload.worker_id, payload.keys)
    return Response(status_code=204)


@router.delete(
    "/env-keys/{worker_id}",
    status_code=204,
    response_class=Response,
    responses={
        204: {"description": "Worker env keys forgotten (idempotent)"},
    },
)
async def forget_env_keys(worker_id: str) -> Response:
    """Forget a worker's env var names. Idempotent: 204 even when unknown."""
    env_registry.forget_worker(worker_id)
    return Response(status_code=204)
