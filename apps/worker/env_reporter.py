# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker self-registration of environment variable *names* (no values).

On startup and on every API ``down -> up`` reconnect, the worker POSTs the
list of env var names visible to its process to the API. On graceful
shutdown, it sends a best-effort DELETE to remove its entry.

Names only. Values are intentionally never transmitted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from urllib.parse import quote

import httpx

from packages.core.settings import get_settings

from .api_connectivity import get_tracker
from .api_utils import get_internal_headers_async

logger = logging.getLogger(__name__)

_REPORT_TIMEOUT_SECONDS = 10.0
_DEREGISTER_TIMEOUT_SECONDS = 3.0
# Periodic re-register interval. Covers cases the connectivity tracker can't:
# API restarts during quiet periods (e.g. uvicorn --reload in dev) where no
# in-flight worker call observes the failure.
_REREGISTER_INTERVAL_SECONDS = 300.0  # 5 minutes


def derive_worker_id() -> str:
    """Stable per-process identifier for this worker."""
    return f"{socket.gethostname()}:{os.getpid()}"


def _collect_env_keys() -> list[str]:
    """Return the sorted list of env var names visible to this process."""
    return sorted(os.environ.keys())  # noqa: TID251 - variable names flows may reference, not settings


async def report_env_keys() -> bool:
    """POST the env var names to the API. Returns True on success.

    Failures are swallowed and logged; the connectivity tracker will trigger
    a retry on the next ``down -> up`` transition.
    """
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    worker_id = derive_worker_id()
    keys = _collect_env_keys()
    payload = {"worker_id": worker_id, "keys": keys}
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            resp = await client.post(
                "/internal/runtime/env-keys",
                headers=await get_internal_headers_async(),
                json=payload,
                timeout=_REPORT_TIMEOUT_SECONDS,
            )
        # Transport errors raise (caught below); here only HTTP responses.
        # 5xx => API is up but unhealthy; treat as connectivity failure so the
        # next 2xx triggers the down->up reconnect callback.
        if resp.status_code >= 500:
            get_tracker().mark_failure()
        else:
            get_tracker().mark_success()
        if resp.status_code >= 400:
            logger.warning(
                "Env-key registration returned HTTP %d",
                resp.status_code,
                extra={
                    "action": "env_reporter_register_http_error",
                    "worker_id": worker_id,
                    "status_code": resp.status_code,
                },
            )
            return False
        logger.info(
            "Registered %d env var names with API as worker %s",
            len(keys),
            worker_id,
            extra={
                "action": "env_reporter_registered",
                "worker_id": worker_id,
                "count": len(keys),
            },
        )
        return True
    except (httpx.HTTPError, OSError) as exc:
        get_tracker().mark_failure()
        logger.warning(
            "Env-key registration failed: %s",
            exc,
            extra={"action": "env_reporter_register_failed", "worker_id": worker_id},
        )
        return False


async def deregister() -> None:
    """Best-effort DELETE on graceful shutdown. Never raises."""
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    worker_id = derive_worker_id()
    safe_worker_id = quote(worker_id, safe="")
    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            await client.delete(
                f"/internal/runtime/env-keys/{safe_worker_id}",
                headers=await get_internal_headers_async(),
                timeout=_DEREGISTER_TIMEOUT_SECONDS,
            )
        logger.info(
            "Deregistered env var names for worker %s",
            worker_id,
            extra={"action": "env_reporter_deregistered", "worker_id": worker_id},
        )
    except (httpx.HTTPError, OSError) as exc:
        logger.info(
            "Env-key deregistration skipped (best-effort): %s",
            exc,
            extra={"action": "env_reporter_deregister_failed", "worker_id": worker_id},
        )


async def run_periodic_reregister(
    interval_seconds: float = _REREGISTER_INTERVAL_SECONDS,
) -> None:
    """Re-POST env-key snapshot every ``interval_seconds`` until cancelled.

    Catches the case the connectivity tracker can't see: API restarts during
    quiet periods (e.g. ``uvicorn --reload`` in dev) where the worker has no
    in-flight call to observe the failure. Failures are swallowed.
    """
    while True:
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            raise
        try:
            await report_env_keys()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Periodic env-key re-register failed",
                exc_info=True,
                extra={"action": "env_reporter_periodic_failed"},
            )
