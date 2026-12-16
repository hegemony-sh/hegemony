# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Host implementation of the step-handler services ABI.

Handlers receive this object as ``ctx.services`` and call it for device
connections, secret/template resolution, and internal-API access — so they
never import the worker's transport, template resolver, or settings. Mirrors
:class:`apps.worker.notifications.services.WorkerNotificationServices` for the
notification SDK.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import httpx

if TYPE_CHECKING:
    from collections.abc import Mapping

    from hegemony_step_sdk import (
        DeviceCredentials,
        NapalmSession,
        NetconfChannel,
        ProbeResult,
        SecretWriteResult,
        ShellTransport,
        StateBackendAccess,
    )

    from ..handler_registry import ContainerRuntime, Transport
    from ..step_run_context import StepRunBinding
    from .file_links import FileDownload, SourceLinks

logger = logging.getLogger(__name__)

#: Default device-transport library when a device does not request a specific one.
_DEFAULT_TRANSPORT_ID = "netmiko"

#: The first-party transports and the wheels that ship them. They check SSH
#: host keys from step plugins 0.28.0 on, so one that does not is an older
#: wheel than this worker requires: it is refused, never dialled unchecked.
_HOST_KEY_CHECKING_TRANSPORTS = {
    "netmiko": "hegemony-transport-netmiko",
    "asyncssh": "hegemony-transport-asyncssh",
    "scrapli": "hegemony-transport-scrapli",
    "napalm": "hegemony-transport-napalm",
}

#: The device transport that serves NAPALM sessions (``open_napalm``).
_NAPALM_TRANSPORT_ID = "napalm"


def _select_transport_id(device: dict[str, Any], step_transport: str | None = None) -> str:
    """Pick which ``hegemony.device_transports`` transport to use for ``device``.

    The step's own ``transport`` wins, so one step can reach a device with
    another library than the device names; then the device's
    ``access_config.ssh.transport``; then the platform default (netmiko).
    """
    if isinstance(step_transport, str) and step_transport:
        return step_transport
    access_config = device.get("access_config")
    if isinstance(access_config, dict):
        ssh_config = access_config.get("ssh")
        if isinstance(ssh_config, dict):
            requested = ssh_config.get("transport")
            if isinstance(requested, str) and requested:
                return requested
    return _DEFAULT_TRANSPORT_ID


def _require_step_run(what: str) -> StepRunBinding:
    """The executing step's binding; a handler outside a step gets a clear error."""
    from ..step_run_context import current_step_run

    bound = current_step_run()
    if bound is None or not bound.run_id:
        raise RuntimeError(f"{what} is only available while a step runs")
    return bound


class WorkerHandlerServices:
    """Binds the ``HandlerServices`` contract to the worker's facilities."""

    def connect(
        self,
        device: dict[str, Any],
        *,
        platform: str | None = None,
        connect_timeout: float | None = None,
        command_timeout: float | None = None,
        step_run_id: str | None = None,
    ) -> Transport:
        """Open a device transport with host-resolved credentials.

        See :meth:`_connect`; the transport is the one the step requests,
        else the one the device requests, else netmiko.
        """
        return self._connect(
            device,
            platform=platform,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
            step_run_id=step_run_id,
        )

    def _connect(
        self,
        device: dict[str, Any],
        *,
        platform: str | None = None,
        connect_timeout: float | None = None,
        command_timeout: float | None = None,
        step_run_id: str | None = None,
        transport_id: str | None = None,
    ) -> Transport:
        """Open a device transport with host-resolved credentials.

        ``transport_id`` names the transport to use instead of the one the
        step or device requests (:meth:`open_napalm` needs the ``napalm``
        one); every check below applies to it all the same.

        The device — and any ``access_config.jump_host`` bastion — must pass
        the flow egress gate before any secret is touched. Credential refs are
        then resolved in the run's org context, registered for redaction from
        all step output, and handed as plain values to the transport class
        named by :func:`_select_transport_id` (the step's ``transport``, else
        the device's, else netmiko), with the worker's connection registry injected so
        in-flight device I/O stays cancellable. Transports that advertise
        ``supports_output_sink`` also receive a host-built live-output sink,
        and every transport gets a
        :class:`~apps.worker.host_key_trust.StepHostKeyVerifier`, so both hops
        are checked against the run organization's trusted SSH host keys. A
        transport that does not advertise ``supports_host_key_verifier`` is
        refused before any credential is resolved.
        Those that advertise ``supports_ssh_algorithm_recorder`` get a
        :class:`~apps.worker.ssh_algorithms.StepSshAlgorithmRecorder`, so the
        step's evidence names what each hop agreed on.

        ``step_run_id`` defaults to the step run ``execute_step`` bound, so a
        handler that passes none is cancellable all the same; for that step
        run the connection registers under the attempt's key. An explicit id
        naming any other step run is used as given.

        Raises:
            ValueError: the device has no ``mgmt_host``, or its jump host has
                no resolvable username or password/key (falling back on the
                worker's ambient credentials is refused), or a resolved
                password or enable secret is shorter than
                ``CREDENTIAL_MIN_CHARS``.
            RuntimeError: the transport cannot check SSH host keys, or no
                step is running, so there is no organization to check them
                against.
        """
        from hegemony_step_sdk import DeviceConnectionSpec, JumpHostSpec
        from packages.core import transports as transport_registry
        from packages.core.defaults import DEFAULT_DEVICE_MGMT_PORT, DEFAULT_DEVICE_PLATFORM
        from packages.core.templates import secret_observer_suppressed

        from ..egress_gate import enforce_worker_dial
        from ..secret_registry import require_credential_length
        from ..ssh_transport import connection_registry
        from ..step_run_context import current_step_run
        from ..template_resolver import get_run_org_context, resolve_template_ref_sync
        from .credentials import (
            _device_private_key_ref,
            _inventory_allows_legacy_ssh,
            _resolve_device_credentials,
            _resolve_jump_host_refs,
        )

        host = device.get("mgmt_host")
        if not host:
            raise ValueError("Device has no mgmt_host configured")
        port = device.get("mgmt_port", DEFAULT_DEVICE_MGMT_PORT)

        # Cancellation tracking: on cancel, execute_step closes what registered
        # under the bound attempt's key, so the step's own connections take
        # that key whether or not the handler named the step run.
        bound = current_step_run()
        if step_run_id is None and bound is not None:
            step_run_id = bound.step_run_id
        cancellation_key = (
            bound.cancellation_key
            if bound is not None and step_run_id == bound.step_run_id
            else step_run_id
        )

        # Optional bastion hop (container-sandbox.md#bastion-access-to-lab-devices): pure ref
        # extraction here; secret refs are resolved below, after the gate.
        jump_refs = _resolve_jump_host_refs(device)

        # Flow egress gate (container-sandbox.md#worker-step-policy-gate): both the device and the bastion the
        # worker would dial first must be permitted — checked before any
        # credential resolution so a refused connection touches no secrets.
        enforce_worker_dial(host, port, "tcp", kind="device connection")
        if jump_refs is not None:
            enforce_worker_dial(jump_refs.host, jump_refs.port, "tcp", kind="jump-host connection")

        # Which transport library runs is host-resolved (default netmiko), never
        # named in a handler id. A transport that cannot check SSH host keys
        # is refused here, before any credential is resolved: an older
        # first-party wheel, or a transport from another plugin.
        if transport_id is None:
            transport_id = _select_transport_id(
                device, bound.transport if bound is not None else None
            )
        transport_cls = transport_registry.get_transport_class(transport_id)
        if not getattr(transport_cls, "supports_host_key_verifier", False):
            if transport_id in _HOST_KEY_CHECKING_TRANSPORTS:
                raise RuntimeError(
                    f"the installed {transport_id} device transport does not check SSH host "
                    f"keys; upgrade {_HOST_KEY_CHECKING_TRANSPORTS[transport_id]} to 0.28.0 "
                    f"or later before {host}:{port} can be dialled"
                )
            raise RuntimeError(
                f"the {transport_id} device transport does not check SSH host keys, so "
                f"{host}:{port} is not dialled with it; a device transport must support "
                "host-key checking (supports_host_key_verifier)"
            )

        # Resolve credentials host-side so the transport wheel stays free of the
        # platform's secret pipeline; the transport receives resolved values.
        username_ref, password_ref, secret_ref = _resolve_device_credentials(device)
        if _device_private_key_ref(device):
            # The wheels take a password only (DeviceConnectionSpec has no key
            # slot); say so rather than let an operator believe key login is on.
            logger.warning(
                "device %s sets access_config.ssh.private_key_ref, which the network-CLI "
                "transports ignore: they authenticate with access_config.ssh.password_ref. "
                "Key login is honoured by shell steps (shell.execute) only.",
                host,
            )

        # Capture the run's org here — before any thread boundary that might
        # not copy contextvars — so credential resolution stays confined to it.
        org_id, org_slug, shared_org_slug = get_run_org_context()

        def _resolve(ref: str | None) -> str:
            if not ref:
                return ""
            return (
                resolve_template_ref_sync(
                    ref,
                    source="worker.ssh_transport",
                    step_id=step_run_id,
                    device_id=host,
                    org_id=org_id,
                    org_slug=org_slug,
                    shared_org_slug=shared_org_slug,
                )
                or ""
            )

        def _resolve_username(ref: str | None) -> str:
            # A login name is not a secret even when it is stored as one: keep
            # it out of the redaction registry, which would otherwise rewrite
            # it in every prompt and in the step's output.
            with secret_observer_suppressed():
                return _resolve(ref)

        # Bastion credentials resolved host-side like the ssh section, so the
        # transport wheels receive only values.
        jump_spec: JumpHostSpec | None = None
        if jump_refs is not None:
            jump_username = _resolve_username(jump_refs.username_ref)
            jump_password = _resolve(jump_refs.password_ref)
            jump_key = _resolve(jump_refs.private_key_ref)
            # A ref that resolves to nothing is not "no bastion credential" —
            # it is a broken one, and the transport wheels treat empty fields
            # as "unset" and fall back on whatever the worker's own
            # environment offers (its local username, its ssh-agent). That
            # authenticates as an account nobody configured for this device,
            # so refuse here rather than letting the hop proceed. Mirrors the
            # identical guard in shell_transport.open_shell_transport.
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
            jump_spec = JumpHostSpec(
                host=jump_refs.host,
                port=jump_refs.port,
                username=jump_username,
                password=jump_password,
                private_key=jump_key,
                allow_legacy_ssh=jump_refs.allow_legacy_ssh,
            )

        spec = DeviceConnectionSpec(
            host=host,
            port=port,
            username=_resolve_username(username_ref),
            password=_resolve(password_ref),
            enable_secret=_resolve(secret_ref),
            platform=platform if platform is not None else DEFAULT_DEVICE_PLATFORM,
            connect_timeout=connect_timeout if connect_timeout is not None else 10.0,
            command_timeout=command_timeout if command_timeout is not None else 30.0,
            jump_host=jump_spec,
            # The inventory's opt-in for this device only; the jump host's own
            # is on its spec, and the step setting reaches the transport later.
            allow_legacy_ssh=_inventory_allows_legacy_ssh(device, "ssh"),
        )

        # Refused before the registry and the output sink see them: below
        # the redaction floor a credential would stream in clear.
        require_credential_length(
            f"device {host}",
            {
                "access_config.ssh.password_ref": spec.password,
                "access_config.enable.password_ref": spec.enable_secret,
            },
        )

        # Every credential this connection carries joins the step's secret
        # registry, so the emit callback and artifact persistence redact it
        # from all step output — never usernames, which legitimately appear
        # in prompts and would mangle transcripts.
        from ..secret_registry import register_step_secrets

        register_step_secrets(
            spec.password,
            spec.enable_secret,
            jump_spec.password if jump_spec else None,
            jump_spec.private_key if jump_spec else None,
        )

        # The worker's connection_registry is injected as the cancellation
        # registry so in-flight device I/O stays cancellable.
        transport_kwargs: dict[str, Any] = {
            "cancellation_registry": connection_registry,
            "step_run_id": cancellation_key,
        }

        # SSH host keys: transports that advertise a verifier check
        # the jump host and the device against the run organization's trusted
        # keys before sending any credential (feature-detected, like the sink
        # below). The verifier keeps the step bound here, since netmiko calls
        # it on behalf of an executor thread.
        # A transport that cannot was refused above, before any credential.
        from ..host_key_trust import StepHostKeyVerifier

        transport_kwargs["host_key_verifier"] = StepHostKeyVerifier(bound)

        # Agreed SSH algorithms: transports that advertise a recorder
        # report what each hop agreed on, saved as the step's evidence.
        if getattr(transport_cls, "supports_ssh_algorithm_recorder", False):
            from ..ssh_algorithms import StepSshAlgorithmRecorder

            transport_kwargs["ssh_algorithm_recorder"] = StepSshAlgorithmRecorder(
                transport_id=transport_id,
                device=device,
                jump_host=(jump_spec.host, jump_spec.port) if jump_spec is not None else None,
            )

        # Phase B live streaming: transports that advertise sink support get a
        # host-built output sink (feature-detected, so older wheels keep
        # working). Redaction covers every resolved credential this
        # connection carries — never usernames, which legitimately appear in
        # prompts and would mangle the transcript.
        if getattr(transport_cls, "supports_output_sink", False):
            from ..output_sink import build_output_sink

            sink = build_output_sink(
                device_id=device.get("id"),
                device_name=device.get("name") or host,
                redact_values=(
                    spec.password,
                    spec.enable_secret,
                    jump_spec.password if jump_spec else "",
                    jump_spec.private_key if jump_spec else "",
                ),
            )
            if sink is not None:
                transport_kwargs["output_sink"] = sink

        return transport_cls(spec, **transport_kwargs)

    async def resolve_secret_ref(self, ref: str | None, *, source: str) -> str | None:
        """Resolve a single secret/template reference through the worker's resolver.

        ``None`` and non-template literals pass through unchanged; ``source``
        labels the resolution in the worker's logs. Handlers call this for
        the secret fields they keep raw, so a reference may use the step's
        own values (inputs, step outputs, run and loop variables) inside a
        ``secret()`` path, under the rules of
        :mod:`apps.worker.step_secret_refs`; such a reference that cannot
        be resolved raises ``ValueError`` naming why.
        """
        from ..template_resolver import resolve_step_secret_ref

        return await resolve_step_secret_ref(ref, source=source)

    async def resolve_device_credentials(self, device: dict[str, Any]) -> DeviceCredentials:
        """Resolve ``device.access_config`` into login material for a step-container tool.

        For handlers that hand credentials to a tool in a step container (an
        Ansible inventory) rather than dialling through :meth:`connect`. The
        reference rules match the shell transport: a username is required, and
        a password is required unless a private key is set. References resolve
        in the run's org, and every secret value joins the step's redaction
        registry before it is returned — usernames excepted, as for
        :meth:`connect`.

        No egress check happens here: the worker dials nothing. The tool's
        connections leave from the step container, which runs on the policy
        network the flow's egress policy prepared for it.

        Raises:
            ValueError: the device's references are missing or malformed, or a
                declared jump host has no resolvable username or password/key,
                or a resolved secret is shorter than ``CREDENTIAL_MIN_CHARS``.
        """
        from hegemony_step_sdk import DeviceCredentials, JumpHostSpec
        from packages.core.templates import secret_observer_suppressed

        from ..secret_registry import register_step_secrets, require_credential_length
        from ..template_resolver import resolve_template_ref
        from .credentials import _resolve_jump_host_refs, _resolve_shell_credentials

        username_ref, password_ref, enable_ref, private_key_ref = _resolve_shell_credentials(device)
        jump_refs = _resolve_jump_host_refs(device)
        source = "worker.device_credentials"

        async def _resolve(ref: str | None) -> str:
            if not ref:
                return ""
            return await resolve_template_ref(ref, source=source) or ""

        async def _resolve_username(ref: str | None) -> str:
            # Not a secret even when stored as one: see connect().
            with secret_observer_suppressed():
                return await _resolve(ref)

        jump_host: JumpHostSpec | None = None
        if jump_refs is not None:
            jump_username = await _resolve_username(jump_refs.username_ref)
            jump_password = await _resolve(jump_refs.password_ref)
            jump_key = await _resolve(jump_refs.private_key_ref)
            # Same refusal as connect(): an empty resolution is a broken
            # credential, not an absent one.
            if not jump_username:
                raise ValueError(
                    f"jump host {jump_refs.host} has no resolvable username "
                    "(access_config.jump_host.username_ref)"
                )
            if not jump_password and not jump_key:
                raise ValueError(
                    f"jump host {jump_refs.host} has neither a resolvable password nor a "
                    "private key (access_config.jump_host.password_ref / private_key_ref)"
                )
            require_credential_length(
                f"jump host {jump_refs.host}",
                {
                    "access_config.jump_host.password_ref": jump_password,
                    "access_config.jump_host.private_key_ref": jump_key,
                },
            )
            jump_host = JumpHostSpec(
                host=jump_refs.host,
                port=jump_refs.port,
                username=jump_username,
                password=jump_password,
                private_key=jump_key,
                allow_legacy_ssh=jump_refs.allow_legacy_ssh,
            )

        username = await _resolve_username(username_ref)
        if not username:
            raise ValueError(
                f"device {device.get('name') or device.get('mgmt_host')} has no resolvable "
                "username (access_config.ssh.username_ref)"
            )
        credentials = DeviceCredentials(
            username=username,
            password=await _resolve(password_ref),
            private_key=await _resolve(private_key_ref),
            enable_password=await _resolve(enable_ref),
            jump_host=jump_host,
        )
        if not credentials.password and not credentials.private_key:
            raise ValueError(
                f"device {device.get('name') or device.get('mgmt_host')} has neither a "
                "resolvable password nor a private key (access_config.ssh)"
            )
        require_credential_length(
            f"device {device.get('name') or device.get('mgmt_host')}",
            {
                "access_config.ssh.password_ref": credentials.password,
                "access_config.ssh.private_key_ref": credentials.private_key,
                "access_config.enable.password_ref": credentials.enable_password,
            },
        )
        register_step_secrets(
            credentials.password,
            credentials.private_key,
            credentials.enable_password,
            jump_host.password if jump_host else None,
            jump_host.private_key if jump_host else None,
        )
        return credentials

    def validate_secret_ref(
        self, ref: Any, *, field_name: str, required: bool = False
    ) -> str | None:
        """Validate a secret-reference field without resolving it.

        Plain literals pass; Jinja values must use the protected
        ``env()``/``file()``/``secret()`` helpers.

        Returns:
            The value unchanged, or None when optional and unset.

        Raises:
            ValueError: a required value is missing, or a template uses
                anything beyond the protected helpers.
        """
        from ..template_resolver import validate_template_ref

        return validate_template_ref(ref, field_name=field_name, required=required)

    async def render_template(self, template: str) -> str:
        """Render ``template`` with the worker's shared Jinja template resolver."""
        from ..template_resolver import get_template_resolver

        resolver = await get_template_resolver()
        return resolver.resolve_string(template)

    def contains_template(self, value: str) -> bool:
        """Whether ``value`` contains any Jinja ``{{ }}`` or ``{% %}`` block."""
        from packages.core.templates import contains_jinja

        return contains_jinja(value)

    # The SDK's secret-store services (for secret.write): forwarded to the
    # internal API, which checks the organization's policy and audits each call
    # (see .secret_store).

    async def read_secret(self, path: str) -> dict[str, str] | None:
        """Read the secret at ``path`` in the run organization's store (None when absent).

        Only for a running step whose handler declares ``writes_secrets``, at a
        path the organization lets steps use. The values join the step's
        redaction registry before they are returned.
        """
        from .secret_store import read_secret

        return await read_secret(path)

    async def write_secret(
        self, path: str, values: Mapping[str, str], *, merge: bool = False
    ) -> SecretWriteResult:
        """Store ``values`` at ``path`` in the run organization's store.

        The values join the step's redaction registry before they are sent.
        Same rules as :meth:`read_secret`, and the default backend must not be
        read-only.
        """
        from .secret_store import write_secret

        return await write_secret(path, values, merge=merge)

    async def delete_secret(self, path: str) -> bool:
        """Delete the secret at ``path`` and every version of it; False when there was none."""
        from .secret_store import delete_secret

        return await delete_secret(path)

    async def sync_inventory(
        self, provider: str, *, max_age_seconds: int | None = None
    ) -> Mapping[str, Any]:
        """Sync the run organization's inventory provider ``provider`` (its id or name).

        Only for a running step whose handler declares ``syncs_inventory``, and
        only for a provider an admin lets flows sync. With ``max_age_seconds``,
        no sync runs when the provider's last sync succeeded no longer ago than
        that (``status: fresh``); while another sync of the provider runs, none
        is started (``status: busy``).
        """
        from .inventory_sync import sync_inventory

        return await sync_inventory(provider, max_age_seconds=max_age_seconds)

    def open_file_download(
        self,
        file_id: str | None = None,
        *,
        repository: str | None = None,
        path: str | None = None,
        ttl_seconds: int = 600,
    ) -> AbstractAsyncContextManager[FileDownload]:
        """A short-lived download link to one file-repository file, for a target to fetch.

        The file is named by its id, or by its repository's name and its path
        there (``folder/file-name``), as a file reference names it. Only for a
        running step, and only for a file its run's organization
        may read (its own, or one the shared organization publishes). The API
        issues and audits the link; its token joins the step's redaction
        registry before the link is returned, and the link is revoked when the
        context exits.
        """
        from .file_links import open_file_download

        return open_file_download(
            file_id, repository=repository, path=path, ttl_seconds=ttl_seconds
        )

    async def trusted_ca_certificates(self) -> str:
        """The run organization's trusted CAs as PEM text (``""`` for none).

        The API picks the organization from the step's run: the organization
        that runs it, never the shared organization a flow came from, and
        never two organizations' lists combined. Raises ``RuntimeError`` when
        the list cannot be fetched.
        """
        from .trusted_cas import trusted_ca_certificates

        return await trusted_ca_certificates()

    def open_source_links(
        self, files: list[dict[str, Any]], *, ttl_seconds: int = 3600
    ) -> AbstractAsyncContextManager[SourceLinks]:
        """Download links a step's container fetches a file-repository source's files by.

        ``files`` are one source's pinned files as :meth:`fetch_run_sources`
        lists them. The links point at the API as step containers reach it,
        and the worker opens that endpoint in the egress policy of a step
        that takes a source by link. A file that changed since the run
        started fails the call. The links are revoked when the context exits.
        """
        from .file_links import open_source_links

        return open_source_links(files, ttl_seconds=ttl_seconds)

    def open_state_backend(
        self, name: str, *, ttl_seconds: int, hold_until_apply: bool = False
    ) -> AbstractAsyncContextManager[StateBackendAccess]:
        """Short-lived access to the run org's managed state ``name`` for this step.

        ``hold_until_apply``: the step's lock also holds the state for the run
        until the run applies or ends.
        """
        from .state_backend import open_state_backend

        return open_state_backend(name, ttl_seconds=ttl_seconds, hold_until_apply=hold_until_apply)

    async def release_state_hold(self, name: str, *, taken_by: str | None = None) -> bool:
        """End this run's hold on the managed state ``name`` early (nothing to apply).

        True when the run held the state and no longer does. With ``taken_by``,
        only a hold that step of the run took ends. Best effort: a failure is
        logged and answers False; the run's end releases the hold.
        """
        from .state_backend import release_state_hold

        return await release_state_hold(name, taken_by=taken_by)

    def open_api_client(self, *, timeout: float = 30.0) -> httpx.AsyncClient:
        """Build an :class:`httpx.AsyncClient` scoped to the internal API.

        The base URL comes from settings and the internal-auth headers are
        pre-attached; the caller owns the client's lifecycle (``async with``).
        """
        from packages.core.settings import get_settings

        from ..api_utils import internal_auth

        return httpx.AsyncClient(
            base_url=get_settings().api_base_url.rstrip("/"),
            timeout=timeout,
            auth=internal_auth(),
        )

    async def dispatch_notification(
        self,
        *,
        destination_type: str,
        destination_config: dict[str, Any],
        title: str,
        body: str,
    ) -> None:
        """Deliver a notification to one destination via the worker's dispatcher.

        Raises:
            ValueError: ``destination_type`` is not a known provider.
        """
        from ..notifications import dispatch_to_destination

        await dispatch_to_destination(
            destination_type=destination_type,
            destination_config=destination_config,
            title=title,
            body=body,
        )

    async def format_run_notification(
        self,
        event: str,
        *,
        run_context: dict[str, Any],
        overrides: dict[str, str] | None = None,
        steps: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Render a run notification ``(title, body)`` for ``event``.

        ``overrides`` take precedence over the shared default templates. When
        the template resolver cannot be built the message still renders — just
        without ``secret()``/``env()`` helper support. An override that fails
        to render is replaced by the default for that part alone, and the
        step's log says which one failed and why, so the notification still
        goes out but the failure is not silent. A ``run_context`` without
        ``flow_version`` gets the version of the executing step's run.
        """
        from packages.core.notification_templates import notification_default_templates

        from ..notifications import format_notification_message
        from ..output_sink import get_step_emit_progress
        from ..step_run_context import current_step_run
        from ..template_resolver import get_template_resolver

        # A handler knows the run's name but not its flow version; take it from
        # the step run, as the run's own notifications show it.
        step_run = current_step_run()
        if (
            "flow_version" not in run_context
            and step_run is not None
            and step_run.flow_version is not None
        ):
            run_context = {**run_context, "flow_version": step_run.flow_version}

        try:
            resolver = await get_template_resolver()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Notification template resolver unavailable", extra={"error": str(exc)})
            resolver = None

        template_errors: dict[str, str] = {}
        title, body = format_notification_message(
            event,
            run_context=run_context,
            resolver=resolver,
            notification_templates=overrides or None,
            default_notification_templates=notification_default_templates(),
            steps=steps or None,
            template_errors=template_errors,
        )
        # Reported through the step's progress events (redacted like all step
        # output), the channel execute_step reports its own warnings on.
        emit = get_step_emit_progress()
        if emit is not None:
            for part, error in template_errors.items():
                await emit(
                    f"The notification {part} template failed to render, so the default "
                    f"{part} was used instead: {error}",
                    None,
                    {"notification_template_error": part},
                )
        return title, body

    async def create_child_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a child flow run via the internal API; returns the creation response."""
        from ..api_utils import create_child_flow_run

        return await create_child_flow_run(payload)

    async def fetch_run(self, run_id: str) -> dict[str, Any]:
        """Fetch a compact run-status payload from the internal API."""
        from ..api_utils import fetch_internal_run

        return await fetch_internal_run(run_id)

    async def fetch_run_outputs(self, run_id: str) -> dict[str, Any]:
        """Fetch the evaluated flow outputs for a terminal run from the internal API."""
        from ..api_utils import fetch_run_outputs

        return await fetch_run_outputs(run_id)

    async def cancel_run(self, run_id: str) -> bool:
        """Request cancellation of a child run via the internal API.

        Best-effort: returns whether the API accepted the request, ``False``
        instead of raising on failure.
        """
        from ..api_utils import cancel_internal_run

        return await cancel_internal_run(run_id)

    async def open_shell(
        self,
        device: dict[str, Any],
        *,
        connect_timeout: float | None = None,
        allow_legacy_ssh: bool = False,
    ) -> ShellTransport:
        """Open an SSH shell channel to ``device`` from its access configuration.

        Delegates to :func:`apps.worker.shell_transport.open_shell_transport`,
        which applies the flow egress gate and the step SDK's SSH policy (unless
        the step sets ``allow_legacy_ssh``) and resolves credentials host-side.
        The caller owns the transport lifecycle.
        """
        from ..shell_transport import open_shell_transport

        return await open_shell_transport(
            device, connect_timeout=connect_timeout, allow_legacy_ssh=allow_legacy_ssh
        )

    async def open_netconf(
        self,
        device: dict[str, Any],
        *,
        port: int = 830,
        connect_timeout: float | None = None,
        allow_legacy_ssh: bool = False,
    ) -> NetconfChannel:
        """Open a NETCONF session's byte stream to ``device`` on ``port``.

        Delegates to :func:`apps.worker.netconf_transport.open_netconf_channel`,
        which connects as :meth:`open_shell` does (flow egress gate, host-key
        trust for ``host:port``, the SSH policy, the jump host, host-side
        credentials) and starts the ``netconf`` subsystem. The caller owns the
        channel.
        """
        from ..netconf_transport import open_netconf_channel

        return await open_netconf_channel(
            device, port=port, connect_timeout=connect_timeout, allow_legacy_ssh=allow_legacy_ssh
        )

    async def open_napalm(
        self,
        device: dict[str, Any],
        *,
        connect_timeout: float | None = None,
        command_timeout: float | None = None,
        allow_legacy_ssh: bool = False,
    ) -> NapalmSession:
        """Open a NAPALM driver session to ``device``.

        Built on :meth:`_connect` with the ``napalm`` transport, whatever
        transport the device requests for CLI steps: the flow egress gate,
        host-side credentials registered for redaction, the organization's
        trusted host keys on both hops, the SSH algorithm record and
        cancellation all apply. The transport hands NAPALM's SSH driver its
        own hardened login, picks the driver from the device's platform and
        refuses a platform it has no secured driver for. The caller owns the
        session.

        Raises:
            NotImplementedError: the NAPALM transport is not installed on
                this worker, or the device's platform has no NAPALM driver
                it supports.
        """
        from packages.core import transports as transport_registry
        from packages.core.defaults import DEFAULT_DEVICE_PLATFORM

        if not transport_registry.has_transport(_NAPALM_TRANSPORT_ID):
            raise NotImplementedError(
                "NAPALM sessions need hegemony-transport-napalm, which is not installed "
                "on this worker"
            )
        transport_cls = transport_registry.get_transport_class(_NAPALM_TRANSPORT_ID)
        if not getattr(transport_cls, "supports_napalm_sessions", False):
            raise NotImplementedError(
                "the installed napalm device transport cannot open NAPALM sessions"
            )
        # The napalm transport's own surface (configure_ssh_security,
        # open_napalm) is wider than the SDK's Transport protocol. _connect
        # blocks (the egress gate resolves the host name, secrets resolve
        # synchronously), so it runs off the event loop; to_thread copies the
        # context, so the bound step run and organization still apply.
        transport = cast(
            Any,
            await asyncio.to_thread(
                self._connect,
                device,
                platform=str(device.get("platform") or DEFAULT_DEVICE_PLATFORM),
                connect_timeout=connect_timeout,
                command_timeout=command_timeout,
                transport_id=_NAPALM_TRANSPORT_ID,
            ),
        )
        if allow_legacy_ssh:
            transport.configure_ssh_security(allow_legacy=True)
        return await transport.open_napalm()

    async def run_probe(
        self,
        check_type: str,
        address: str,
        options: dict[str, Any],
    ) -> ProbeResult:
        """Run a registered ``hegemony.probes`` probe against ``address``.

        The flow egress gate evaluates the probe's target first — whichever
        path (direct or SOCKS) would carry it — so a restricted flow refuses
        before anything is dialled.

        Raises:
            KeyError: no probe is registered for ``check_type``.
        """
        from packages.core import probes as probe_registry

        from ..egress_gate import enforce_probe_target

        # Flow egress gate (container-sandbox.md#worker-step-policy-gate): the probe's target must be
        # permitted — whichever path (direct or SOCKS) would carry it.
        await enforce_probe_target(check_type, address, options, kind="probe")
        return await probe_registry.run_probe(check_type, address, options)

    async def enforce_egress(
        self,
        host: str,
        port: int | None = None,
        *,
        proto: str | None = None,
        kind: str = "connection",
    ) -> None:
        """Refuse ``host``[:``port``] when the flow's egress policy forbids it.

        ``run_probe`` and ``open_shell`` gate what they dial, but a handler
        that opens its own socket (``probe.http``'s httpx client,
        ``probe.wait_reachable``'s raw TCP check) sits outside those seams —
        the policy never saw those targets, so a restricted flow did not
        actually restrict them. This is the seam such a handler calls before
        dialling; raising here is what makes the refusal fail-closed rather
        than a check that merely reports "unreachable".

        The check can resolve names, so it runs off the event loop: resolving
        on it would stall the step's other work, its heartbeats included.
        """
        from ..egress_gate import enforce_worker_dial_async

        await enforce_worker_dial_async(host, port, proto, kind=kind)

    def is_check_registered(self, check_id: str) -> bool:
        """Whether ``check_id`` names a probe registered in the worker's check registry.

        An id that is not a valid ``MonitorCheckId`` value returns ``False``
        instead of raising.
        """
        from packages.core.enums import MonitorCheckId

        from ..checks import check_is_registered

        try:
            return check_is_registered(MonitorCheckId(check_id))
        except ValueError:
            return False

    async def start_monitor(
        self,
        config: dict[str, Any],
        resolved_targets: list[dict[str, Any]],
        *,
        run_id: str,
        step_id: str | None,
        step_run_id: str | None,
        phase: str | None,
    ) -> str:
        """Start a background monitor over ``resolved_targets`` and return its id.

        Each target's egress verdict is computed here, at start, while the
        step's policy contextvar is still bound; targets are fixed for the
        monitor's lifetime, so the verdict covers every later tick. A denied
        target is not dropped — it is carried with its ``policy_denial`` and
        reports a failed sample each tick, so the target set a join gate may
        be waiting on is never thinned.

        The monitor is keyed by the step run that starts it (the bound one when
        ``step_run_id`` is not given), so each pass of a monitor step in a loop
        gets its own monitor under the same ``monitor_id``.
        """
        from ..egress_gate import probe_target_denial
        from ..monitor_handlers import get_monitor_manager, resolved_target_from_dict
        from ..step_run_context import current_step_run

        if step_run_id is None:
            bound = current_step_run()
            step_run_id = bound.step_run_id if bound is not None else None

        # Flow egress gate (container-sandbox.md#worker-step-policy-gate): each target is evaluated here, at
        # start, while the step's policy contextvar is bound (the monitor
        # loop's task carries only a frozen copy of it); targets are fixed for
        # the monitor's lifetime, so the verdict covers every later tick. Kernel
        # parity: a denied target does not refuse the monitor — it is carried
        # as blocked and reports a failed sample every tick (a container
        # pinging a denied address keeps running; only those pings fail), so
        # the target set a join gate may be waiting on is never thinned.
        check_id = str(config.get("check_id", ""))
        check_options = config.get("options", {}) or config.get(check_id, {}) or {}
        targets = []
        for target in resolved_targets:
            resolved = resolved_target_from_dict(target)
            resolved.policy_denial = await probe_target_denial(
                check_id, target["address"], check_options, kind="monitor target"
            )
            targets.append(resolved)

        manager = get_monitor_manager()
        return await manager.start_monitor(
            run_id=run_id,
            step_id=step_id,
            step_run_id=step_run_id,
            config=config,
            resolved_targets=targets,
            phase=phase,
        )

    async def stop_monitor(self, monitor_id: str, *, reason: str = "step_requested") -> bool:
        """Stop the current run's monitors named ``monitor_id``; returns whether any stopped.

        Scoped to the run of the step calling it — another run's monitor with
        the same id is left alone — and reaches monitors another worker runs
        through their rows. Outside a step there is no run to scope it to, so
        nothing is stopped; nor when no monitor ran here and the rows could
        not be updated (the API is unreachable), which is logged.
        """
        from ..monitor_handlers import get_monitor_manager
        from ..step_run_context import current_step_run

        bound = current_step_run()
        if bound is None:
            logger.warning(
                "stop_monitor(%s) called outside a step: no run to scope it to", monitor_id
            )
            return False
        try:
            return await get_monitor_manager().stop_everywhere(
                bound.run_id, reason=reason, monitor_id=monitor_id
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "stop_monitor(%s): no monitor of run %s ran here, and its rows could not be "
                "marked stopped: %s",
                monitor_id,
                bound.run_id,
                exc,
            )
            return False

    def container_runtime(self) -> ContainerRuntime:
        """Describe the container runtime for the step currently executing.

        Static settings (docker binary, shared workspaces, artifact size
        limit) are combined with per-step egress state: the policy Docker
        network prepared for this step and the MAC address its container must
        take for its egress counters to be its own.

        Raises when no sandbox daemon is configured. The container plugin
        refuses an empty ``docker_host`` too (hegemony-step-plugins 0.5.0 and
        later), but the check stays on this side of the contract as well, so
        the refusal names ``HEGEMONY_CONTAINER_DOCKER_HOST`` and does not
        depend on the plugin. Worker startup already refuses to run this way;
        this is the per-step guard for any path that bypasses it.

        Also raises until this process has attested the configured daemon as
        the sandbox (:data:`~apps.worker.egress_enforcement.SANDBOX_ATTESTATION`).
        After a degraded start — the sandbox did not answer at startup — the
        worker attests it in the background once it answers; a container step
        dispatched before then fails here instead of running on whatever
        answers at the endpoint, and the refusal carries the background
        attestation's last failure so the step says why.
        """
        from packages.core.settings import get_settings

        from ..egress_enforcement import (
            SANDBOX_ATTESTATION,
            current_step_container_mac,
            current_step_docker_network,
        )
        from ..handler_registry import ContainerRuntime

        settings = get_settings()
        docker_host = (settings.container_docker_host or "").strip()
        if not docker_host:
            raise RuntimeError(
                "HEGEMONY_CONTAINER_DOCKER_HOST is empty: container steps run only on "
                "the Docker-in-Docker sandbox (docker-compose.dind.yml sets it to "
                "tcp://dind:2375), never on the host Docker daemon"
            )
        if not SANDBOX_ATTESTATION.covers(docker_host):
            last_error = SANDBOX_ATTESTATION.last_error
            raise RuntimeError(
                f"the Docker-in-Docker sandbox at {docker_host} is not attested yet, so "
                "this container step is refused: the worker attests the sandbox (its "
                "marker volume must carry HEGEMONY_SANDBOX_TOKEN) as soon as the daemon "
                "answers, and runs no container step on a daemon it has not attested"
                + (f". Last attempt: {last_error}" if last_error else "")
            )
        import dataclasses

        from ..template_resolver import get_run_org_context
        from .docker_config import (
            current_step_access_failed,
            current_step_build_network,
            current_step_builds_images,
            current_step_docker_config_dir,
            current_step_image_build,
            current_step_image_cache,
            image_build_settings,
        )

        extra: dict[str, Any] = {}
        # The step's Docker configuration (the organization's registry logins)
        # is a newer SDK field: a plugin release without it still gets a
        # runtime it can construct, and its pulls stay anonymous as before.
        runtime_fields = {f.name for f in dataclasses.fields(ContainerRuntime)}
        if "docker_config_dir" in runtime_fields:
            extra["docker_config_dir"] = current_step_docker_config_dir()
        # An image cache (newer still, the platform registry's): passed only
        # when the step's access granted one and the installed SDK knows the
        # field, so a plugin release without it pulls from the images' own
        # registries as before.
        grant = current_step_image_cache()
        if grant is not None and "image_cache" in runtime_fields:
            import hegemony_step_sdk

            # Looked up by name: an SDK whose runtime has the field exports the
            # class too, and a plain import would not type-check against the
            # older SDK the pins may still name.
            image_cache_cls = getattr(hegemony_step_sdk, "ImageCache", None)
            if image_cache_cls is not None:
                extra["image_cache"] = image_cache_cls(
                    registry=grant.registry,
                    api_url=grant.api_url,
                    namespace=grant.namespace,
                    read_namespaces=tuple(grant.read_namespaces),
                )
        # How a building step names its image and where it may push it (newer
        # again): the build target the step's access granted (the platform
        # registry's); with none granted, the organization's namespace with
        # push off; with some access missing, none at all. The network is the
        # one the step dispatch decided from the egress policy, which also
        # decides whether the step may push elsewhere. (A build target is
        # granted only to a step that asked as a building step.)
        granted_build = current_step_image_build()
        builds = current_step_builds_images() or granted_build is not None
        if builds and "image_build" in runtime_fields:
            import hegemony_step_sdk

            image_build_cls = getattr(hegemony_step_sdk, "ImageBuild", None)
            build = image_build_settings(
                builds=True,
                granted=granted_build,
                access_failed=current_step_access_failed(),
                network=current_step_build_network(),
                registry_host=settings.registry_host,
                org_slug=get_run_org_context()[1],
            )
            if image_build_cls is not None and build is not None:
                known = {f.name for f in dataclasses.fields(image_build_cls)}
                # An SDK older than ``push`` can only push to the platform
                # registry: without one it gets no build target, and its build
                # step fails saying so. Fields it does not know are left out
                # (``external_push`` then stays off for it).
                if build["push"] or "push" in known:
                    extra["image_build"] = image_build_cls(
                        **{key: value for key, value in build.items() if key in known}
                    )
        return ContainerRuntime(
            docker_bin=settings.docker_bin,
            shared_workspaces_enabled=settings.shared_workspaces_enabled,
            shared_workspace_root=settings.shared_workspace_root,
            shared_workspace_volume=settings.shared_workspace_volume,
            docker_host=docker_host,
            artifact_max_file_size_bytes=settings.run_artifact_max_file_size_bytes,
            # Policy network prepared by the step dispatch's egress enforcement
            # for the step currently executing ("" = none, "none" = deny-all).
            docker_network=current_step_docker_network(),
            # ...and the hardware address the container must take for its
            # egress counters to be its own. Empty = let Docker choose one, and
            # report against the policy network as a whole.
            docker_mac=current_step_container_mac(),
            **extra,
        )

    async def fetch_run_attachments(self, run_id: str) -> list[dict]:
        """Fetch a run's resolved attachments (``filename``/``content`` dicts)."""
        from ..api_utils import fetch_run_attachments

        return await fetch_run_attachments(run_id)

    async def fetch_run_sources(self, run_id: str) -> list[dict]:
        """The sources a run pinned when it started (see ``api_utils.fetch_run_sources``)."""
        from ..api_utils import fetch_run_sources

        return await fetch_run_sources(run_id)

    async def download_run_source(self, run_id: str, source_id: str, dest: Path) -> str:
        """Download a pinned run source's tar archive to ``dest``; return its SHA-256."""
        from ..api_utils import download_run_source

        return await download_run_source(run_id, source_id, dest)

    async def fetch_run_step_outputs(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Fetch a run's completed step-output summaries, keyed by step id."""
        from ..api_utils import fetch_run_step_outputs

        return await fetch_run_step_outputs(run_id)

    async def fetch_notification_destination(self, destination_id: str) -> dict[str, Any] | None:
        """A notification destination of the executing step's run organization, or None.

        Also a destination of the shared organization. The run comes from the
        step's own binding, never from the handler.
        """
        from ..api_utils import fetch_run_notification_destination

        bound = _require_step_run("a notification destination")
        try:
            # Only a UUID reaches the URL: a path such as "../../x" would
            # otherwise leave the run's own route.
            destination = str(UUID(str(destination_id)))
        except ValueError:
            return None
        return await fetch_run_notification_destination(bound.run_id, destination)

    async def report_external_approval_check(
        self, approval_id: str, report: dict[str, Any]
    ) -> str | None:
        """Report one check of an external approval (``flow.approval_watch``).

        Returns the approval's status after the report, or None when it does
        not exist or the id is not a UUID. Raises when the API refuses it,
        also when this step run is not the approval's own.
        The step's secrets are redacted from the report first: the API keeps
        its error and comment on the approval and in the run log.
        """
        from ..api_utils import report_external_approval_check
        from ..secret_registry import current_step_secrets, redact_json

        try:
            approval_id = str(UUID(str(approval_id)))
        except ValueError:
            return None
        bound = _require_step_run("an approval check")
        secrets = current_step_secrets() or set()
        payload = redact_json(report, secrets) if secrets else dict(report)
        # The step run comes from the step's own binding, never from the
        # report: the API accepts a report only from the approval's step run.
        payload["step_run_id"] = bound.step_run_id
        return await report_external_approval_check(approval_id, payload)

    async def emit_run_event(
        self,
        message: str,
        *,
        kind: str = "log",
        attrs: dict[str, Any] | None = None,
        phase: str = "",
    ) -> None:
        """Record an event on the executing step's own run, attributed to the step.

        The step's secrets are redacted from the message and the attributes
        first, as for the step's progress events.
        """
        from ..api_utils import post_run_event
        from ..secret_registry import current_step_secrets, redact_json, redact_text

        bound = _require_step_run("a run event")
        secrets = current_step_secrets() or set()
        await post_run_event(
            bound.run_id,
            {
                "step_run_id": bound.step_run_id,
                "step_id": bound.step_id,
                "phase": phase,
                "kind": kind,
                "message": redact_text(message, secrets) if secrets else message,
                "attrs": redact_json(attrs or {}, secrets) if secrets else (attrs or {}),
            },
        )

    async def fetch_run_artifacts(self, run_id: str) -> list[dict]:
        """Fetch the evidence artifacts recorded for a run from the internal API."""
        from ..api_utils import fetch_run_artifacts

        return await fetch_run_artifacts(run_id)

    async def upload_binary_artifact(
        self,
        run_id: str,
        name: str,
        file_path: str,
        *,
        step_run_id: str | None = None,
        step_id: str | None = None,
        phase: str | None = None,
        content_type: str | None = None,
        kind: str = "downloadable_file",
        target_role: str | None = None,
        device_id: str | None = None,
    ) -> bool:
        """Stream the file at ``file_path`` into run-artifact storage.

        Best-effort: returns whether the upload succeeded, ``False`` instead
        of raising, so callers can treat artifact upload as non-fatal.
        """
        from ..api_utils import upload_binary_artifact

        return await upload_binary_artifact(
            run_id=run_id,
            name=name,
            file_path=file_path,
            step_run_id=step_run_id,
            step_id=step_id,
            phase=phase,
            content_type=content_type,
            kind=kind,
            target_role=target_role,
            device_id=device_id,
        )
