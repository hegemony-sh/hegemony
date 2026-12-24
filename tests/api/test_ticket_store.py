# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the pluggable BFF ticket store backends."""

import asyncio
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

from apps.api.auth.principal import Principal
from apps.api.services import ticket_store as ticket_store_module
from apps.api.services.ticket_store import (
    InMemoryTicketStore,
    ValkeyTicketStore,
    _principal_from_json,
    _principal_to_json,
    _ticket_id_and_key,
    _user_index_key,
)


def _principal(sub="user-1"):
    return Principal(
        sub=sub,
        username="alice",
        email="alice@example.com",
        realm_roles=["viewer"],
        client_roles=["api-access"],
    )


class _DummyAsyncValkeyClient:
    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True


def _install_fake_valkey(
    monkeypatch, *, captured: dict[str, object], client: _DummyAsyncValkeyClient
):
    valkey_pkg = types.ModuleType("valkey")
    valkey_asyncio = types.ModuleType("valkey.asyncio")

    def fake_from_url(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return client

    monkeypatch.setattr(valkey_asyncio, "from_url", fake_from_url, raising=False)
    monkeypatch.setattr(valkey_pkg, "asyncio", valkey_asyncio, raising=False)
    monkeypatch.setitem(sys.modules, "valkey", valkey_pkg)
    monkeypatch.setitem(sys.modules, "valkey.asyncio", valkey_asyncio)


def test_principal_json_round_trip():
    original = _principal()

    restored = _principal_from_json(_principal_to_json(original))

    assert restored == original
    assert set(restored.all_roles) == set(original.all_roles)


def test_get_ticket_store_uses_default_valkey_timeouts(monkeypatch):
    from packages.core.settings import reset_settings

    captured: dict[str, object] = {}
    client = _DummyAsyncValkeyClient()
    _install_fake_valkey(monkeypatch, captured=captured, client=client)

    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "valkey")
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_VALKEY_URL", "valkey://valkey:6379/0")
    reset_settings()
    ticket_store_module.reset_ticket_store()

    try:
        store = ticket_store_module.get_ticket_store()

        assert isinstance(store, ValkeyTicketStore)
        assert captured["url"] == "valkey://valkey:6379/0"
        assert captured["kwargs"] == {
            "decode_responses": True,
            "socket_connect_timeout": 2.0,
            "socket_timeout": 5.0,
        }
    finally:
        ticket_store_module.reset_ticket_store()
        reset_settings()


def test_get_ticket_store_uses_configured_valkey_timeouts(monkeypatch):
    from packages.core.settings import reset_settings

    captured: dict[str, object] = {}
    client = _DummyAsyncValkeyClient()
    _install_fake_valkey(monkeypatch, captured=captured, client=client)

    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "valkey")
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_VALKEY_URL", "valkey://valkey:6379/0")
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS", "1.25")
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS", "4.75")
    reset_settings()
    ticket_store_module.reset_ticket_store()

    try:
        store = ticket_store_module.get_ticket_store()

        assert isinstance(store, ValkeyTicketStore)
        assert captured["kwargs"] == {
            "decode_responses": True,
            "socket_connect_timeout": 1.25,
            "socket_timeout": 4.75,
        }
    finally:
        ticket_store_module.reset_ticket_store()
        reset_settings()


@pytest.mark.asyncio
async def test_close_ticket_store_closes_current_store(monkeypatch):
    class _CloseTrackingStore(InMemoryTicketStore):
        def __init__(self) -> None:
            super().__init__()
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    store = _CloseTrackingStore()
    monkeypatch.setattr(ticket_store_module, "_store", store)

    await ticket_store_module.close_ticket_store()

    assert store.closed is True
    assert ticket_store_module._store is None


def test_reset_ticket_store_closes_current_store(monkeypatch):
    class _CloseTrackingStore(InMemoryTicketStore):
        def __init__(self) -> None:
            super().__init__()
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    store = _CloseTrackingStore()
    monkeypatch.setattr(ticket_store_module, "_store", store)

    ticket_store_module.reset_ticket_store()

    assert store.closed is True
    assert ticket_store_module._store is None


@pytest.mark.asyncio
async def test_reset_ticket_store_clears_singleton_before_async_cleanup(monkeypatch):
    class _CloseTrackingStore(InMemoryTicketStore):
        def __init__(self) -> None:
            super().__init__()
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    old_store = _CloseTrackingStore()
    monkeypatch.setattr(ticket_store_module, "_store", old_store)
    monkeypatch.setattr(
        ticket_store_module,
        "get_settings",
        lambda: types.SimpleNamespace(
            bff_ticket_store="memory",
            bff_ticket_valkey_url="valkey://unused:6379/0",
            bff_ticket_valkey_socket_connect_timeout_seconds=2.0,
            bff_ticket_valkey_socket_timeout_seconds=5.0,
        ),
    )

    ticket_store_module.reset_ticket_store()

    assert ticket_store_module._store is None

    replacement_store = ticket_store_module.get_ticket_store()

    assert isinstance(replacement_store, InMemoryTicketStore)
    assert replacement_store is not old_store
    assert old_store.closed is False

    await asyncio.sleep(0)

    assert old_store.closed is True

    await ticket_store_module.close_ticket_store()
    assert ticket_store_module._store is None


class TestInMemoryTicketStore:
    @pytest.mark.asyncio
    async def test_put_consume_round_trip(self):
        store = InMemoryTicketStore()
        await store.put("t1", _principal(), ttl_seconds=60)

        principal = await store.consume("t1")

        assert principal is not None
        assert principal.sub == "user-1"
        # Single-use
        assert await store.consume("t1") is None

    @pytest.mark.asyncio
    async def test_expired_ticket_not_consumable(self):
        store = InMemoryTicketStore()
        await store.put("t1", _principal(), ttl_seconds=60)
        principal, _ = store._tickets["t1"]
        store._tickets["t1"] = (principal, datetime.now(UTC) - timedelta(seconds=1))

        assert await store.consume("t1") is None

    @pytest.mark.asyncio
    async def test_count_active_excludes_expired_and_other_users(self):
        store = InMemoryTicketStore()
        await store.put("t1", _principal(), ttl_seconds=60)
        await store.put("t2", _principal(), ttl_seconds=60)
        await store.put("t3", _principal(sub="user-2"), ttl_seconds=60)
        principal, _ = store._tickets["t2"]
        store._tickets["t2"] = (principal, datetime.now(UTC) - timedelta(seconds=1))

        assert await store.count_active("user-1") == 1
        assert await store.count_active("user-2") == 1
        assert await store.count_active("user-3") == 0

    @pytest.mark.asyncio
    async def test_put_if_below_limit_enforces_cap(self):
        store = InMemoryTicketStore()

        assert await store.put_if_below_limit(
            "t1",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )
        assert not await store.put_if_below_limit(
            "t2",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )
        assert await store.count_active("user-1") == 1

        await store.consume("t1")

        assert await store.put_if_below_limit(
            "t3",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )
        assert await store.count_active("user-1") == 1


class _FakeValkey:
    """Minimal async Valkey stand-in covering the commands the store uses."""

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.ttls: dict[str, int] = {}
        self.expires_at: dict[str, float] = {}
        #: Seconds this server's clock is ahead of the test host's.
        self.clock_ahead = 0.0

    async def time(self):
        now = datetime.now(UTC).timestamp() + self.clock_ahead
        return int(now), int(now % 1 * 1_000_000)

    def _purge_if_expired(self, key: str) -> bool:
        expiry = self.expires_at.get(key)
        if expiry is None or datetime.now(UTC).timestamp() < expiry:
            return False

        self.strings.pop(key, None)
        self.zsets.pop(key, None)
        self.ttls.pop(key, None)
        self.expires_at.pop(key, None)
        return True

    async def set(self, key, value, ex=None):
        self.strings[key] = value
        if ex is not None:
            ttl = int(ex)
            self.ttls[key] = ttl
            self.expires_at[key] = datetime.now(UTC).timestamp() + ttl
        else:
            self.ttls.pop(key, None)
            self.expires_at.pop(key, None)

    async def getdel(self, key):
        if self._purge_if_expired(key):
            return None

        self.ttls.pop(key, None)
        self.expires_at.pop(key, None)
        return self.strings.pop(key, None)

    async def eval(self, script, numkeys, *keys_and_args):
        del script
        assert numkeys == 2
        ticket_key, user_key, payload, ttl_seconds, ticket, max_active, ticket_prefix = (
            keys_and_args
        )
        now_ts = datetime.now(UTC).timestamp()

        await self.zremrangebyscore(user_key, "-inf", now_ts)
        for existing_ticket in await self.zrange(user_key, 0, -1):
            if not await self.exists(f"{ticket_prefix}{existing_ticket}"):
                await self.zrem(user_key, existing_ticket)
        if await self.zcard(user_key) >= int(max_active):
            return 0

        await self.set(ticket_key, payload, ex=int(ttl_seconds))
        await self.zadd(user_key, {ticket: now_ts + int(ttl_seconds)})
        await self.expire(user_key, int(ttl_seconds))
        return 1

    async def exists(self, key):
        if self._purge_if_expired(key):
            return 0
        return 1 if key in self.strings or key in self.zsets else 0

    async def zadd(self, key, mapping):
        self._purge_if_expired(key)
        self.zsets.setdefault(key, {}).update(mapping)

    async def zrange(self, key, start, stop, withscores=False):
        if self._purge_if_expired(key):
            return []
        members = [
            (member, score) if withscores else member
            for member, score in sorted(self.zsets.get(key, {}).items(), key=lambda item: item[1])
        ]
        if stop == -1:
            return members[start:]
        return members[start : stop + 1]

    async def zrem(self, key, member):
        if self._purge_if_expired(key):
            return
        self.zsets.get(key, {}).pop(member, None)

    async def zremrangebyscore(self, key, min_score, max_score):
        if self._purge_if_expired(key):
            return
        zset = self.zsets.get(key, {})
        low = float("-inf") if min_score == "-inf" else float(min_score)
        for member in [m for m, s in zset.items() if low <= s <= float(max_score)]:
            del zset[member]

    async def zcard(self, key):
        if self._purge_if_expired(key):
            return 0
        return len(self.zsets.get(key, {}))

    async def expire(self, key, ttl):
        ttl_int = int(ttl)
        self.ttls[key] = ttl_int
        self.expires_at[key] = datetime.now(UTC).timestamp() + ttl_int


def _valkey_store():
    store = ValkeyTicketStore.__new__(ValkeyTicketStore)
    store._client = _FakeValkey()
    return store


class TestValkeyTicketStore:
    @pytest.mark.asyncio
    async def test_seconds_until_expiry_is_the_first_ticket_to_expire(self):
        store = _valkey_store()
        assert await store.seconds_until_expiry("user-1") is None
        await store.put("t1", _principal(), ttl_seconds=60)
        await store.put("t2", _principal(), ttl_seconds=300)

        wait = await store.seconds_until_expiry("user-1")
        assert wait is not None and 50 < wait <= 60

    @pytest.mark.asyncio
    async def test_seconds_until_expiry_uses_the_clock_of_valkey(self):
        """The admission script scores by Valkey's TIME, so the wait must too."""
        store = _valkey_store()
        store._client.clock_ahead = 1000.0
        seconds, _ = await store._client.time()
        store._client.zsets[_user_index_key("user-1")] = {"t1": float(seconds + 30)}

        wait = await store.seconds_until_expiry("user-1")
        assert wait is not None and 25 < wait <= 30

    @pytest.mark.asyncio
    async def test_put_consume_round_trip(self):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)

        principal = await store.consume("t1")

        assert principal is not None
        assert principal.sub == "user-1"
        assert principal.realm_roles == ["viewer"]
        # Single-use (GETDEL semantics)
        assert await store.consume("t1") is None

    @pytest.mark.asyncio
    async def test_expired_ticket_not_consumable(self):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)
        ticket_key = f"hegemony:bff:ticket:{_ticket_id_and_key('t1')[0]}"
        store._client.expires_at[ticket_key] = datetime.now(UTC).timestamp() - 1

        assert await store.consume("t1") is None
        assert ticket_key not in store._client.strings

    @pytest.mark.asyncio
    async def test_consume_removes_user_index_entry(self):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)
        assert await store.count_active("user-1") == 1

        await store.consume("t1")

        assert await store.count_active("user-1") == 0

    @pytest.mark.asyncio
    async def test_count_active_prunes_expired_index_entries(self):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)
        # Simulate an expired entry in the user index
        user_key = _user_index_key("user-1")
        store._client.zsets[user_key]["t-old"] = datetime.now(UTC).timestamp() - 10

        assert await store.count_active("user-1") == 1
        assert "t-old" not in store._client.zsets[user_key]

    @pytest.mark.asyncio
    async def test_count_active_prunes_missing_ticket_entries(self):
        store = _valkey_store()
        user_key = _user_index_key("user-1")
        store._client.zsets[user_key] = {"t-stale": datetime.now(UTC).timestamp() + 60}

        assert await store.count_active("user-1") == 0
        assert "t-stale" not in store._client.zsets[user_key]

    @pytest.mark.asyncio
    async def test_unknown_ticket_returns_none(self):
        store = _valkey_store()

        assert await store.consume("missing") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("capped", [False, True], ids=["put", "put_if_below_limit"])
    async def test_valkey_holds_neither_the_ticket_nor_the_principal(self, capped: bool):
        """Reading Valkey gives no ticket to redeem, no principal to read, and no user id."""
        store = _valkey_store()
        ticket = "t1-a-ticket-of-256-random-bits"
        if capped:
            assert await store.put_if_below_limit(ticket, _principal(), 60, max_active=5)
        else:
            await store.put(ticket, _principal(), ttl_seconds=60)

        stored = repr((store._client.strings, store._client.zsets))
        assert ticket not in stored
        for value in ("user-1", "alice", "alice@example.com", "viewer", "api-access"):
            assert value not in stored
        assert (await store.consume(ticket)).email == "alice@example.com"

    @pytest.mark.asyncio
    async def test_an_entry_that_does_not_open_is_refused(self):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)
        ticket_key = f"hegemony:bff:ticket:{_ticket_id_and_key('t1')[0]}"
        # Another ticket's entry moved under this ticket's name.
        await store.put("t2", _principal("user-2"), ttl_seconds=60)
        other_key = f"hegemony:bff:ticket:{_ticket_id_and_key('t2')[0]}"
        store._client.strings[ticket_key] = store._client.strings[other_key]

        assert await store.consume("t1") is None

    @pytest.mark.asyncio
    async def test_an_entry_in_the_old_clear_form_is_refused(self):
        """A principal written in clear, as before, is not taken at its word."""
        store = _valkey_store()
        ticket_key = f"hegemony:bff:ticket:{_ticket_id_and_key('t1')[0]}"
        store._client.strings[ticket_key] = _principal_to_json(_principal())

        assert await store.consume("t1") is None

    @pytest.mark.asyncio
    async def test_put_if_below_limit_enforces_cap(self):
        store = _valkey_store()

        assert await store.put_if_below_limit(
            "t1",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )
        assert not await store.put_if_below_limit(
            "t2",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )
        assert await store.count_active("user-1") == 1

    @pytest.mark.asyncio
    async def test_consume_cleanup_failure_does_not_strand_quota_entry(self, monkeypatch, caplog):
        store = _valkey_store()
        await store.put("t1", _principal(), ttl_seconds=60)
        original_zrem = store._client.zrem

        async def broken_zrem(key, member):
            del key, member
            raise RuntimeError("valkey is temporarily unavailable")

        monkeypatch.setattr(store._client, "zrem", broken_zrem)

        with caplog.at_level("WARNING"):
            principal = await store.consume("t1")

        monkeypatch.setattr(store._client, "zrem", original_zrem)

        assert principal is not None
        assert principal.sub == "user-1"
        assert await store.consume("t1") is None
        assert "Failed to remove consumed BFF ticket from user index after GETDEL" in caplog.text
        assert await store.put_if_below_limit(
            "t2",
            _principal(),
            ttl_seconds=60,
            max_active=1,
        )

        user_key = _user_index_key("user-1")
        assert _ticket_id_and_key("t1")[0] not in store._client.zsets[user_key]
        assert await store.count_active("user-1") == 1


def test_the_ticket_script_runs_on_redis_as_well_as_valkey() -> None:
    """The script calls the server through ``redis``, the name both servers have.

    Valkey also calls it ``server``. Redis does not, and refuses the whole script,
    so every ticket request failed with a 503.
    """
    script = ticket_store_module._VALKEY_PUT_IF_BELOW_LIMIT_SCRIPT  # noqa: SLF001
    assert "redis.call(" in script
    assert "server." not in script
