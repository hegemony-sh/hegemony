# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker -> API connectivity state tracker.

Lightweight in-process tracker that observes the success/failure of every
outbound HTTP call to the Hegemony API and fires registered callbacks on
``down -> up`` transitions. This is the trigger for re-registering the
worker's env-key snapshot after the API was restarted (and forgot the
worker's previous report).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Literal

logger = logging.getLogger(__name__)

ConnectivityState = Literal["unknown", "up", "down"]
OnReconnectCallback = Callable[[], Awaitable[None]]


class ConnectivityTracker:
    """Tracks API reachability and notifies on reconnect."""

    def __init__(self) -> None:
        self._state: ConnectivityState = "unknown"
        self._callbacks: list[OnReconnectCallback] = []
        self._lock = threading.Lock()
        # Captured lazily the first time _fire_callbacks() runs on the event
        # loop thread, so that subsequent calls from worker threads can
        # schedule coroutines via run_coroutine_threadsafe instead of the
        # non-thread-safe loop.create_task().
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def state(self) -> ConnectivityState:
        """Return the last observed connectivity state (``unknown`` before any call)."""
        return self._state

    def register_on_reconnect(self, callback: OnReconnectCallback) -> None:
        """Register an async callback fired on every ``down -> up`` transition."""
        with self._lock:
            self._callbacks.append(callback)

    def mark_success(self) -> None:
        """Record a successful API call. Schedules reconnect callbacks if rising edge."""
        with self._lock:
            previous = self._state
            self._state = "up"
            fire_reconnect = previous == "down"
        if fire_reconnect:
            logger.info(
                "API connectivity restored",
                extra={"action": "api_reconnect", "previous_state": previous},
            )
            self._fire_callbacks()

    def mark_failure(self) -> None:
        """Record a failed API call (network error or 5xx)."""
        with self._lock:
            previous = self._state
            self._state = "down"
        if previous != "down":
            logger.warning(
                "API connectivity lost",
                extra={"action": "api_disconnect", "previous_state": previous},
            )

    def _fire_callbacks(self) -> None:
        # Fast path: caller is on the event loop thread.
        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
            on_loop_thread = True
        except RuntimeError:
            loop = self._loop
            on_loop_thread = False
        if loop is None or loop.is_closed():
            logger.warning(
                "Reconnect callbacks skipped: no running event loop",
                extra={"action": "api_reconnect_callback_skipped"},
            )
            return
        with self._lock:
            callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                if on_loop_thread:
                    loop.create_task(self._run_callback(cb))
                else:
                    # Called from a worker thread (e.g. httpx callback in a
                    # thread pool). loop.create_task() is not thread-safe;
                    # run_coroutine_threadsafe is the supported primitive.
                    asyncio.run_coroutine_threadsafe(self._run_callback(cb), loop)
            except RuntimeError:
                # Loop may have been closed between the is_closed() check and
                # this call (shutdown race). Log and continue with remaining
                # callbacks rather than propagating into mark_success().
                logger.warning(
                    "Reconnect callback scheduling failed: event loop unavailable",
                    extra={"action": "api_reconnect_callback_schedule_failed"},
                )

    @staticmethod
    async def _run_callback(callback: OnReconnectCallback) -> None:
        try:
            await callback()
        except Exception:
            logger.exception(
                "Reconnect callback failed",
                extra={"action": "api_reconnect_callback_error"},
            )


_tracker = ConnectivityTracker()


def get_tracker() -> ConnectivityTracker:
    """Return the process-wide connectivity tracker."""
    return _tracker
