# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Dedicated scheduler runner for Hegemony."""

import asyncio
import contextlib
import logging
import signal
import sys

from packages.core import get_build_info, get_settings, setup_logging, setup_metrics, setup_tracing
from packages.core.service_auth import set_service_kind
from packages.core.tls import accept_private_cas_as_in_1_0

from .scheduler import run_maintenance_loop, run_schedule_loop

# Initialize settings, logging, and tracing
settings = get_settings()
setup_logging(settings.log_level)
accept_private_cas_as_in_1_0()
setup_tracing("hegemony-scheduler")
setup_metrics("hegemony-scheduler")
# Log in to the API as the scheduler's own Keycloak client, not the workers'.
set_service_kind("scheduler")

logger = logging.getLogger(__name__)


async def run_scheduler(stop_event: asyncio.Event) -> None:
    """Run the scheduler loop.

    Args:
        stop_event: Event to signal graceful shutdown
    """
    logger.info(
        "Scheduler starting",
        extra={
            "action": "scheduler_starting",
            **get_build_info().log_fields(),
            "poll_interval": settings.schedule_poll_interval_seconds,
        },
    )

    # Platform settings stored in the UI win over this process's environment.
    # Load them before the loops read a setting once for good; a third task
    # follows later changes.
    from apps.worker.platform_settings import (
        follow_platform_settings,
        load_platform_settings_at_startup,
    )

    await load_platform_settings_at_startup()

    tasks = [
        asyncio.create_task(run_schedule_loop(stop_event), name="schedule-loop"),
        asyncio.create_task(run_maintenance_loop(stop_event), name="maintenance-loop"),
        asyncio.create_task(follow_platform_settings(stop_event), name="platform-settings"),
    ]

    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for task, result in zip(tasks, results, strict=True):
            if isinstance(result, Exception):
                logger.exception(
                    "Scheduler loop failed: %s",
                    task.get_name(),
                    extra={"action": "scheduler_loop_failed", "loop": task.get_name()},
                    exc_info=result,
                )
    except asyncio.CancelledError:
        logger.info(
            "Scheduler shutdown requested",
            extra={"action": "scheduler_shutdown_requested"},
        )
        stop_event.set()
        for task in tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_with_signal_handling() -> None:
    """Run scheduler with signal handling for graceful shutdown."""
    stop_event = asyncio.Event()
    scheduler_task: asyncio.Task | None = None

    def signal_handler(sig: signal.Signals) -> None:
        """Handle shutdown signals."""
        logger.info(
            "Received shutdown signal",
            extra={"action": "shutdown_signal", "signal": sig.name},
        )
        stop_event.set()
        # If task hasn't started yet, we'll check stop_event before creating it
        # If task is running, setting stop_event will trigger graceful shutdown

    # Set up signal handlers
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda s=sig: signal_handler(s))
        except NotImplementedError:
            # Windows doesn't support add_signal_handler for SIGTERM
            # Fall back to signal.signal for basic handling
            signal.signal(sig, lambda s, f, sig=sig: signal_handler(sig))

    # Check if shutdown was signaled before we even start
    if stop_event.is_set():
        logger.info(
            "Shutdown signal received before scheduler start, exiting",
            extra={"action": "early_shutdown"},
        )
        return

    # Run the scheduler
    scheduler_task = asyncio.create_task(run_scheduler(stop_event))

    try:
        await scheduler_task
    except asyncio.CancelledError:
        logger.info(
            "Scheduler task cancelled, shutting down gracefully",
            extra={"action": "scheduler_graceful_shutdown"},
        )
        # Ensure stop_event is set for the scheduler loop
        stop_event.set()
        # Give the task a brief moment to observe stop_event and exit cleanly
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(scheduler_task), timeout=5.0)
    except Exception as e:
        logger.exception(
            "Scheduler crashed with exception",
            extra={"action": "scheduler_crash", "error": str(e)},
        )
        raise

    logger.info("Scheduler shutdown complete", extra={"action": "scheduler_stopped"})


def main() -> None:
    """Entry point for the scheduler with signal handling."""
    try:
        asyncio.run(run_with_signal_handling())
    except KeyboardInterrupt:
        # Handle Ctrl+C gracefully
        logger.info("Scheduler interrupted by user")
        sys.exit(0)


if __name__ == "__main__":
    main()
