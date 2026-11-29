# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""NETCONF over SSH channel (RFC 6242) behind ``HandlerServices.open_netconf``.

The worker opens the SSH connection exactly as for ``open_shell`` (flow egress
gate for both hops, the organization's host-key trust checked for the NETCONF
``host:port``, the step SDK's SSH policy, the device's jump host, credentials
from ``device.access_config.ssh``) and starts the ``netconf`` subsystem. The
handler gets the subsystem's byte stream and speaks NETCONF itself (the
``netconf.*`` step wheel), so the worker carries no NETCONF protocol code.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

import asyncssh

from .shell_transport import DEFAULT_CONNECT_TIMEOUT, DeviceSsh, connect_device_ssh
from .ssh_handshake import HandshakeStalled

logger = logging.getLogger(__name__)

#: The SSH subsystem NETCONF runs in, and its port (RFC 6242, section 3). The
#: step SDK exports the same port as DEFAULT_NETCONF_PORT.
NETCONF_SUBSYSTEM = "netconf"
DEFAULT_NETCONF_PORT = 830
#: Least time the subsystem request gets after the SSH hops connected. The
#: whole open can therefore take up to this much longer than connect_timeout.
MIN_SUBSYSTEM_SECONDS = 1.0
#: An SSH handshake (key exchange and login) still unfinished this long after
#: TCP connected is given up and tried once more on a new connection. Catalyst
#: 3850s on IOS XE 16.12 now and then stall in the key exchange for good, while
#: a new connection succeeds in seconds.
HANDSHAKE_STALL_SECONDS = 15.0
#: Least connect budget the retry must still have: with a smaller
#: connect_timeout there is no retry (and no stall limit) at all.
MIN_RETRY_SECONDS = 10.0


class AsyncSSHNetconfChannel:
    """``hegemony_step_sdk.NetconfChannel`` over an asyncssh subsystem process."""

    def __init__(self, process: Any, ssh: DeviceSsh) -> None:
        self._process = process
        self._ssh = ssh
        self._closed = False
        #: Why the session ended, when it ended with an error ("" otherwise).
        self.disconnect_reason = ""

    async def write(self, data: bytes) -> None:
        """Send ``data`` to the device."""
        self._process.stdin.write(data)
        await self._process.stdin.drain()

    async def read(self, max_bytes: int = 65536) -> bytes:
        """Receive up to ``max_bytes``; ``b""`` once the session ended."""
        try:
            return await self._process.stdout.read(max_bytes)
        except (asyncssh.Error, ConnectionError, EOFError) as exc:
            # The protocol reads end of stream as "the device closed the
            # session"; the reason is kept for whoever needs to say why.
            self.disconnect_reason = str(exc) or type(exc).__name__
            logger.debug(
                "netconf session ended",
                extra={"host": self._ssh.host, "reason": self.disconnect_reason},
            )
            return b""

    async def close(self) -> None:
        """Close the subsystem, the connection and its tunnel (idempotent)."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._process.close()
        self._ssh.close()
        for connection in (self._ssh.connection, self._ssh.tunnel):
            if connection is None:
                continue
            try:
                await connection.wait_closed()
            except Exception:  # noqa: BLE001 - closing is best-effort
                logger.debug("netconf connection close wait failed", exc_info=True)


async def open_netconf_channel(
    device: dict[str, Any],
    *,
    port: int = DEFAULT_NETCONF_PORT,
    connect_timeout: float | None = None,
    allow_legacy_ssh: bool = False,
) -> AsyncSSHNetconfChannel:
    """Connect to ``device`` on ``port`` and start its ``netconf`` subsystem.

    ``connect_timeout`` bounds the SSH hops (including the host-key lookup and
    the credential resolution) and the subsystem request together, except
    that the subsystem request always gets at least ``MIN_SUBSYSTEM_SECONDS``:
    when the hops used up the budget, the open may overrun it by up to that.

    When the budget leaves room for it, a device SSH handshake that has not
    finished ``HANDSHAKE_STALL_SECONDS`` after TCP connected is abandoned and
    tried once more, on a new connection, with what is left of the budget.

    Raises:
        ValueError: missing host or credentials, or a port out of range.
        OSError / asyncssh.Error: connection failures, or a device without
            the netconf subsystem.
    """
    if not device.get("mgmt_host"):
        raise ValueError("Device has no mgmt_host configured")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError(f"invalid NETCONF port {port!r}")
    timeout = connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT
    started = time.perf_counter()
    # The same budget on the event loop's clock, for the handshake watch.
    deadline = asyncio.get_running_loop().time() + timeout
    stall = (
        HANDSHAKE_STALL_SECONDS if timeout >= HANDSHAKE_STALL_SECONDS + MIN_RETRY_SECONDS else None
    )
    try:
        ssh = await connect_device_ssh(
            device,
            port=port,
            kind="netconf connection",
            transport_id="netconf",
            connect_timeout=timeout,
            allow_legacy_ssh=allow_legacy_ssh,
            handshake_stall_seconds=stall,
            handshake_retry_seconds=MIN_RETRY_SECONDS,
            # The reserve is counted against this function's budget, which
            # started before connect_device_ssh's own setup.
            handshake_deadline=deadline,
        )
    except HandshakeStalled as exc:
        left = timeout - (time.perf_counter() - started)
        if left < MIN_RETRY_SECONDS:
            raise TimeoutError(f"{exc}; no connect budget left to try again") from exc
        logger.info(
            "netconf ssh handshake stalled; trying a new connection",
            extra={"host": device.get("mgmt_host"), "port": port, "budget_left": round(left, 1)},
        )
        # Bounded as a whole: the retry repeats the egress check, the host-key
        # lookup and the credential resolution, which the connect timeout of
        # connect_device_ssh does not count.
        try:
            ssh = await asyncio.wait_for(
                connect_device_ssh(
                    device,
                    port=port,
                    kind="netconf connection",
                    transport_id="netconf",
                    connect_timeout=left,
                    allow_legacy_ssh=allow_legacy_ssh,
                ),
                timeout=left,
            )
        except TimeoutError as retry_exc:
            raise TimeoutError(
                f"{exc}; a new connection did not open within the {left:.1f}s left of the "
                f"connect timeout of {timeout:.1f}s"
            ) from retry_exc
    from .secret_registry import register_step_secrets

    # The session's credentials join the step's redaction registry, so a
    # device that echoes one into a reply never puts it in an artifact.
    register_step_secrets(*(value or None for value in ssh.secrets))
    # The subsystem request shares the connect budget: a device that logs in
    # but never answers the channel open would otherwise hold the step until
    # its activity times out. At least a second, as the hops may have spent
    # the rest. stderr is discarded: NETCONF replies come on stdout only, and
    # an unread stderr would stall the channel once its window filled.
    remaining = max(timeout - (time.perf_counter() - started), MIN_SUBSYSTEM_SECONDS)
    try:
        process = await asyncio.wait_for(
            ssh.connection.create_process(
                subsystem=NETCONF_SUBSYSTEM, encoding=None, stderr=asyncssh.DEVNULL
            ),
            timeout=remaining,
        )
    except TimeoutError:
        ssh.close()
        raise TimeoutError(
            f"{device.get('mgmt_host')} did not open its netconf subsystem within the connect "
            f"timeout of {timeout:.1f}s"
        ) from None
    except BaseException:
        ssh.close()
        raise
    return AsyncSSHNetconfChannel(process, ssh)
