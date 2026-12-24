# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Valkey only: the shared session-ticket store against a real server.

The docs promise Valkey 7.2 or later. CI's ``valkey-tests`` job runs this
module against the oldest and the newest supported release, so both ends of
that range are proven on every change. The unit tests in
``test_ticket_store.py`` use a fake client and cannot catch a command or a
script the server refuses.

Empties the database ``HEGEMONY_TEST_VALKEY_URL`` names (CI uses database 15
of a server of its own) before and after each test; the tests skip without one.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from apps.api.auth.principal import Principal
from apps.api.services.ticket_store import ValkeyTicketStore

_URL = os.environ.get("HEGEMONY_TEST_VALKEY_URL", "")

pytestmark = pytest.mark.skipif(
    not _URL.startswith(("valkey://", "valkeys://")),
    reason="set HEGEMONY_TEST_VALKEY_URL to a Valkey server to run",
)


@pytest_asyncio.fixture
async def store() -> AsyncIterator[ValkeyTicketStore]:
    store = ValkeyTicketStore(_URL, socket_connect_timeout=2.0, socket_timeout=5.0)
    await store._client.flushdb()  # noqa: SLF001
    try:
        yield store
    finally:
        await store._client.flushdb()  # noqa: SLF001
        await store.aclose()


def _principal() -> Principal:
    return Principal(sub=f"user-{uuid.uuid4().hex}", username="perf", realm_roles=["viewer"])


@pytest.mark.asyncio
async def test_the_server_is_valkey_7_2_or_later(store: ValkeyTicketStore) -> None:
    info = await store._client.info("server")  # noqa: SLF001
    version = tuple(int(part) for part in str(info["valkey_version"]).split(".")[:2])
    assert version >= (7, 2)


@pytest.mark.asyncio
async def test_a_ticket_opens_once_and_gives_back_its_principal(store: ValkeyTicketStore) -> None:
    principal = _principal()
    assert await store.put_if_below_limit("ticket-a", principal, 60, 5)
    assert await store.consume("ticket-a") == principal
    assert await store.consume("ticket-a") is None
    assert await store.consume("never-issued") is None


@pytest.mark.asyncio
async def test_the_per_user_cap_holds_and_frees_a_place_on_use(store: ValkeyTicketStore) -> None:
    principal = _principal()
    assert await store.put_if_below_limit("one", principal, 60, 2)
    assert await store.put_if_below_limit("two", principal, 60, 2)
    assert not await store.put_if_below_limit("three", principal, 60, 2)
    assert await store.count_active(principal.sub) == 2
    # Another user has places of their own.
    assert await store.put_if_below_limit("other", _principal(), 60, 2)
    assert await store.consume("one") == principal
    assert await store.count_active(principal.sub) == 1
    assert await store.put_if_below_limit("three", principal, 60, 2)


@pytest.mark.asyncio
async def test_the_wait_for_the_next_ticket_uses_the_clock_of_the_server(
    store: ValkeyTicketStore,
) -> None:
    principal = _principal()
    assert await store.seconds_until_expiry(principal.sub) is None
    assert await store.put_if_below_limit("one", principal, 30, 10)
    wait = await store.seconds_until_expiry(principal.sub)
    assert wait is not None and 25 < wait <= 30


@pytest.mark.asyncio
async def test_an_expired_ticket_opens_no_more(store: ValkeyTicketStore) -> None:
    principal = _principal()
    await store.put("short", principal, 1)
    await asyncio.sleep(1.5)
    assert await store.consume("short") is None
    assert await store.count_active(principal.sub) == 0


@pytest.mark.asyncio
async def test_the_server_holds_neither_ticket_nor_user_in_clear(
    store: ValkeyTicketStore,
) -> None:
    principal = _principal()
    await store.put_if_below_limit("secret-ticket", principal, 60, 5)
    client = store._client  # noqa: SLF001
    for key in await client.keys("*"):
        assert "secret-ticket" not in key
        assert principal.sub not in key
        if await client.type(key) == "string":
            value = await client.get(key)
            assert principal.sub not in value
            assert "perf" not in value
