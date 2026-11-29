# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: one request claims an Idempotency-Key, however many arrive at once.

``apps/api/internal_idempotency.py`` claims a key with an insert that does
nothing on conflict, each request on its own session. On PostgreSQL several
requests with one key can run that insert at the same time; exactly one may
win, the others must see the key taken. SQLite, which the rest of the suite
runs on, runs one writer at a time, so the race is not exercised there.
Runs only against the migrated PostgreSQL database
``HEGEMONY_TEST_DATABASE_URL`` names, and skips otherwise.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api import db as db_module, internal_idempotency
from apps.api.models import InternalIdempotencyKey

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)


@pytest_asyncio.fixture
async def key(monkeypatch) -> AsyncIterator[str]:
    """A fresh key, with the middleware's sessions on the PostgreSQL database."""
    engine = create_async_engine(_PG_URL, pool_size=10)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(db_module, "async_session_factory", factory)
    value = f"pg-{uuid4().hex}"
    try:
        yield value
    finally:
        async with factory() as session:
            await session.execute(
                delete(InternalIdempotencyKey).where(InternalIdempotencyKey.key == value)
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_one_of_many_concurrent_claims_wins(key):
    claims = await asyncio.gather(
        *(internal_idempotency._claim("worker", key, "POST", "/internal/x") for _ in range(8))
    )
    assert sorted(isinstance(claim, str) for claim in claims) == [False] * 7 + [True]


@pytest.mark.asyncio
async def test_a_completed_answer_is_replayed_and_a_released_key_is_free(key):
    claim = await internal_idempotency._claim("worker", key, "POST", "/internal/x")
    assert isinstance(claim, str)
    await internal_idempotency._complete("worker", key, claim, 201, "application/json", b'{"ok":1}')

    row = await internal_idempotency._claim("worker", key, "POST", "/internal/x")
    assert isinstance(row, InternalIdempotencyKey)
    assert (row.response_status, row.response_body) == (201, b'{"ok":1}')

    other = f"{key}-released"
    claim = await internal_idempotency._claim("worker", other, "POST", "/internal/x")
    assert isinstance(claim, str)
    await internal_idempotency._release("worker", other, claim)
    claim = await internal_idempotency._claim("worker", other, "POST", "/internal/x")
    assert isinstance(claim, str)
    await internal_idempotency._release("worker", other, claim)


@pytest.mark.asyncio
async def test_a_renewal_just_before_a_takeover_keeps_the_claim(key, monkeypatch):
    """The holder renews after the stale row was read: the takeover must not go through.

    Runs the renewal in its own committed transaction between the read and the
    conditional update, the READ COMMITTED ordering that matters.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    old = datetime.now(UTC) - timedelta(minutes=10)
    async with db_module.async_session_factory() as session:
        session.add(
            InternalIdempotencyKey(
                service="worker",
                key=key,
                method="POST",
                path="/internal/x",
                claim_id="holder",
                created_at=old,
                alive_at=old,
            )
        )
        await session.commit()

    take_over = internal_idempotency._take_over

    async def renewal_first(db, *args, **kwargs):
        async with db_module.async_session_factory() as other:
            await other.execute(
                update(InternalIdempotencyKey)
                .where(InternalIdempotencyKey.key == key)
                .values(alive_at=datetime.now(UTC))
            )
            await other.commit()
        return await take_over(db, *args, **kwargs)

    monkeypatch.setattr(internal_idempotency, "_take_over", renewal_first)
    result = await internal_idempotency._claim("worker", key, "POST", "/internal/x")
    assert isinstance(result, InternalIdempotencyKey)  # answered 503, not admitted
    assert result.claim_id == "holder"


@pytest.mark.asyncio
async def test_a_stale_claim_is_taken_over(key):
    from datetime import UTC, datetime, timedelta

    old = datetime.now(UTC) - timedelta(minutes=10)
    async with db_module.async_session_factory() as session:
        session.add(
            InternalIdempotencyKey(
                service="worker",
                key=key,
                method="POST",
                path="/internal/x",
                claim_id="gone",
                created_at=old,
                alive_at=old,
            )
        )
        await session.commit()
    claim = await internal_idempotency._claim("worker", key, "POST", "/internal/x")
    assert isinstance(claim, str) and claim != "gone"
