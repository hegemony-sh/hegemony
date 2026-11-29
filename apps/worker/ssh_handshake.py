# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Give up an SSH handshake that stalls after the TCP connection opened.

Used by ``connect_device_ssh`` for the device login and by
``host_key_trust.learn_before_login`` for the first-contact key fetch, so a
caller (the NETCONF channel) can try a new connection within its budget.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncssh


class HandshakeStalled(TimeoutError):
    """The device's SSH handshake made no progress for the stall limit after TCP connected."""


class HandshakeWatch:
    """Gives up an SSH connect whose handshake stalls after the TCP connection opened.

    Some devices (Catalyst 3850 on IOS XE 16.12, offering only
    diffie-hellman-group-exchange) now and then accept the TCP connection and
    never finish the key exchange; a new connection then usually succeeds.
    The clock starts when TCP connects (``connection_made``) and stops when
    the login completes (``auth_completed``), or when the watched call
    returns (a host-key fetch ends after the key exchange, without a login). It is armed only when, at that
    moment, the connect budget still holds the stall limit plus
    ``retry_seconds`` for a new attempt; otherwise the handshake keeps the
    whole budget, as without a stall limit.
    """

    def __init__(
        self,
        stall_seconds: float | None,
        retry_seconds: float = 0.0,
        deadline: float | None = None,
    ) -> None:
        self._stall = stall_seconds
        self._retry = retry_seconds
        #: The caller's own deadline (event-loop time), when its budget
        #: started before this connect's setup did.
        self._caller_deadline = deadline
        self._deadline = 0.0
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Future[Any] | None = None
        self.stalled = False

    def wrap(self, options: dict[str, Any]) -> dict[str, Any]:
        """``options`` with its client class (the SSH policy's) watched."""
        if self._stall is None:
            return options
        watch = self
        base = options.get("client_factory") or asyncssh.SSHClient

        class _WatchedClient(base):  # type: ignore[misc, valid-type]
            def connection_made(self, conn: asyncssh.SSHClientConnection) -> None:
                loop = asyncio.get_running_loop()
                if (
                    watch._stall is not None
                    and watch._timer is None
                    and watch._deadline - loop.time() >= watch._stall + watch._retry
                ):
                    watch._timer = loop.call_later(watch._stall, watch._give_up)
                super().connection_made(conn)

            def auth_completed(self) -> None:
                watch._stop()
                super().auth_completed()

        return {**options, "client_factory": _WatchedClient}

    def _give_up(self) -> None:
        self.stalled = True
        if self._task is not None:
            self._task.cancel()

    def _stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    async def run(self, connect: Any, *, timeout: float, host: str) -> Any:
        """Await ``connect`` within ``timeout``; HandshakeStalled when the handshake stalls."""
        self._deadline = asyncio.get_running_loop().time() + timeout
        if self._caller_deadline is not None:
            self._deadline = min(self._deadline, self._caller_deadline)
        self._task = asyncio.ensure_future(connect)
        try:
            return await asyncio.wait_for(self._task, timeout=timeout)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self.stalled and (current is None or not current.cancelling()):
                raise HandshakeStalled(
                    f"{host} accepted the TCP connection, but its SSH handshake made no "
                    f"progress for {self._stall:g} s"
                ) from None
            raise
        finally:
            self._stop()
