# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the NETCONF over SSH channel behind services.open_netconf."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncssh
import pytest

from apps.worker.netconf_transport import (
    DEFAULT_NETCONF_PORT,
    AsyncSSHNetconfChannel,
    open_netconf_channel,
)

DEVICE: dict[str, Any] = {
    "id": "r1",
    "name": "edge-1",
    "mgmt_host": "192.0.2.30",
    "mgmt_port": 22,
    "access_config": {"ssh": {"username_ref": "netops", "password_ref": "netops-pass"}},
}


@pytest.fixture(autouse=True)
def _host_keys_unchecked(host_key_api):
    """Host-key checks have their own tests (``test_host_key_trust.py``)."""
    host_key_api.mode = "off"


class _FakeProcess:
    def __init__(self) -> None:
        self.stdin = MagicMock()
        self.stdin.drain = AsyncMock()
        self.stdout = MagicMock()
        self.stdout.read = AsyncMock(return_value=b"<hello/>]]>]]>")
        self.close = MagicMock()


def _fake_connect(captured: dict[str, Any], process: _FakeProcess):
    connection = MagicMock()
    connection.create_process = AsyncMock(return_value=process)
    connection.close = MagicMock()
    connection.wait_closed = AsyncMock()

    async def fake_connect(host, **kwargs):
        captured["host"] = host
        captured.update(kwargs)
        return connection

    return fake_connect, connection


@pytest.fixture
def resolved(monkeypatch):
    async def fake_resolve(ref, *, source):
        return {"netops": "netops-user", "netops-pass": "n3tconf-secret"}[ref]

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    registered: list[tuple] = []
    monkeypatch.setattr(
        "apps.worker.secret_registry.register_step_secrets",
        lambda *values: registered.append(values),
    )
    return registered


async def test_opens_the_netconf_subsystem_on_port_830(monkeypatch, resolved):
    captured: dict[str, Any] = {}
    process = _FakeProcess()
    fake_connect, connection = _fake_connect(captured, process)
    monkeypatch.setattr("asyncssh.connect", fake_connect)
    dials: list[tuple] = []

    async def fake_dial(host, port, proto, *, kind):
        dials.append((host, port, proto, kind))

    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial_async", fake_dial)

    channel = await open_netconf_channel(DEVICE, connect_timeout=5)

    assert isinstance(channel, AsyncSSHNetconfChannel)
    assert captured["host"] == "192.0.2.30"
    # The NETCONF port, not the device's CLI port.
    assert captured["port"] == DEFAULT_NETCONF_PORT == 830
    assert captured["username"] == "netops-user"
    assert captured["password"] == "n3tconf-secret"
    assert captured["client_keys"] is None
    assert dials == [("192.0.2.30", 830, "tcp", "netconf connection")]
    connection.create_process.assert_awaited_once_with(
        subsystem="netconf", encoding=None, stderr=asyncssh.DEVNULL
    )
    assert any("n3tconf-secret" in values for values in resolved)


async def test_the_channel_carries_bytes_and_closes_once(monkeypatch, resolved):
    process = _FakeProcess()
    fake_connect, connection = _fake_connect({}, process)
    monkeypatch.setattr("asyncssh.connect", fake_connect)

    channel = await open_netconf_channel(DEVICE, port=2830)
    await channel.write(b"<hello/>]]>]]>")
    process.stdin.write.assert_called_once_with(b"<hello/>]]>]]>")
    process.stdin.drain.assert_awaited_once()
    assert await channel.read(100) == b"<hello/>]]>]]>"
    process.stdout.read.assert_awaited_with(100)

    await channel.close()
    await channel.close()
    process.close.assert_called_once()
    connection.close.assert_called_once()
    connection.wait_closed.assert_awaited_once()


async def test_a_dropped_session_reads_as_end_of_stream(monkeypatch, resolved, caplog):
    process = _FakeProcess()
    process.stdout.read = AsyncMock(side_effect=asyncssh.ConnectionLost("gone"))
    fake_connect, _ = _fake_connect({}, process)
    monkeypatch.setattr("asyncssh.connect", fake_connect)

    channel = await open_netconf_channel(DEVICE)
    with caplog.at_level(logging.DEBUG, logger="apps.worker.netconf_transport"):
        assert await channel.read() == b""
    assert channel.disconnect_reason == "gone"
    assert any(record.__dict__.get("reason") == "gone" for record in caplog.records)


async def test_a_device_without_the_subsystem_closes_the_connection(monkeypatch, resolved):
    process = _FakeProcess()
    fake_connect, connection = _fake_connect({}, process)
    connection.create_process = AsyncMock(
        side_effect=asyncssh.ChannelOpenError(1, "subsystem request failed")
    )
    monkeypatch.setattr("asyncssh.connect", fake_connect)

    with pytest.raises(asyncssh.ChannelOpenError):
        await open_netconf_channel(DEVICE)
    connection.close.assert_called_once()


@pytest.mark.parametrize("port", [0, 70000, True, "830"])
async def test_an_invalid_port_is_refused(port):
    with pytest.raises(ValueError, match="invalid NETCONF port"):
        await open_netconf_channel(DEVICE, port=port)


async def test_a_device_without_a_host_is_refused():
    with pytest.raises(ValueError, match="mgmt_host"):
        await open_netconf_channel({"id": "x", "access_config": {"ssh": {}}})


async def test_the_service_delegates_to_the_channel(monkeypatch):
    from apps.worker.step_handlers import services as services_module

    seen: dict[str, Any] = {}

    async def fake_open(device, **kwargs):
        seen.update(kwargs, device=device)
        return "channel"

    monkeypatch.setattr("apps.worker.netconf_transport.open_netconf_channel", fake_open)
    service_class = next(
        value
        for value in vars(services_module).values()
        if isinstance(value, type)
        and hasattr(value, "open_shell")
        and hasattr(value, "open_netconf")
    )
    instance = service_class.__new__(service_class)
    result = await instance.open_netconf(DEVICE, port=2830, connect_timeout=3.0)
    assert result == "channel"
    assert seen == {
        "device": DEVICE,
        "port": 2830,
        "connect_timeout": 3.0,
        "allow_legacy_ssh": False,
    }


async def test_a_subsystem_that_never_opens_times_out_and_closes(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    fake_connect, connection = _fake_connect({}, process)

    async def never_opens(**kwargs):
        await asyncio.sleep(60)

    connection.create_process = never_opens
    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_SUBSYSTEM_SECONDS", 0.05)

    with pytest.raises(TimeoutError, match="did not open its netconf subsystem"):
        await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=0.05), timeout=5)
    connection.close.assert_called_once()


# --- A stalled SSH handshake is tried once more ---------------------------------


def _handshake_connect(connection, behaviours: list[str], calls: list[dict[str, Any]]):
    """asyncssh.connect stand-in: each call follows the next behaviour.

    "stall": TCP connects (connection_made), then the handshake never ends.
    "ok": TCP connects, the login completes, the connection is returned.
    """
    import asyncio

    async def fake_connect(host, **kwargs):
        calls.append(kwargs)
        behaviour = behaviours.pop(0)
        client = kwargs["client_factory"]()
        client.connection_made(connection)
        if behaviour == "stall":
            await asyncio.sleep(60)
        client.auth_completed()
        return connection

    return fake_connect


async def test_a_stalled_handshake_is_retried_on_a_new_connection(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("asyncssh.connect", _handshake_connect(connection, ["stall", "ok"], calls))
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.05)

    channel = await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=5), timeout=5)
    assert isinstance(channel, AsyncSSHNetconfChannel)
    assert len(calls) == 2
    await channel.close()


async def test_a_second_stall_is_not_retried_again(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "asyncssh.connect", _handshake_connect(connection, ["stall", "stall"], calls)
    )
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.05)

    # The retry has no stall limit of its own: it runs out the connect budget.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=0.3), timeout=5)
    assert len(calls) == 2


async def test_a_short_connect_budget_has_no_stall_limit(monkeypatch, resolved):
    import asyncio

    from apps.worker.ssh_handshake import HandshakeStalled

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("asyncssh.connect", _handshake_connect(connection, ["stall"], calls))
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 10.0)

    with pytest.raises(TimeoutError) as caught:
        await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=0.3), timeout=5)
    assert not isinstance(caught.value, HandshakeStalled)
    assert len(calls) == 1


async def test_a_handshake_that_completes_is_not_cut_short(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []

    async def slow_after_login(host, **kwargs):
        calls.append(kwargs)
        client = kwargs["client_factory"]()
        client.connection_made(connection)
        client.auth_completed()
        await asyncio.sleep(0.2)  # longer than the stall limit, after the login
        return connection

    monkeypatch.setattr("asyncssh.connect", slow_after_login)
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.05)

    channel = await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=5), timeout=5)
    assert len(calls) == 1
    await channel.close()


async def test_cancelling_the_open_is_not_taken_for_a_stall(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("asyncssh.connect", _handshake_connect(connection, ["stall"], calls))

    task = asyncio.ensure_future(open_netconf_channel(DEVICE, connect_timeout=60))
    while not calls:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 1


async def test_no_stall_limit_when_the_budget_left_at_connect_cannot_hold_a_retry(
    monkeypatch, resolved
):
    # The budget was large enough up front, but reaching the device used most
    # of it: the handshake then keeps the rest instead of being cut short.
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []

    async def slow_then_complete(host, **kwargs):
        calls.append(kwargs)
        await asyncio.sleep(0.6)  # reaching the device
        client = kwargs["client_factory"]()
        client.connection_made(connection)
        await asyncio.sleep(0.2)  # longer than the stall limit, but within the budget
        client.auth_completed()
        return connection

    monkeypatch.setattr("asyncssh.connect", slow_then_complete)
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.1)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.5)

    channel = await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=1.0), timeout=5)
    assert len(calls) == 1
    await channel.close()


async def test_the_retry_as_a_whole_stays_within_the_budget_left(monkeypatch, resolved):
    import asyncio

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("asyncssh.connect", _handshake_connect(connection, ["stall", "ok"], calls))
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.05)
    trust_lookups = 0
    from apps.worker import host_key_trust

    real_fetch = host_key_trust.fetch_trust

    async def slow_second_lookup(host, port):
        nonlocal trust_lookups
        trust_lookups += 1
        if trust_lookups > 1:
            await asyncio.sleep(60)  # the retry's setup, outside connect_device_ssh's clock
        return await real_fetch(host, port)

    monkeypatch.setattr("apps.worker.host_key_trust.fetch_trust", slow_second_lookup)

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(TimeoutError, match="did not open within"):
        await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=0.5), timeout=5)
    assert loop.time() - started < 2


async def test_the_stall_limit_counts_the_setup_before_the_connect(monkeypatch, resolved):
    # The host-key lookup and credential resolution run before connect_device_ssh
    # starts its own clock. The stall limit must count them too: here they leave
    # too little for a retry, so the handshake keeps the rest of the budget.
    import asyncio

    from apps.worker import host_key_trust

    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    calls: list[dict[str, Any]] = []

    async def slow_handshake(host, **kwargs):
        calls.append(kwargs)
        client = kwargs["client_factory"]()
        client.connection_made(connection)
        await asyncio.sleep(0.2)  # longer than the stall limit, within the budget
        client.auth_completed()
        return connection

    real_fetch = host_key_trust.fetch_trust

    async def slow_lookup(host, port):
        await asyncio.sleep(0.6)  # setup before connect_device_ssh's own clock
        return await real_fetch(host, port)

    monkeypatch.setattr("asyncssh.connect", slow_handshake)
    monkeypatch.setattr("apps.worker.host_key_trust.fetch_trust", slow_lookup)
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.1)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.5)

    channel = await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=1.0), timeout=5)
    assert len(calls) == 1
    await channel.close()


async def test_a_stalled_first_contact_key_fetch_is_retried(monkeypatch, resolved, host_key_api):
    # First contact records the device's key with a key exchange of its own,
    # before any login. That exchange can stall like the login's, and gets the
    # same retry on a new connection.
    import asyncio

    host_key_api.mode = "accept_new"
    device_key = asyncssh.generate_private_key("ssh-ed25519")
    process = _FakeProcess()
    _, connection = _fake_connect({}, process)
    fetches: list[dict[str, Any]] = []
    logins: list[dict[str, Any]] = []

    async def fake_get_server_host_key(host, port, **kwargs):
        fetches.append(kwargs)
        options = kwargs.get("options")
        if len(fetches) == 1:
            # The first fetch is watched: TCP connects, the key exchange never ends.
            assert options is not None, "the key fetch is watched"
            options.protocol_factory().connection_made(connection)
            await asyncio.sleep(60)
        # The retry has no stall limit of its own: it keeps the rest of the budget.
        assert options is None
        return device_key

    async def fake_connect(host, **kwargs):
        logins.append(kwargs)
        client = kwargs["client_factory"]()
        client.connection_made(connection)
        client.auth_completed()
        return connection

    monkeypatch.setattr("asyncssh.get_server_host_key", fake_get_server_host_key)
    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.netconf_transport.HANDSHAKE_STALL_SECONDS", 0.05)
    monkeypatch.setattr("apps.worker.netconf_transport.MIN_RETRY_SECONDS", 0.05)

    channel = await asyncio.wait_for(open_netconf_channel(DEVICE, connect_timeout=5), timeout=5)
    assert len(fetches) == 2 and len(logins) == 1
    assert host_key_api.keys[("192.0.2.30", DEFAULT_NETCONF_PORT)]
    await channel.close()


async def test_a_key_fetch_without_a_stall_limit_is_not_watched(
    monkeypatch, resolved, host_key_api
):
    # Shell and netcli connects pass no stall limit: their first-contact key
    # fetch is left exactly as before.
    from apps.worker.host_key_trust import fetch_trust, learn_before_login

    host_key_api.mode = "accept_new"
    device_key = asyncssh.generate_private_key("ssh-ed25519")
    seen: list[dict[str, Any]] = []

    async def fake_get_server_host_key(host, port, **kwargs):
        seen.append(kwargs)
        return device_key

    monkeypatch.setattr("asyncssh.get_server_host_key", fake_get_server_host_key)
    trust = await fetch_trust("192.0.2.30", 22)
    await learn_before_login(trust, timeout=5)
    assert seen and seen[0].get("options") is None


async def test_the_real_key_fetch_gives_up_on_a_silent_peer(host_key_api):
    # No fake for asyncssh here: a local TCP server accepts the connection and
    # never sends an SSH banner. The real key fetch must run its connection
    # through the watched client and give up after the stall limit, long
    # before its own timeout.
    import asyncio

    from apps.worker.host_key_trust import fetch_trust, learn_before_login
    from apps.worker.ssh_handshake import HandshakeStalled

    host_key_api.mode = "accept_new"
    peers: list[asyncio.StreamWriter] = []

    async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        trust = await fetch_trust("127.0.0.1", port)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(HandshakeStalled, match=f"127.0.0.1:{port}"):
            await learn_before_login(trust, timeout=10, stall_seconds=0.2, retry_seconds=0.1)
        assert loop.time() - started < 5
        assert peers, "the fetch connected to the peer"
        assert host_key_api.operations() == ["trust"]  # nothing recorded
    finally:
        for writer in peers:
            writer.close()
        server.close()
        await server.wait_closed()
