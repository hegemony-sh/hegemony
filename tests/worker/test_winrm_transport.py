# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the WinRM shell transport behind services.open_shell.

pypsrp is replaced by fakes here: these tests are about settings, the order of
the egress check and secret resolution, output handling and cleanup. A real
Windows host is exercised by ``tests/integration/test_winrm_roundtrip.py``.
"""

from __future__ import annotations

import asyncio
import http.server
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pypsrp.shell
import pypsrp.wsman
import pytest
import requests
from pypsrp.exceptions import AuthenticationError, WinRMTransportError, WSManFaultError
from pypsrp.shell import CommandState, SignalCode, WinRS as RealWinRS
from pypsrp.wsman import WSMan as RealWSMan

from apps.worker import winrm_transport as wt
from apps.worker.winrm_transport import (
    WinRMShellTransport,
    open_winrm_transport,
    winrm_settings,
)

PASSWORD = "Winrm-Pa55word-long"

DEVICE: dict[str, Any] = {
    "id": "win-1",
    "name": "win-app-1",
    "mgmt_host": "192.0.2.40",
    "access_config": {"winrm": {"username_ref": "svc", "password_ref": "svc-pass"}},
}


# ── Settings ─────────────────────────────────────────────────────────────────


def test_settings_none_without_a_winrm_section():
    assert winrm_settings({"access_config": {"ssh": {}}}) is None
    assert winrm_settings({}) is None


def test_settings_default_to_https_with_certificate_checks():
    settings = winrm_settings(DEVICE)
    assert settings is not None
    assert (settings.port, settings.https, settings.verify_tls, settings.auth) == (
        5986,
        True,
        True,
        "ntlm",
    )


def test_settings_plain_http_defaults_to_port_5985():
    device = {"access_config": {"winrm": {**DEVICE["access_config"]["winrm"], "https": False}}}
    settings = winrm_settings(device)
    assert settings is not None and settings.port == 5985


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"auth": "kerberos"}, "not supported"),
        ({"port": 0}, "port number"),
        ({"port": True}, "port number"),
        ({"https": "yes"}, "true or false"),
        ({"verify_tls": 1}, "true or false"),
    ],
)
def test_settings_refuse_malformed_values(extra, message):
    device = {"access_config": {"winrm": {**DEVICE["access_config"]["winrm"], **extra}}}
    with pytest.raises(ValueError, match=message):
        winrm_settings(device)


def test_settings_require_a_password_ref():
    with pytest.raises(ValueError, match="password_ref"):
        winrm_settings({"access_config": {"winrm": {"username_ref": "svc"}}})


def test_settings_refuse_a_section_that_is_not_an_object():
    with pytest.raises(ValueError, match="must be an object"):
        winrm_settings({"access_config": {"winrm": "on"}})


# ── Fakes ────────────────────────────────────────────────────────────────────


class FakeHTTPTransport:
    def _build_session(self) -> requests.Session:
        return requests.Session()


class FakeWSMan:
    instances: list[FakeWSMan] = []

    def __init__(self, server: str, **kwargs: Any) -> None:
        self.server = server
        self.kwargs = kwargs
        self.transport = FakeHTTPTransport()
        self.closed = False
        FakeWSMan.instances.append(self)

    def close(self) -> None:
        self.closed = True


class FakeWinRS:
    open_error: BaseException | None = None
    #: When set, the login waits for it, as a slow first login would.
    hold_open: threading.Event | None = None
    instances: list[FakeWinRS] = []

    def __init__(self, wsman: FakeWSMan, **kwargs: Any) -> None:
        self.wsman = wsman
        self.kwargs = kwargs
        self.opened = False
        self.closed = False
        #: Whether a close deleted a shell that was open on the host.
        self.deleted = False
        FakeWinRS.instances.append(self)

    def open(self) -> None:
        if FakeWinRS.hold_open is not None:
            FakeWinRS.hold_open.wait(5)
        if FakeWinRS.open_error is not None:
            raise FakeWinRS.open_error
        self.opened = True

    def close(self) -> None:
        self.closed = True
        self.deleted = self.deleted or self.opened
        self.opened = False


class FakeProcess:
    """A command whose polls return the scripted (stdout, stderr, done, rc) steps."""

    script: list[tuple[bytes, bytes, bool, int | None]] = []
    instances: list[FakeProcess] = []
    #: When set, the dispatch or a poll waits for it, as a stalled request would.
    hold_dispatch: threading.Event | None = None
    hold_poll: threading.Event | None = None

    def __init__(self, shell: Any, executable: str) -> None:
        self.shell = shell
        self.executable = executable
        self.state = CommandState.PENDING
        self.rc: int | None = None
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._steps = list(FakeProcess.script)
        self.signals: list[str] = []
        self.started = False
        self.id: str | None = None
        FakeProcess.instances.append(self)

    def begin_invoke(self) -> None:
        if FakeProcess.hold_dispatch is not None:
            FakeProcess.hold_dispatch.wait(5)
        self.started = True
        self.id = "command-1"
        self.state = CommandState.RUNNING

    def poll_invoke(self, timeout: int | None = None) -> None:
        if FakeProcess.hold_poll is not None:
            FakeProcess.hold_poll.wait(5)
        if not self._steps:
            return  # still running, nothing new
        out, err, done, rc = self._steps.pop(0)
        self._stdout += out
        self._stderr += err
        if done:
            self.state = CommandState.DONE
            self.rc = rc

    @property
    def stdout(self) -> bytes:
        return bytes(self._stdout)

    @property
    def stderr(self) -> bytes:
        return bytes(self._stderr)

    def signal(self, code: str) -> None:
        self.signals.append(code)


@pytest.fixture(autouse=True)
def _fake_pypsrp(monkeypatch):
    FakeWSMan.instances = []
    FakeWinRS.instances = []
    FakeWinRS.open_error = None
    FakeWinRS.hold_open = None
    FakeProcess.instances = []
    FakeProcess.script = []
    FakeProcess.hold_dispatch = None
    FakeProcess.hold_poll = None
    monkeypatch.setattr(pypsrp.wsman, "WSMan", FakeWSMan)
    monkeypatch.setattr(pypsrp.shell, "WinRS", FakeWinRS)
    monkeypatch.setattr(pypsrp.shell, "Process", FakeProcess)


#: What the run organization's trusted CAs answer with: PEM text, or an error.
ORG_CAS: dict[str, str | Exception] = {"pem": ""}
ORG_CA = "-----BEGIN CERTIFICATE-----\nMIIB-org\n-----END CERTIFICATE-----"


@pytest.fixture
def calls(monkeypatch) -> list[tuple]:
    """Records the egress check and each secret resolution, in order."""
    recorded: list[tuple] = []

    async def fake_gate(host, port=None, proto=None, *, kind="connection"):
        recorded.append(("gate", host, port, kind))

    async def fake_resolve(ref, *, source):
        recorded.append(("resolve", ref))
        return {"svc": "svc-hegemony@corp.example", "svc-pass": PASSWORD}[ref]

    async def fake_trusted_cas():
        recorded.append(("trusted_cas",))
        if isinstance(ORG_CAS["pem"], Exception):
            raise ORG_CAS["pem"]
        return ORG_CAS["pem"]

    registered: list[str | None] = []
    monkeypatch.setattr("apps.worker.egress_gate.enforce_worker_dial_async", fake_gate)
    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    ORG_CAS["pem"] = ""
    monkeypatch.setattr(
        "apps.worker.step_handlers.trusted_cas.trusted_ca_certificates", fake_trusted_cas
    )
    monkeypatch.setattr(
        "apps.worker.secret_registry.register_step_secrets",
        lambda *values: registered.extend(values),
    )
    recorded.append(("registered", registered))
    return recorded


def _transport() -> tuple[WinRMShellTransport, FakeWinRS]:
    shell = FakeWinRS(FakeWSMan("192.0.2.40"))
    executor = ThreadPoolExecutor(max_workers=1)
    return WinRMShellTransport(shell, host="192.0.2.40", executor=executor), shell


# ── Opening ──────────────────────────────────────────────────────────────────


async def test_open_checks_egress_before_resolving_secrets(calls):
    settings = winrm_settings(DEVICE)
    assert settings is not None

    transport = await open_winrm_transport(DEVICE, settings, connect_timeout=7)

    steps = [c for c in calls if c[0] != "registered"]
    assert steps[0] == ("gate", "192.0.2.40", 5986, "WinRM connection")
    assert ("resolve", "svc-pass") in steps[1:]
    wsman = FakeWSMan.instances[0]
    assert wsman.server == "192.0.2.40"
    assert wsman.kwargs["username"] == "svc-hegemony@corp.example"
    assert wsman.kwargs["password"] == PASSWORD
    assert wsman.kwargs["auth"] == "ntlm"
    assert wsman.kwargs["ssl"] is True
    # Checked against a CA bundle file (the system store), not the client's own.
    assert isinstance(wsman.kwargs["cert_validation"], str)
    # The egress gate allowed this host: no proxy from the environment.
    assert wsman.kwargs["no_proxy"] is True
    assert wsman.kwargs["connection_timeout"] == 7
    # Opening the shell may use the whole connect budget, not the short
    # wait of an output poll; the client waits a little longer than the host.
    assert wsman.kwargs["operation_timeout"] == 7
    assert wsman.kwargs["read_timeout"] > wsman.kwargs["operation_timeout"]
    # Output arrives as UTF-8 whatever the host's console code page.
    assert FakeWinRS.instances[0].kwargs["codepage"] == 65001
    assert FakeWinRS.instances[0].opened
    # The password joins the step's redaction registry.
    assert PASSWORD in calls[0][1]
    await transport.close()


async def test_plain_http_always_encrypts_messages(calls):
    device = {
        **DEVICE,
        "access_config": {"winrm": {**DEVICE["access_config"]["winrm"], "https": False}},
    }
    settings = winrm_settings(device)
    assert settings is not None
    transport = await open_winrm_transport(device, settings)
    wsman = FakeWSMan.instances[0]
    assert wsman.kwargs["ssl"] is False
    assert wsman.kwargs["encryption"] == "always"
    assert calls[1] == ("gate", "192.0.2.40", 5985, "WinRM connection")
    await transport.close()


async def test_org_trusted_cas_join_the_system_store_and_are_removed_on_close(calls, monkeypatch):
    """The login trusts the system store plus the organization's trusted CAs."""
    monkeypatch.setattr(
        "apps.worker.winrm_transport.system_ca_pem",
        lambda: "-----BEGIN CERTIFICATE-----\nMIIB-system\n-----END CERTIFICATE-----\n",
    )
    ORG_CAS["pem"] = ORG_CA
    settings = winrm_settings(DEVICE)
    assert settings is not None
    transport = await open_winrm_transport(DEVICE, settings)
    path = FakeWSMan.instances[0].kwargs["cert_validation"]
    assert isinstance(path, str) and os.path.exists(path)
    with open(path, encoding="utf-8") as stream:
        bundle = stream.read()
    assert "MIIB-system" in bundle and "MIIB-org" in bundle
    await transport.close()
    assert not os.path.exists(path)
    assert FakeWinRS.instances[0].closed
    # Deleting the shell does not free the HTTP connections; closing the client does.
    assert FakeWSMan.instances[0].closed


async def test_without_org_trusted_cas_the_system_store_alone_is_used(calls, monkeypatch):
    """With no trusted CAs the login still checks against the worker's system store.

    Passing True would let the HTTP client use its own bundle instead.
    """
    monkeypatch.setattr(
        "apps.worker.winrm_transport.system_ca_pem",
        lambda: "-----BEGIN CERTIFICATE-----\nMIIB-system\n-----END CERTIFICATE-----\n",
    )
    settings = winrm_settings(DEVICE)
    assert settings is not None
    transport = await open_winrm_transport(DEVICE, settings)
    path = FakeWSMan.instances[0].kwargs["cert_validation"]
    assert isinstance(path, str)
    with open(path, encoding="utf-8") as stream:
        assert "MIIB-system" in stream.read()
    assert ("trusted_cas",) in calls
    await transport.close()
    assert not os.path.exists(path)


async def test_an_unreadable_system_store_leaves_the_client_default(calls, monkeypatch):
    monkeypatch.setattr("apps.worker.winrm_transport.system_ca_pem", lambda: "")
    settings = winrm_settings(DEVICE)
    assert settings is not None
    transport = await open_winrm_transport(DEVICE, settings)
    assert FakeWSMan.instances[0].kwargs["cert_validation"] is True
    await transport.close()


async def test_trusted_cas_are_not_fetched_when_tls_is_not_checked(calls):
    device = {
        **DEVICE,
        "access_config": {"winrm": {**DEVICE["access_config"]["winrm"], "verify_tls": False}},
    }
    settings = winrm_settings(device)
    assert settings is not None
    transport = await open_winrm_transport(device, settings)
    assert FakeWSMan.instances[0].kwargs["cert_validation"] is False
    assert ("trusted_cas",) not in calls
    await transport.close()


async def test_a_failed_trusted_ca_fetch_fails_before_the_login(calls):
    """Checking the host against less than the organization trusts is refused."""
    ORG_CAS["pem"] = RuntimeError("the trusted CAs could not be fetched: boom")
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(RuntimeError, match="trusted CAs"):
        await open_winrm_transport(DEVICE, settings)
    assert FakeWSMan.instances == []
    assert not any(c[0] == "resolve" for c in calls)


async def test_a_jump_host_is_refused_not_bypassed(calls):
    device = {
        **DEVICE,
        "access_config": {
            **DEVICE["access_config"],
            "jump_host": {"host": "bastion", "username_ref": "j", "password_ref": "jp"},
        },
    }
    settings = winrm_settings(device)
    assert settings is not None
    with pytest.raises(ValueError, match="jump host"):
        await open_winrm_transport(device, settings)
    # Refused before any dial or secret.
    assert [c for c in calls if c[0] != "registered"] == []
    assert FakeWSMan.instances == []


async def test_refused_login_names_the_cause_without_the_password(calls):
    FakeWinRS.open_error = AuthenticationError("401 for " + PASSWORD)
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(ValueError) as caught:
        await open_winrm_transport(DEVICE, settings)
    assert "username and password" in str(caught.value)
    assert PASSWORD not in str(caught.value)


async def test_a_login_without_shell_rights_says_what_permission_is_missing(calls):
    # What Windows answers an account that logged in but may not open a shell.
    FakeWinRS.open_error = WSManFaultError(5, "localhost", "Access is denied.", None, None, None)
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(ValueError, match="accepted the login but refused to open a shell"):
        await open_winrm_transport(DEVICE, settings)


async def test_a_slow_shell_open_is_reported_as_a_timeout(calls):
    FakeWinRS.open_error = WSManFaultError(
        2150858793, "localhost", "OperationTimeout", None, None, None
    )
    settings = winrm_settings(DEVICE)
    assert settings is not None
    # Retryable: the next attempt may find the login warmed up.
    with pytest.raises(TimeoutError, match="did not open a shell within the connect timeout"):
        await open_winrm_transport(DEVICE, settings)


async def test_a_failing_host_is_a_connection_error(calls):
    FakeWinRS.open_error = WinRMTransportError("http", 503, "Service Unavailable")
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(ConnectionError, match="answered with an error"):
        await open_winrm_transport(DEVICE, settings)


async def test_a_shell_opened_after_the_deadline_is_closed(calls):
    FakeWinRS.hold_open = threading.Event()
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(TimeoutError, match="took longer than"):
        await open_winrm_transport(DEVICE, settings, connect_timeout=0.2)

    # The login still finishes on the host after the client gave up on it.
    FakeWinRS.hold_open.set()
    shell = FakeWinRS.instances[0]
    deadline = time.monotonic() + 5
    while not shell.closed and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert shell.deleted
    assert FakeWSMan.instances[0].closed


async def test_the_client_refuses_redirects(calls):
    settings = winrm_settings(DEVICE)
    assert settings is not None
    transport = await open_winrm_transport(DEVICE, settings)
    session = FakeWSMan.instances[0].transport._build_session()
    assert session.max_redirects == 0
    await transport.close()


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Records each request, and answers it with a redirect to ``location`` or a 500."""

    hits: list[str]
    location: str | None

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        type(self).hits.append(self.path)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if type(self).location:
            self.send_response(302)
            self.send_header("Location", type(self).location or "")
        else:
            self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # requests turns a POST into a GET when it follows a 302.
    do_GET = do_POST  # noqa: N815 - http.server's name

    def log_message(self, *args: Any) -> None:
        pass


def _serve(location: str | None) -> tuple[http.server.HTTPServer, list[str]]:
    handler = type("Handler", (_Recorder,), {"hits": [], "location": location})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, handler.hits


def test_a_redirect_never_reaches_its_target():
    # pypsrp itself, not a fake: an approved endpoint points the client elsewhere.
    target, target_hits = _serve(None)
    approved, approved_hits = _serve(f"http://127.0.0.1:{target.server_port}/wsman")
    try:
        wsman = RealWSMan(
            "127.0.0.1",
            port=approved.server_port,
            ssl=False,
            auth="basic",
            username="u",
            password="p",
            encryption="never",
            no_proxy=True,
            connection_timeout=2,
            reconnection_retries=0,
        )
        wt._refuse_redirects(wsman)
        with pytest.raises(requests.exceptions.TooManyRedirects):
            RealWinRS(wsman).open()
        assert approved_hits
        assert target_hits == []
    finally:
        approved.shutdown()
        target.shutdown()


async def test_unreachable_host_is_a_connection_error(calls):
    FakeWinRS.open_error = OSError("connection refused")
    settings = winrm_settings(DEVICE)
    assert settings is not None
    with pytest.raises(ConnectionError, match="could not reach WinRM on 192.0.2.40:5986"):
        await open_winrm_transport(DEVICE, settings)


# ── Running commands ─────────────────────────────────────────────────────────


async def test_run_collects_output_across_polls_and_frees_the_command(monkeypatch):
    # "é" is split between two polls: it must still decode as one character.
    FakeProcess.script = [
        (b"caf\xc3", b"", False, None),
        (b"\xa9\r\n", b"warn\r\n", True, 3),
    ]
    transport, _ = _transport()

    result = await transport.run("hostname", timeout=5)

    assert result.command == "hostname"
    assert result.exit_code == 3
    assert result.stdout == "café\r\n"
    assert result.stderr == "warn\r\n"
    process = FakeProcess.instances[0]
    assert process.executable == "hostname"
    # A finished command is terminated, which frees it on the host.
    assert process.signals == [SignalCode.TERMINATE]
    await transport.close()


async def test_run_streaming_stops_when_the_caller_has_enough():
    FakeProcess.script = [(b"waiting\r\n", b"", False, None), (b"ready\r\n", b"", False, None)]
    transport, _ = _transport()
    seen: list[tuple[str, str]] = []

    def on_output(stream: str, text: str) -> bool:
        seen.append((stream, text))
        return "ready" in text

    result = await transport.run_streaming("watch.cmd", timeout=5, on_output=on_output)

    assert result.stdout == "waiting\r\nready\r\n"
    assert result.exit_code == -1
    assert seen == [("stdout", "waiting\r\n"), ("stdout", "ready\r\n")]
    assert FakeProcess.instances[0].signals == [SignalCode.CTRL_C, SignalCode.TERMINATE]
    await transport.close()


async def test_run_timeout_stops_the_command(monkeypatch):
    monkeypatch.setattr(wt, "_POLL_SECONDS", 0)
    FakeProcess.script = []  # never finishes
    transport, _ = _transport()

    with pytest.raises(TimeoutError, match="timed out after 0.2s on 192.0.2.40"):
        await transport.run("ping -t 192.0.2.1", timeout=0.2)

    assert FakeProcess.instances[0].signals[:1] == [SignalCode.CTRL_C]
    await transport.close()


def test_the_transport_says_its_host_runs_windows():
    # Shell steps write cmd.exe or encoded PowerShell lines for such a host.
    transport, _ = _transport()
    assert transport.remote_os == "windows"


async def test_close_is_idempotent():
    transport, shell = _transport()
    await transport.close()
    await transport.close()
    assert shell.closed


async def _drained(executor: ThreadPoolExecutor) -> None:
    """Wait until every call queued on ``executor`` has run."""
    await asyncio.get_running_loop().run_in_executor(None, executor.shutdown, True)


async def test_a_timeout_during_dispatch_still_stops_the_command(monkeypatch):
    # The command is still being sent when the step gives up on it.
    monkeypatch.setattr(wt, "_STOP_WAIT_SECONDS", 0.05)
    FakeProcess.hold_dispatch = threading.Event()
    transport, _ = _transport()
    executor = transport._executor

    with pytest.raises(TimeoutError):
        await transport.run("shutdown /r /t 600", timeout=0.1)

    # The dispatch then goes through on the host: the queued stop follows it.
    FakeProcess.hold_dispatch.set()
    await _drained(executor)
    assert FakeProcess.instances[0].started
    assert FakeProcess.instances[0].signals == [SignalCode.CTRL_C, SignalCode.TERMINATE]


async def test_close_keeps_the_stop_queued_behind_a_stalled_request(monkeypatch):
    monkeypatch.setattr(wt, "_STOP_WAIT_SECONDS", 0.05)
    FakeProcess.hold_poll = threading.Event()
    transport, shell = _transport()
    executor = transport._executor

    with pytest.raises(TimeoutError):
        await transport.run("ping -t 192.0.2.1", timeout=0.1)
    # Both bounded waits give up while the poll is still stalled.
    await transport.close()
    assert FakeProcess.instances[0].signals == []
    assert not shell.closed

    # Once the stalled request returns, the stop and the close still run.
    FakeProcess.hold_poll.set()
    await _drained(executor)
    assert FakeProcess.instances[0].signals == [SignalCode.CTRL_C, SignalCode.TERMINATE]
    assert shell.closed
