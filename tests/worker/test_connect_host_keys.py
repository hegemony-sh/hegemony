# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Network-CLI steps check SSH host keys through ``services.connect``.

``services.connect`` hands the netmiko, asyncssh and scrapli transports a
:class:`~apps.worker.host_key_trust.StepHostKeyVerifier`, and an SSH algorithm
recorder whose record the last test reads. The end-to-end tests
open each real transport against a real SSH server in this process, so the
key exchange is what is under test; only the internal API is in memory
(``host_key_api``).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import asyncssh
import pytest

from apps.worker import host_key_trust, ssh_algorithms
from apps.worker.host_key_trust import HostKeyNotTrustedError, StepHostKeyVerifier
from apps.worker.step_handlers.services import WorkerHandlerServices

USERNAME, PASSWORD = "admin", "device-pw"
PROMPT = "r1#"


def _line(key: asyncssh.SSHKey) -> str:
    return " ".join(key.export_public_key("openssh").decode().split()[:2])


@pytest.fixture(autouse=True)
def connect_env(monkeypatch):
    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", lambda *a, **k: None)
    monkeypatch.setattr(
        "apps.worker.template_resolver.get_run_org_context", lambda: ("org", "slug", "")
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.resolve_template_ref_sync",
        lambda ref, **kwargs: {"user": USERNAME, "pass": PASSWORD}.get(ref, ""),
    )


def _device(port: int, transport_id: str) -> dict[str, Any]:
    return {
        "id": "r1",
        "name": "r1",
        "mgmt_host": "127.0.0.1",
        "mgmt_port": port,
        "access_config": {
            "ssh": {"username_ref": "user", "password_ref": "pass", "transport": transport_id}
        },
    }


# --- what connect() hands the transport --------------------------------------------------


class _Unchecking:
    """A transport without host-key support; records what it was built with."""

    built: list[dict[str, Any]] = []

    def __init__(self, spec, **kwargs) -> None:
        _Unchecking.built.append(kwargs)


class _Checking(_Unchecking):
    supports_host_key_verifier = True


def _use(monkeypatch, transport_class: type) -> None:
    _Unchecking.built = []
    monkeypatch.setattr(
        "packages.core.transports.get_transport_class", lambda transport_id: transport_class
    )


def test_a_checking_transport_gets_a_verifier_for_the_running_step(monkeypatch, host_key_api):
    _use(monkeypatch, _Checking)

    WorkerHandlerServices().connect(_device(22, "netmiko"))

    verifier = _Unchecking.built[-1]["host_key_verifier"]
    assert isinstance(verifier, StepHostKeyVerifier)


def test_a_checking_transport_outside_a_step_is_refused(monkeypatch):
    _use(monkeypatch, _Checking)

    with pytest.raises(RuntimeError, match="no step is running here"):
        WorkerHandlerServices().connect(_device(22, "netmiko"))


def _count_resolved_credentials(monkeypatch) -> list[str]:
    resolved: list[str] = []

    def resolve(ref, **kwargs):
        resolved.append(ref)
        return {"user": USERNAME, "pass": PASSWORD}.get(ref, "")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref_sync", resolve)
    return resolved


@pytest.mark.parametrize("transport_id", ["netmiko", "asyncssh", "scrapli", "napalm"])
def test_a_first_party_transport_that_cannot_check_is_refused(monkeypatch, transport_id):
    # An older wheel than the worker requires: dialling it would skip the check.
    _use(monkeypatch, _Unchecking)
    resolved = _count_resolved_credentials(monkeypatch)

    with pytest.raises(RuntimeError, match=f"upgrade hegemony-transport-{transport_id} to 0.28.0"):
        WorkerHandlerServices().connect(_device(22, transport_id))

    assert _Unchecking.built == []
    assert resolved == []


def test_another_transport_that_cannot_check_is_refused(monkeypatch):
    # A transport from another plugin: it is refused before any credential is resolved.
    _use(monkeypatch, _Unchecking)
    resolved = _count_resolved_credentials(monkeypatch)

    with pytest.raises(
        RuntimeError,
        match="the custom device transport does not check SSH host keys.*"
        "must support host-key checking",
    ):
        WorkerHandlerServices().connect(_device(22, "custom"))

    assert _Unchecking.built == []
    assert resolved == []


# --- the verifier ------------------------------------------------------------------------


async def test_the_verifier_answers_for_the_step_it_was_built_for(host_key_api):
    key = asyncssh.generate_private_key("ssh-ed25519")
    verifier = StepHostKeyVerifier()
    bound = host_key_trust.current_step_run()

    async def from_another_thread() -> None:
        # netmiko calls the verifier on behalf of a thread where no step is bound.
        assert host_key_trust.current_step_run() is None
        assert await verifier.trusted_keys("R1.example.net", 22) == ()
        await verifier.learn("R1.example.net", 22, _line(key))
        assert await verifier.trusted_keys("r1.example.net", 22) == (_line(key),)

    await asyncio.create_task(from_another_thread(), context=contextvars.Context())

    assert host_key_api.keys[("r1.example.net", 22)] == [_line(key)]
    assert host_key_api.bound == [bound, bound, bound]


async def test_the_verifier_says_none_when_checks_are_off(host_key_api):
    host_key_api.mode = "off"

    assert await StepHostKeyVerifier().trusted_keys("r1", 22) is None


async def test_the_verifier_refuses_strict_without_a_key(host_key_api):
    host_key_api.mode = "strict"

    with pytest.raises(HostKeyNotTrustedError, match="strict"):
        await StepHostKeyVerifier().trusted_keys("r1", 22)


async def test_the_verifier_reports_a_rejected_key(host_key_api):
    trusted = asyncssh.generate_private_key("ssh-ed25519")
    presented = asyncssh.generate_private_key("ssh-ed25519")
    host_key_api.keys[("r1", 22)] = [_line(trusted)]
    verifier = StepHostKeyVerifier()
    await verifier.trusted_keys("r1", 22)

    error = await verifier.rejected("r1", 22, _line(presented))

    assert isinstance(error, HostKeyNotTrustedError)
    assert "r1:22 does not match" in str(error)
    operation, body = host_key_api.calls[-1]
    assert operation == "mismatch"
    assert body["presented_key"] == _line(presented)


async def test_learning_a_key_another_step_recorded_first_is_refused(host_key_api):
    host_key_api.keys[("r1", 22)] = [_line(asyncssh.generate_private_key("ssh-ed25519"))]
    verifier = StepHostKeyVerifier()

    with pytest.raises(HostKeyNotTrustedError, match="trusts another key"):
        await verifier.learn("r1", 22, _line(asyncssh.generate_private_key("ssh-ed25519")))


# --- the real transports against a real server -------------------------------------------


class _Device(asyncssh.SSHServer):
    def __init__(self, seen: dict[str, list]) -> None:
        self._seen = seen

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._seen["connections"].append(conn)

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def kbdint_auth_supported(self) -> bool:
        return False

    def validate_password(self, username: str, password: str) -> bool:
        self._seen["passwords"].append(password)
        return (username, password) == (USERNAME, PASSWORD)


async def _session(process: asyncssh.SSHServerProcess) -> None:
    """An exec command answers once; a shell is a router-like prompt loop."""
    if process.command is not None:
        process.stdout.write(f"ran {process.command}\n")
        process.exit(0)
        return
    process.stdout.write(PROMPT)
    while True:
        try:
            line = await process.stdin.readline()
        except asyncssh.TerminalSizeChanged:
            continue
        except (asyncssh.BreakReceived, asyncssh.SignalReceived, asyncssh.DisconnectError):
            break
        command = line.strip()
        if not line or command in ("exit", "logout"):
            break
        if command and not command.startswith("terminal"):
            process.stdout.write(f"output of {command}\r\n")
        process.stdout.write(PROMPT)
    with contextlib.suppress(Exception):
        process.exit(0)


Serve = Callable[..., Awaitable[int]]


@pytest.fixture
async def ssh_server() -> AsyncIterator[tuple[Serve, dict[str, list]]]:
    """Start an SSH device with a given host key, on a given port or a free one."""
    servers: list[Any] = []
    seen: dict[str, list] = {"connections": [], "passwords": []}

    async def stop() -> None:
        for conn in seen["connections"]:
            conn.close()
        for server in servers:
            server.close()
            await server.wait_closed()
        servers.clear()

    async def serve(*host_keys: asyncssh.SSHKey, port: int = 0) -> int:
        await stop()
        server = await asyncssh.create_server(
            lambda: _Device(seen),
            "127.0.0.1",
            port,
            server_host_keys=list(host_keys),
            process_factory=_session,
        )
        servers.append(server)
        return server.sockets[0].getsockname()[1]

    yield serve, seen
    await stop()


@pytest.mark.parametrize("transport_id", ["netmiko", "asyncssh", "scrapli", "napalm"])
async def test_a_changed_host_key_fails_a_network_cli_step(transport_id, host_key_api, ssh_server):
    serve, seen = ssh_server
    original = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(original)
    services = WorkerHandlerServices()

    # First contact: the key is recorded, then the step logs in and runs.
    transport = services.connect(_device(port, transport_id), connect_timeout=5)
    [result] = await transport.execute_commands(["show version"])

    assert result.exit_code == 0, result.error
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(original)]
    assert seen["passwords"] == [PASSWORD]

    # The host comes back with another key: the step fails before logging in.
    replaced = asyncssh.generate_private_key("ssh-ed25519")
    await serve(replaced, port=port)
    seen["passwords"].clear()

    transport = services.connect(_device(port, transport_id), connect_timeout=5)
    [result] = await transport.execute_commands(["show version"])

    assert result.exit_code != 0
    assert f"127.0.0.1:{port} does not match" in (result.error or "")
    assert seen["passwords"] == []
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(original)]
    operation, body = host_key_api.calls[-1]
    assert operation == "mismatch"
    assert body["presented_key"] == _line(replaced)
    assert host_key_api.bound[-1].step_run_id == "sr-1"


@pytest.mark.usefixtures("host_key_api", "ssh_algorithm_record")
@pytest.mark.parametrize("transport_id", ["netmiko", "asyncssh", "scrapli", "napalm"])
async def test_a_network_cli_step_records_what_its_hop_agreed_on(transport_id, ssh_server):
    serve, _ = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))

    transport = WorkerHandlerServices().connect(_device(port, transport_id), connect_timeout=5)
    [result] = await transport.execute_commands(["show version"])

    assert result.exit_code == 0, result.error
    [entry] = ssh_algorithms.current_step_ssh_connections()
    assert (entry["host"], entry["port"], entry["hop"]) == ("127.0.0.1", port, "device")
    assert (entry["transport"], entry["host_key"]) == (transport_id, "ssh-ed25519")
    # asyncssh, and paramiko from 5.1 (netmiko), offer mlkem768x25519-sha256 first.
    assert (entry["kex"], entry["post_quantum_kex"]) == ("mlkem768x25519-sha256", True)


def _resolve_shell_credentials(monkeypatch) -> None:
    """Shell steps resolve their login references through the async resolver."""

    async def resolve(ref, **kwargs):
        return {"user": USERNAME, "pass": PASSWORD}.get(ref, "")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", resolve)


def _shell_device(port: int) -> dict[str, Any]:
    return {
        "id": "h1",
        "name": "h1",
        "mgmt_host": "127.0.0.1",
        "mgmt_port": port,
        "access_config": {"ssh": {"username_ref": "user", "password_ref": "pass"}},
    }


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_a_shell_step_refuses_a_small_host_key_unless_legacy(
    host_key_api, ssh_server, monkeypatch, trusted, legacy
):
    """The worker's shell transport applies the step SDK's SSH policy.

    A 1024-bit RSA host key is refused before any password is sent, on first
    contact (and then it is not recorded) and when it is already trusted; the
    step's explicit allow_legacy_ssh lets it through.
    """
    _resolve_shell_credentials(monkeypatch)
    serve, seen = ssh_server
    key = asyncssh.generate_private_key("ssh-rsa", key_size=1024)
    port = await serve(key)
    if trusted:
        host_key_api.keys[("127.0.0.1", port)] = [_line(key)]

    services = WorkerHandlerServices()
    if legacy:
        transport = await services.open_shell(_shell_device(port), allow_legacy_ssh=True)
        await transport.close()
        assert seen["passwords"] == [PASSWORD]
        return
    with pytest.raises(Exception, match="RSA key is smaller than 2048 bits"):
        await services.open_shell(_shell_device(port))
    assert seen["passwords"] == []
    assert host_key_api.keys.get(("127.0.0.1", port), []) == ([_line(key)] if trusted else [])


async def test_a_shell_step_offers_no_weak_key_exchange(host_key_api, ssh_server, monkeypatch):
    """A host that only speaks SHA-1 key exchange is refused before any password."""
    _resolve_shell_credentials(monkeypatch)
    serve, seen = ssh_server
    del serve
    server = await asyncssh.create_server(
        lambda: _Device(seen),
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        process_factory=_session,
        kex_algs=["diffie-hellman-group14-sha1"],
    )
    try:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(Exception):  # noqa: B017 - asyncssh's own negotiation error
            await WorkerHandlerServices().open_shell(_shell_device(port))
        assert seen["passwords"] == []
        assert host_key_api.keys.get(("127.0.0.1", port), []) == []
    finally:
        server.close()
        await server.wait_closed()


# --- NAPALM sessions (services.open_napalm) -------------------------------------------------


async def test_a_napalm_session_checks_the_host_key_whatever_transport_the_device_names(
    host_key_api, ssh_server
):
    serve, seen = ssh_server
    original = asyncssh.generate_private_key("ssh-ed25519")
    port = await serve(original)
    services = WorkerHandlerServices()
    # The device names netmiko for its CLI steps; NAPALM sessions take the
    # napalm transport all the same, with every check connect() applies.
    device = {**_device(port, "netmiko"), "platform": "ios-xe"}

    session = await services.open_napalm(device, connect_timeout=5)
    try:
        assert session.driver == "ios"
    finally:
        await session.close()
    assert host_key_api.keys[("127.0.0.1", port)] == [_line(original)]
    assert seen["passwords"] == [PASSWORD]

    replaced = asyncssh.generate_private_key("ssh-ed25519")
    await serve(replaced, port=port)
    seen["passwords"].clear()

    with pytest.raises(HostKeyNotTrustedError, match=f"127.0.0.1:{port} does not match"):
        await services.open_napalm(device, connect_timeout=5)

    assert seen["passwords"] == []
    operation, body = host_key_api.calls[-1]
    assert operation == "mismatch"
    assert body["presented_key"] == _line(replaced)


async def test_a_napalm_session_passes_the_egress_gate_first(monkeypatch, host_key_api):
    dials: list[tuple[str, int]] = []

    def refuse(host, port, _protocol, *, kind):
        dials.append((host, port))
        raise PermissionError(f"{kind} to {host}:{port} is not allowed by the flow")

    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", refuse)
    resolved = _count_resolved_credentials(monkeypatch)

    with pytest.raises(PermissionError, match="not allowed by the flow"):
        await WorkerHandlerServices().open_napalm({**_device(22, "netmiko"), "platform": "eos"})

    assert dials == [("127.0.0.1", 22)]
    assert resolved == []


async def test_a_napalm_session_resolves_and_gates_the_host_off_the_event_loop(
    monkeypatch, host_key_api
):
    # The egress gate resolves the host name and secrets resolve
    # synchronously: on the loop thread a slow resolver would stall every
    # task on the worker, heartbeats included.
    loop_thread = threading.get_ident()
    gate_threads: list[int] = []

    def refuse(host, port, _protocol, *, kind):
        gate_threads.append(threading.get_ident())
        raise PermissionError(f"{kind} to {host}:{port} is not allowed by the flow")

    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial", refuse)

    with pytest.raises(PermissionError, match="not allowed by the flow"):
        await WorkerHandlerServices().open_napalm({**_device(22, "netmiko"), "platform": "eos"})

    assert gate_threads
    assert loop_thread not in gate_threads


async def test_without_the_napalm_transport_no_session_is_offered(monkeypatch, host_key_api):
    monkeypatch.setattr("packages.core.transports.has_transport", lambda transport_id: False)
    resolved = _count_resolved_credentials(monkeypatch)

    with pytest.raises(NotImplementedError, match="hegemony-transport-napalm"):
        await WorkerHandlerServices().open_napalm(_device(22, "netmiko"))

    assert resolved == []


async def test_a_platform_without_a_napalm_driver_is_refused_before_dialling(
    host_key_api, ssh_server
):
    serve, seen = ssh_server
    port = await serve(asyncssh.generate_private_key("ssh-ed25519"))

    with pytest.raises(NotImplementedError, match="junos"):
        await WorkerHandlerServices().open_napalm({**_device(port, "netmiko"), "platform": "junos"})

    assert seen["connections"] == []
    assert seen["passwords"] == []
