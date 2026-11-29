# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``RBACMiddleware`` binds the request-scoped audit context.

Every request that reaches a handler runs with ``current_audit_context`` set
to the caller's identity, authentication method, client address, user agent,
and route; it is reset when the response is done. The context is captured
from inside the ``get_db`` dependency, which runs where handlers run.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio

import apps.api.auth.rbac_middleware as rbac_mod
import packages.core.settings as settings_module
from apps.api.audit_context import AuditContext, current_audit_context
from apps.api.db import get_db
from apps.api.main import app
from packages.core.enums import AuditAuthMethod


@asynccontextmanager
async def _client(db_session, captured: dict) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _get_test_db():
        captured["context"] = current_audit_context.get()
        yield db_session

    @asynccontextmanager
    async def _fake_session_factory():
        yield db_session

    app.dependency_overrides[get_db] = _get_test_db
    original_factory = rbac_mod.async_session_factory
    rbac_mod.async_session_factory = _fake_session_factory  # type: ignore[assignment]
    try:
        transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 4242))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        rbac_mod.async_session_factory = original_factory


@pytest_asyncio.fixture
async def captured(db_session):
    holder: dict[str, AuditContext | None] = {}
    async with _client(db_session, holder) as client:
        holder["client"] = client  # type: ignore[assignment]
        yield holder


@pytest.fixture
def trust_proxy_headers(monkeypatch):
    def _set(enabled: bool, *, hops: int = 1, peers: str = "") -> None:
        monkeypatch.setenv("HEGEMONY_TRUST_PROXY_HEADERS", "true" if enabled else "false")
        monkeypatch.setenv("HEGEMONY_TRUSTED_PROXY_HOPS", str(hops))
        monkeypatch.setenv("HEGEMONY_TRUSTED_PROXY_PEERS", peers)
        monkeypatch.setattr(settings_module, "_settings", None)

    return _set


@pytest.mark.asyncio
async def test_dev_request_binds_actor_client_and_route(captured):
    client = captured["client"]
    response = await client.get("/sites", headers={"User-Agent": "audit-test/1.0"})
    assert response.status_code == 200, response.text

    context = captured["context"]
    assert isinstance(context, AuditContext)
    assert context.actor_sub == "dev-user"
    assert context.actor_username == "dev"
    assert context.auth_method is AuditAuthMethod.DEV_BYPASS
    assert context.client_ip == "203.0.113.9"
    assert context.user_agent == "audit-test/1.0"
    assert context.request_method == "GET"
    assert context.request_path == "/sites"
    # Reset once the response is done: nothing leaks into the next request.
    assert current_audit_context.get() is None


@pytest.mark.asyncio
async def test_internal_route_records_the_internal_method(captured):
    client = captured["client"]
    response = await client.post(
        "/internal/workers/heartbeat",
        json={"worker_id": "w-1", "host_task_queue": "hegemony-w-1", "capabilities": []},
    )
    assert response.status_code == 200, response.text
    context = captured["context"]
    assert isinstance(context, AuditContext)
    assert context.auth_method is AuditAuthMethod.INTERNAL
    assert context.actor_sub is None


@pytest.mark.asyncio
async def test_forwarded_for_is_ignored_unless_trusted(captured, trust_proxy_headers):
    client = captured["client"]
    trust_proxy_headers(False)
    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7, 10.0.0.1"})
    assert captured["context"].client_ip == "203.0.113.9"

    trust_proxy_headers(True)
    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7"})
    assert captured["context"].client_ip == "198.51.100.7"


@pytest.mark.asyncio
async def test_a_hop_the_caller_added_is_not_taken_as_the_client(captured, trust_proxy_headers):
    """nginx appends the address it saw, so the caller's own header stays on the left.

    A caller at 192.0.2.44 sends ``X-Forwarded-For: 198.51.100.7``; the
    bundled proxy forwards ``198.51.100.7, 192.0.2.44``. The recorded address
    must be the one the proxy wrote, not the one the caller chose.
    """
    client = captured["client"]
    trust_proxy_headers(True)
    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7, 192.0.2.44"})
    assert captured["context"].client_ip == "192.0.2.44"

    # Repeated headers count as one list, in order.
    await client.get(
        "/sites",
        headers=[("X-Forwarded-For", "198.51.100.7"), ("X-Forwarded-For", "192.0.2.44")],
    )
    assert captured["context"].client_ip == "192.0.2.44"


@pytest.mark.asyncio
async def test_two_trusted_proxies_take_the_second_entry_from_the_right(
    captured, trust_proxy_headers
):
    """Caddy in front of nginx: Caddy writes the client, nginx appends Caddy."""
    client = captured["client"]
    trust_proxy_headers(True, hops=2)

    await client.get("/sites", headers={"X-Forwarded-For": "192.0.2.44, 172.18.0.5"})
    assert captured["context"].client_ip == "192.0.2.44"

    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7, 192.0.2.44, 172.18.0.5"})
    assert captured["context"].client_ip == "192.0.2.44"

    # Fewer entries than trusted proxies: a proxy was skipped, so trust none of it.
    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7"})
    assert captured["context"].client_ip == "203.0.113.9"


@pytest.mark.asyncio
async def test_the_header_is_read_only_from_a_trusted_peer(captured, trust_proxy_headers):
    """The test client connects from 203.0.113.9."""
    client = captured["client"]
    headers = {"X-Forwarded-For": "192.0.2.44"}

    trust_proxy_headers(True, peers="10.0.0.0/8, 2001:db8::/32")
    await client.get("/sites", headers=headers)
    assert captured["context"].client_ip == "203.0.113.9"

    trust_proxy_headers(True, peers="10.0.0.0/8, 203.0.113.9")
    await client.get("/sites", headers=headers)
    assert captured["context"].client_ip == "192.0.2.44"


@pytest.mark.asyncio
async def test_trusted_peers_skip_known_proxies_from_the_right(captured, trust_proxy_headers):
    """Caddy (172.18.0.5) in front of nginx (the peer, 203.0.113.9), with nginx also reachable.

    A count of two would take the caller's own entry from a request sent
    straight to nginx. Skipping known proxies from the right gives the
    caller's real address on both paths, so the count is not used.
    """
    client = captured["client"]
    trust_proxy_headers(True, hops=2, peers="203.0.113.9, 172.18.0.0/16")

    cases = {
        # Through Caddy: Caddy wrote the client, nginx appended Caddy.
        "192.0.2.44, 172.18.0.5": "192.0.2.44",
        # Straight to nginx with a forged entry: nginx appended the caller.
        "198.51.100.7, 192.0.2.44": "192.0.2.44",
        # A forged proxy address on the left changes nothing.
        "198.51.100.7, 172.18.0.5, 192.0.2.44": "192.0.2.44",
        # Started at a proxy: every entry is one.
        "172.18.0.5": "172.18.0.5",
        # Nothing left of an entry no proxy writes is trusted.
        "192.0.2.44, not-an-ip, 172.18.0.5": "203.0.113.9",
    }
    for header, expected in cases.items():
        await client.get("/sites", headers={"X-Forwarded-For": header})
        assert captured["context"].client_ip == expected, header


def test_a_peer_entry_that_is_not_an_address_stops_startup(monkeypatch):
    monkeypatch.setenv("HEGEMONY_TRUSTED_PROXY_PEERS", "10.0.0.0/8, nginx")
    with pytest.raises(ValueError, match="'nginx' is not an IP address or CIDR range"):
        settings_module.Settings()


@pytest.mark.asyncio
async def test_a_forwarded_hop_that_is_not_an_address_falls_back_to_the_peer(
    captured, trust_proxy_headers
):
    """The header is written by the caller, so a value that is not an address is data, not fact.

    ``client_ip`` is a 45-character column and the insert shares the caller's
    transaction, so storing an arbitrary header would let anyone fail every
    request that records an entry.
    """
    client = captured["client"]
    trust_proxy_headers(True)

    for header in ("unknown", "x" * 200, "not-an-ip", "  "):
        await client.get("/sites", headers={"X-Forwarded-For": header})
        assert captured["context"].client_ip == "203.0.113.9", header


@pytest.mark.asyncio
async def test_a_scoped_ipv6_hop_falls_back_to_the_peer(captured, trust_proxy_headers):
    """A scope id names an interface on the sender, and ipaddress accepts any length.

    ``str(ip_address("fe80::1%" + "e" * 200))`` is 208 characters, so it parses
    as a valid address and then overflows the 45-character column. Because the
    insert shares the caller's transaction, that is a header a caller can send
    to fail every request that records an entry.
    """
    from apps.api.audit_context import CLIENT_IP_MAX

    client = captured["client"]
    trust_proxy_headers(True)

    for header in ("fe80::1%eth0", "fe80::1%" + "e" * 200):
        await client.get("/sites", headers={"X-Forwarded-For": header})
        assert captured["context"].client_ip == "203.0.113.9", header

    # And nothing this parser accepts can exceed the column.
    for header in ("198.51.100.7", "2001:db8::1", "::ffff:192.0.2.128"):
        await client.get("/sites", headers={"X-Forwarded-For": header})
        assert len(captured["context"].client_ip) <= CLIENT_IP_MAX, header


@pytest.mark.asyncio
async def test_a_forwarded_hop_with_a_port_keeps_the_address(captured, trust_proxy_headers):
    client = captured["client"]
    trust_proxy_headers(True)

    await client.get("/sites", headers={"X-Forwarded-For": "198.51.100.7:41234"})
    assert captured["context"].client_ip == "198.51.100.7"

    await client.get("/sites", headers={"X-Forwarded-For": "[2001:db8::1]:41234"})
    assert captured["context"].client_ip == "2001:db8::1"


@pytest.mark.asyncio
async def test_public_hook_route_masks_the_client_address(captured):
    client = captured["client"]
    response = await client.post("/hooks/no-such-token", content=b"{}")
    assert response.status_code in (401, 404, 422), response.text
    context = captured["context"]
    assert isinstance(context, AuditContext)
    assert context.auth_method is AuditAuthMethod.PUBLIC
    assert context.client_ip == "203.0.113.0"
    assert context.actor_sub is None
