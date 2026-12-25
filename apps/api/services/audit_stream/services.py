# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the platform lends an audit sink: secrets, TLS and the destination check.

A sink plugin never imports the platform. It gets an ``AuditSinkContext``
whose ``services`` is a :class:`PlatformSinkServices`:

- ``resolve_secret_ref`` resolves a credential reference. Sinks are
  platform-wide and only a platform admin configures them, so a reference may
  be ``{{ secret('…') }}`` outside any organization's namespace, or
  ``{{ env('…') }}`` / ``{{ file('…') }}`` as for other platform settings.
- ``ssl_context`` trusts the public CAs shipped with httpx, or instead of them
  the CA bundle the operator gave the API (``SSL_CERT_FILE``, else
  ``SSL_CERT_DIR``), with certificate and host name checks on and TLS 1.2 at
  least; a client certificate and key, given as references, enable mutual TLS.
- ``resolve_destination`` looks a host name up without blocking the event
  loop and returns its addresses, refusing loopback, link-local, unspecified
  and multicast ones, cloud metadata endpoints among them, unless
  ``HEGEMONY_AUDIT_STREAM_ALLOW_LOCAL_DESTINATIONS`` is on. The sink connects
  to those addresses, so a DNS answer that changes after the check cannot
  point it elsewhere. Private ranges are allowed: a SIEM usually sits on the
  internal network.
- ``check_destination`` is the same check for sinks built on SDK 0.1. It
  resolves with a blocking call and the sink then resolves again, so new
  sinks use ``resolve_destination``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import ssl
import tempfile
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core import get_settings
from packages.core.templates.resolver import TemplateResolver

#: A credential field holds exactly one of these, and nothing around it.
_REFERENCE = re.compile(r"""^\{\{\s*(?:secret|env|file)\(\s*(?:'[^'{}]+'|"[^"{}]+")\s*\)\s*\}\}$""")

REFERENCE_HINT = "{{ secret('scheme://path/key') }}, {{ env('NAME') }} or {{ file('NAME') }}"


def is_sink_secret_ref(value: object) -> bool:
    """Whether ``value`` is one secret reference a sink config may hold."""
    return isinstance(value, str) and _REFERENCE.match(value.strip()) is not None


def is_local_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Loopback, link-local (cloud metadata included), unspecified or multicast."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        # AWS's IPv6 metadata endpoint sits in unique-local space.
        or address == ipaddress.ip_address("fd00:ec2::254")
    )


class PlatformSinkServices:
    """The ``AuditSinkServices`` the dispatcher hands every sink call."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def resolve_secret_ref(self, ref: str | None, *, source: str) -> str | None:
        """Resolve one reference; ``None`` in, ``None`` out. ``source`` is for errors only."""
        if ref is None or ref == "":
            return None
        if not is_sink_secret_ref(ref):
            raise ValueError(f"{source}: a credential must be a reference ({REFERENCE_HINT})")
        from ..secret_clients import get_backend_clients

        async with self._session_factory() as db:
            backends = await get_backend_clients(db, [ref])
        resolver = TemplateResolver(
            backends=backends,
            secrets_dir=get_settings().secrets_dir,
            secret_org_scope=None,
            secret_shared_org_scope=None,
            enforce_org_scope=True,
            allow_unscoped_secret_paths=True,
            allow_env_and_file=True,
        )
        # Backends answer over blocking clients; keep the event loop free meanwhile.
        return await asyncio.to_thread(resolver.resolve_string, ref.strip())

    def validate_secret_ref(
        self, ref: Any, *, field_name: str, required: bool = False
    ) -> str | None:
        """Return ``ref`` stripped when it is a reference; raise ``ValueError`` otherwise."""
        if ref is None or ref == "":
            if required:
                raise ValueError(f"'{field_name}' is required")
            return None
        if not is_sink_secret_ref(ref):
            raise ValueError(f"'{field_name}' must be a secret reference ({REFERENCE_HINT})")
        return str(ref).strip()

    async def ssl_context(
        self,
        *,
        client_cert_ref: str | None = None,
        client_key_ref: str | None = None,
    ) -> ssl.SSLContext:
        """A verifying client context, with a client certificate when both refs are given."""
        context = httpx.create_ssl_context(trust_env=True)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        if bool(client_cert_ref) != bool(client_key_ref):
            raise ValueError("A client certificate and its key are given together")
        if client_cert_ref and client_key_ref:
            cert = await self.resolve_secret_ref(client_cert_ref, source="audit_sink.tls")
            key = await self.resolve_secret_ref(client_key_ref, source="audit_sink.tls")
            _load_client_certificate(context, cert or "", key or "")
        return context

    async def resolve_destination(self, host: str, port: int) -> list[str]:
        """The addresses of ``host`` a sink may connect to.

        Raises ``PermissionError`` when an address is not allowed, and
        ``OSError`` when the name does not resolve.

        The lookup runs on the event loop's resolver, so a slow DNS server
        holds up only this sink. Every address must pass: a name that answers
        one public and one local address is refused.
        """
        _check_port(port)
        literal = _literal_address(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
            except socket.gaierror as exc:
                # A DNS failure may pass: OSError, which a sink retries.
                raise OSError(f"Cannot resolve {host}: {exc.strerror}") from exc
            addresses = _addresses(infos)
        _vet(host, addresses)
        return list(dict.fromkeys(str(address) for address in addresses))

    def check_destination(self, host: str, port: int) -> None:
        """Raise ``PermissionError`` when connecting to ``host:port`` is not allowed.

        Kept for sinks built on SDK 0.1; it resolves with a blocking call.
        """
        _check_port(port)
        literal = _literal_address(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                raise PermissionError(f"Cannot resolve {host}: {exc.strerror}") from exc
            addresses = _addresses(infos)
        _vet(host, addresses)


_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _check_port(port: int) -> None:
    if not 0 < port < 65536:
        raise PermissionError(f"Port {port} is not a valid destination port")


def _literal_address(host: str) -> _Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _addresses(infos: list[Any]) -> list[_Address]:
    return [ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos]


def _vet(host: str, addresses: list[_Address]) -> None:
    if not addresses:
        raise PermissionError(f"{host} has no address")
    if get_settings().audit_stream_allow_local_destinations:
        return
    for address in addresses:
        if is_local_address(address):
            raise PermissionError(
                f"{host} resolves to {address}, a local or metadata address; set "
                "HEGEMONY_AUDIT_STREAM_ALLOW_LOCAL_DESTINATIONS to allow it"
            )


def _load_client_certificate(context: ssl.SSLContext, cert_pem: str, key_pem: str) -> None:
    """Load a PEM certificate and key; ``load_cert_chain`` reads only files."""
    directory = tempfile.mkdtemp(prefix="hegemony-audit-sink-")
    cert_path = os.path.join(directory, "cert.pem")
    key_path = os.path.join(directory, "key.pem")
    try:
        for path, text in ((cert_path, cert_pem), (key_path, key_pem)):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
        context.load_cert_chain(cert_path, key_path)
    finally:
        for path in (cert_path, key_path):
            if os.path.exists(path):
                os.unlink(path)
        os.rmdir(directory)
