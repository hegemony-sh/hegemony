# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Behavioral tests for the BFF session-ticket lifecycle.

Exercises the endpoint logic against a real (in-memory) ticket store:
creation, single-use consumption, expiry, and the per-user rate limit.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.auth.principal import Principal
from apps.api.routers import bff
from apps.api.services.ticket_store import InMemoryTicketStore


class ExpirableInMemoryTicketStore(InMemoryTicketStore):
    def expire_ticket(self, ticket: str) -> None:
        principal, _ = self._tickets[ticket]
        self._tickets[ticket] = (
            principal,
            datetime.now(UTC) - timedelta(seconds=1),
        )


@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    """Give each test an isolated in-memory store and enabled auth."""
    store = ExpirableInMemoryTicketStore()
    monkeypatch.setattr(bff, "get_ticket_store", lambda: store)
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=False))
    return store


def _principal(sub="user-1", username="alice"):
    return Principal(sub=sub, username=username, email="alice@example.com", realm_roles=["viewer"])


@pytest.mark.asyncio
async def test_ticket_round_trip_consumes_ticket(fresh_store):
    created = await bff.create_session_ticket(_principal())

    assert created.ttl_seconds == bff.TICKET_TTL_SECONDS
    assert await fresh_store.count_active("user-1") == 1

    validated = await bff.validate_session_ticket(created.ticket)

    assert validated.sub == "user-1"
    assert validated.username == "alice"
    assert validated.roles == ["viewer"]
    # Single-use: consumed on validation
    assert await fresh_store.count_active("user-1") == 0


@pytest.mark.asyncio
async def test_ticket_cannot_be_used_twice():
    created = await bff.create_session_ticket(_principal())
    await bff.validate_session_ticket(created.ticket)

    with pytest.raises(HTTPException) as exc_info:
        await bff.validate_session_ticket(created.ticket)

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_unknown_ticket_is_rejected():
    with pytest.raises(HTTPException) as exc_info:
        await bff.validate_session_ticket("no-such-ticket")

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_expired_ticket_is_rejected(fresh_store):
    created = await bff.create_session_ticket(_principal())
    fresh_store.expire_ticket(created.ticket)

    with pytest.raises(HTTPException) as exc_info:
        await bff.validate_session_ticket(created.ticket)

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_ticket_creation_returns_503_when_store_backend_is_unavailable(monkeypatch):
    class UnavailableStore:
        async def put(self, ticket, principal, ttl_seconds):
            raise AssertionError("create_session_ticket should not call put() directly")

        async def put_if_below_limit(self, ticket, principal, ttl_seconds, max_active):
            del ticket, principal, ttl_seconds, max_active
            raise TimeoutError("valkey timed out")

        async def consume(self, ticket):
            del ticket
            return None

        async def count_active(self, user_sub):
            del user_sub
            return 0

    monkeypatch.setattr(bff, "get_ticket_store", lambda: UnavailableStore())
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=False))

    with pytest.raises(HTTPException) as exc_info:
        await bff.create_session_ticket(_principal())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Session ticket service temporarily unavailable"
    assert exc_info.value.headers == {"Retry-After": "30"}


@pytest.mark.asyncio
async def test_ticket_creation_returns_503_when_store_construction_fails(monkeypatch):
    def broken_store():
        raise TimeoutError("valkey timed out during client creation")

    monkeypatch.setattr(bff, "get_ticket_store", broken_store)
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=False))

    with pytest.raises(HTTPException) as exc_info:
        await bff.create_session_ticket(_principal())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Session ticket service temporarily unavailable"


@pytest.mark.asyncio
async def test_ticket_validation_returns_503_when_store_backend_is_unavailable(monkeypatch):
    class UnavailableStore:
        async def put(self, ticket, principal, ttl_seconds):
            del ticket, principal, ttl_seconds

        async def put_if_below_limit(self, ticket, principal, ttl_seconds, max_active):
            del ticket, principal, ttl_seconds, max_active
            return True

        async def consume(self, ticket):
            del ticket
            raise OSError("valkey connection dropped")

        async def count_active(self, user_sub):
            del user_sub
            return 0

    monkeypatch.setattr(bff, "get_ticket_store", lambda: UnavailableStore())
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=False))

    with pytest.raises(HTTPException) as exc_info:
        await bff.validate_session_ticket("ticket-123")

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Session ticket service temporarily unavailable"


@pytest.mark.asyncio
async def test_per_user_ticket_limit_enforced(fresh_store):
    principal = _principal()
    for _ in range(bff.MAX_TICKETS_PER_USER):
        await bff.create_session_ticket(principal)

    with pytest.raises(HTTPException) as exc_info:
        await bff.create_session_ticket(principal)

    assert exc_info.value.status_code == 429
    # The first ticket expires in five minutes, less the time this test took.
    assert exc_info.value.headers is not None
    wait = int(exc_info.value.headers["Retry-After"])
    assert bff.TICKET_TTL_SECONDS - 10 < wait <= bff.TICKET_TTL_SECONDS
    # A different user is unaffected by the limit
    await bff.create_session_ticket(_principal(sub="user-2", username="bob"))
    assert await fresh_store.count_active("user-2") == 1


@pytest.mark.asyncio
async def test_per_user_ticket_limit_uses_atomic_store_check(monkeypatch):
    class RejectingStore:
        async def put(self, ticket, principal, ttl_seconds):
            raise AssertionError("create_session_ticket should not call put() directly")

        async def put_if_below_limit(self, ticket, principal, ttl_seconds, max_active):
            return False

        async def consume(self, ticket):
            return None

        async def count_active(self, user_sub):
            raise AssertionError("create_session_ticket should not pre-count tickets")

        async def seconds_until_expiry(self, user_sub):
            return None  # the last ticket was used since: a slot is free now

    monkeypatch.setattr(bff, "get_ticket_store", lambda: RejectingStore())
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=False))

    with pytest.raises(HTTPException) as exc_info:
        await bff.create_session_ticket(_principal())

    assert exc_info.value.status_code == 429
    assert exc_info.value.headers == {"Retry-After": "1"}


@pytest.mark.asyncio
async def test_tickets_unavailable_when_auth_disabled(monkeypatch):
    monkeypatch.setattr(bff, "get_settings", lambda: SimpleNamespace(auth_disabled=True))

    with pytest.raises(HTTPException) as exc_info:
        await bff.create_session_ticket(_principal())

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_sse_dependency_consumes_ticket():
    created = await bff.create_session_ticket(_principal())

    principal = await bff.get_principal_from_ticket(created.ticket)

    assert principal is not None
    assert principal.sub == "user-1"
    # Consumed: second use fails
    assert await bff.get_principal_from_ticket(created.ticket) is None


@pytest.mark.asyncio
async def test_sse_dependency_returns_none_without_ticket():
    assert await bff.get_principal_from_ticket(None) is None
    assert await bff.get_principal_from_ticket("bogus") is None
