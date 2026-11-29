# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker connection registry for device-transport cancellation.

The device transports themselves live in the ``hegemony.device_transports``
plugin wheels (e.g. ``hegemony-transport-netmiko``); this module keeps only the
host-owned :class:`ConnectionRegistry`. When Temporal cancels an activity,
blocking device I/O in a thread pool keeps running — the registry lets both the
transport (which registers each live connection) and the worker's cancellation
path (``flow_activities``) force-close connections by step-run attempt. It
satisfies ``hegemony_step_sdk.ConnectionCancellationRegistry`` and is injected
into each transport by ``WorkerHandlerServices.connect``, which picks the key
(:attr:`apps.worker.step_run_context.StepRunBinding.cancellation_key`).
"""

import contextlib
import logging
import socket
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


def _safe_disconnect(connection) -> None:
    """Safely force-close a device connection, suppressing all errors.

    Netmiko's disconnect() and Paramiko's close() can raise decode errors when
    reading from a closed connection, so the registry shuts the underlying
    socket down at the OS level without triggering any reads. The transport
    wheel carries its own copy for its own disconnect path; this one backs the
    registry's cancellation force-close.
    """
    if not connection:
        return

    try:
        transport = getattr(connection, "remote_conn_pre", None)
        if transport is not None:
            sock = getattr(transport, "sock", None)
            if sock is not None:
                # Socket may already be closed or in an error state.
                with contextlib.suppress(Exception):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(Exception):
                    sock.close()

            with contextlib.suppress(Exception):
                transport.close()

        channel = getattr(connection, "remote_conn", None)
        if channel is not None:
            with contextlib.suppress(Exception):
                channel.close()
    except Exception:
        # Final catch-all: closing is best-effort.
        pass


# ============================================================
# Connection Registry for Activity Cancellation Support
# ============================================================
# When Temporal cancels an activity, blocking SSH operations in thread pools
# continue running. This registry allows us to forcefully close connections
# when cancellation is detected.


#: How long a cancelled key stays cancelled. A transport thread outlives its
#: cancelled activity until its own I/O fails or times out, and checks
#: ``is_cancelled`` until then; this comfortably outlasts the longest step
#: timeout while keeping the set from growing for the worker's lifetime.
CANCELLED_RETENTION_SECONDS = 24 * 3600.0


class ConnectionRegistry:
    """Global registry of active SSH connections for cancellation support.

    Thread-safe tracking of Netmiko connections by key — one step-run attempt
    per key (see ``StepRunBinding.cancellation_key``), so a retry never shares
    a key with the attempt it replaces. When an activity is cancelled, we can
    forcefully close all connections associated with that attempt.
    """

    def __init__(self):
        self._connections: dict[str, list[Any]] = {}  # key -> [connections]
        # key -> monotonic time it was cancelled; pruned after the retention.
        self._cancelled: dict[str, float] = {}
        self._lock = threading.Lock()

    def register(self, step_run_id: str, connection: Any) -> None:
        """Register a connection for a step run.

        A connection that registers after its key was cancelled — the
        transport thread was still connecting when the activity was cancelled
        — is closed at once instead of being left to run.
        """
        with self._lock:
            cancelled = step_run_id in self._cancelled
            if not cancelled:
                self._connections.setdefault(step_run_id, []).append(connection)
        if cancelled:
            _safe_disconnect(connection)
            logger.info(f"Closed connection registered after step {step_run_id} was cancelled")
            return
        logger.debug(f"Registered connection for step {step_run_id}")

    def unregister(self, step_run_id: str, connection: Any) -> None:
        """Unregister a specific connection."""
        with self._lock:
            if step_run_id in self._connections:
                try:
                    self._connections[step_run_id].remove(connection)
                    if not self._connections[step_run_id]:
                        del self._connections[step_run_id]
                except ValueError:
                    pass  # Connection not in list

    def cancel_all(self, step_run_id: str) -> int:
        """Forcefully close all connections for a step run.

        Also marks the step as cancelled so sync loops can check and exit.
        Returns the number of connections closed.
        """
        now = time.monotonic()
        with self._lock:
            connections = self._connections.pop(step_run_id, [])
            # Prune before marking: the set only grows here.
            expired = [
                key
                for key, cancelled_at in self._cancelled.items()
                if now - cancelled_at > CANCELLED_RETENTION_SECONDS
            ]
            for key in expired:
                del self._cancelled[key]
            self._cancelled[step_run_id] = now  # Mark as cancelled

        closed = 0
        for conn in connections:
            try:
                _safe_disconnect(conn)
                closed += 1
            except Exception as e:
                logger.warning(f"Error closing connection during cancel: {e}")

        if closed > 0:
            logger.info(f"Cancelled {closed} connection(s) for step {step_run_id}")

        return closed

    def cancel_all_for_run(self, run_id: str) -> int:
        """Cancel all connections for step_run_ids that start with run_id prefix."""
        to_cancel = []
        with self._lock:
            for step_run_id in list(self._connections.keys()):
                if step_run_id.startswith(run_id):
                    to_cancel.append(step_run_id)

        total = 0
        for step_run_id in to_cancel:
            total += self.cancel_all(step_run_id)
        return total

    def is_cancelled(self, step_run_id: str | None) -> bool:
        """Check if a step has been cancelled."""
        if step_run_id is None:
            return False
        with self._lock:
            return step_run_id in self._cancelled

    def clear_cancelled(self, step_run_id: str) -> None:
        """Clear the cancelled flag for a key."""
        with self._lock:
            self._cancelled.pop(step_run_id, None)

    def get_active_count(self) -> int:
        """Get count of active connections."""
        with self._lock:
            return sum(len(conns) for conns in self._connections.values())


# Global connection registry instance
connection_registry = ConnectionRegistry()
