# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Request-scoped audit context: the "who" behind every audit entry.

``RBACMiddleware`` binds an :class:`AuditContext` for the duration of each
request (the same ContextVar pattern as :data:`apps.api.tenancy.current_org_id`),
and :func:`apps.api.audit.emit_audit_log` fills every actor and client field
it was not given explicitly from it. Call sites therefore never have to thread
the principal, client IP, user agent, or authentication method through
themselves. Background jobs and other request-less paths bind
:func:`system_audit_context` instead.
"""

from __future__ import annotations

import contextvars
import ipaddress
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from fastapi import Request

from packages.core.enums import AuditAuthMethod
from packages.core.settings import get_settings

from .path_redaction import mask_path_credentials

#: Width of ``AuditLog.client_ip``. Long enough for every textual IP form,
#: including an IPv4-mapped IPv6 address.
CLIENT_IP_MAX = 45


@dataclass(frozen=True)
class AuditContext:
    """Actor and client facts an audit entry records when not given explicitly.

    Attributes:
        actor_sub: Principal subject (``sub`` claim, ``pat:<id>``, ``system:<kind>``).
        actor_username: Human-readable actor name.
        auth_method: How the actor authenticated (:class:`AuditAuthMethod`).
        client_ip: Client address, possibly masked for public routes.
        user_agent: ``User-Agent`` header.
        request_method: HTTP method of the originating request, if any.
        request_path: Path of the originating request, if any.
    """

    actor_sub: str | None = None
    actor_username: str | None = None
    auth_method: AuditAuthMethod | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    request_method: str | None = None
    request_path: str | None = None


current_audit_context: contextvars.ContextVar[AuditContext | None] = contextvars.ContextVar(
    "current_audit_context", default=None
)


class bind_audit_context:
    """Bind an :class:`AuditContext` for a block; sync and async.

    Usage::

        async with bind_audit_context(system_audit_context("maintenance")):
            await job.run(db, now)
    """

    def __init__(self, context: AuditContext | None) -> None:
        self.context = context
        self._token: contextvars.Token[AuditContext | None] | None = None

    def __enter__(self) -> bind_audit_context:
        self._token = current_audit_context.set(self.context)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._token is not None:
            current_audit_context.reset(self._token)
            self._token = None

    async def __aenter__(self) -> bind_audit_context:
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.__exit__(exc_type, exc, tb)


def mask_source_ip(source_ip: str | None) -> str | None:
    """Coarsen a client address for records of unauthenticated traffic.

    IPv4 keeps the first three octets, IPv6 the /64 prefix. An unparsable
    value becomes ``"invalid"`` rather than being stored verbatim.
    """
    if not source_ip:
        return None
    try:
        ip_obj = ipaddress.ip_address(source_ip)
    except ValueError:
        return "invalid"

    if ip_obj.version == 4:
        octets = source_ip.split(".")
        return f"{octets[0]}.{octets[1]}.{octets[2]}.0"

    network = ipaddress.ip_network(f"{source_ip}/64", strict=False)
    return str(network.network_address)


def _parsed_address(value: str) -> str | None:
    """``value`` as an IP address, or None when it is not one.

    A forwarded hop is written by whoever sent the request, so it is data,
    not fact: proxies emit ``unknown``, some append ``:port``, and a caller
    can put anything at all there. ``client_ip`` is a 45-character column, so
    an unchecked value fails the insert — and the insert shares the caller's
    transaction, which would turn a long header into a way to fail every
    request that records an entry.
    """
    candidate = value.strip()
    if not candidate:
        return None
    # "[2001:db8::1]:443" and "203.0.113.7:443" — strip the port, keep IPv6
    # itself (which is full of colons) alone.
    if candidate.startswith("["):
        candidate = candidate[1:].split("]", 1)[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    # A scope id ("fe80::1%eth0") names an interface on the sending host, so it
    # says nothing about a remote client — and ipaddress accepts one of any
    # length, which is how a 45-character column receives 200 characters.
    if "%" in candidate:
        return None
    try:
        parsed = str(ipaddress.ip_address(candidate))
    except ValueError:
        return None
    # The textual forms ipaddress can return all fit, so this is a backstop
    # against a future parser change rather than a reachable branch today.
    return parsed if len(parsed) <= CLIENT_IP_MAX else None


@lru_cache(maxsize=8)
def _trusted_peer_networks(
    value: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """``HEGEMONY_TRUSTED_PROXY_PEERS`` parsed; settings validation already refused bad entries."""
    return tuple(
        ipaddress.ip_network(peer.strip(), strict=False)
        for peer in value.split(",")
        if peer.strip()
    )


def _is_trusted_proxy(value: str | None, trusted_peers: str) -> bool:
    parsed = _parsed_address(value) if value else None
    if parsed is None:
        return False
    address = ipaddress.ip_address(parsed)
    return any(address in network for network in _trusted_peer_networks(trusted_peers))


def client_ip_from_request(request: Request) -> str | None:
    """The client address, from ``X-Forwarded-For`` only when a trusted proxy wrote it.

    Behind the UI's nginx proxy the socket peer is the proxy. nginx, like most
    proxies, *appends* the address it received the request from, so whatever
    the caller sent stays on the left: ``X-Forwarded-For: 1.2.3.4`` from a
    caller at 198.51.100.9 reaches the API as ``1.2.3.4, 198.51.100.9``. Only
    entries on the right were written by proxies, so the header is read from
    the right and the left-most entry is never taken on trust.

    The header is read only with ``HEGEMONY_TRUST_PROXY_HEADERS`` on. Then:

    - With ``HEGEMONY_TRUSTED_PROXY_PEERS`` set, the socket peer must be one
      of those addresses, and the client is the right-most entry that is not.
      Entries a proxy wrote about another trusted proxy are skipped, so this
      holds however many of them a request passed through, including a path
      that skips one.
    - Without it, the client is the entry ``HEGEMONY_TRUSTED_PROXY_HOPS``
      places from the right. That count is only right when every request
      passes every proxy; a header with fewer entries is not trusted at all.

    Otherwise, or when the chosen entry is not an address, the result is the
    peer, which is always one.
    """
    peer = request.client.host if request.client else None
    settings = get_settings()
    if not settings.trust_proxy_headers:
        return peer
    # Repeated headers are joined, as a proxy that appends would have written them.
    hops = [
        hop
        for value in request.headers.getlist("x-forwarded-for")
        for hop in value.split(",")
        if hop.strip()
    ]

    trusted_peers = settings.trusted_proxy_peers
    if trusted_peers.strip():
        if not _is_trusted_proxy(peer, trusted_peers):
            return peer
        for hop in reversed(hops):
            if _parsed_address(hop) is None:
                # Nothing to the left of an entry no proxy would write can be trusted.
                return peer
            if not _is_trusted_proxy(hop, trusted_peers):
                return _parsed_address(hop)
        # Every entry is a trusted proxy: the request started at one of them.
        return _parsed_address(hops[0]) if hops else peer

    if len(hops) < settings.trusted_proxy_hops:
        return peer
    return _parsed_address(hops[-settings.trusted_proxy_hops]) or peer


def _auth_method(value: Any) -> AuditAuthMethod | None:
    try:
        return AuditAuthMethod(value) if value is not None else None
    except ValueError:
        return None


def audit_context_from_request(request: Request, *, mask_ip: bool = False) -> AuditContext:
    """Build the context for a request from ``request.state`` and headers.

    ``request.state.principal`` and ``request.state.auth_method`` are stamped
    by ``RBACMiddleware``; both may be absent on public routes, whose client
    address is masked (``mask_ip``) because nothing authenticated it.
    """
    principal = getattr(request.state, "principal", None)
    client_ip = client_ip_from_request(request)
    if mask_ip:
        client_ip = mask_source_ip(client_ip)
    return AuditContext(
        actor_sub=getattr(principal, "sub", None),
        actor_username=getattr(principal, "username", None),
        auth_method=_auth_method(getattr(request.state, "auth_method", None)),
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        request_method=request.method,
        request_path=mask_path_credentials(request.url.path),
    )


def system_audit_context(kind: str) -> AuditContext:
    """Context for a request-less path: the scheduler, a maintenance job, bootstrap.

    The actor is recorded as ``system:<kind>`` so entries stay attributable
    and filterable without pretending a person acted.
    """
    actor = f"system:{kind}"
    return AuditContext(actor_sub=actor, actor_username=actor, auth_method=AuditAuthMethod.SYSTEM)
