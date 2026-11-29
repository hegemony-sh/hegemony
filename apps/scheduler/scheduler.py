# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Background scheduler loop for recurring and one-time schedules."""

import asyncio
import logging
from typing import TypedDict

import httpx

from apps.worker.api_utils import get_internal_headers_async
from packages.core import get_settings

logger = logging.getLogger(__name__)

# Connection retry settings
MAX_BACKOFF_SECONDS = 60
INITIAL_BACKOFF_SECONDS = 2
IDLE_HEARTBEAT_POLLS = 10


class ScheduleTriggerError(RuntimeError):
    """A trigger the API refused, carrying the API's own reason.

    ``raise_for_status`` reports only the status line and the URL, which turned
    every refused trigger into an unexplained ``400 Bad Request`` in the log
    while the actual reason — an invalid flow input, a deleted flow — sat
    unread in the response body. This keeps that body on the exception so the
    warning the schedule loop already logs carries it.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"API returned HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


# Long enough for the API's own validation messages, which name every offending
# field; short enough that one refusal cannot dominate a log line.
MAX_ERROR_DETAIL_CHARS = 500


def _error_detail(response: httpx.Response) -> str:
    """Extract the API's error text from a response body, bounded in length.

    Every branch is capped: a ``detail`` that is not a string (FastAPI renders
    validation errors as a list of objects) would otherwise reach the log
    unbounded.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:MAX_ERROR_DETAIL_CHARS]
        if detail is not None:
            return str(detail)[:MAX_ERROR_DETAIL_CHARS]
    text = (response.text or "").strip()
    if text:
        return text[:MAX_ERROR_DETAIL_CHARS]
    return response.reason_phrase or "no response body"


class DueSchedule(TypedDict):
    """Schedule metadata needed for trigger logging."""

    schedule_id: str
    schedule_name: str | None
    flow_name: str | None


def _format_schedule_ref(schedule: DueSchedule) -> str:
    """Build a human-friendly schedule reference for logs."""
    schedule_id = schedule["schedule_id"]
    schedule_name = schedule.get("schedule_name")
    flow_name = schedule.get("flow_name")

    schedule_ref = f"{schedule_name} ({schedule_id})" if schedule_name else schedule_id
    return f"{schedule_ref} [flow={flow_name}]" if flow_name else schedule_ref


async def _wait_for_api(client: httpx.AsyncClient, stop_event: asyncio.Event) -> bool:
    """Wait for API to become available with exponential backoff.

    Returns True if API is available, False if stop_event was set.
    """
    backoff = INITIAL_BACKOFF_SECONDS
    consecutive_failures = 0

    while not stop_event.is_set():
        try:
            # Use the ready endpoint to check API health
            response = await client.get(f"{get_settings().api_base_url}/ready", timeout=5)
            if response.status_code == 200:
                if consecutive_failures > 0:
                    logger.warning(
                        "API connection restored after %d attempts",
                        consecutive_failures,
                        extra={"action": "api_reconnected"},
                    )
                return True
        except (httpx.ConnectError, httpx.TimeoutException):
            pass  # Expected during API restart

        consecutive_failures += 1
        if consecutive_failures == 1:
            logger.warning(
                "API unavailable, waiting for it to become ready...",
                extra={"action": "api_waiting"},
            )
        elif consecutive_failures % 5 == 0:
            logger.warning(
                "Still waiting for API (attempt %d)...",
                consecutive_failures,
                extra={"action": "api_waiting", "attempts": consecutive_failures},
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            return False  # stop_event was set
        except TimeoutError:
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
            continue

    return False


async def _fetch_due_schedules(client: httpx.AsyncClient) -> list[DueSchedule]:
    settings = get_settings()
    response = await client.get(
        f"{settings.api_base_url}/internal/schedules/due",
        headers=await get_internal_headers_async(),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        logger.warning(
            "Unexpected due-schedules response type: %s",
            type(payload).__name__,
            extra={"action": "schedule_bad_response"},
        )
        return []
    schedules_payload = payload.get("schedules")
    if not isinstance(schedules_payload, list):
        logger.warning(
            "Unexpected due-schedules payload: missing schedules list",
            extra={"action": "schedule_bad_response"},
        )
        return []

    schedules: list[DueSchedule] = []
    for item in schedules_payload:
        if not isinstance(item, dict):
            continue
        schedule_id = item.get("schedule_id")
        if schedule_id is None:
            continue
        schedules.append(
            {
                "schedule_id": str(schedule_id),
                "schedule_name": item.get("schedule_name"),
                "flow_name": item.get("flow_name"),
            }
        )
    return schedules


async def _trigger_schedule(client: httpx.AsyncClient, schedule: DueSchedule) -> str:
    schedule_id = schedule["schedule_id"]
    settings = get_settings()
    response = await client.post(
        f"{settings.api_base_url}/internal/schedules/{schedule_id}/trigger",
        headers=await get_internal_headers_async(),
    )
    if response.status_code == 409:
        logger.info(
            "Schedule trigger skipped (conflict): %s",
            _format_schedule_ref(schedule),
            extra={"action": "schedule_trigger_conflict", "schedule_id": schedule_id},
        )
        return "conflict"
    if response.status_code == 429:
        # The flow declares run limits and is at capacity. The API already
        # advanced this schedule to its next slot, so the occurrence was
        # deliberately skipped — reporting it as a trigger failure would log a
        # warning on every tick for, say, a flow whose cooldown exceeds its
        # schedule interval.
        logger.info(
            "Schedule trigger skipped (run limit): %s",
            _format_schedule_ref(schedule),
            extra={"action": "schedule_trigger_rate_limited", "schedule_id": schedule_id},
        )
        return "limited"
    if response.status_code >= 400:
        raise ScheduleTriggerError(response.status_code, _error_detail(response))

    response_payload = response.json() if response.content else {}
    if isinstance(response_payload, dict):
        schedule_name = response_payload.get("schedule_name")
        flow_name = response_payload.get("flow_name")
        if schedule_name is not None:
            schedule["schedule_name"] = schedule_name
        if flow_name is not None:
            schedule["flow_name"] = flow_name

    logger.info(
        "Triggered schedule: %s",
        _format_schedule_ref(schedule),
        extra={"action": "schedule_triggered", "schedule_id": schedule_id},
    )
    return "triggered"


async def _run_maintenance_tick(client: httpx.AsyncClient) -> dict[str, int]:
    """Trigger one API-owned maintenance tick and return summary counts."""
    settings = get_settings()
    response = await client.post(
        f"{settings.api_base_url}/internal/maintenance/tick",
        headers=await get_internal_headers_async(),
        timeout=settings.maintenance_tick_timeout_seconds,
    )
    response.raise_for_status()

    payload = response.json() if response.content else {}
    if not isinstance(payload, dict):
        raise ValueError(f"Unexpected maintenance tick response type: {type(payload).__name__}")

    ran_payload = payload.get("ran")
    skipped_payload = payload.get("skipped")
    if not isinstance(ran_payload, list) or not isinstance(skipped_payload, list):
        raise ValueError("Unexpected maintenance tick payload: expected ran/skipped lists")

    ran = ran_payload
    skipped = skipped_payload
    failed = sum(1 for item in ran if isinstance(item, dict) and item.get("status") == "FAILED")

    logger.info(
        "Maintenance tick summary: ran=%d skipped=%d failed=%d",
        len(ran),
        len(skipped),
        failed,
        extra={
            "action": "maintenance_tick_summary",
            "ran": len(ran),
            "skipped": len(skipped),
            "failed": failed,
        },
    )
    return {"ran": len(ran), "skipped": len(skipped), "failed": failed}


async def run_schedule_loop(stop_event: asyncio.Event) -> None:
    """Poll for due schedules and trigger runs."""
    # Logged once; each wait reads the setting again, so a value a platform
    # admin changes in Settings -> Platform Configuration applies to the next.
    poll_interval = get_settings().schedule_poll_interval_seconds
    idle_polls = 0

    logger.info(
        "Schedule loop starting",
        extra={"action": "schedule_loop_start", "interval": poll_interval},
    )

    async with httpx.AsyncClient(timeout=30) as client:
        while not stop_event.is_set():
            try:
                due_schedules = await _fetch_due_schedules(client)
                if due_schedules:
                    idle_polls = 0
                    logger.info(
                        "Scheduler found %d due schedule(s)",
                        len(due_schedules),
                        extra={
                            "action": "schedule_due_found",
                            "count": len(due_schedules),
                        },
                    )
                    results = await asyncio.gather(
                        *[_trigger_schedule(client, schedule) for schedule in due_schedules],
                        return_exceptions=True,
                    )
                    triggered_count = 0
                    conflict_count = 0
                    limited_count = 0
                    failure_count = 0
                    for schedule, result in zip(due_schedules, results, strict=True):
                        schedule_id = schedule["schedule_id"]
                        if isinstance(result, Exception):
                            failure_count += 1
                            error_extra: dict[str, object] = {
                                "action": "schedule_trigger_error",
                                "schedule_id": schedule_id,
                            }
                            if isinstance(result, ScheduleTriggerError):
                                error_extra["status_code"] = result.status_code
                                error_extra["detail"] = result.detail
                            logger.warning(
                                "Failed to trigger schedule %s: %s",
                                _format_schedule_ref(schedule),
                                result,
                                extra=error_extra,
                            )
                            continue

                        if result == "triggered":
                            triggered_count += 1
                        elif result == "conflict":
                            conflict_count += 1
                        elif result == "limited":
                            limited_count += 1
                        else:
                            failure_count += 1
                            logger.warning(
                                "Unknown scheduler trigger result for %s: %r",
                                _format_schedule_ref(schedule),
                                result,
                                extra={
                                    "action": "schedule_trigger_unknown_result",
                                    "schedule_id": schedule_id,
                                },
                            )

                    logger.info(
                        "Scheduler trigger summary: due=%d triggered=%d conflicts=%d "
                        "limited=%d failed=%d",
                        len(due_schedules),
                        triggered_count,
                        conflict_count,
                        limited_count,
                        failure_count,
                        extra={
                            "action": "schedule_trigger_summary",
                            "due": len(due_schedules),
                            "triggered": triggered_count,
                            "conflicts": conflict_count,
                            "failed": failure_count,
                        },
                    )
                else:
                    idle_polls += 1
                    if idle_polls % IDLE_HEARTBEAT_POLLS == 0:
                        logger.info(
                            "Scheduler heartbeat: no due schedules (idle_polls=%d)",
                            idle_polls,
                            extra={
                                "action": "schedule_idle_heartbeat",
                                "idle_polls": idle_polls,
                            },
                        )
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                # Connection errors during API restart - wait for API to recover
                logger.warning(
                    "API connection error: %s, waiting for recovery...",
                    type(exc).__name__,
                    extra={"action": "schedule_loop_api_error"},
                )
                if not await _wait_for_api(client, stop_event):
                    break  # stop_event was set
                continue  # Retry immediately after API recovers
            except httpx.HTTPStatusError as exc:
                # HTTP errors (4xx, 5xx) - log and continue polling
                logger.warning(
                    "Schedule loop HTTP error: %s %s",
                    exc.response.status_code,
                    exc.response.text[:200] if exc.response.text else "",
                    extra={
                        "action": "schedule_loop_http_error",
                        "status_code": exc.response.status_code,
                    },
                )
            except Exception as exc:
                # Unexpected errors - log with traceback
                logger.warning(
                    "Schedule loop error: %s",
                    exc,
                    extra={"action": "schedule_loop_error", "error": str(exc)},
                    exc_info=True,
                )

            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=get_settings().schedule_poll_interval_seconds
                )
            except TimeoutError:
                continue

    logger.info("Schedule loop stopped", extra={"action": "schedule_loop_stop"})


async def run_maintenance_loop(stop_event: asyncio.Event) -> None:
    """Poll the API maintenance endpoint on the configured interval."""
    settings = get_settings()
    if not settings.maintenance_enabled:
        logger.info(
            "Maintenance loop disabled by configuration",
            extra={"action": "maintenance_loop_disabled"},
        )
        return

    # Logged once; each wait reads the setting again (see run_schedule_loop).
    poll_interval = settings.maintenance_tick_interval_seconds
    idle_polls = 0

    logger.info(
        "Maintenance loop starting",
        extra={"action": "maintenance_loop_start", "interval": poll_interval},
    )

    # The tick timeout may exceed the interval: each _run_maintenance_tick call
    # runs synchronously, and the next interval is measured after it completes.
    async with httpx.AsyncClient(timeout=settings.maintenance_tick_timeout_seconds) as client:
        while not stop_event.is_set():
            try:
                summary = await _run_maintenance_tick(client)
                if summary["ran"] > 0:
                    idle_polls = 0
                else:
                    idle_polls += 1
                    if idle_polls % IDLE_HEARTBEAT_POLLS == 0:
                        logger.info(
                            "Maintenance heartbeat: no jobs ran (idle_polls=%d)",
                            idle_polls,
                            extra={
                                "action": "maintenance_idle_heartbeat",
                                "idle_polls": idle_polls,
                            },
                        )
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning(
                    "API connection error during maintenance tick: %s, waiting for recovery...",
                    type(exc).__name__,
                    extra={"action": "maintenance_loop_api_error"},
                )
                if not await _wait_for_api(client, stop_event):
                    break
                continue
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "Maintenance loop HTTP error: %s %s",
                    exc.response.status_code,
                    exc.response.text[:200] if exc.response.text else "",
                    extra={
                        "action": "maintenance_loop_http_error",
                        "status_code": exc.response.status_code,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Maintenance loop error: %s",
                    exc,
                    extra={"action": "maintenance_loop_error", "error": str(exc)},
                    exc_info=True,
                )

            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=get_settings().maintenance_tick_interval_seconds
                )
            except TimeoutError:
                continue

    logger.info("Maintenance loop stopped", extra={"action": "maintenance_loop_stop"})
