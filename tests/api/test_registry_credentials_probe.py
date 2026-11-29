# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry login probe speaks the registry protocol like ``docker login``.

Every outcome is encoded, never raised; messages carry status codes and class
names, never the password.
"""

from __future__ import annotations

import base64

import httpx
import pytest

from apps.api.services.registry_credentials import parse_www_authenticate, probe_registry_login

HOST = "registry.example.com"
PASSWORD = "s3cret-token-value"


def _basic(request: httpx.Request) -> tuple[str, str] | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    user, _, password = base64.b64decode(header.split(" ", 1)[1]).decode().partition(":")
    return user, password


def test_parse_www_authenticate_splits_scheme_and_params():
    scheme, params = parse_www_authenticate(
        'Bearer realm="https://auth.example.com/token",service="registry.example.com",scope="x"'
    )
    assert scheme == "bearer"
    assert params == {
        "realm": "https://auth.example.com/token",
        "service": "registry.example.com",
        "scope": "x",
    }
    assert parse_www_authenticate('Basic realm="Registry"') == ("basic", {"realm": "Registry"})


@pytest.mark.asyncio
async def test_basic_challenge_verifies_with_the_credentials():
    seen: list[tuple[str, str] | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == f"https://{HOST}/v2/"
        creds = _basic(request)
        seen.append(creds)
        if creds == ("robot", PASSWORD):
            return httpx.Response(200)
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="Registry"'})

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler)
    )
    assert outcome.ok is True
    assert outcome.error_kind is None
    assert seen == [None, ("robot", PASSWORD)]


@pytest.mark.asyncio
async def test_bearer_challenge_fetches_a_token_and_presents_it():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "auth.example.com":
            assert request.url.params["service"] == HOST
            assert _basic(request) == ("robot", PASSWORD)
            return httpx.Response(200, json={"token": "jwt-for-robot", "expires_in": 300})
        if request.headers.get("authorization") == "Bearer jwt-for-robot":
            return httpx.Response(200)
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer realm="https://auth.example.com/token",service="{HOST}"'
                )
            },
        )

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler)
    )
    assert outcome.ok is True
    assert calls[0] == f"https://{HOST}/v2/"
    assert calls[1].startswith("https://auth.example.com/token?")
    assert calls[2] == f"https://{HOST}/v2/"


@pytest.mark.asyncio
async def test_rejected_login_is_an_auth_failure_without_the_password():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "auth.example.com":
            return httpx.Response(401, json={"errors": [{"code": "UNAUTHORIZED"}]})
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Bearer realm="https://auth.example.com/token"'},
        )

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler)
    )
    assert outcome.ok is False
    assert outcome.error_kind == "auth"
    assert PASSWORD not in outcome.message


@pytest.mark.asyncio
async def test_an_http_realm_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, headers={"WWW-Authenticate": 'Bearer realm="http://auth.example.com/token"'}
        )

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler)
    )
    assert outcome.ok is False
    assert outcome.error_kind == "endpoint_invalid"


@pytest.mark.asyncio
async def test_anonymous_registry_cannot_verify_the_login():
    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    )
    assert outcome.ok is True
    assert "could not be verified" in outcome.message


@pytest.mark.asyncio
async def test_unreachable_registry_is_a_network_failure():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler)
    )
    assert outcome.ok is False
    assert outcome.error_kind == "network"
    assert "ConnectError" in outcome.message


@pytest.mark.asyncio
async def test_a_guard_pins_every_request_to_an_address_it_returned():
    guarded: list[str] = []
    seen: list[tuple[str, str, str]] = []

    def guard(url: str) -> list[str]:
        guarded.append(url)
        return ["203.0.113.5"]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.url.host, request.headers["host"], request.extensions.get("sni_hostname", ""))
        )
        if request.url.host == "203.0.113.5" and request.headers["host"] == "auth.example.com":
            assert _basic(request) == ("robot", PASSWORD)
            return httpx.Response(200, json={"token": "jwt-for-robot"})
        if request.headers.get("authorization") == "Bearer jwt-for-robot":
            return httpx.Response(200)
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer realm="https://auth.example.com/token",service="{HOST}"'
                )
            },
        )

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler), url_guard=guard
    )
    assert outcome.ok is True
    # The guard saw the registry and the realm; the wire saw only the literal,
    # with the real names in the Host header and the SNI extension.
    assert guarded == [
        f"https://{HOST}/v2/",
        "https://auth.example.com/token",
        f"https://{HOST}/v2/",
    ]
    assert seen == [
        ("203.0.113.5", HOST, HOST),
        ("203.0.113.5", "auth.example.com", "auth.example.com"),
        ("203.0.113.5", HOST, HOST),
    ]


@pytest.mark.asyncio
async def test_a_realm_the_guard_refuses_is_never_called():
    class Refused(Exception):
        detail = "URL resolves to private/internal network (10.0.0.5) which is not allowed"

    def guard(url: str) -> list[str]:
        if httpx.URL(url).host == "auth.example.com":
            raise Refused()
        return ["203.0.113.5"]

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["host"])
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Bearer realm="https://auth.example.com/token"'},
        )

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler), url_guard=guard
    )
    assert outcome.ok is False
    assert outcome.error_kind == "endpoint_invalid"
    assert "10.0.0.5" in outcome.message
    assert calls == [HOST]


@pytest.mark.asyncio
async def test_a_registry_the_guard_refuses_is_never_called():
    def guard(_url: str) -> list[str]:
        raise ValueError("private")

    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover - guard
        raise AssertionError("the registry must not be contacted")

    outcome = await probe_registry_login(
        HOST, "robot", PASSWORD, transport=httpx.MockTransport(handler), url_guard=guard
    )
    assert outcome.ok is False
    assert outcome.error_kind == "endpoint_invalid"
