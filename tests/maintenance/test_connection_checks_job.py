# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The connection_checks job: what it tests, and what it keeps of the outcome."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import FileRepository, SecretBackend
from apps.api.services import connection_checks, secret_clients
from apps.api.services.maintenance.jobs.connection_checks import run
from apps.api.services.storage import StorageConnectionTestOutcome
from apps.api.tenancy import DEFAULT_ORG_ID

pytest_plugins = ["tests.conftest_db"]

NOW = datetime.now(UTC)


def _backend(tag: str, **values: Any) -> SecretBackend:
    return SecretBackend(tag=tag, scheme=tag, name=tag, type="vault", config={}, **values)


def _repository(name: str, **values: Any) -> FileRepository:
    return FileRepository(
        org_id=DEFAULT_ORG_ID,
        name=name,
        kind="s3",
        endpoint_url="https://s3.example",
        bucket=name,
        prefix="files",
        config={},
        **values,
    )


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What each service answers, by tag or bucket: None passes, a text fails.

    A callable runs instead. ``tested`` lists what was reached.
    """
    answers: dict[str, Any] = {"tested": []}

    async def client_for(_db: AsyncSession, backend: SecretBackend) -> Any:
        def test() -> None:
            answers["tested"].append(backend.tag)
            if answers[backend.tag] is not None:
                raise RuntimeError(answers[backend.tag])

        return SimpleNamespace(test=test)

    async def resolve(_db: AsyncSession, _repository: FileRepository) -> object:
        return object()

    async def test_connection(repository: FileRepository, _conn: object) -> Any:
        answers["tested"].append(repository.bucket)
        answer = answers[repository.bucket]
        if callable(answer):
            answer = await answer()
        return StorageConnectionTestOutcome(ok=answer is None, message=answer)

    monkeypatch.setattr(secret_clients, "get_backend_client_for", client_for)
    monkeypatch.setattr(connection_checks, "resolve_repository_connection", resolve)
    monkeypatch.setattr(
        connection_checks,
        "get_storage_kind",
        lambda _kind: SimpleNamespace(test_connection=test_connection),
    )
    return answers


@pytest.mark.asyncio
async def test_due_connections_are_tested_and_the_outcome_kept(
    db_session: AsyncSession, services: dict[str, Any]
) -> None:
    edited = NOW - timedelta(days=9)
    due = NOW - timedelta(hours=1)
    recent = NOW - timedelta(minutes=1)
    rows: dict[str, Any] = {
        "works": _backend("works", last_tested_at=due, last_test_ok=False, last_test_error="old"),
        "broken": _backend("broken", updated_at=edited),
        "off": _backend("off", enabled=False),
        "fresh": _backend("fresh", last_tested_at=recent, last_test_ok=True),
        "bucket": _repository("bucket"),
        "expired": _repository("expired", last_tested_at=due, last_test_ok=True),
    }
    db_session.add_all(rows.values())
    await db_session.commit()
    services |= {"works": None, "broken": "token expired", "bucket": None, "expired": "denied"}

    result = await run(db_session, NOW)

    assert sorted(services["tested"]) == ["broken", "bucket", "expired", "works"]
    assert (result.scanned, result.affected, result.notes["failing"]) == (4, 4, 2)
    for row in rows.values():
        await db_session.refresh(row)
    kept = {name: (row.last_test_ok, row.last_test_error) for name, row in rows.items()}
    assert kept == {
        "works": (True, None),
        "broken": (False, "token expired"),
        "off": (None, None),
        "fresh": (True, None),
        "bucket": (True, None),
        "expired": (False, "denied"),
    }
    assert rows["bucket"].last_connected_at is not None
    assert rows["expired"].last_connected_at is None
    # A test is not an edit of the backend.
    assert rows["broken"].updated_at.replace(tzinfo=UTC) == edited

    # Nothing is due again until the interval has passed.
    services["tested"].clear()
    await run(db_session, NOW + timedelta(seconds=60))
    assert services["tested"] == []


@pytest.mark.asyncio
async def test_an_outcome_of_settings_changed_meanwhile_is_dropped(
    db_session: AsyncSession, services: dict[str, Any]
) -> None:
    repository = _repository("bucket", last_tested_at=NOW - timedelta(days=1))
    other = _repository("other", last_tested_at=NOW - timedelta(hours=1))
    db_session.add_all([repository, other])
    await db_session.commit()

    async def moved_during_the_test() -> str:
        await db_session.execute(
            update(FileRepository)
            .where(FileRepository.name == "bucket")
            .values(endpoint_url="https://new.example", last_tested_at=None)
            .execution_options(synchronize_session=False)
        )
        return "denied"

    services |= {"bucket": moved_during_the_test, "other": None}
    result = await run(db_session, NOW)

    assert (result.scanned, result.affected) == (2, 1)
    await db_session.refresh(repository)
    await db_session.refresh(other)
    assert (repository.last_tested_at, repository.last_test_ok) == (None, None)
    assert other.last_test_ok is True


@pytest.mark.asyncio
async def test_changing_what_was_tested_forgets_the_outcome(db_session: AsyncSession) -> None:
    tested = {"last_tested_at": NOW, "last_test_ok": False, "last_test_error": "denied"}
    rows = (_backend("vault", **tested), _repository("bucket", **tested))
    db_session.add_all(rows)
    await db_session.commit()

    for row in rows:
        row.name = "renamed"
        row.config = dict(row.config)
        await db_session.commit()
        assert row.last_test_ok is False

        row.config = {"region": "eu"}
        await db_session.commit()
        assert (row.last_tested_at, row.last_test_ok, row.last_test_error) == (None, None, None)
