# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pluggable storage for BFF session tickets.

The BFF auth gateway (``apps/api/routers/bff.py``) exchanges access tokens
for short-lived, single-use tickets so SSE/EventSource connections can
authenticate via query parameter. Tickets must be visible to whichever API
instance receives the SSE request, so the store is pluggable:

- ``memory`` (default): per-process dict; correct only for single-instance
  deployments.
- ``valkey``: shared store for load-balanced/multi-replica deployments.
  Select with ``HEGEMONY_BFF_TICKET_STORE=valkey`` and point
    ``HEGEMONY_BFF_TICKET_VALKEY_URL`` at your Valkey instance. Optional
    ``HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS`` and
    ``HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS`` keep ticket
    issuance/consumption fail-fast when Valkey is unhealthy.

Valkey keeps neither a ticket nor what it grants in clear: an entry's name
and the key that encrypts its principal are both derived from the ticket, and
each user's index of tickets is named by a hash of the user's id, so reading
Valkey yields no ticket to use and no principal to read.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from packages.core import get_settings

from ..auth.principal import Principal

logger = logging.getLogger(__name__)

_VALKEY_KEY_PREFIX = "hegemony:bff:ticket:"
_VALKEY_USER_PREFIX = "hegemony:bff:user:"
# Names the derivation and the payload format; also the AES-GCM associated data.
_TICKET_CONTEXT = b"hegemony-bff-ticket:v1"
_USER_INDEX_CONTEXT = b"hegemony-bff-user-index:v1"
_SEALED_PREFIX = "v1:"
_NONCE_BYTES = 12
# redis.call, not server.call: Valkey has both names, Redis only ``redis``, and
# a Redis server is still accepted (HEGEMONY_BFF_TICKET_STORE=redis).
_VALKEY_PUT_IF_BELOW_LIMIT_SCRIPT = """
local ticket_key = KEYS[1]
local user_key = KEYS[2]
local payload = ARGV[1]
local ttl_seconds = tonumber(ARGV[2])
local ticket = ARGV[3]
local max_active = tonumber(ARGV[4])
local ticket_key_prefix = ARGV[5]

local now = redis.call('TIME')
local now_ts = tonumber(now[1]) + (tonumber(now[2]) / 1000000)

redis.call('ZREMRANGEBYSCORE', user_key, '-inf', now_ts)
local existing_tickets = redis.call('ZRANGE', user_key, 0, -1)
for _, existing_ticket in ipairs(existing_tickets) do
    if redis.call('EXISTS', ticket_key_prefix .. existing_ticket) == 0 then
        redis.call('ZREM', user_key, existing_ticket)
    end
end
if redis.call('ZCARD', user_key) >= max_active then
    return 0
end

redis.call('SET', ticket_key, payload, 'EX', ttl_seconds)
redis.call('ZADD', user_key, now_ts + ttl_seconds, ticket)
redis.call('EXPIRE', user_key, ttl_seconds)
return 1
"""


class TicketStore(ABC):
    """Storage contract for single-use, TTL-bound session tickets."""

    @abstractmethod
    async def put(self, ticket: str, principal: Principal, ttl_seconds: int) -> None:
        """Store a ticket bound to a principal, expiring after ttl_seconds."""

    @abstractmethod
    async def put_if_below_limit(
        self,
        ticket: str,
        principal: Principal,
        ttl_seconds: int,
        max_active: int,
    ) -> bool:
        """Atomically store a ticket when the user has fewer than max_active tickets."""

    @abstractmethod
    async def consume(self, ticket: str) -> Principal | None:
        """Atomically fetch and invalidate a ticket.

        Returns the bound principal, or None when the ticket is unknown,
        expired, or already consumed.
        """

    @abstractmethod
    async def count_active(self, user_sub: str) -> int:
        """Count unexpired tickets currently held by a user."""

    @abstractmethod
    async def seconds_until_expiry(self, user_sub: str) -> float | None:
        """Seconds until the first of a user's tickets expires; None without tickets."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release any backing resources held by the store."""


def _principal_to_json(principal: Principal) -> str:
    return json.dumps(asdict(principal), ensure_ascii=False)


def _ticket_id_and_key(ticket: str) -> tuple[str, bytes]:
    """The Valkey name of ``ticket``'s entry, and the key its principal is sealed with.

    Both come from the ticket (256 random bits) through HKDF, so neither gives
    the ticket back.
    """
    derived = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=_TICKET_CONTEXT).derive(
        ticket.encode()
    )
    return derived[:32].hex(), derived[32:]


def _user_index_key(sub: str) -> str:
    """The Valkey name of the index of ``sub``'s tickets: a SHA-256 of the id, not the id."""
    return _VALKEY_USER_PREFIX + hashlib.sha256(_USER_INDEX_CONTEXT + sub.encode()).hexdigest()


def _seal_principal(principal: Principal, key: bytes) -> str:
    """``principal`` encrypted with AES-256-GCM under ``key``, as text for Valkey."""
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, _principal_to_json(principal).encode(), _TICKET_CONTEXT)
    return _SEALED_PREFIX + base64.b64encode(nonce + sealed).decode("ascii")


def _open_principal(payload: str, key: bytes) -> Principal | None:
    """The principal sealed in ``payload``, or None when it does not open under ``key``."""
    if not payload.startswith(_SEALED_PREFIX):
        return None
    try:
        raw = base64.b64decode(payload[len(_SEALED_PREFIX) :], validate=True)
        plaintext = AESGCM(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _TICKET_CONTEXT)
    except (ValueError, InvalidTag):
        return None
    return _principal_from_json(plaintext.decode())


def _principal_from_json(payload: str) -> Principal:
    return Principal(**json.loads(payload))


class InMemoryTicketStore(TicketStore):
    """Per-process ticket store for single-instance deployments."""

    def __init__(self) -> None:
        self._tickets: dict[str, tuple[Principal, datetime]] = {}
        self._lock = asyncio.Lock()

    def _prune_expired(self) -> None:
        now = datetime.now(UTC)
        expired = [t for t, (_, exp) in self._tickets.items() if exp < now]
        for t in expired:
            del self._tickets[t]

    def _store_ticket(self, ticket: str, principal: Principal, ttl_seconds: int) -> None:
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        self._tickets[ticket] = (principal, expires_at)

    def _count_active_unlocked(self, user_sub: str) -> int:
        return sum(1 for principal, _ in self._tickets.values() if principal.sub == user_sub)

    async def put(self, ticket: str, principal: Principal, ttl_seconds: int) -> None:
        """Store the ticket in the process-local dict, pruning expired entries first."""
        async with self._lock:
            self._prune_expired()
            self._store_ticket(ticket, principal, ttl_seconds)

    async def put_if_below_limit(
        self,
        ticket: str,
        principal: Principal,
        ttl_seconds: int,
        max_active: int,
    ) -> bool:
        """Store the ticket under the lock unless the user already holds ``max_active`` tickets."""
        async with self._lock:
            self._prune_expired()
            if self._count_active_unlocked(principal.sub) >= max_active:
                return False
            self._store_ticket(ticket, principal, ttl_seconds)
            return True

    async def consume(self, ticket: str) -> Principal | None:
        """Pop the ticket from the dict, returning its principal only when still unexpired."""
        async with self._lock:
            self._prune_expired()
            entry = self._tickets.pop(ticket, None)
            if entry is None:
                return None
            principal, expires_at = entry
            if datetime.now(UTC) > expires_at:
                return None
            return principal

    async def count_active(self, user_sub: str) -> int:
        """Count the user's tickets left in the dict after pruning expired entries."""
        async with self._lock:
            self._prune_expired()
            return self._count_active_unlocked(user_sub)

    async def seconds_until_expiry(self, user_sub: str) -> float | None:
        """Read the user's earliest expiry from the dict."""
        async with self._lock:
            self._prune_expired()
            expiries = [
                exp for principal, exp in self._tickets.values() if principal.sub == user_sub
            ]
        if not expiries:
            return None
        return max((min(expiries) - datetime.now(UTC)).total_seconds(), 0.0)

    async def aclose(self) -> None:
        """In-memory store has no external resources to close."""
        return None


class ValkeyTicketStore(TicketStore):
    """Shared ticket store backed by Valkey (for multi-instance deployments).

    Layout, where ``<id>`` is derived from the ticket (:func:`_ticket_id_and_key`)
    and ``<user>`` from the principal's ``sub`` (:func:`_user_index_key`):
    - ``hegemony:bff:ticket:<id>`` — the principal, sealed with a key derived
      from the ticket; expires via SET EX.
    - ``hegemony:bff:user:<user>`` — sorted set of the user's ticket ids scored
      by expiry epoch, used for the per-user active-ticket cap. Pruned by
      score on every put/count, and given a TTL so abandoned sets clean
      themselves up.

    Requires Valkey 7.2+ (uses GETDEL for atomic single-use consumption).
    """

    def __init__(
        self,
        url: str,
        *,
        socket_connect_timeout: float,
        socket_timeout: float,
    ) -> None:
        try:
            import valkey.asyncio as valkey_asyncio
        except ImportError as exc:  # pragma: no cover - import guard
            raise RuntimeError(
                "HEGEMONY_BFF_TICKET_STORE=valkey requires the 'valkey' package. "
                "Install the API dependencies (uv sync --extra api)."
            ) from exc
        self._client: Any = valkey_asyncio.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=socket_connect_timeout,
            socket_timeout=socket_timeout,
        )

    async def _prune_stale_user_index_entries(self, user_key: str) -> None:
        """Drop expired or already-consumed tickets from a user's Valkey index."""
        now_ts = datetime.now(UTC).timestamp()
        await self._client.zremrangebyscore(user_key, "-inf", now_ts)

        for ticket in await self._client.zrange(user_key, 0, -1):
            if not await self._client.exists(f"{_VALKEY_KEY_PREFIX}{ticket}"):
                await self._client.zrem(user_key, ticket)

    async def put(self, ticket: str, principal: Principal, ttl_seconds: int) -> None:
        """Write the ticket key with a TTL and index it in the user's sorted set."""
        ticket_id, key = _ticket_id_and_key(ticket)
        now_ts = datetime.now(UTC).timestamp()
        user_key = _user_index_key(principal.sub)
        await self._client.set(
            f"{_VALKEY_KEY_PREFIX}{ticket_id}",
            _seal_principal(principal, key),
            ex=ttl_seconds,
        )
        await self._client.zremrangebyscore(user_key, "-inf", now_ts)
        await self._client.zadd(user_key, {ticket_id: now_ts + ttl_seconds})
        await self._client.expire(user_key, ttl_seconds)

    async def put_if_below_limit(
        self,
        ticket: str,
        principal: Principal,
        ttl_seconds: int,
        max_active: int,
    ) -> bool:
        """Enforce the per-user cap and store the ticket atomically via a server-side Lua script."""
        ticket_id, key = _ticket_id_and_key(ticket)
        result = await self._client.eval(
            _VALKEY_PUT_IF_BELOW_LIMIT_SCRIPT,
            2,
            f"{_VALKEY_KEY_PREFIX}{ticket_id}",
            _user_index_key(principal.sub),
            _seal_principal(principal, key),
            ttl_seconds,
            ticket_id,
            max_active,
            _VALKEY_KEY_PREFIX,
        )
        return bool(result)

    async def consume(self, ticket: str) -> Principal | None:
        """Atomically GETDEL the ticket key, then best-effort remove it from the user's index."""
        ticket_id, key = _ticket_id_and_key(ticket)
        payload = await self._client.getdel(f"{_VALKEY_KEY_PREFIX}{ticket_id}")
        if payload is None:
            return None
        principal = _open_principal(payload, key)
        if principal is None:
            logger.warning("BFF ticket entry in Valkey did not open; refusing the ticket")
            return None
        try:
            await self._client.zrem(_user_index_key(principal.sub), ticket_id)
        except Exception as exc:
            logger.warning(
                "Failed to remove consumed BFF ticket from user index after GETDEL; "
                "returning principal and relying on later pruning "
                "(user_sub=%s)",
                principal.sub,
                exc_info=exc,
            )
        return principal

    async def count_active(self, user_sub: str) -> int:
        """Return the user index's cardinality after pruning stale entries from it."""
        user_key = _user_index_key(user_sub)
        await self._prune_stale_user_index_entries(user_key)
        return int(await self._client.zcard(user_key))

    async def seconds_until_expiry(self, user_sub: str) -> float | None:
        """Read the lowest score (expiry epoch) of the user's index.

        Measured with Valkey's clock, which set the score: this host's may differ.
        """
        first = await self._client.zrange(_user_index_key(user_sub), 0, 0, withscores=True)
        if not first:
            return None
        seconds, microseconds = await self._client.time()
        return max(float(first[0][1]) - (seconds + microseconds / 1_000_000), 0.0)

    async def aclose(self) -> None:
        """Close the managed Valkey client and its connection pool."""
        await self._client.aclose()


_store: TicketStore | None = None


async def _close_store_safely(store: TicketStore) -> None:
    """Close a ticket store instance, logging any best-effort cleanup failure."""
    try:
        await store.aclose()
    except Exception as exc:  # pragma: no cover - defensive cleanup
        logger.warning("Failed to close BFF ticket store cleanly", exc_info=exc)


async def close_ticket_store() -> None:
    """Close and clear the process-wide ticket store singleton."""
    global _store
    store = _store
    _store = None
    if store is None:
        return

    await _close_store_safely(store)


def get_ticket_store() -> TicketStore:
    """Return the process-wide ticket store selected by settings."""
    global _store
    if _store is None:
        settings = get_settings()
        backend = settings.bff_ticket_store.lower()
        if backend == "valkey":
            logger.info(
                "BFF ticket store: valkey (socket_connect_timeout=%ss, socket_timeout=%ss)",
                settings.bff_ticket_valkey_socket_connect_timeout_seconds,
                settings.bff_ticket_valkey_socket_timeout_seconds,
            )
            _store = ValkeyTicketStore(
                settings.bff_ticket_valkey_url,
                socket_connect_timeout=settings.bff_ticket_valkey_socket_connect_timeout_seconds,
                socket_timeout=settings.bff_ticket_valkey_socket_timeout_seconds,
            )
        else:
            logger.info("BFF ticket store: in-memory (single-instance only)")
            _store = InMemoryTicketStore()
    return _store


def reset_ticket_store() -> None:
    """Reset the store singleton (tests only), closing any backing client."""
    global _store
    store = _store
    _store = None
    if store is None:
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(_close_store_safely(store))
    else:
        loop.create_task(_close_store_safely(store))
