# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The shell transport checks SSH host keys against the organization's trusted keys.

The direct-hop tests dial a real SSH server in this process, so the key
exchange and asyncssh's own check are what is under test; only the internal
API is in memory (``host_key_api``). The jump-host tests fake the dial, except
the one that checks what each hop agreed on.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncssh
import httpx
import pytest

from apps.worker import host_key_trust, ssh_algorithms
from apps.worker.host_key_trust import HostKeyNotTrustedError
from apps.worker.shell_transport import open_shell_transport

USERNAME, PASSWORD = "deploy-user", "s3cret"


def _line(key: asyncssh.SSHKey) -> str:
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


class _Server(asyncssh.SSHServer):
    """Accepts one password; records every login attempt and connection."""

    def __init__(self, seen: dict[str, list]) -> None:
        self._seen = seen

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._seen["connections"].append(conn)

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        self._seen["passwords"].append(password)
        return (username, password) == (USERNAME, PASSWORD)


Serve = Callable[..., Awaitable[int]]


@pytest.fixture
async def ssh_server() -> AsyncIterator[tuple[Serve, dict[str, list]]]:
    """Start an SSH server with a given host key, on a given port or a free one."""
    servers: list[Any] = []
    seen: dict[str, list] = {"connections": [], "passwords": []}

    async def stop() -> None:
        # A connection a failing test left open would keep wait_closed waiting.
        for conn in seen["connections"]:
            conn.close()
        for server in servers:
            server.close()
            await server.wait_closed()
        servers.clear()

    async def serve(*host_keys: asyncssh.SSHKey, port: int = 0) -> int:
        await stop()
        server = await asyncssh.create_server(
            lambda: _Server(seen), "127.0.0.1", port, server_host_keys=list(host_keys)
        )
        servers.append(server)
        return server.sockets[0].getsockname()[1]

    yield serve, seen
    await stop()


@pytest.fixture(autouse=True)
def _credentials(monkeypatch) -> list[str]:
    resolved: list[str] = []

    async def fake_resolve(ref, *, source):
        resolved.append(ref)
        return {"deploy": USERNAME, "deploy-pass": PASSWORD}.get(ref, "")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    return resolved


def _device(port: int) -> dict[str, Any]:
    return {
        "id": "srv-1",
        "name": "web-1",
        "mgmt_host": "127.0.0.1",
        "mgmt_port": port,
        "access_config": {"ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"}},
    }


# --- a real server, one hop --------------------------------------------------------------


async def test_first_contact_learns_the_key_and_a_changed_key_fails_the_step(
    host_key_api, ssh_server
):
    serve, seen = ssh_server
    original = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(original)

    transport = await open_shell_transport(_device(port), connect_timeout=10)
    await transport.close()

    assert host_key_api.keys[("127.0.0.1", port)] == [_line(original)]
    assert host_key_api.operations() == ["trust", "learn"]

    # The host comes back with another key: the step fails before logging in.
    replaced = asyncssh.generate_private_key("ssh-ed25519")
    await serve(replaced, port=port)
    seen["passwords"].clear()

    with pytest.raises(HostKeyNotTrustedError, match=f"127.0.0.1:{port} does not match"):
        await open_shell_transport(_device(port), connect_timeout=10)

    assert seen["passwords"] == []
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(original)]
    operation, body = host_key_api.calls[-1]
    assert operation == "mismatch"
    assert body["presented_key"] == _line(replaced)


async def test_a_host_that_now_offers_only_another_key_type_is_refused(host_key_api, ssh_server):
    serve, seen = ssh_server
    trusted = asyncssh.generate_private_key("ssh-ed25519")
    presented = asyncssh.generate_private_key("ecdsa-sha2-nistp256")
    port = await serve(presented)
    host_key_api.keys[("127.0.0.1", port)] = [_line(trusted)]

    with pytest.raises(HostKeyNotTrustedError):
        await open_shell_transport(_device(port), connect_timeout=10)

    assert seen["passwords"] == []
    operation, body = host_key_api.calls[-1]
    assert (operation, body["presented_key"]) == ("mismatch", _line(presented))


async def test_a_host_with_its_trusted_key_connects_without_learning(host_key_api, ssh_server):
    serve, seen = ssh_server
    key = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(key)
    host_key_api.mode = "strict"
    host_key_api.keys[("127.0.0.1", port)] = [_line(key)]

    transport = await open_shell_transport(_device(port), connect_timeout=10)
    await transport.close()

    assert seen["passwords"] == [PASSWORD]
    assert host_key_api.operations() == ["trust"]


async def test_strict_refuses_a_host_without_a_trusted_key_before_dialling(
    host_key_api, ssh_server, _credentials
):
    serve, seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))
    host_key_api.mode = "strict"

    with pytest.raises(HostKeyNotTrustedError, match="strict"):
        await open_shell_transport(_device(port), connect_timeout=10)

    assert seen["connections"] == []
    # No credential was resolved for a host the organization refuses.
    assert _credentials == []


async def test_off_connects_to_any_key_and_learns_nothing(host_key_api, ssh_server):
    serve, _seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))
    host_key_api.mode = "off"
    host_key_api.keys[("127.0.0.1", port)] = [_line(asyncssh.generate_private_key("ssh-ed25519"))]

    transport = await open_shell_transport(_device(port), connect_timeout=10)
    await transport.close()

    assert host_key_api.operations() == ["trust"]


async def test_a_step_that_loses_a_first_contact_race_sends_no_password(
    host_key_api, ssh_server, monkeypatch
):
    serve, seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))
    real_api = host_key_api.__call__

    async def racing_api(operation, bound, body):
        answer = await real_api(operation, bound, body)
        if operation == "trust":
            # Another step stores a different key between this one's look and its learn.
            other = _line(asyncssh.generate_private_key("ssh-ed25519"))
            host_key_api.keys[("127.0.0.1", port)].append(other)
        return answer

    monkeypatch.setattr(host_key_trust, "_call", racing_api)

    with pytest.raises(HostKeyNotTrustedError, match="trusts another key"):
        await open_shell_transport(_device(port), connect_timeout=10)

    # The losing step learns of the other key before it logs in: no password left.
    assert seen["passwords"] == []


async def test_a_host_that_refuses_the_login_still_has_its_key_recorded(
    host_key_api, ssh_server, monkeypatch
):
    serve, seen = ssh_server
    key = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(key)

    async def wrong_password(ref, *, source):
        return {"deploy": USERNAME, "deploy-pass": "not-the-password"}.get(ref, "")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", wrong_password)

    with pytest.raises(asyncssh.PermissionDenied):
        await open_shell_transport(_device(port), connect_timeout=10)

    # Trusted on first contact even though the login failed, so the next try
    # is checked against this key rather than accepting any.
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(key)]
    assert seen["passwords"] == ["not-the-password"]


async def test_the_login_must_present_the_key_just_recorded(host_key_api, ssh_server, monkeypatch):
    serve, seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))
    fetched = asyncssh.generate_private_key("ssh-ed25519")

    async def other_key(host, port, **kwargs):
        # What answered the key fetch is not what answers the login.
        return fetched

    monkeypatch.setattr("asyncssh.get_server_host_key", other_key)

    with pytest.raises(HostKeyNotTrustedError, match=f"127.0.0.1:{port} does not match"):
        await open_shell_transport(_device(port), connect_timeout=10)

    assert seen["passwords"] == []
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(fetched)]
    assert host_key_api.operations()[:2] == ["trust", "learn"]
    assert host_key_api.operations()[-1] == "mismatch"


# --- exempt hosts ------------------------------------------------------------------------


@pytest.fixture
def recorded_step(host_key_api):
    """The running step of ``host_key_api``, keeping what it refuses and changes."""
    from apps.worker.step_run_context import current_step_run

    bound = current_step_run()
    assert bound is not None
    host_key_trust.begin_step_refusal_recording(bound)
    try:
        yield bound
    finally:
        host_key_trust.end_step_refusal_recording(bound)


async def test_an_exempt_host_whose_key_changed_connects_and_the_change_is_reported(
    host_key_api, recorded_step, ssh_server
):
    serve, seen = ssh_server
    original = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(original)
    host_key_api.keys[("127.0.0.1", port)] = [_line(original)]
    host_key_api.exempt.add(("127.0.0.1", port))
    rebuilt = asyncssh.generate_private_key("ssh-ed25519")
    await serve(rebuilt, port=port)

    transport = await open_shell_transport(_device(port), connect_timeout=10)
    await transport.close()
    events = host_key_trust.step_events(recorded_step)

    # The new key was stored before the login, which then accepted only it.
    assert host_key_api.operations() == ["trust", "learn"]
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(rebuilt)]
    assert seen["passwords"] == [PASSWORD]
    [(message, attrs)] = events
    assert f"127.0.0.1:{port} changed" in message
    assert attrs == {
        "milestone": "host_key_changed",
        "host": "127.0.0.1",
        "port": port,
        "fingerprint": rebuilt.get_fingerprint("sha256"),
        "replaced_fingerprints": [original.get_fingerprint("sha256")],
    }


async def test_an_exempt_host_with_its_stored_key_reports_nothing(
    host_key_api, recorded_step, ssh_server
):
    serve, _seen = ssh_server
    key = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(key)
    host_key_api.keys[("127.0.0.1", port)] = [_line(key)]
    host_key_api.exempt.add(("127.0.0.1", port))

    transport = await open_shell_transport(_device(port), connect_timeout=10)
    await transport.close()

    assert host_key_trust.step_events(recorded_step) == []


async def test_strict_dials_an_exempt_host_without_a_trusted_key(host_key_api):
    host_key_api.mode = "strict"
    host_key_api.exempt.add(("lab-1", 22))

    trust = await host_key_trust.fetch_trust("lab-1", 22)

    assert trust.learns and not trust.verifies


def test_off_checks_nothing_even_for_an_exempt_host():
    trust = host_key_trust.HostKeyTrust(host="r1", port=22, mode="off", exempt=True)

    assert not trust.learns and not trust.verifies and trust.known_hosts() is None


async def test_the_verifier_has_transports_record_an_exempt_hosts_key(host_key_api, recorded_step):
    old = asyncssh.generate_private_key("ssh-ed25519")
    new = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("lab-1", 22)] = [_line(old)]
    host_key_api.exempt.add(("lab-1", 22))
    verifier = host_key_trust.StepHostKeyVerifier()

    # Empty: the transport fetches the key the host presents and records it.
    assert await verifier.trusted_keys("lab-1", 22) == ()
    await verifier.learn("lab-1", 22, _line(new))
    changes, more = host_key_trust.current_step_changes(recorded_step)

    assert host_key_api.keys[("lab-1", 22)] == [_line(new)]
    assert more == 0
    [change] = changes
    assert (change.host, change.fingerprint, change.replaced) == (
        "lab-1",
        new.get_fingerprint("sha256"),
        (old.get_fingerprint("sha256"),),
    )


def test_many_changed_hosts_share_one_event_after_the_first_ones():
    changes = [
        host_key_trust.HostKeyChange(host=f"r{i}", port=22, fingerprint=f"SHA256:{i}")
        for i in range(12)
    ]

    events = host_key_trust.change_events(changes, more_hosts=3)

    assert len(events) == 11
    message, attrs = events[-1]
    assert message == (
        "SSH host key changed on 5 more exempt hosts, and was accepted: r10:22, r11:22, +3 more."
    )
    assert attrs == {
        "milestone": "host_key_changed",
        "hosts": ["r10:22", "r11:22"],
        "more_hosts": 5,
    }
    assert "was no key" in host_key_trust.change_events(changes[:1])[0][0]


async def test_outside_a_step_nothing_is_dialled(ssh_server, monkeypatch):
    serve, seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))

    with pytest.raises(RuntimeError, match="no step is running"):
        await open_shell_transport(_device(port), connect_timeout=10)

    assert seen["connections"] == []


# --- the jump host -----------------------------------------------------------------------

JUMP_DEVICE: dict[str, Any] = {
    "id": "lab-1",
    "mgmt_host": "172.20.30.11",
    "mgmt_port": 22,
    "access_config": {
        "ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"},
        "jump_host": {
            "host": "bastion",
            "port": 2222,
            "username_ref": "deploy",
            "password_ref": "deploy-pass",
        },
    },
}


def _connection() -> MagicMock:
    conn = MagicMock()
    conn.close = MagicMock()
    conn.wait_closed = AsyncMock()
    return conn


async def test_the_jump_host_is_checked_and_the_device_learned_through_it(
    host_key_api, monkeypatch
):
    bastion_key = asyncssh.generate_private_key("ssh-ed25519")
    device_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("bastion", 2222)] = [_line(bastion_key)]
    calls: list[dict] = []
    fetched: list[tuple[str, Any]] = []
    connections = [_connection(), _connection()]

    async def fake_connect(host, **kwargs):
        calls.append({"host": host, **kwargs})
        return connections[len(calls) - 1]

    async def fake_get_server_host_key(host, port, **kwargs):
        fetched.append((host, kwargs.get("tunnel")))
        return device_key

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("asyncssh.get_server_host_key", fake_get_server_host_key)

    await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    stranger = asyncssh.generate_private_key("ssh-ed25519")

    def accepts(call: dict, key: Any) -> bool:
        """Whether the hop's SDK policy client accepts ``key`` as the host's key."""
        assert call["known_hosts"] == ([], [], [])
        public = asyncssh.import_public_key(key.export_public_key())
        return call["client_factory"]().validate_host_public_key("h", "h", 22, public)

    assert accepts(calls[0], bastion_key) and not accepts(calls[0], stranger)
    # The device's key is fetched through the tunnel and recorded before the
    # device login, which then accepts only that key.
    assert fetched == [("172.20.30.11", connections[0])]
    assert host_key_api.operations() == ["trust", "trust", "learn"]
    assert host_key_api.keys[("172.20.30.11", 22)] == [_line(device_key)]
    assert accepts(calls[1], device_key) and not accepts(calls[1], bastion_key)


async def test_a_changed_jump_host_key_fails_before_the_device_is_dialled(
    host_key_api, monkeypatch
):
    bastion_key = asyncssh.generate_private_key("ssh-ed25519")
    replaced = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("bastion", 2222)] = [_line(bastion_key)]
    dialled: list[str] = []

    async def fake_connect(host, **kwargs):
        dialled.append(host)
        raise asyncssh.HostKeyNotVerifiable("Host key is not trusted for host bastion")

    async def fake_get_server_host_key(host, port, **kwargs):
        return replaced

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("asyncssh.get_server_host_key", fake_get_server_host_key)

    with pytest.raises(HostKeyNotTrustedError, match="bastion:2222"):
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    assert dialled == ["bastion"]
    operation, body = host_key_api.calls[-1]
    assert (operation, body["host"], body["presented_key"]) == (
        "mismatch",
        "bastion",
        _line(replaced),
    )


class _Bastion(_Server):
    """A jump host: also forwards the device session (direct-tcpip)."""

    def connection_requested(self, *_args) -> bool:
        return True


@pytest.mark.usefixtures("host_key_api", "ssh_algorithm_record")
async def test_each_shell_hop_records_what_it_agreed_on(ssh_server):
    serve, seen = ssh_server
    device_port = await serve(asyncssh.generate_private_key("ssh-ed25519"))
    bastion = await asyncssh.create_server(
        lambda: _Bastion(seen),
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
    )
    bastion_port = bastion.sockets[0].getsockname()[1]
    device = _device(device_port)
    device["access_config"]["jump_host"] = {
        "host": "127.0.0.1",
        "port": bastion_port,
        "username_ref": "deploy",
        "password_ref": "deploy-pass",
    }

    try:
        transport = await open_shell_transport(device, connect_timeout=10)
        await transport.close()
    finally:
        bastion.close()
        await bastion.wait_closed()

    entries = ssh_algorithms.current_step_ssh_connections()
    assert [(entry["hop"], entry["port"]) for entry in entries] == [
        ("jump_host", bastion_port),
        ("device", device_port),
    ]
    for entry in entries:
        assert (entry["device_name"], entry["transport"]) == ("web-1", "shell")
        # asyncssh on both sides: the worker's offer comes first.
        assert (entry["kex"], entry["post_quantum_kex"]) == ("mlkem768x25519-sha256", True)
        assert entry["host_key"] == "ssh-ed25519"


# --- the API calls -----------------------------------------------------------------------


def _api(monkeypatch, answer: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def _client(**kwargs):
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(host_key_trust.httpx, "AsyncClient", _client)
    return seen


@pytest.fixture
def step():
    from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

    token = bind_step_run(StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1))
    try:
        yield
    finally:
        reset_step_run(token)


async def test_the_worker_asks_for_the_run_and_step_it_connects_for(monkeypatch, step):
    seen = _api(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"mode": "accept_new", "host": "r1", "port": 22, "keys": []}
        ),
    )

    trust = await host_key_trust.fetch_trust("R1", 22)

    assert trust.learns and trust.known_hosts() is None
    [request] = seen
    assert request.url.path == "/internal/runs/run-1/ssh-host-keys/trust"
    assert request.read() == b'{"step_run_id":"sr-1","host":"R1","port":22}'


async def test_an_unreachable_api_refuses_the_connection(monkeypatch, step):
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _api(monkeypatch, _down)

    with pytest.raises(RuntimeError, match="could not be reached"):
        await host_key_trust.fetch_trust("r1", 22)


async def test_a_learn_the_api_refuses_is_a_refused_key(monkeypatch, step):
    _api(
        monkeypatch,
        lambda request: httpx.Response(409, json={"detail": "r1:22 does not match (SHA256:x)"}),
    )
    trust = host_key_trust.HostKeyTrust(host="r1", port=22, mode="accept_new")

    async def fake_get_server_host_key(host, port, **kwargs):
        return asyncssh.generate_private_key("ssh-ed25519")

    monkeypatch.setattr("asyncssh.get_server_host_key", fake_get_server_host_key)

    with pytest.raises(HostKeyNotTrustedError, match="does not match"):
        await host_key_trust.learn_before_login(trust, timeout=5)
