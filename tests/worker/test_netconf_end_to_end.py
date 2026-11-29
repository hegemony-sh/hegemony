# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``services.open_netconf`` against a real asyncssh server in this process.

The server serves the ``netconf`` subsystem as bytes (``encoding=None``; a
text server would decode the stream and break binary framing), so the key
exchange, the host-key check for the NETCONF port, the login and the
subsystem request are what is under test; only the internal API is in memory
(``host_key_api``).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import asyncssh
import pytest

from apps.worker.step_handlers.services import WorkerHandlerServices

USERNAME, PASSWORD = "admin", "device-pw"
JUMP_USER, JUMP_PASSWORD = "jumper", "jump-pw"
REFS = {"user": USERNAME, "pass": PASSWORD, "jump-user": JUMP_USER, "jump-pass": JUMP_PASSWORD}


def _line(key: asyncssh.SSHKey) -> str:
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


@pytest.fixture(autouse=True)
def resolve_refs(monkeypatch):
    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", lambda *a, **k: None)

    async def resolve(ref, **kwargs):
        return REFS.get(ref, "")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", resolve)


class _Server(asyncssh.SSHServer):
    """A login server; ``forwards`` lets it act as a jump host."""

    def __init__(self, seen: dict[str, list], user: str, password: str) -> None:
        self._seen = seen
        self._login = (user, password)

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._seen["connections"].append(conn)

    def connection_lost(self, exc: Exception | None) -> None:
        self._seen["lost"].append(exc)

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def kbdint_auth_supported(self) -> bool:
        return False

    def validate_password(self, username: str, password: str) -> bool:
        self._seen["passwords"].append(password)
        return (username, password) == self._login

    def connection_requested(self, *_args) -> bool:
        return True  # a jump host forwards to the device

    def session_requested(self):
        # Only asked when the server has no process factory (no NETCONF).
        return _NoSubsystems()


async def _netconf(process: asyncssh.SSHServerProcess) -> None:
    """The ``netconf`` subsystem: a hello, then every write echoed back as bytes."""
    if process.subsystem != "netconf":
        process.exit(1)
        return
    process.stdout.write(b"<hello/>]]>]]>")
    while True:
        data = await process.stdin.read(65536)
        if not data:
            break
        process.stdout.write(b"echo:" + data)
    with contextlib.suppress(Exception):
        process.exit(0)


class _NoSubsystems(asyncssh.SSHServerSession):
    """A session that refuses every subsystem (a device without NETCONF)."""

    def subsystem_requested(self, subsystem: str) -> bool:
        return False


Serve = Callable[..., Awaitable[int]]


@pytest.fixture
async def servers() -> AsyncIterator[tuple[Serve, dict[str, dict[str, list]]]]:
    """Start SSH servers by role ("device", "jump"); returns each one's port."""
    running: list[Any] = []
    seen: dict[str, dict[str, list]] = {}

    async def serve(
        role: str,
        key: asyncssh.SSHKey,
        *,
        netconf: bool = True,
        login: tuple[str, str] = (USERNAME, PASSWORD),
    ) -> int:
        seen[role] = {"connections": [], "lost": [], "passwords": []}
        server = await asyncssh.create_server(
            lambda: _Server(seen[role], *login),
            "127.0.0.1",
            0,
            server_host_keys=[key],
            # A process factory serves every session, so a server without
            # NETCONF has none: its sessions refuse subsystems instead.
            process_factory=_netconf if netconf else None,
            encoding=None,
        )
        running.append(server)
        return server.sockets[0].getsockname()[1]

    yield serve, seen
    for server in running:
        server.close()
        await server.wait_closed()


def _device(*, jump_port: int | None = None) -> dict[str, Any]:
    access: dict[str, Any] = {"ssh": {"username_ref": "user", "password_ref": "pass"}}
    if jump_port is not None:
        access["jump_host"] = {
            "host": "127.0.0.1",
            "port": jump_port,
            "username_ref": "jump-user",
            "password_ref": "jump-pass",
        }
    # mgmt_port is the CLI port; NETCONF is reached on the port the step asks for.
    return {
        "id": "r1",
        "name": "r1",
        "mgmt_host": "127.0.0.1",
        "mgmt_port": 22,
        "access_config": access,
    }


async def _read_until(channel: Any, marker: bytes) -> bytes:
    data = b""
    while marker not in data:
        chunk = await asyncio.wait_for(channel.read(), timeout=5)
        assert chunk, f"the session ended before {marker!r}; got {data!r}"
        data += chunk
    return data


async def test_bytes_flow_both_ways_and_the_key_is_learned_for_the_netconf_port(
    host_key_api, servers
):
    serve, seen = servers
    key = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve("device", key)

    channel = await WorkerHandlerServices().open_netconf(_device(), port=port, connect_timeout=5)
    try:
        assert await _read_until(channel, b"]]>]]>") == b"<hello/>]]>]]>"
        payload = bytes(range(256))  # not text: the channel must not decode it
        await channel.write(payload)
        assert await _read_until(channel, payload[-8:]) == b"echo:" + payload
    finally:
        await channel.close()

    assert host_key_api.keys[("127.0.0.1", port)] == [_line(key)]
    assert ("127.0.0.1", 22) not in host_key_api.keys
    assert seen["device"]["passwords"] == [PASSWORD]


async def test_strict_mode_refuses_an_unknown_key_before_logging_in(host_key_api, servers):
    serve, seen = servers
    port = await serve("device", asyncssh.generate_private_key("ssh-ed25519"))
    host_key_api.mode = "strict"

    with pytest.raises(Exception, match="strict"):
        await WorkerHandlerServices().open_netconf(_device(), port=port, connect_timeout=5)

    assert seen["device"]["passwords"] == []
    assert host_key_api.keys.get(("127.0.0.1", port), []) == []


async def test_a_server_without_the_subsystem_fails_and_is_disconnected(host_key_api, servers):
    serve, seen = servers
    port = await serve("device", asyncssh.generate_private_key("ssh-ed25519"), netconf=False)

    with pytest.raises(asyncssh.ChannelOpenError):
        await WorkerHandlerServices().open_netconf(_device(), port=port, connect_timeout=5)

    assert seen["device"]["passwords"] == [PASSWORD]
    for _ in range(50):  # the worker closes; the server sees it shortly after
        if seen["device"]["lost"]:
            break
        await asyncio.sleep(0.02)
    assert len(seen["device"]["lost"]) == 1


async def test_close_ends_the_device_session_and_the_jump_host_tunnel(host_key_api, servers):
    serve, seen = servers
    device_key = asyncssh.generate_private_key("ssh-ed25519")
    jump_key = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve("device", device_key)
    jump_port = await serve("jump", jump_key, netconf=False, login=(JUMP_USER, JUMP_PASSWORD))

    channel = await WorkerHandlerServices().open_netconf(
        _device(jump_port=jump_port), port=port, connect_timeout=5
    )
    assert await _read_until(channel, b"]]>]]>") == b"<hello/>]]>]]>"
    assert seen["jump"]["passwords"] == [JUMP_PASSWORD]
    assert seen["device"]["passwords"] == [PASSWORD]
    assert host_key_api.keys[("127.0.0.1", jump_port)] == [_line(jump_key)]
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(device_key)]

    await channel.close()
    await channel.close()  # idempotent

    for _ in range(50):
        if seen["device"]["lost"] and seen["jump"]["lost"]:
            break
        await asyncio.sleep(0.02)
    assert len(seen["device"]["lost"]) == 1
    assert len(seen["jump"]["lost"]) == 1
    assert await channel.read() == b""
