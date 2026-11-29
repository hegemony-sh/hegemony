# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The API server never takes the client address from forwarding headers.

uvicorn's ``proxy_headers`` replaces the connection's peer with an
``X-Forwarded-For`` entry when the peer is in ``FORWARDED_ALLOW_IPS``; with
that set to ``*`` it takes the left-most entry, which the caller writes. The
API turns it off, so ``request.client`` is always the real peer and
``client_ip_from_request`` is the only reader of the header.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn

from apps.api.run import _uvicorn_server_options


async def _echo_client(scope, receive, send) -> None:
    """Answer with the client address the server handed the application."""
    assert scope["type"] == "http"
    host = (scope.get("client") or ("", 0))[0].encode()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": host})


@asynccontextmanager
async def _serve(options: dict) -> AsyncIterator[str]:
    config = uvicorn.Config(_echo_client, host="127.0.0.1", port=0, lifespan="off", **options)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def test_the_server_options_turn_proxy_headers_off():
    assert _uvicorn_server_options()["proxy_headers"] is False


@pytest.mark.timeout(30)
@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded_allow_ips", ["127.0.0.1", "*"])
async def test_a_forwarded_address_never_replaces_the_peer(monkeypatch, forwarded_allow_ips):
    """The connection comes from 127.0.0.1, which uvicorn trusts by default."""
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", forwarded_allow_ips)
    options = {**_uvicorn_server_options(), "log_config": None}

    async with _serve(options) as base_url, httpx.AsyncClient(base_url=base_url) as client:
        response = await client.get("/", headers={"X-Forwarded-For": "198.51.100.7"})

    assert response.text == "127.0.0.1"
