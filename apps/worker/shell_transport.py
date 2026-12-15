# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Remote shell-execution transport (asyncssh exec channel).

Backs ``HandlerServices.open_shell``: exec-channel semantics (meaningful exit
codes, separate stdout/stderr) for the ``shell.*`` handlers — distinct from the
netmiko network-CLI transport (``hegemony-transport-netmiko``, behind
``services.connect``). Credentials come from ``device.access_config.ssh``
exactly like the CLI transport; a ``winrm`` access section selects the WinRM
transport instead (:mod:`apps.worker.winrm_transport`), behind the same surface.
Both SSH hops (the jump host and the device) check the host's key against the
keys the run's organization trusts (:mod:`apps.worker.host_key_trust`), and
record what they agreed on in the step's evidence
(:mod:`apps.worker.ssh_algorithms`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import asyncssh

from hegemony_step_sdk import ShellResult
from packages.core.defaults import DEFAULT_DEVICE_MGMT_PORT

from .ssh_handshake import HandshakeWatch
from .winrm_transport import WinRMShellTransport, open_winrm_transport, winrm_settings

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 10.0


_STREAM_READ_BYTES = 4096

#: How long a command ended by ``run_streaming``'s caller may take to report its status.
_STOP_WAIT_SECONDS = 2.0


async def _join(task: asyncio.Future[Any]) -> None:
    """Cancel ``task`` and wait for it to end, without hiding a cancellation of the caller.

    ``asyncio.wait`` neither raises the task's own cancellation nor swallows
    the caller's: a deadline that expires meanwhile still reaches the caller.
    """
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled():
        task.exception()


class AsyncSSHShellTransport:
    """``hegemony_step_sdk.ShellTransport`` implementation over asyncssh."""

    def __init__(
        self,
        connection: asyncssh.SSHClientConnection,
        *,
        host: str,
        tunnel: asyncssh.SSHClientConnection | None = None,
        output_sink: Any = None,
    ) -> None:
        self._connection = connection
        self._host = host
        self._tunnel = tunnel
        self._output_sink = output_sink
        # Duck-typed flag handlers read to skip their completed-output
        # emission when the transport already streamed it live (Phase B).
        self.streams_exec_output = output_sink is not None

    async def run(self, command: str, *, timeout: float | None = None) -> ShellResult:
        """Run one command on the exec channel and capture its result.

        With an output sink bound, the command runs on a process channel and
        its stdout/stderr stream to the Logs tab incrementally while still
        being captured for the returned :class:`ShellResult`.
        """
        if self._output_sink is None:
            try:
                completed = await asyncio.wait_for(
                    self._connection.run(command, check=False),
                    timeout=timeout,
                )
            except TimeoutError as exc:
                raise TimeoutError(
                    f"Command timed out after {timeout}s on {self._host}: {command!r}"
                ) from exc

            exit_code = completed.exit_status
            if exit_code is None:
                # Killed by a signal (exit_signal set) or channel closed without status.
                exit_code = -1

            stdout = completed.stdout if isinstance(completed.stdout, str) else ""
            stderr = completed.stderr if isinstance(completed.stderr, str) else ""
            return ShellResult(command=command, exit_code=exit_code, stdout=stdout, stderr=stderr)

        return await self._run_streaming(command, timeout=timeout)

    #: Duck-typed flag (``hegemony_step_sdk.ShellStreamTransport``): handlers
    #: such as ``shell.watch`` may call :meth:`run_streaming`.
    supports_exec_stream = True

    async def run_streaming(
        self,
        command: str,
        *,
        timeout: float | None = None,
        on_output: Callable[[str, str], bool] | None = None,
    ) -> ShellResult:
        """Run ``command`` and hand its output to ``on_output`` as it arrives.

        ``on_output`` gets the stream name (``"stdout"`` or ``"stderr"``) and
        each piece of text. When it returns True the command is ended and
        what was captured so far is returned. With an output sink bound the
        pieces also stream to the Logs tab, as :meth:`run` does.
        """
        return await self._run_streaming(command, timeout=timeout, on_output=on_output)

    async def _run_streaming(
        self,
        command: str,
        *,
        timeout: float | None,
        on_output: Callable[[str, str], bool] | None = None,
    ) -> ShellResult:
        """Process-channel execution with incremental sink pushes and callbacks."""
        sink = self._output_sink

        if sink is not None:
            # Command boundary marker: mirrors what an operator would see in
            # a terminal, and labels the following output in the merged view.
            # Same exposure as the Phase A events' attrs.command labelling.
            await sink.push(f"$ {command}\n", stream="stdout")

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        stopped = asyncio.Event()

        async def _consume() -> int:
            # The channel is closed and its close awaited on success and failure
            # alike — wait()/kill() alone would leave channels open on the
            # shared per-step connection.
            process = await self._connection.create_process(command)
            # After a stop the caller has what it needs, so the close is awaited
            # only so long: a host that never answers it cannot hold the result.
            bounded_close = False
            try:
                try:

                    async def _drain(reader: Any, stream: str, parts: list[str]) -> None:
                        while True:
                            chunk = await reader.read(_STREAM_READ_BYTES)
                            if not chunk:
                                return
                            parts.append(chunk)
                            if sink is not None:
                                await sink.push(chunk, stream=stream)
                            if on_output is not None and on_output(stream, chunk):
                                stopped.set()
                                return

                    # Kept as tasks of their own: when one reader fails, the
                    # finished gather no longer reaches the other one.
                    readers = [
                        asyncio.ensure_future(_drain(process.stdout, "stdout", stdout_parts)),
                        asyncio.ensure_future(_drain(process.stderr, "stderr", stderr_parts)),
                    ]
                    drains = asyncio.gather(*readers)

                    async def _stop_readers() -> None:
                        for reader_task in readers:
                            await _join(reader_task)
                        await _join(drains)

                    stop_wait = asyncio.ensure_future(stopped.wait())
                    try:
                        await asyncio.wait({drains, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
                    except BaseException:
                        # A timeout or cancellation here does not reach the
                        # readers by itself: stop them before the command is
                        # killed, so none calls on_output during the cleanup.
                        await _stop_readers()
                        raise
                    finally:
                        stop_wait.cancel()
                    if stopped.is_set():
                        # The caller has what it needs: end the command and
                        # report whatever status it leaves (-1 for none).
                        bounded_close = True
                        await _stop_readers()
                        with contextlib.suppress(Exception):
                            process.kill()
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(process.wait(), _STOP_WAIT_SECONDS)
                        status = process.exit_status
                        return -1 if status is None else status
                    try:
                        await drains
                    except BaseException:
                        # One reader (or the sink, or on_output) failed: the
                        # other one must not read on while the command is killed.
                        await _stop_readers()
                        raise
                    completed = await process.wait()
                    exit_code = completed.exit_status
                    return -1 if exit_code is None else exit_code
                except BaseException:
                    # Timeout/cancellation mid-stream: kill the remote command
                    # so it doesn't linger past the caller's deadline.
                    with contextlib.suppress(Exception):
                        process.kill()
                    raise
            finally:
                process.close()
                if bounded_close:
                    try:
                        await asyncio.wait_for(process.wait_closed(), _STOP_WAIT_SECONDS)
                    except TimeoutError:
                        # asyncssh cannot end one channel by itself; this one
                        # closes with the connection, at the latest when the
                        # step closes the transport.
                        logger.debug("shell channel on %s did not close after a stop", self._host)
                else:
                    await process.wait_closed()

        try:
            exit_code = await asyncio.wait_for(_consume(), timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(
                f"Command timed out after {timeout}s on {self._host}: {command!r}"
            ) from exc
        finally:
            if sink is not None:
                with contextlib.suppress(Exception):
                    await sink.flush()

        return ShellResult(
            command=command,
            exit_code=exit_code,
            stdout="".join(stdout_parts),
            stderr="".join(stderr_parts),
        )

    async def close(self) -> None:
        """Close the SSH connection and any bastion tunnel (idempotent)."""
        self._connection.close()
        try:
            await self._connection.wait_closed()
        except Exception:  # noqa: BLE001 - closing is best-effort
            logger.debug("shell connection close wait failed for %s", self._host, exc_info=True)
        if self._tunnel is not None:
            self._tunnel.close()
            try:
                await self._tunnel.wait_closed()
            except Exception:  # noqa: BLE001 - closing is best-effort
                logger.debug("shell tunnel close wait failed for %s", self._host, exc_info=True)


def _import_client_key(pem: str, *, field: str, host: str) -> asyncssh.SSHKey:
    """Load a resolved private key for ``client_keys``, naming the usual failure.

    Passphrase-protected keys are refused rather than prompted for, matching the
    git auth path (``ssh-keygen -y -P ''`` in ``git_ops.resolve_auth_env``).
    """
    try:
        return asyncssh.import_private_key(pem)
    except asyncssh.KeyImportError as exc:
        raise ValueError(
            f"{field} for {host} is not an unencrypted PEM/OpenSSH private key "
            f"(passphrase-protected keys are not supported): {exc}"
        ) from exc


def _client_key_options(pem: str | None, *, field: str, host: str) -> dict[str, Any]:
    """asyncssh public-key options for one hop: the configured key, or none at all.

    asyncssh consults ambient identities unless told otherwise: with
    ``client_keys`` omitted it loads the worker's default key files, and with a
    key list it still offers SSH agent identities alongside. Devices carry
    their own credentials, so a hop offers exactly the configured key and
    nothing else: ``client_keys=None`` disables public-key auth and the agent
    together, and ``agent_path=None`` keeps the agent out when a key is set.
    """
    if not pem:
        return {"client_keys": None}
    return {
        "client_keys": [_import_client_key(pem, field=field, host=host)],
        "agent_path": None,
    }


def _ssh_policy(trust: Any, allow_legacy: bool) -> dict[str, Any]:
    """asyncssh options that apply the step SDK's SSH policy to one hop.

    The options (:mod:`apps.worker.ssh_policy`) filter weak algorithms (unless ``allow_legacy``) and check
    host-key strength before matching the trusted keys. They take the place of
    ``known_hosts``: with trusted keys, any other key still fails the key
    exchange (``HostKeyNotVerifiable``); without (the check switched off, or a
    key recorded just before this login is not), the presented key is checked
    for strength only.
    """
    from .ssh_policy import asyncssh_security_options

    return asyncssh_security_options(trust.keys if trust.verifies else None, allow_legacy)


def _policy_refusal(exc: BaseException) -> bool:
    """The SDK's policy refused the host's key for its strength, not a mismatch.

    Its host-key callback raises with this phrase and asyncssh reports it as
    ``HostKeyNotVerifiable``; that is not a key change, so it is not reported
    as one.
    """
    return "rejected by secure policy" in str(exc)


@dataclass
class DeviceSsh:
    """An SSH connection to a device, its bastion tunnel, and the secrets it used."""

    connection: asyncssh.SSHClientConnection
    tunnel: asyncssh.SSHClientConnection | None
    host: str
    # password, enable secret, jump password, jump key, private key ("" if unset)
    secrets: tuple[str, ...]

    def close(self) -> None:
        """Close the connection and its tunnel without waiting."""
        self.connection.close()
        if self.tunnel is not None:
            self.tunnel.close()


async def connect_device_ssh(
    device: dict[str, Any],
    *,
    port: int,
    kind: str,
    transport_id: str,
    connect_timeout: float | None,
    allow_legacy_ssh: bool,
    handshake_stall_seconds: float | None = None,
    handshake_retry_seconds: float = 0.0,
    handshake_deadline: float | None = None,
) -> DeviceSsh:
    """Open the hardened SSH connection to ``device`` on ``port`` (both hops).

    With ``handshake_stall_seconds``, a device hop whose SSH handshake (key
    exchange and login) has not finished that long after the TCP connection
    opened is given up with ``HandshakeStalled``, so the caller can try again
    within its budget. The limit applies only while the budget left when TCP
    connects still holds it plus ``handshake_retry_seconds`` for that retry,
    counted to ``handshake_deadline`` (event-loop time) when the caller's
    budget started earlier, before the egress check, host-key lookup and
    credential resolution here.

    Shared by the shell transport and the NETCONF channel: the flow egress gate
    for both hops (``kind`` names the dial in a denial), the organization's
    host-key trust per hop, the step SDK's SSH policy, the device's jump host,
    and one connect budget across both hops. ``transport_id`` labels the
    algorithms recorded for the step's evidence.

    Raises:
        ValueError: missing host or credentials, or a resolved credential
            shorter than ``CREDENTIAL_MIN_CHARS``.
        OSError / asyncssh.Error: connection failures.
        HandshakeStalled: the device hop's handshake stalled (see above).
    """
    from packages.core.templates import secret_observer_suppressed

    from .egress_gate import enforce_worker_dial_async
    from .host_key_trust import check_refusal, fetch_trust, learn_before_login
    from .secret_registry import require_credential_length
    from .ssh_algorithms import StepSshAlgorithmRecorder
    from .step_handlers.credentials import (
        _inventory_allows_legacy_ssh,
        _resolve_jump_host_refs,
        _resolve_shell_credentials,
    )
    from .template_resolver import resolve_template_ref

    host = device.get("mgmt_host")
    if not host:
        raise ValueError("Device has no mgmt_host configured")

    # Flow egress gate (container-sandbox.md#worker-step-policy-gate): both hops must be permitted, checked
    # before any credential resolution.
    gate_jump_refs = _resolve_jump_host_refs(device)
    # Legacy SSH per hop: the step setting, or that hop's own inventory flag.
    device_legacy = allow_legacy_ssh or _inventory_allows_legacy_ssh(device, "ssh")
    jump_legacy = allow_legacy_ssh or (
        gate_jump_refs is not None and gate_jump_refs.allow_legacy_ssh
    )
    await enforce_worker_dial_async(host, port, "tcp", kind=kind)
    if gate_jump_refs is not None:
        await enforce_worker_dial_async(
            gate_jump_refs.host, gate_jump_refs.port, "tcp", kind="jump-host connection"
        )

    # The host keys each hop must present, also before any credential
    # is resolved: a host the organization will not trust never gets a secret
    # resolved for it. Outside the connect budget, which is for the hosts.
    device_trust = await fetch_trust(host, port)
    jump_trust = (
        await fetch_trust(gate_jump_refs.host, gate_jump_refs.port)
        if gate_jump_refs is not None
        else None
    )
    # What each hop agrees on, for the step's evidence.
    algorithm_recorder = StepSshAlgorithmRecorder(
        transport_id=transport_id,
        device=device,
        jump_host=(
            (gate_jump_refs.host, gate_jump_refs.port) if gate_jump_refs is not None else None
        ),
    )

    username_ref, password_ref, enable_ref, private_key_ref = _resolve_shell_credentials(device)
    # A login name is not a secret even when stored as one: keep it out of
    # the redaction registry (the secrets are registered explicitly below).
    with secret_observer_suppressed():
        username = await resolve_template_ref(username_ref, source="worker.shell_transport")
    password = (
        await resolve_template_ref(password_ref, source="worker.shell_transport")
        if password_ref
        else None
    )
    private_key = (
        await resolve_template_ref(private_key_ref, source="worker.shell_transport")
        if private_key_ref
        else None
    )
    # Shell sessions have no enable mode, but the device's enable secret is
    # still a credential this step could echo — resolve it for redaction only.
    enable_secret = (
        await resolve_template_ref(enable_ref, source="worker.shell_transport")
        if enable_ref
        else None
    )
    if not username:
        raise ValueError("Shell access requires access_config.ssh.username_ref")
    # The same refusal as the bastion hop below: a ref that resolves to nothing
    # is a broken credential, not "no credential", and asyncssh given neither a
    # password nor client_keys would try the worker's own identities and agent.
    if not password and not private_key:
        raise ValueError(
            f"device {host} has neither a resolvable password nor a private key "
            "(access_config.ssh.password_ref / private_key_ref); refusing to "
            "connect with ambient credentials"
        )
    require_credential_length(
        f"device {host}",
        {
            "access_config.ssh.password_ref": password,
            "access_config.ssh.private_key_ref": private_key,
            "access_config.enable.password_ref": enable_secret,
        },
    )
    # Import the device key before any hop is dialled: a bad key fails here,
    # not after a bastion session was opened for nothing.
    device_key_options = _client_key_options(
        private_key, field="access_config.ssh.private_key_ref", host=host
    )

    timeout = connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT

    # Optional bastion hop (container-sandbox.md#bastion-access-to-lab-devices): SSH session #1 to the
    # jump host with bastion credentials only, then the device session runs
    # inside a forwarded channel — end-to-end encrypted, so the bastion never
    # sees device credentials and the device never sees bastion credentials.
    # One connect budget across both hops: the bastion connect must not let the
    # total exceed ``timeout`` (the device transport shares its budget the same
    # way), so the device hop gets only what the bastion left — and if the
    # bastion consumed all of it, the device is never dialled at all.
    connect_start = time.perf_counter()

    def _budget_left(spent_by: str) -> float:
        left = timeout - (time.perf_counter() - connect_start)
        if left <= 0:
            raise TimeoutError(f"connect timeout of {timeout:.1f}s was exhausted by {spent_by}")
        return left

    tunnel: asyncssh.SSHClientConnection | None = None
    jump_password: str | None = None
    jump_key: str | None = None
    jump_refs = gate_jump_refs
    if jump_refs is not None:
        with secret_observer_suppressed():
            jump_username = await resolve_template_ref(
                jump_refs.username_ref, source="worker.shell_transport"
            )
        jump_password = (
            await resolve_template_ref(jump_refs.password_ref, source="worker.shell_transport")
            if jump_refs.password_ref
            else None
        )
        jump_key = (
            await resolve_template_ref(jump_refs.private_key_ref, source="worker.shell_transport")
            if jump_refs.private_key_ref
            else None
        )
        # A ref that resolves to nothing is not "no bastion credential" — it is
        # a broken one. Without a username asyncssh silently falls back to the
        # worker's own local username, so a correctly-resolved password would
        # be presented for the wrong account; without any secret the hop would
        # try whatever the worker's environment offers. Both authenticate as
        # something nobody configured, so refuse before dialling.
        if not jump_username:
            raise ValueError(
                f"jump host {jump_refs.host} has no resolvable username "
                "(access_config.jump_host.username_ref); refusing to connect as "
                "the worker's local user"
            )
        if not jump_password and not jump_key:
            raise ValueError(
                f"jump host {jump_refs.host} has neither a resolvable password nor "
                "a private key (access_config.jump_host.password_ref / "
                "private_key_ref); refusing to connect with ambient credentials"
            )
        require_credential_length(
            f"jump host {jump_refs.host}",
            {
                "access_config.jump_host.password_ref": jump_password,
                "access_config.jump_host.private_key_ref": jump_key,
            },
        )
        key_options = _client_key_options(
            jump_key, field="access_config.jump_host.private_key_ref", host=jump_refs.host
        )
        assert jump_trust is not None
        jump_timeout = timeout
        if jump_trust.learns:
            # Trust on first use, settled before the bastion sees a credential.
            jump_trust = await learn_before_login(
                jump_trust, timeout=timeout, allow_legacy=jump_legacy
            )
            jump_timeout = _budget_left(f"the first contact with jump host {jump_refs.host}")
        try:
            tunnel = await asyncio.wait_for(
                asyncssh.connect(
                    jump_refs.host,
                    port=jump_refs.port,
                    username=jump_username,
                    password=jump_password or None,
                    **key_options,
                    **_ssh_policy(jump_trust, jump_legacy),
                ),
                timeout=jump_timeout,
            )
        except (asyncssh.HostKeyNotVerifiable, asyncssh.KeyExchangeFailed) as exc:
            if _policy_refusal(exc):
                raise
            refusal = await check_refusal(jump_trust, exc)
            if refusal is None:
                raise
            raise refusal from exc
        algorithm_recorder.record_connection(jump_refs.host, jump_refs.port, tunnel)

    device_timeout = timeout
    if tunnel is not None:
        # One budget across both hops, so honour it exactly. Flooring the
        # remainder at a second would let the pair overrun the caller's
        # connect_timeout; a bastion that consumed all of it has already
        # blown the deadline, and saying so names the slow hop.
        device_timeout = timeout - (time.perf_counter() - connect_start)
        if device_timeout <= 0:
            tunnel.close()
            raise TimeoutError(
                f"connect timeout of {timeout:.1f}s was exhausted by the jump host "
                f"{jump_refs.host if jump_refs else ''}; no budget left for the device hop"
            )
    if device_trust.learns:
        # Trust on first use, settled before the device sees a credential:
        # the login below accepts only the key recorded here.
        try:
            # The first-contact key fetch is a key exchange of its own, and
            # can stall the same way as the login below.
            device_trust = await learn_before_login(
                device_trust,
                tunnel=tunnel,
                timeout=device_timeout,
                allow_legacy=device_legacy,
                stall_seconds=handshake_stall_seconds,
                retry_seconds=handshake_retry_seconds,
                deadline=handshake_deadline,
            )
            device_timeout = _budget_left(f"the first contact with {host}")
        except BaseException:
            if tunnel is not None:
                tunnel.close()
            raise
    watch = HandshakeWatch(handshake_stall_seconds, handshake_retry_seconds, handshake_deadline)
    try:
        connection = await watch.run(
            asyncssh.connect(
                host,
                port=port,
                username=username,
                # A key-only login presents no password at all.
                password=password or None,
                **device_key_options,
                # The SSH policy, and the trusted keys (on first contact, the
                # one just recorded) unless the organization switched the
                # check off.
                **watch.wrap(_ssh_policy(device_trust, device_legacy)),
                # () is asyncssh's "no tunnel" sentinel.
                tunnel=tunnel if tunnel is not None else (),
            ),
            timeout=device_timeout,
            host=host,
        )
    except (asyncssh.HostKeyNotVerifiable, asyncssh.KeyExchangeFailed) as exc:
        if _policy_refusal(exc):
            if tunnel is not None:
                tunnel.close()
            raise
        try:
            refusal = await check_refusal(device_trust, exc, tunnel=tunnel)
        finally:
            if tunnel is not None:
                tunnel.close()
        if refusal is None:
            raise
        raise refusal from exc
    except BaseException:
        if tunnel is not None:
            tunnel.close()
        raise
    algorithm_recorder.record_connection(host, port, connection)
    return DeviceSsh(
        connection=connection,
        tunnel=tunnel,
        host=host,
        secrets=(
            password or "",
            enable_secret or "",
            jump_password or "",
            jump_key or "",
            private_key or "",
        ),
    )


async def open_shell_transport(
    device: dict[str, Any],
    *,
    connect_timeout: float | None = None,
    allow_legacy_ssh: bool = False,
) -> AsyncSSHShellTransport | WinRMShellTransport:
    """Connect a shell transport to ``device`` using its access configuration.

    A device with an ``access_config.winrm`` section gets the WinRM transport
    (:mod:`apps.worker.winrm_transport`); ``allow_legacy_ssh`` does not apply
    to it. Every other device gets SSH.

    Both hops apply the step SDK's SSH policy (weak algorithms and small keys
    refused). ``allow_legacy_ssh`` is the step's explicit opt-in for older hosts
    and covers both hops. Without it each hop follows its own inventory flag
    (``access_config.ssh.allow_legacy_ssh`` for the device,
    ``access_config.jump_host.allow_legacy_ssh`` for the jump host), so an old
    device does not weaken its bastion.

    Raises:
        ValueError: missing host or credentials.
        OSError / asyncssh.Error: connection failures.
    """
    winrm = winrm_settings(device)
    if winrm is not None:
        return await open_winrm_transport(device, winrm, connect_timeout=connect_timeout)
    if not device.get("mgmt_host"):
        raise ValueError("Device has no mgmt_host configured")
    ssh = await connect_device_ssh(
        device,
        port=device.get("mgmt_port", DEFAULT_DEVICE_MGMT_PORT),
        kind="shell connection",
        transport_id="shell",
        connect_timeout=connect_timeout,
        allow_legacy_ssh=allow_legacy_ssh,
    )
    connection, tunnel, host = ssh.connection, ssh.tunnel, ssh.host

    # Phase B live streaming: bind a host-built output sink when the step has
    # a progress emitter, so shell commands stream to the Logs tab while they
    # run. Redaction covers the resolved credentials this session carries,
    # which also join the step's secret registry for callback/artifact
    # redaction.
    from .output_sink import build_output_sink
    from .secret_registry import register_step_secrets

    register_step_secrets(*(value or None for value in ssh.secrets))
    sink = build_output_sink(
        device_id=device.get("id"),
        device_name=device.get("name") or host,
        redact_values=ssh.secrets,
    )
    return AsyncSSHShellTransport(connection, host=host, tunnel=tunnel, output_sink=sink)
