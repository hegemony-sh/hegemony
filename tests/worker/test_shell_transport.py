# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the asyncssh-backed shell transport behind services.open_shell."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncssh
import pytest

from apps.worker.shell_transport import AsyncSSHShellTransport, open_shell_transport

DEVICE = {
    "id": "srv-1",
    "name": "web-1",
    "mgmt_host": "192.0.2.10",
    "mgmt_port": 2222,
    "access_config": {"ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"}},
}


@pytest.fixture(autouse=True)
def _host_keys_unchecked(host_key_api):
    """These tests are about credentials, hops and budgets: no host-key check.

    The checks have their own tests (``test_host_key_trust.py``).
    """
    host_key_api.mode = "off"


def _connection_with(result: SimpleNamespace) -> MagicMock:
    connection = MagicMock()
    connection.run = AsyncMock(return_value=result)
    connection.close = MagicMock()
    connection.wait_closed = AsyncMock()
    return connection


async def test_run_maps_result_fields():
    connection = _connection_with(
        SimpleNamespace(exit_status=3, stdout="out text", stderr="err text")
    )
    transport = AsyncSSHShellTransport(connection, host="192.0.2.10")

    result = await transport.run("systemctl is-active nginx", timeout=5)

    assert result.command == "systemctl is-active nginx"
    assert result.exit_code == 3
    assert result.stdout == "out text"
    assert result.stderr == "err text"
    connection.run.assert_awaited_once_with("systemctl is-active nginx", check=False)


async def test_run_maps_signal_exit_to_minus_one():
    connection = _connection_with(SimpleNamespace(exit_status=None, stdout="", stderr=""))
    transport = AsyncSSHShellTransport(connection, host="h")

    result = await transport.run("sleep 100")
    assert result.exit_code == -1


async def test_close_is_idempotent_and_best_effort():
    connection = _connection_with(SimpleNamespace(exit_status=0, stdout="", stderr=""))
    connection.wait_closed = AsyncMock(side_effect=RuntimeError("already closed"))
    transport = AsyncSSHShellTransport(connection, host="h")

    await transport.close()  # must not raise
    connection.close.assert_called_once()


async def test_open_shell_transport_connects_with_resolved_credentials(monkeypatch):
    captured: dict = {}

    async def fake_connect(host, **kwargs):
        captured["host"] = host
        captured.update(kwargs)
        return MagicMock()

    async def fake_resolve(ref, *, source):
        return {"deploy": "deploy-user", "deploy-pass": "s3cret"}[ref]

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    transport = await open_shell_transport(DEVICE, connect_timeout=7)

    assert isinstance(transport, AsyncSSHShellTransport)
    assert captured["host"] == "192.0.2.10"
    assert captured["port"] == 2222
    assert captured["username"] == "deploy-user"
    assert captured["password"] == "s3cret"
    # The host-key check is off for this host, so the SDK policy client
    # accepts any strong key, and no weak algorithm is offered.
    assert captured["known_hosts"] == ([], [], [])
    client = captured["client_factory"]()
    presented = asyncssh.generate_private_key("ssh-ed25519").export_public_key()
    assert client.validate_host_public_key(
        "192.0.2.10", "192.0.2.10", 2222, asyncssh.import_public_key(presented)
    )
    assert not any("sha1" in alg for alg in captured["kex_algs"])
    # No configured key: no public key offered, no agent consulted.
    assert captured["client_keys"] is None


async def test_open_shell_transport_picks_winrm_for_a_winrm_section(monkeypatch):
    device = {
        "id": "win-1",
        "mgmt_host": "192.0.2.20",
        "access_config": {
            "ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"},
            "winrm": {"username_ref": "u", "password_ref": "p"},
        },
    }
    opened: dict = {}

    async def fake_open_winrm(dev, settings, *, connect_timeout=None):
        opened.update(device=dev, settings=settings, connect_timeout=connect_timeout)
        return "winrm-transport"

    async def no_ssh(*args, **kwargs):
        raise AssertionError("a WinRM device must not be dialled over SSH")

    monkeypatch.setattr("apps.worker.shell_transport.open_winrm_transport", fake_open_winrm)
    monkeypatch.setattr("asyncssh.connect", no_ssh)

    assert await open_shell_transport(device, connect_timeout=4) == "winrm-transport"
    assert opened["settings"].port == 5986
    assert opened["connect_timeout"] == 4


async def test_open_shell_transport_requires_host():
    with pytest.raises(ValueError, match="mgmt_host"):
        await open_shell_transport({"id": "x", "access_config": {"ssh": {}}})


# ── Jump host (bastion) tunneling ────────────────────────────────────────────

_JUMP_BLOCK: dict[str, Any] = {
    "host": "dind",
    "port": 2222,
    "username_ref": "jump-user-ref",
    "password_ref": "jump-pass-ref",
}

_JUMP_ACCESS_CONFIG: dict[str, Any] = {
    "ssh": {"username_ref": "device-user-ref", "password_ref": "device-pass-ref"},
    "jump_host": _JUMP_BLOCK,
}

JUMP_DEVICE: dict[str, Any] = {
    "id": "lab-1",
    "mgmt_host": "172.20.30.11",
    "mgmt_port": 22,
    "access_config": _JUMP_ACCESS_CONFIG,
}

_RESOLVED = {
    "device-user-ref": "admin",
    "device-pass-ref": "device-pw",
    "jump-user-ref": "jump",
    "jump-pass-ref": "bastion-pw",
}


async def test_open_shell_transport_tunnels_through_the_jump_host(monkeypatch):
    calls: list[dict] = []
    bastion = MagicMock()
    bastion.close = MagicMock()
    bastion.wait_closed = AsyncMock()
    device_conn = MagicMock()
    device_conn.close = MagicMock()
    device_conn.wait_closed = AsyncMock()
    connections = [bastion, device_conn]

    async def fake_connect(host, **kwargs):
        calls.append({"host": host, **kwargs})
        return connections[len(calls) - 1]

    async def fake_resolve(ref, *, source):
        return _RESOLVED.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    transport = await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    assert len(calls) == 2
    # Session #1: bastion endpoint with bastion credentials only.
    assert calls[0]["host"] == "dind"
    assert calls[0]["port"] == 2222
    assert calls[0]["username"] == "jump"
    assert calls[0]["password"] == "bastion-pw"
    assert "device-pw" not in calls[0].values()
    # Session #2: the device, tunneled, with device credentials only.
    assert calls[1]["host"] == "172.20.30.11"
    assert calls[1]["username"] == "admin"
    assert calls[1]["password"] == "device-pw"
    assert calls[1]["tunnel"] is bastion
    assert "bastion-pw" not in calls[1].values()

    # Closing the shell tears both sessions down.
    await transport.close()
    device_conn.close.assert_called_once()
    bastion.close.assert_called_once()


async def test_open_shell_transport_shares_connect_budget_across_hops(monkeypatch):
    from apps.worker import shell_transport as st

    timeouts: list[float] = []

    async def fake_wait_for(coro, timeout):
        timeouts.append(timeout)
        return await coro

    async def fake_connect(host, **kwargs):
        conn = MagicMock()
        conn.close = MagicMock()
        conn.wait_closed = AsyncMock()
        return conn

    async def fake_resolve(ref, *, source):
        return _RESOLVED.get(ref, "") if ref else None

    # connect_start=100.0, then 104.0 when sizing the device hop → 4s elapsed.
    monkeypatch.setattr(st.time, "perf_counter", MagicMock(side_effect=[100.0, 104.0]))
    monkeypatch.setattr(st.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    # Bastion hop gets the full budget; the device hop only the remainder, so
    # the two hops together cannot exceed connect_timeout.
    assert timeouts[0] == 7
    assert timeouts[1] == pytest.approx(3.0)


async def test_open_shell_transport_without_jump_uses_no_tunnel(monkeypatch):
    captured: dict = {}

    async def fake_connect(host, **kwargs):
        captured.update({"host": host, **kwargs})
        conn = MagicMock()
        conn.close = MagicMock()
        conn.wait_closed = AsyncMock()
        return conn

    async def fake_resolve(ref, *, source):
        return {"deploy": "deploy-user", "deploy-pass": "s3cret"}.get(ref) if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    await open_shell_transport(DEVICE, connect_timeout=7)

    assert captured["tunnel"] == ()


async def test_open_shell_transport_closes_bastion_when_device_connect_fails(monkeypatch):
    bastion = MagicMock()
    bastion.close = MagicMock()
    bastion.wait_closed = AsyncMock()
    attempts: list[str] = []

    async def fake_connect(host, **kwargs):
        attempts.append(host)
        if host == "dind":
            return bastion
        raise OSError("connection refused")

    async def fake_resolve(ref, *, source):
        return _RESOLVED.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(OSError, match="connection refused"):
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    assert attempts == ["dind", "172.20.30.11"]
    bastion.close.assert_called_once()


async def test_open_shell_transport_refuses_an_exhausted_connect_budget(monkeypatch):
    # connect_timeout is one budget for reaching the device. Flooring the
    # remainder at a second let the pair overrun it; a bastion that consumed
    # the whole budget has already blown the deadline, and saying so names the
    # slow hop instead of hiding it behind a device-side timeout.
    dialed: list = []
    closed: list = []

    async def fake_connect(host, **kwargs):
        dialed.append(host)
        conn = MagicMock()
        conn.close = MagicMock(side_effect=lambda: closed.append(host))
        conn.wait_closed = AsyncMock()
        return conn

    async def fake_wait_for(coro, timeout):
        return await coro

    async def fake_resolve(ref, *, source):
        return _RESOLVED.get(ref, "") if ref else None

    from apps.worker import shell_transport as st

    # connect_start=100.0, then 130.0 → the bastion ate all 7 seconds.
    monkeypatch.setattr(st.time, "perf_counter", MagicMock(side_effect=[100.0, 130.0]))
    monkeypatch.setattr(st.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(TimeoutError, match="exhausted by the jump host"):
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)

    # The device hop is never started — the budget is already blown, so dialling
    # it could only overrun the caller's deadline further. Asserting on the
    # *dial* rather than only on the teardown is what pins that: a version that
    # floored the remainder at a second would still close the tunnel on the way
    # out, and would still pass a teardown-only check.
    assert dialed == [_JUMP_BLOCK["host"]]
    assert JUMP_DEVICE["mgmt_host"] not in dialed
    # ...and the tunnel is not leaked.
    assert closed == [_JUMP_BLOCK["host"]]


async def test_open_shell_transport_refuses_an_unresolvable_jump_username(monkeypatch):
    # asyncssh falls back to the worker's local username when given None, so a
    # correctly-resolved bastion password would be presented for an account
    # nobody configured.
    async def fake_connect(host, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("must not dial the bastion")

    async def fake_resolve(ref, *, source):
        # Everything resolves except the bastion username.
        if ref == _JUMP_BLOCK["username_ref"]:
            return None
        return _RESOLVED.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(ValueError, match="no resolvable username"):
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)


async def test_open_shell_transport_refuses_a_jump_host_with_no_secret(monkeypatch):
    async def fake_connect(host, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("must not dial the bastion")

    jump = _JUMP_BLOCK

    async def fake_resolve(ref, *, source):
        # The username resolves; neither secret does.
        if ref in (jump.get("password_ref"), jump.get("private_key_ref")):
            return None
        return _RESOLVED.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(ValueError, match="neither a resolvable password nor"):
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)


async def test_open_shell_transport_uses_client_keys_for_a_key_only_bastion(monkeypatch):
    """A key-only bastion must reach asyncssh as client_keys, not as a password.

    The password-only case passes ``client_keys=None`` on purpose: asyncssh
    reads it as "no public-key auth" and clears ``agent_path`` with it, so the
    hop never offers the worker's own identities or agent.
    """
    key_block = {**_JUMP_BLOCK, "private_key_ref": "jump-key-ref"}
    key_block.pop("password_ref")
    key_device = {
        **JUMP_DEVICE,
        "access_config": {**_JUMP_ACCESS_CONFIG, "jump_host": key_block},
    }
    imported = object()
    calls: list[dict] = []

    async def fake_connect(host, **kwargs):
        calls.append({"host": host, **kwargs})
        conn = MagicMock()
        conn.close = MagicMock()
        conn.wait_closed = AsyncMock()
        return conn

    async def fake_resolve(ref, *, source):
        return {**_RESOLVED, "jump-key-ref": "-----BEGIN PRIVATE KEY-----"}.get(ref, "")

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("asyncssh.import_private_key", lambda text: imported)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    await open_shell_transport(key_device, connect_timeout=7)

    bastion_call = calls[0]
    assert bastion_call["host"] == _JUMP_BLOCK["host"]
    assert bastion_call["client_keys"] == [imported]
    # The configured key only: the worker's agent stays out of the exchange.
    assert bastion_call["agent_path"] is None
    # A key is a secret in its own right: no password is presented with it.
    assert bastion_call["password"] is None

    # Without a configured key the hop offers no public key at all.
    calls.clear()
    await open_shell_transport(JUMP_DEVICE, connect_timeout=7)
    assert calls[0]["client_keys"] is None
    assert calls[0]["password"] == "bastion-pw"


# -- device private key on the shell path --

_DEVICE_KEY = "-----BEGIN KEY-----\nfake-device-key\n-----END KEY-----\n"

KEY_DEVICE = {
    **DEVICE,
    "access_config": {"ssh": {"username_ref": "deploy", "private_key_ref": "deploy-key"}},
}

KEY_AND_PASSWORD_DEVICE = {
    **DEVICE,
    "access_config": {
        "ssh": {
            "username_ref": "deploy",
            "password_ref": "deploy-pass",
            "private_key_ref": "deploy-key",
        }
    },
}


async def _resolve_key_device(ref, *, source):
    return {"deploy": "deploy-user", "deploy-pass": "s3cret", "deploy-key": _DEVICE_KEY}.get(
        ref, ""
    )


def _capture_connect(monkeypatch, captured: dict, imported: object):
    async def fake_connect(host, **kwargs):
        captured["host"] = host
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("asyncssh.import_private_key", lambda text: imported)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", _resolve_key_device)


async def test_open_shell_transport_uses_client_keys_for_a_key_only_device(monkeypatch):
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        reset_step_secrets,
    )

    captured: dict = {}
    imported = object()
    _capture_connect(monkeypatch, captured, imported)

    token = bind_step_secrets()
    try:
        await open_shell_transport(KEY_DEVICE, connect_timeout=7)
        # The key is a credential this step could echo: it joins the redaction set.
        assert _DEVICE_KEY in (current_step_secrets() or set())
    finally:
        reset_step_secrets(token)

    assert captured["username"] == "deploy-user"
    assert captured["client_keys"] == [imported]
    # The configured key only: the worker's agent stays out of the exchange.
    assert captured["agent_path"] is None
    # A key is a secret in its own right: no password is presented with it.
    assert captured["password"] is None
    # The host-key check is off for this host, so the SDK policy client
    # accepts any strong key, and no weak algorithm is offered.
    assert captured["known_hosts"] == ([], [], [])
    client = captured["client_factory"]()
    presented = asyncssh.generate_private_key("ssh-ed25519").export_public_key()
    assert client.validate_host_public_key(
        "192.0.2.10", "192.0.2.10", 2222, asyncssh.import_public_key(presented)
    )
    assert not any("sha1" in alg for alg in captured["kex_algs"])


async def test_open_shell_transport_presents_key_and_password_together(monkeypatch):
    captured: dict = {}
    imported = object()
    _capture_connect(monkeypatch, captured, imported)

    await open_shell_transport(KEY_AND_PASSWORD_DEVICE, connect_timeout=7)

    assert captured["client_keys"] == [imported]
    assert captured["password"] == "s3cret"


async def test_open_shell_transport_rejects_a_passphrase_protected_device_key(monkeypatch):
    import asyncssh

    async def fake_connect(host, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("must not dial the device")

    def fake_import(text):
        raise asyncssh.KeyImportError("Passphrase must be specified to import encrypted keys")

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("asyncssh.import_private_key", fake_import)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", _resolve_key_device)

    with pytest.raises(ValueError, match="passphrase"):
        await open_shell_transport(KEY_DEVICE, connect_timeout=7)


async def test_open_shell_transport_refuses_a_device_with_no_resolvable_secret(monkeypatch):
    async def fake_connect(host, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("must not dial the device")

    async def fake_resolve(ref, *, source):
        # The username resolves; the password ref resolves to nothing.
        return {"deploy": "deploy-user"}.get(ref, "")

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(ValueError, match="neither a resolvable password nor a private key"):
        await open_shell_transport(DEVICE, connect_timeout=7)


async def test_open_shell_transport_requires_a_password_or_key_ref():
    device = {**DEVICE, "access_config": {"ssh": {"username_ref": "deploy"}}}

    with pytest.raises(ValueError, match="password_ref"):
        await open_shell_transport(device, connect_timeout=7)


async def test_open_shell_transport_keeps_secret_stored_usernames_unregistered(monkeypatch):
    """Usernames resolved from secret() refs never join the redaction registry."""
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        install_resolver_observer,
        reset_step_secrets,
    )
    from packages.core.templates import set_secret_observer
    from packages.core.templates.resolver import _notify_secret_resolved

    async def fake_connect(host, **kwargs):
        connection = MagicMock()
        connection.close = MagicMock()
        connection.wait_closed = AsyncMock()
        return connection

    async def fake_resolve(ref, *, source):
        # Every ref is a secret() lookup: the helper notifies the observer.
        value = _RESOLVED.get(ref, "") if ref else None
        if value:
            _notify_secret_resolved(value)
        return value

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    install_resolver_observer()
    token = bind_step_secrets()
    try:
        await open_shell_transport(JUMP_DEVICE, connect_timeout=7)
        registered = set(current_step_secrets() or ())
    finally:
        reset_step_secrets(token)
        set_secret_observer(None)
        install_resolver_observer()

    assert registered == {"device-pw", "bastion-pw"}


@pytest.mark.parametrize(
    ("device_flag", "jump_flag", "step_setting", "legacy_hops"),
    [
        (False, False, False, (False, False)),
        # Each inventory flag opens its own hop only.
        (True, False, False, (False, True)),
        (False, True, False, (True, False)),
        # The step setting covers both hops.
        (False, False, True, (True, True)),
    ],
)
async def test_open_shell_transport_allows_legacy_ssh_per_hop(
    monkeypatch, device_flag, jump_flag, step_setting, legacy_hops
):
    """``legacy_hops`` is (jump host, device): which hop offers a weak cipher."""
    calls: list[dict] = []

    async def fake_connect(host, **kwargs):
        calls.append({"host": host, **kwargs})
        connection = MagicMock()
        connection.wait_closed = AsyncMock()
        return connection

    async def fake_resolve(ref, *, source):
        return _RESOLVED.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    device = {
        **JUMP_DEVICE,
        "access_config": {
            "ssh": {**_JUMP_ACCESS_CONFIG["ssh"], "allow_legacy_ssh": device_flag},
            "jump_host": {**_JUMP_BLOCK, "allow_legacy_ssh": jump_flag},
        },
    }

    await open_shell_transport(device, allow_legacy_ssh=step_setting)

    assert [call["host"] for call in calls] == ["dind", "172.20.30.11"]
    assert tuple("aes128-cbc" in call["encryption_algs"] for call in calls) == legacy_hops


# --- run_streaming: output handed over as it arrives (shell.watch) ---------------------------


class _Reader:
    """Hands out ``chunks`` one per read, then end of stream; ``hang`` never ends."""

    def __init__(self, chunks: list[str], *, hang: bool = False):
        self._chunks = list(chunks)
        self._hang = hang

    async def read(self, _n: int) -> str:
        await asyncio.sleep(0)
        if self._chunks:
            return self._chunks.pop(0)
        if self._hang:
            await asyncio.sleep(3600)
        return ""


class _Process:
    def __init__(self, stdout: Any, stderr: Any, exit_status: int | None = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.exit_status = exit_status
        self.wait = AsyncMock(return_value=SimpleNamespace(exit_status=exit_status))
        self.kill = MagicMock()
        self.closed = False

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def _streaming_transport(process: _Process, sink: Any = None) -> AsyncSSHShellTransport:
    connection = MagicMock()
    connection.create_process = AsyncMock(return_value=process)
    return AsyncSSHShellTransport(connection, host="192.0.2.10", output_sink=sink)


async def test_run_streaming_hands_over_each_piece_in_order():
    process = _Process(_Reader(["line 1\n", "line 2\n"]), _Reader(["warn\n"]), exit_status=124)
    transport = _streaming_transport(process)
    seen: list[tuple[str, str]] = []

    result = await transport.run_streaming(
        "tail -F /var/log/syslog",
        timeout=5,
        on_output=lambda stream, text: seen.append((stream, text)) is not None,
    )

    assert transport.supports_exec_stream is True
    assert [text for stream, text in seen if stream == "stdout"] == ["line 1\n", "line 2\n"]
    assert ("stderr", "warn\n") in seen
    assert result.stdout == "line 1\nline 2\n"
    assert result.stderr == "warn\n"
    assert result.exit_code == 124
    process.kill.assert_not_called()
    assert process.closed is True


async def test_run_streaming_stops_when_the_caller_asks():
    # stdout would go on for an hour; stderr never says anything.
    process = _Process(
        _Reader(["booting\n", "ready\n", "later\n"], hang=True),
        _Reader([], hang=True),
        exit_status=None,
    )
    transport = _streaming_transport(process)

    result = await asyncio.wait_for(
        transport.run_streaming(
            "journalctl -f", timeout=60, on_output=lambda stream, text: "ready" in text
        ),
        timeout=5,
    )

    assert result.stdout == "booting\nready\n"
    assert result.exit_code == -1
    process.kill.assert_called_once()
    assert process.closed is True


async def test_run_streaming_also_streams_to_the_live_log():
    pushed: list[tuple[str, str]] = []

    class Sink:
        async def push(self, text: str, *, stream: str = "stdout") -> None:
            pushed.append((stream, text))

        async def flush(self) -> None:
            return None

    process = _Process(_Reader(["out\n"]), _Reader([]))
    transport = _streaming_transport(process, sink=Sink())

    await transport.run_streaming("uptime", timeout=5, on_output=lambda stream, text: False)

    assert pushed == [("stdout", "$ uptime\n"), ("stdout", "out\n")]


async def test_run_streaming_times_out_and_kills_the_command():
    process = _Process(_Reader([], hang=True), _Reader([], hang=True))
    transport = _streaming_transport(process)

    with pytest.raises(TimeoutError, match="timed out"):
        await transport.run_streaming("tail -F x", timeout=0.05, on_output=lambda s, t: False)

    process.kill.assert_called_once()
    assert process.closed is True


async def test_run_streaming_stops_its_readers_when_it_times_out():
    calls: list[str] = []

    class Trickle:
        """Hands out a piece every 20 ms for as long as it is read."""

        async def read(self, _n: int) -> str:
            await asyncio.sleep(0.02)
            return "tick\n"

    process = _Process(Trickle(), _Reader([], hang=True))
    transport = _streaming_transport(process)

    with pytest.raises(TimeoutError):
        await transport.run_streaming(
            "tail -F x", timeout=0.1, on_output=lambda s, t: calls.append(t) is not None
        )
    seen = len(calls)
    await asyncio.sleep(0.1)

    # Nothing reads, or calls back, after the call has ended.
    assert len(calls) == seen
    process.kill.assert_called_once()


async def test_run_stops_its_readers_when_the_caller_is_cancelled():
    class Trickle:
        def __init__(self) -> None:
            self.reads = 0

        async def read(self, _n: int) -> str:
            self.reads += 1
            await asyncio.sleep(0.02)
            return "tick\n"

    class Sink:
        async def push(self, text: str, *, stream: str = "stdout") -> None:
            return None

        async def flush(self) -> None:
            return None

    reader = Trickle()
    process = _Process(reader, _Reader([], hang=True))
    transport = _streaming_transport(process, sink=Sink())

    task = asyncio.create_task(transport.run("tail -F x", timeout=30))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reads = reader.reads
    await asyncio.sleep(0.1)

    assert reader.reads == reads
    process.kill.assert_called_once()


async def test_run_streaming_returns_after_a_stop_even_if_the_host_never_closes(monkeypatch):
    from apps.worker import shell_transport as st

    monkeypatch.setattr(st, "_STOP_WAIT_SECONDS", 0.1)

    class Silent(_Process):
        async def wait_closed(self):
            await asyncio.sleep(3600)

    process = Silent(_Reader(["ready\n"], hang=True), _Reader([], hang=True), exit_status=None)
    process.wait = AsyncMock(side_effect=lambda: asyncio.sleep(3600))
    transport = _streaming_transport(process)

    result = await asyncio.wait_for(
        transport.run_streaming("tail -F x", timeout=60, on_output=lambda s, t: True), timeout=5
    )

    assert result.stdout == "ready\n"
    assert result.exit_code == -1
    assert process.closed is True


async def test_join_does_not_hide_a_cancellation_of_the_caller():
    from apps.worker.shell_transport import _join

    async def slow_to_stop():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
            raise

    child = asyncio.ensure_future(slow_to_stop())
    await asyncio.sleep(0)
    caller = asyncio.ensure_future(_join(child))
    await asyncio.sleep(0.05)
    caller.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller


async def test_a_failing_reader_stops_the_other_one():
    class Failing:
        async def read(self, _n: int) -> str:
            await asyncio.sleep(0.02)
            raise ConnectionResetError("channel reset")

    class Trickle:
        def __init__(self) -> None:
            self.reads = 0

        async def read(self, _n: int) -> str:
            self.reads += 1
            await asyncio.sleep(0.01)
            return "tick\n"

    other = Trickle()
    process = _Process(other, Failing())
    transport = _streaming_transport(process)

    with pytest.raises(ConnectionResetError):
        await transport.run_streaming("tail -F x", timeout=30, on_output=lambda s, t: False)
    reads = other.reads
    await asyncio.sleep(0.1)

    assert other.reads == reads
    process.kill.assert_called_once()


@pytest.mark.parametrize(
    ("device", "short_ref", "message"),
    [
        (DEVICE, "deploy-pass", "device 192.0.2.10: access_config.ssh.password_ref"),
        (
            DEVICE
            | {
                "access_config": {
                    "ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"},
                    "enable": {"password_ref": "enable-ref"},
                }
            },
            "enable-ref",
            "device 192.0.2.10: access_config.enable.password_ref",
        ),
        (JUMP_DEVICE, "jump-pass-ref", "jump host dind: access_config.jump_host.password_ref"),
    ],
    ids=["device-password", "enable-secret", "jump-password"],
)
async def test_open_shell_transport_refuses_a_credential_below_the_redaction_floor(
    monkeypatch, device, short_ref, message
):
    """Shell and NETCONF share connect_device_ssh: a short credential never dials."""

    async def fake_connect(host, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("must not dial")

    resolved = _RESOLVED | {
        "deploy": "deploy-user",
        "deploy-pass": "s3cret",
        "enable-ref": "en4ble",
    }

    async def fake_resolve(ref, *, source):
        if ref == short_ref:
            return "q7Z"
        return resolved.get(ref, "") if ref else None

    monkeypatch.setattr("asyncssh.connect", fake_connect)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)

    with pytest.raises(ValueError, match=message) as caught:
        await open_shell_transport(device, connect_timeout=7)
    assert "q7Z" not in str(caught.value)
