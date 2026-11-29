# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Registry login test: does a username and password open an external registry?

The probe speaks the registry's own protocol, as ``docker login`` does:
``GET /v2/`` answers 401 with a ``WWW-Authenticate`` challenge, which is
either ``Basic`` (send the credentials on the same request) or ``Bearer``
(fetch a token from the challenge's realm with the credentials, then present
it). A registry that answers 200 to an anonymous ``GET /v2/`` needs no login
for the version check, so the credentials cannot be verified against it and
the probe says so.

Failures are encoded in the outcome, never raised: the endpoint keeps the
always-200 envelope of the other connection tests. Messages carry status
codes and exception class names, never the password.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

ProbeErrorKind = Literal["auth", "network", "endpoint_invalid", "unknown"]

_PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_CHALLENGE_PARAM_RE = re.compile(r'(\w+)="([^"]*)"')


@dataclass(frozen=True, slots=True)
class RegistryProbeOutcome:
    """Result of one registry login probe."""

    ok: bool
    message: str
    error_kind: ProbeErrorKind | None = None


def parse_www_authenticate(header: str) -> tuple[str, dict[str, str]]:
    """Split a ``WWW-Authenticate`` header into its lowercase scheme and parameters."""
    scheme, _, rest = header.strip().partition(" ")
    params = {key.lower(): value for key, value in _CHALLENGE_PARAM_RE.findall(rest)}
    return scheme.lower(), params


def _realm_is_acceptable(realm: str) -> bool:
    """A token realm must be an absolute https URL.

    Docker Hub and every public registry challenge with https realms; an http
    realm would send the credentials in clear.
    """
    parts = urlsplit(realm)
    return parts.scheme == "https" and bool(parts.hostname)


UrlGuard = Callable[[str], Sequence[str]]
"""Checks a URL before the probe calls it and returns the addresses it may connect to.

The API passes its SSRF guard (``validate_url_for_ssrf``): it refuses private,
loopback, link-local and metadata addresses and returns the public addresses
the name resolved to. The probe then connects to one of those literals (Host
header and SNI keep the real name), so a name whose answer changes between
the check and the connection cannot redirect the request inside the network.
The guard runs for every URL the probe touches: the registry itself and the
token realm a Bearer challenge names, which the registry chooses.
"""


class _GuardRefused(Exception):
    """The URL guard refused a URL; ``detail`` is the guard's own, tenant-safe message."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _run_guard(guard: UrlGuard, url: str) -> list[str]:
    try:
        return list(guard(url))
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        raise _GuardRefused(str(detail) if detail else type(exc).__name__) from exc


async def _guarded_get(
    client: httpx.AsyncClient, guard: UrlGuard | None, url: str, **kwargs: Any
) -> httpx.Response:
    """GET ``url``; with a guard, pinned to an address the guard returned.

    Raises:
        _GuardRefused: The guard refused the URL.
        httpx.HTTPError: No pinned address could be reached.
    """
    if guard is None:
        return await client.get(url, **kwargs)
    addresses = _run_guard(guard, url)
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    headers = {**kwargs.pop("headers", {}), "Host": parts.netloc}
    extensions = {"sni_hostname": parts.hostname or ""}
    last_error: httpx.HTTPError | None = None
    for address in addresses:
        literal = f"[{address}]" if ":" in address else address
        pinned = parts._replace(netloc=f"{literal}{port}").geturl()
        try:
            return await client.get(pinned, headers=headers, extensions=extensions, **kwargs)
        except httpx.TransportError as exc:
            last_error = exc
    raise last_error or httpx.ConnectError("No validated address could be reached")


async def probe_registry_login(
    host: str,
    username: str,
    password: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    url_guard: UrlGuard | None = None,
) -> RegistryProbeOutcome:
    """Check that ``username``/``password`` are accepted by the registry at ``host``.

    ``url_guard`` vets every URL the probe calls and pins the connection to an
    address it returned (see :data:`UrlGuard`); the API always passes one.
    ``transport`` is a test seam (``httpx.MockTransport``). The client never
    follows redirects (a redirect to another origin would carry the
    credentials along) and ignores proxy environment variables.
    """
    base = f"https://{host}"
    async with httpx.AsyncClient(
        transport=transport, timeout=_PROBE_TIMEOUT, trust_env=False, follow_redirects=False
    ) as client:
        try:
            first = await _guarded_get(client, url_guard, f"{base}/v2/")
        except _GuardRefused as exc:
            return RegistryProbeOutcome(
                ok=False,
                message=f"{host} is not an address the test may call ({exc.detail})",
                error_kind="endpoint_invalid",
            )
        except httpx.HTTPError as exc:
            return RegistryProbeOutcome(
                ok=False,
                message=f"Could not reach {host} ({type(exc).__name__})",
                error_kind="network",
            )
        if first.status_code == 200:
            return RegistryProbeOutcome(
                ok=True,
                message=(
                    f"{host} accepts anonymous requests, so the login could not be verified; "
                    "it will be sent only if the registry asks for it"
                ),
            )
        if first.status_code != 401:
            return RegistryProbeOutcome(
                ok=False,
                message=f"{host} answered HTTP {first.status_code} to the registry version check",
                error_kind="endpoint_invalid"
                if first.status_code in (301, 302, 307, 308, 404)
                else "unknown",
            )
        scheme, params = parse_www_authenticate(first.headers.get("www-authenticate", ""))
        try:
            if scheme == "basic":
                verify = await _guarded_get(
                    client, url_guard, f"{base}/v2/", auth=(username, password)
                )
            elif scheme == "bearer":
                realm = params.get("realm", "")
                if not _realm_is_acceptable(realm):
                    return RegistryProbeOutcome(
                        ok=False,
                        message=f"{host} names a token realm the test refuses to call: {realm!r}",
                        error_kind="endpoint_invalid",
                    )
                query = {key: params[key] for key in ("service", "scope") if key in params}
                try:
                    token_response = await _guarded_get(
                        client, url_guard, realm, params=query, auth=(username, password)
                    )
                except _GuardRefused as exc:
                    # The registry chose this URL; it must pass the same check
                    # as the registry itself before it sees the credentials.
                    return RegistryProbeOutcome(
                        ok=False,
                        message=(
                            f"{host} names a token realm the test refuses to call ({exc.detail})"
                        ),
                        error_kind="endpoint_invalid",
                    )
                if token_response.status_code in (401, 403):
                    return RegistryProbeOutcome(
                        ok=False,
                        message=f"{host} rejected the login (HTTP {token_response.status_code})",
                        error_kind="auth",
                    )
                if token_response.status_code != 200:
                    return RegistryProbeOutcome(
                        ok=False,
                        message=(
                            f"The token service for {host} answered HTTP "
                            f"{token_response.status_code}"
                        ),
                        error_kind="unknown",
                    )
                body = token_response.json()
                token = (
                    body.get("token") or body.get("access_token")
                    if isinstance(body, dict)
                    else None
                )
                if not isinstance(token, str) or not token:
                    return RegistryProbeOutcome(
                        ok=False,
                        message=f"The token service for {host} returned no token",
                        error_kind="unknown",
                    )
                verify = await _guarded_get(
                    client, url_guard, f"{base}/v2/", headers={"Authorization": f"Bearer {token}"}
                )
            else:
                return RegistryProbeOutcome(
                    ok=False,
                    message=f"{host} asks for an unsupported login scheme ({scheme or 'none'})",
                    error_kind="unknown",
                )
        except httpx.HTTPError as exc:
            return RegistryProbeOutcome(
                ok=False,
                message=f"Could not reach {host} ({type(exc).__name__})",
                error_kind="network",
            )
        except ValueError as exc:
            return RegistryProbeOutcome(
                ok=False,
                message=f"The token service for {host} sent an unreadable answer ({type(exc).__name__})",
                error_kind="unknown",
            )
    if verify.status_code == 200:
        return RegistryProbeOutcome(ok=True, message="ok")
    if verify.status_code in (401, 403):
        return RegistryProbeOutcome(
            ok=False,
            message=f"{host} rejected the login (HTTP {verify.status_code})",
            error_kind="auth",
        )
    return RegistryProbeOutcome(
        ok=False,
        message=f"{host} answered HTTP {verify.status_code} after the login",
        error_kind="unknown",
    )
