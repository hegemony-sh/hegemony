# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""WinRM (Windows Remote Management) shell transport.

Backs ``HandlerServices.open_shell`` for devices whose ``access_config`` has a
``winrm`` section, with the same surface as the SSH transport
(:class:`hegemony_step_sdk.ShellTransport`): one command per call, its exit
code, and stdout and stderr kept apart. Commands run in a WinRS (Windows Remote
Shell) session, so a line is read by ``cmd.exe`` exactly as Windows OpenSSH
reads it with its default shell.

The client is pypsrp, which blocks: every call runs on one thread of this
transport's own, so calls on one session never overlap and the event loop is
never held. Login is NTLM (NT LAN Manager); HTTPS is the default, and over
plain HTTP every message is encrypted with the NTLM session key.

What is not there yet: Kerberos login, and reaching a host through the
device's jump host (a device with both is refused rather than dialled
directly). See ``TODO.md``, "Device Access".
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import math
import os
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from hegemony_step_sdk import ShellResult
from hegemony_step_sdk.trust import system_ca_pem

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 10.0

#: WinRM's standard listener ports.
WINRM_HTTPS_PORT = 5986
WINRM_HTTP_PORT = 5985

#: Login methods the transport supports today. Kerberos comes next.
SUPPORTED_AUTH = frozenset({"ntlm"})

#: UTF-8, so output decodes the same whatever the host's console code page is.
_UTF8_CODEPAGE = 65001

#: How long one receive call waits on the host for output (seconds). Short, so
#: a timeout or a stop is noticed soon and the transport's thread is free again.
_POLL_SECONDS = 5

#: How long the host may take to answer one request beyond its own wait.
_READ_MARGIN_SECONDS = 10

#: How long ending a command or closing the shell may take before it is left.
_STOP_WAIT_SECONDS = 5.0

#: The fault code WinRM answers with when the account may not open a shell.
_ACCESS_DENIED = 5

#: The fault the host answers a receive with when nothing came out in time.
_RECEIVE_TIMED_OUT = 2150858793

#: What a PEM certificate starts with.
_PEM_BEGIN = "-----BEGIN CERTIFICATE-----"


@dataclass(frozen=True)
class WinRMSettings:
    """The ``access_config.winrm`` section, checked.

    The secrets are references here; they are resolved only once the egress
    gate has allowed the dial.
    """

    username_ref: str
    password_ref: str
    port: int
    https: bool
    verify_tls: bool
    auth: str


def _flag(block: dict[str, Any], key: str, default: bool) -> bool:
    value = block.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"access_config.winrm.{key} must be true or false")
    return value


def winrm_settings(device: dict[str, Any]) -> WinRMSettings | None:
    """The device's WinRM settings, or None when it has no ``winrm`` section.

    Raises:
        ValueError: the section is there but malformed. A broken section fails
            the step instead of falling back to SSH, which would send the
            device's SSH credentials somewhere nobody meant them to go.
    """
    from .template_resolver import validate_template_ref

    access_config = device.get("access_config")
    block = access_config.get("winrm") if isinstance(access_config, dict) else None
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ValueError("access_config.winrm must be an object")

    https = _flag(block, "https", True)
    verify_tls = _flag(block, "verify_tls", True)
    port = block.get("port", WINRM_HTTPS_PORT if https else WINRM_HTTP_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("access_config.winrm.port must be a port number (1-65535)")
    auth = block.get("auth", "ntlm")
    if auth not in SUPPORTED_AUTH:
        raise ValueError(
            f"access_config.winrm.auth {auth!r} is not supported; supported: "
            + ", ".join(sorted(SUPPORTED_AUTH))
        )
    username_ref = validate_template_ref(
        block.get("username_ref") if isinstance(block.get("username_ref"), str) else None,
        field_name="access_config.winrm.username_ref",
        required=True,
    )
    password_ref = validate_template_ref(
        block.get("password_ref") if isinstance(block.get("password_ref"), str) else None,
        field_name="access_config.winrm.password_ref",
        required=True,
    )
    assert username_ref is not None and password_ref is not None
    return WinRMSettings(
        username_ref=username_ref,
        password_ref=password_ref,
        port=port,
        https=https,
        verify_tls=verify_tls,
        auth=auth,
    )


class WinRMShellTransport:
    """``hegemony_step_sdk.ShellTransport`` implementation over WinRM (pypsrp WinRS)."""

    #: Duck-typed flag (``hegemony_step_sdk.ShellStreamTransport``): handlers
    #: such as ``shell.watch`` may call :meth:`run_streaming`.
    supports_exec_stream = True
    #: Commands run in cmd.exe on a Windows host. Shell steps read this
    #: (``getattr(transport, "remote_os", None)``) and write cmd.exe or
    #: encoded PowerShell lines instead of POSIX ones.
    remote_os = "windows"

    def __init__(
        self,
        shell: Any,
        *,
        host: str,
        executor: ThreadPoolExecutor,
        output_sink: Any = None,
        cleanup_paths: tuple[str, ...] = (),
    ) -> None:
        self._shell = shell
        self._host = host
        self._executor = executor
        self._output_sink = output_sink
        self._cleanup_paths = cleanup_paths
        self._closed = False
        # Duck-typed flag handlers read to skip their completed-output
        # emission when the transport already streamed it live.
        self.streams_exec_output = output_sink is not None

    async def _call(self, func: Callable[..., Any], *args: Any) -> Any:
        """Run one blocking pypsrp call on this transport's thread."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, func, *args)

    async def run(self, command: str, *, timeout: float | None = None) -> ShellResult:
        """Run one command in the WinRS shell and capture its result."""
        return await self._run(command, timeout=timeout)

    async def run_streaming(
        self,
        command: str,
        *,
        timeout: float | None = None,
        on_output: Callable[[str, str], bool] | None = None,
    ) -> ShellResult:
        """Run ``command`` and hand its output to ``on_output`` as it arrives.

        ``on_output`` gets the stream name (``"stdout"`` or ``"stderr"``) and
        each piece of text. When it returns True the command is ended and what
        was captured so far is returned.
        """
        return await self._run(command, timeout=timeout, on_output=on_output)

    async def _run(
        self,
        command: str,
        *,
        timeout: float | None,
        on_output: Callable[[str, str], bool] | None = None,
    ) -> ShellResult:
        from pypsrp.shell import CommandState, Process, SignalCode

        sink = self._output_sink
        if sink is not None:
            await sink.push(f"> {command}\n", stream="stdout")

        process = Process(self._shell, command)
        decoders = {
            "stdout": codecs.getincrementaldecoder("utf-8")(errors="replace"),
            "stderr": codecs.getincrementaldecoder("utf-8")(errors="replace"),
        }
        parts: dict[str, list[str]] = {"stdout": [], "stderr": []}
        seen = {"stdout": 0, "stderr": 0}
        started = False

        async def _deliver(stream: str, data: bytes, final: bool) -> bool:
            text = decoders[stream].decode(data, final=final)
            if not text:
                return False
            parts[stream].append(text)
            if sink is not None:
                await sink.push(text, stream=stream)
            return on_output is not None and bool(on_output(stream, text))

        def _poll() -> None:
            process.poll_invoke(timeout=_POLL_SECONDS)

        async def _consume() -> int:
            nonlocal started
            # Set before the dispatch is awaited: a timeout or cancellation
            # while it is in flight still queues the stop, which runs on the
            # same thread after the dispatch and finds out whether it started.
            started = True
            await self._call(process.begin_invoke)
            while True:
                await self._call(_poll)
                done = process.state == CommandState.DONE
                for stream, buffer in (("stdout", process.stdout), ("stderr", process.stderr)):
                    fresh = buffer[seen[stream] :]
                    seen[stream] = len(buffer)
                    if await _deliver(stream, fresh, final=done):
                        # The caller has what it needs: end the command.
                        await self._end(process, SignalCode.CTRL_C)
                        return -1 if process.rc is None else int(process.rc)
                if done:
                    await self._end(process, SignalCode.TERMINATE)
                    return -1 if process.rc is None else int(process.rc)

        try:
            exit_code = await asyncio.wait_for(_consume(), timeout=timeout)
        except TimeoutError as exc:
            if started:
                await self._end(process, SignalCode.CTRL_C)
            raise TimeoutError(
                f"Command timed out after {timeout}s on {self._host}: {command!r}"
            ) from exc
        except BaseException:
            # Cancellation or a failed poll: do not leave the command running.
            if started:
                await self._end(process, SignalCode.CTRL_C)
            raise
        finally:
            if sink is not None:
                with contextlib.suppress(Exception):
                    await sink.flush()

        return ShellResult(
            command=command,
            exit_code=exit_code,
            stdout="".join(parts["stdout"]),
            stderr="".join(parts["stderr"]),
        )

    async def _end(self, process: Any, first_signal: str) -> None:
        """Stop ``process`` and free it on the host, within a bounded wait.

        A stopped command is interrupted first, then terminated, which is what
        frees it on the host; a finished one only needs the terminate. The
        stop is queued on the transport's thread, so it runs after any request
        still in flight there even when this wait gives up on it first.
        """
        from pypsrp.shell import SignalCode

        def _stop() -> None:
            if process.id is None:
                # The dispatch failed or never ran: there is nothing to stop.
                return
            with contextlib.suppress(Exception):
                process.signal(first_signal)
            if first_signal != SignalCode.TERMINATE:
                with contextlib.suppress(Exception):
                    process.signal(SignalCode.TERMINATE)

        try:
            await asyncio.wait_for(asyncio.shield(self._call(_stop)), _STOP_WAIT_SECONDS)
        except Exception:  # noqa: BLE001 - stopping is best-effort
            logger.debug("winrm command on %s did not stop cleanly", self._host, exc_info=True)

    async def close(self) -> None:
        """Close the WinRS shell on the host (idempotent, best-effort).

        The close waits a bounded time, but is never dropped: work already
        queued on the transport's thread (a stop behind a stalled request)
        and the close itself still run once that request returns, which its
        read timeout bounds. The CA bundle is removed after them, as the close
        may still need it.
        """
        if self._closed:
            return
        self._closed = True
        shell = self._shell
        cleanup_paths = self._cleanup_paths

        try:
            await asyncio.wait_for(
                asyncio.shield(self._call(lambda: _close_shell(shell, cleanup_paths))),
                _STOP_WAIT_SECONDS,
            )
        except Exception:  # noqa: BLE001 - closing is best-effort
            logger.debug("winrm shell close failed for %s", self._host, exc_info=True)
        finally:
            # No cancel_futures: the queued stop and close must still run.
            self._executor.shutdown(wait=False)


def _close_shell(shell: Any, cleanup_paths: Sequence[str]) -> None:
    """Delete the shell on the host, then free its connections and CA bundle.

    Runs on the transport's thread. Deleting a shell that never opened does
    nothing, so this is also the cleanup after a failed or late login.
    """
    try:
        shell.close()
    finally:
        # Deleting the shell leaves the HTTP session and its pooled
        # connections open; closing the client frees them.
        with contextlib.suppress(Exception):
            shell.wsman.close()
        for path in cleanup_paths:
            with contextlib.suppress(OSError):
                os.unlink(path)


def _refuse_redirects(wsman: Any) -> None:
    """Make ``wsman`` refuse HTTP redirects instead of following them.

    The egress gate approved only the configured host and port, and requests
    follows a redirect to any other address. pypsrp has no setting for this
    and builds its session on the first request, so the session builder is
    wrapped: with ``max_redirects`` at 0, requests raises TooManyRedirects
    before it opens a connection to the redirect target.
    """
    transport = getattr(wsman, "transport", None)
    build = getattr(transport, "_build_session", None)
    if transport is None or build is None:
        # Fail closed if a pypsrp release moves the session builder.
        raise RuntimeError("this pypsrp version cannot be stopped from following redirects")

    def _build_session_without_redirects() -> Any:
        session = build()
        session.max_redirects = 0
        return session

    transport._build_session = _build_session_without_redirects


async def _org_trusted_pem() -> str | None:
    """The run organization's trusted CAs as PEM text, or None when it has none.

    A failed fetch raises: the login must not be checked against less than
    the organization trusts without saying so.
    """
    from .step_handlers.trusted_cas import trusted_ca_certificates

    pem = await trusted_ca_certificates()
    return pem.strip() + "\n" if _PEM_BEGIN in pem else None


def _write_ca_bundle(pem: str) -> str:
    """Write a CA certificate bundle to a private file; return its path."""
    handle, path = tempfile.mkstemp(prefix="hegemony-winrm-ca-", suffix=".pem")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(pem if pem.endswith("\n") else pem + "\n")
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _describe_open_failure(exc: BaseException, host: str, port: int) -> str:
    """A plain reason for a failed WinRM login or connection, without secrets."""
    from pypsrp.exceptions import AuthenticationError, WinRMTransportError, WSManFaultError
    from requests.exceptions import TooManyRedirects

    if isinstance(exc, WSManFaultError):
        if exc.code == _ACCESS_DENIED:
            # The login worked; the account may not open a remote shell.
            return (
                f"WinRM on {host}:{port} accepted the login but refused to open a shell: "
                "the account needs Execute permission on WinRM (an administrator, or "
                "an account granted it in WinRM's RootSDDL)"
            )
        if exc.code == _RECEIVE_TIMED_OUT:
            return (
                f"WinRM host {host}:{port} did not open a shell within the connect "
                "timeout; a first login on a slow host can take longer, so raise it"
            )
        return f"WinRM host {host}:{port} refused to open a shell: {exc.reason or exc}"
    if isinstance(exc, AuthenticationError):
        return f"WinRM login to {host}:{port} was refused: check the username and password"
    if isinstance(exc, WinRMTransportError):
        if getattr(exc, "code", None) == 401:
            return f"WinRM login to {host}:{port} was refused: check the username and password"
        return f"WinRM host {host}:{port} answered with an error: {exc}"
    if isinstance(exc, TooManyRedirects):
        return (
            f"WinRM host {host}:{port} answered with a redirect, which is refused: "
            "set the device's address to the host that serves WinRM"
        )
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
        return (
            f"the TLS certificate of {host}:{port} is not trusted: add the CA that "
            "signed it under Settings, Trusted CAs"
        )
    return f"could not reach WinRM on {host}:{port}: {exc}"


def _is_server_error(exc: BaseException) -> bool:
    """Whether a WinRM HTTP error is the host's own failure (5xx), worth a retry."""
    code = getattr(exc, "code", None)
    return isinstance(code, int) and 500 <= code < 600


async def open_winrm_transport(
    device: dict[str, Any],
    settings: WinRMSettings,
    *,
    connect_timeout: float | None = None,
) -> WinRMShellTransport:
    """Open a WinRS shell on ``device`` with its ``access_config.winrm`` settings.

    The flow's egress gate is checked before any secret is resolved. The
    resolved password joins the step's redaction registry.

    Raises:
        ValueError: missing host or credentials, a jump host (not supported
            for WinRM yet), a login the host refused, or a redirect.
        ConnectionError: the host could not be reached, or failed (HTTP 5xx).
        TimeoutError: the login took longer than ``connect_timeout``, or the
            host did not open the shell in time.
    """
    from pypsrp.exceptions import AuthenticationError, WinRMTransportError, WSManFaultError
    from pypsrp.shell import WinRS
    from pypsrp.wsman import WSMan
    from requests.exceptions import TooManyRedirects

    from packages.core.templates import secret_observer_suppressed

    from .egress_gate import enforce_worker_dial_async
    from .output_sink import build_output_sink
    from .secret_registry import register_step_secrets, require_credential_length
    from .template_resolver import resolve_template_ref

    host = device.get("mgmt_host")
    if not host:
        raise ValueError("Device has no mgmt_host configured")
    access_config = device.get("access_config")
    if isinstance(access_config, dict) and access_config.get("jump_host") is not None:
        # Dialling the host directly would bypass the bastion the inventory
        # declared, so refuse instead.
        raise ValueError(
            f"device {host} reaches WinRM through a jump host, which is not supported yet; "
            "remove access_config.jump_host or reach the host over SSH"
        )
    port = settings.port

    await enforce_worker_dial_async(host, port, "tcp", kind="WinRM connection")
    # The worker's system store plus the organization's trusted CAs, as every
    # step that checks TLS trusts. Fetched before any secret is resolved.
    org_pem = await _org_trusted_pem() if settings.https and settings.verify_tls else None

    with secret_observer_suppressed():
        username = await resolve_template_ref(settings.username_ref, source="worker.winrm")
    password = await resolve_template_ref(settings.password_ref, source="worker.winrm")
    if not username:
        raise ValueError(f"device {host}: access_config.winrm.username_ref resolved to nothing")
    if not password:
        raise ValueError(f"device {host}: access_config.winrm.password_ref resolved to nothing")
    require_credential_length(f"device {host}", {"access_config.winrm.password_ref": password})
    register_step_secrets(password)

    timeout = connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT
    cleanup: list[str] = []
    cert_validation: bool | str = settings.verify_tls
    if settings.https and settings.verify_tls:
        # Pass the system store as a file even when the organization has no
        # trusted CAs: left to itself the HTTP client checks against its own
        # bundle, not the worker's system store.
        bundle = system_ca_pem() + "\n" + (org_pem or "")
        if _PEM_BEGIN in bundle:
            ca_path = _write_ca_bundle(bundle)
            cleanup.append(ca_path)
            cert_validation = ca_path

    operation_timeout = max(_POLL_SECONDS, math.ceil(timeout))
    wsman = WSMan(
        host,
        port=port,
        username=username,
        password=password,
        ssl=settings.https,
        auth=settings.auth,
        cert_validation=cert_validation,
        # Over plain HTTP every message is sealed with the NTLM session key.
        encryption="auto" if settings.https else "always",
        # The egress gate allowed this host and port; a proxy from the
        # worker's environment would carry the dial somewhere else.
        no_proxy=True,
        connection_timeout=max(1, int(timeout)),
        # What the host may spend on one request: opening the shell, which
        # for an account's first login takes seconds, gets the connect
        # budget. Output polls pass their own shorter wait (_POLL_SECONDS).
        operation_timeout=operation_timeout,
        read_timeout=operation_timeout + _READ_MARGIN_SECONDS,
    )
    _refuse_redirects(wsman)
    shell = WinRS(wsman, codepage=_UTF8_CODEPAGE, no_profile=True)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="winrm")

    def _discard() -> None:
        # A login past the deadline still runs on the thread and may open a
        # shell after all: queue the close behind it, and keep the CA bundle
        # until then. No cancel_futures, which would drop that close.
        executor.submit(_close_shell, shell, tuple(cleanup))
        executor.shutdown(wait=False)

    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(loop.run_in_executor(executor, shell.open), timeout=timeout)
    except TimeoutError as exc:
        _discard()
        raise TimeoutError(f"WinRM login to {host}:{port} took longer than {timeout:.1f}s") from exc
    except (AuthenticationError, WinRMTransportError, WSManFaultError) as exc:
        _discard()
        reason = _describe_open_failure(exc, host, port)
        # A busy or slow host may answer the next attempt: keep those
        # retryable, and refusals (login, permissions) final.
        if isinstance(exc, WSManFaultError) and exc.code == _RECEIVE_TIMED_OUT:
            raise TimeoutError(reason) from exc
        if isinstance(exc, WinRMTransportError) and _is_server_error(exc):
            raise ConnectionError(reason) from exc
        raise ValueError(reason) from exc
    except TooManyRedirects as exc:
        _discard()
        raise ValueError(_describe_open_failure(exc, host, port)) from exc
    except OSError as exc:
        # requests' connection errors are OSErrors.
        _discard()
        raise ConnectionError(_describe_open_failure(exc, host, port)) from exc
    except BaseException:
        _discard()
        raise

    sink = build_output_sink(
        device_id=device.get("id"),
        device_name=device.get("name") or host,
        redact_values=(password,),
    )
    return WinRMShellTransport(
        shell,
        host=host,
        executor=executor,
        output_sink=sink,
        cleanup_paths=tuple(cleanup),
    )
