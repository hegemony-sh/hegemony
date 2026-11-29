# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.services.sync._shared.locks import operation_lock, try_xact_lock


class _FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one(self) -> object:
        return self._value


class _FakeBind:
    def __init__(self, dialect_name: str) -> None:
        self.dialect = type("Dialect", (), {"name": dialect_name})


class _FakeSession:
    def __init__(self, dialect_name: str, results: list[object]) -> None:
        self._bind = _FakeBind(dialect_name)
        self._results = list(results)
        self.executed: list[str] = []

    def get_bind(self):
        return self._bind

    async def execute(self, statement, params=None):
        self.executed.append(str(statement))
        value = self._results.pop(0)
        return _FakeResult(value)


@pytest.mark.asyncio
async def test_try_xact_lock_non_postgres_is_noop_true() -> None:
    db = _FakeSession("sqlite", [])
    assert await try_xact_lock(cast(AsyncSession, db), "k") is True
    assert db.executed == []


@pytest.mark.asyncio
async def test_try_xact_lock_postgres_uses_hashtextextended() -> None:
    db = _FakeSession("postgresql", [True])
    assert await try_xact_lock(cast(AsyncSession, db), "k") is True
    assert "pg_try_advisory_xact_lock(hashtextextended(:key, 0))" in db.executed[0]


@pytest.mark.asyncio
async def test_operation_lock_non_postgres_yields_true() -> None:
    db = _FakeSession("sqlite", [])
    async with operation_lock(cast(AsyncSession, db), "k") as acquired:
        assert acquired is True
    assert db.executed == []


@pytest.mark.asyncio
async def test_operation_lock_postgres_not_acquired_does_not_unlock() -> None:
    db = _FakeSession("postgresql", [False])
    async with operation_lock(cast(AsyncSession, db), "k") as acquired:
        assert acquired is False

    assert len(db.executed) == 1
    assert "pg_try_advisory_xact_lock(hashtextextended(:key, 0))" in db.executed[0]


@pytest.mark.asyncio
async def test_operation_lock_postgres_uses_xact_lock_on_success() -> None:
    db = _FakeSession("postgresql", [True])
    async with operation_lock(cast(AsyncSession, db), "k") as acquired:
        assert acquired is True

    assert len(db.executed) == 1
    assert "pg_try_advisory_xact_lock(hashtextextended(:key, 0))" in db.executed[0]


@pytest.mark.asyncio
async def test_operation_lock_postgres_no_explicit_unlock_on_exception() -> None:
    db = _FakeSession("postgresql", [True])

    with pytest.raises(RuntimeError, match="boom"):
        async with operation_lock(cast(AsyncSession, db), "k") as acquired:
            assert acquired is True
            raise RuntimeError("boom")

    assert len(db.executed) == 1
    assert "pg_try_advisory_xact_lock(hashtextextended(:key, 0))" in db.executed[0]
