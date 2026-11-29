# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's inventory sync service: ``sync_inventory``.

The worker does not sync inventory itself. The call goes to the internal API,
which checks that an admin lets flows sync the provider, runs the sync and
audits it (:mod:`apps.api.services.step_inventory`). Here the worker:

- refuses a call outside a step, or from a handler that does not declare
  ``syncs_inventory``;
- waits as long as a sync may take (the sync deadline plus a margin for the
  database work around it);
- turns the API's answer into the errors the step SDK names:
  ``PermissionError`` (refused), ``LookupError`` (no such provider),
  ``ValueError`` (malformed request, an ambiguous name), ``RuntimeError``
  (the API cannot be reached, the provider is disabled, or the step or run
  has ended).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from packages.core.settings import get_settings
from packages.core.step_handlers.registry import syncs_inventory

from ..step_run_context import StepRunBinding, current_step_run

logger = logging.getLogger(__name__)

#: The API holds the request while the sync runs. Its provider calls get the
#: sync deadline; the database work around them gets this much more.
_MARGIN_SECONDS = 300.0
#: How long to wait when the sync deadline is switched off (0).
_NO_DEADLINE_SECONDS = 3600.0


def _bound_step() -> StepRunBinding:
    bound = current_step_run()
    if bound is None:
        raise RuntimeError("inventory syncs are only available while a step runs")
    if not syncs_inventory(bound.handler):
        raise PermissionError(
            f"handler {bound.handler or '(unknown)'} does not declare syncs_inventory, so its "
            "steps cannot sync inventory providers"
        )
    return bound


def _timeout_seconds() -> float:
    deadline = int(get_settings().inventory_sync_deadline_seconds)
    return (float(deadline) if deadline > 0 else _NO_DEADLINE_SECONDS) + _MARGIN_SECONDS


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or f"HTTP {response.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list):
        problems = []
        for item in detail:
            if isinstance(item, dict):
                where = ".".join(str(part) for part in item.get("loc") or [])
                problems.append(f"{where}: {item.get('msg') or 'invalid'}")
        return "; ".join(problems) or f"HTTP {response.status_code}"
    return str(detail) if detail else f"HTTP {response.status_code}"


async def sync_inventory(provider: str, *, max_age_seconds: int | None = None) -> dict[str, Any]:
    """Sync the run organization's inventory provider ``provider`` (its id or name).

    Returns the API's answer: ``status`` (``ok``, ``partial``, ``error``,
    ``fresh`` or ``busy``), the provider's ``provider_id``, ``provider_name``
    and ``provider_type``, ``last_sync_at``, and for a sync that ran its
    ``history_id``, ``started_at``, ``finished_at``, ``duration_ms``,
    ``counts`` and ``error_message``.
    """
    from ..api_utils import internal_auth

    bound = _bound_step()
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must name an inventory provider by its id or name")
    if max_age_seconds is not None and (
        isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int)
    ):
        raise ValueError("max_age_seconds must be a whole number of seconds")
    body: dict[str, Any] = {"step_run_id": bound.step_run_id, "provider": provider.strip()}
    if max_age_seconds is not None:
        body["max_age_seconds"] = max_age_seconds
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.api_base_url.rstrip("/"),
            auth=internal_auth(),
            timeout=_timeout_seconds(),
        ) as client:
            response = await client.post(f"/internal/runs/{bound.run_id}/inventory/sync", json=body)
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"the inventory sync could not be requested: {str(exc) or type(exc).__name__}"
        ) from exc
    if response.status_code == 200:
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError("the API answered the sync with something other than JSON") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("the API answered the sync with something other than an object")
        logger.info(
            "Step %s of run %s asked to sync inventory provider %s: %s",
            bound.step_id,
            bound.run_id,
            payload.get("provider_id") or provider,
            payload.get("status"),
        )
        return payload
    detail = _detail(response)
    if response.status_code == 403:
        raise PermissionError(detail)
    if response.status_code == 404 and "provider" in detail.lower():
        raise LookupError(detail)
    if response.status_code in (400, 422):
        raise ValueError(detail)
    raise RuntimeError(f"the inventory sync was refused: {detail}")
