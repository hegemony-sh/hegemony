# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Follow the platform settings a platform admin stores in the UI.

Workers and the scheduler have no database of their own: they ask the API
(``GET /internal/platform-configuration/overrides``) for the stored values and
apply them with :func:`packages.core.settings_overrides.apply_overrides`. A
stored value wins over this process's environment variable, so every process
runs with what the Platform Configuration page shows.

Best-effort: an unreachable API, or values this process cannot validate, are
logged and the values in force stay.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import httpx

from packages.core.settings import get_settings
from packages.core.settings_overrides import (
    REFRESH_SECONDS,
    SettingsOverrideError,
    add_change_listener,
    applied_overrides,
    apply_log_level,
    apply_overrides,
    overrides_fingerprint,
)

from .api_utils import get_internal_headers_async

logger = logging.getLogger(__name__)

__all__ = [
    "follow_platform_settings",
    "load_platform_settings",
    "load_platform_settings_at_startup",
]

_listening = False


async def load_platform_settings(*, at_startup: bool = False) -> list[str]:
    """Fetch the stored values once and apply them when they changed; return what changed.

    ``at_startup`` also applies the settings marked ``restart_required``; the
    periodic refresh leaves those as the process started with them.
    """
    global _listening
    if not _listening:
        add_change_listener(apply_log_level)
        _listening = True
    base_url = get_settings().api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await client.get(
            "/internal/platform-configuration/overrides",
            headers=await get_internal_headers_async(),
            timeout=10,
        )
        resp.raise_for_status()
        payload = resp.json()
    values = dict(payload.get("overrides") or {})
    if not at_startup and overrides_fingerprint(values) == overrides_fingerprint(
        applied_overrides()
    ):
        return []
    try:
        changed = apply_overrides(values, at_startup=at_startup)
    except SettingsOverrideError as exc:
        logger.error(
            "Stored platform settings do not validate here; the values in force stay: %s",
            exc,
            extra={"action": "platform_settings_refresh_failed"},
        )
        return []
    if changed:
        logger.info(
            "Platform settings changed: %s",
            ", ".join(changed),
            extra={"action": "platform_settings_applied", "settings": changed},
        )
    return changed


# Waits between startup attempts: about a minute in all.
STARTUP_RETRY_DELAYS: tuple[float, ...] = (1, 2, 4, 8, 15, 15, 15)


async def load_platform_settings_at_startup() -> bool:
    """Load the stored values at startup, retrying while the API is unreachable.

    Settings marked ``restart_required`` are applied only here: the periodic
    refresh never applies them, so a process that started without them runs
    on the environment's values until its next restart. Retry for about a
    minute, then go on with the environment's values and say so loudly.
    Return whether the stored values were loaded.
    """
    for delay in (*STARTUP_RETRY_DELAYS, None):
        try:
            await load_platform_settings(at_startup=True)
            return True
        except Exception as exc:
            if delay is None:
                logger.error(
                    "Could not load the platform settings stored in the UI at startup; "
                    "running on the environment's values. Settings that need a restart "
                    "take the stored values only after the next restart: %s",
                    exc,
                    extra={"action": "platform_settings_startup_failed"},
                )
                return False
            logger.warning(
                "Could not load the platform settings stored in the UI yet; retrying in %ss: %s",
                delay,
                exc,
            )
            await asyncio.sleep(delay)
    return False


async def follow_platform_settings(stop_event: asyncio.Event | None = None) -> None:
    """Apply stored values every few seconds until ``stop_event`` is set or cancelled."""
    while stop_event is None or not stop_event.is_set():
        try:
            await load_platform_settings()
        except Exception as exc:
            logger.warning("Platform settings refresh failed: %s", exc)
        if stop_event is None:
            await asyncio.sleep(REFRESH_SECONDS)
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=REFRESH_SECONDS)
