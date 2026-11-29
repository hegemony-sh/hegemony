# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for backend-folder collision guards and metadata-only renames.

Generated folders case-fold names ("My Secret" and "my secret" both map to
orgs/default/secrets/my-secret), so creates must reject a folder another secret
already manages, and must never write over unmanaged backend data. Renames are
metadata-only: the folder never moves, so existing {{ secret('...') }} references
keep resolving and claimed/custom folders stay safe.

Fixture style mirrors ``tests/api/test_secrets_claim.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.auth import Principal
from apps.api.models import Base, Secret, SecretBackend
from apps.api.routers import secrets as secrets_router
from apps.api.schemas import SecretCreate, SecretUpdate
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Create an in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


class _FakeStoreClient:
    """In-memory secret store recording all calls."""

    def __init__(self, data: dict[str, dict[str, str]] | None = None) -> None:
        self.data = dict(data or {})
        self.writes: list[tuple[str, dict[str, str]]] = []
        self.deletes: list[str] = []

    def read(self, path: str):
        return self.data.get(path)

    def write(self, path: str, values: dict[str, str]) -> None:
        self.writes.append((path, dict(values)))
        self.data[path] = dict(values)

    def delete(self, path: str) -> None:
        self.deletes.append(path)
        self.data.pop(path, None)


def _async_client(client: Any):
    async def _get(_db, _backend):
        return client

    return _get


def _backend_row(*, enabled: bool = True, read_only: bool = False) -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme="vault",
        name="Folder Test Backend",
        type="vault",
        is_default=False,
        enabled=enabled,
        read_only=read_only,
        config={},
    )


# --- create-time folder collision guards --------------------------------------------------


@pytest.mark.asyncio
async def test_create_rejects_folder_collision_from_case_folded_names(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """ "My Secret" and "my secret" are distinct names but map to the same folder."""
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeStoreClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    await secrets_router.create_secret(
        SecretCreate(name="My Secret", backend_id=backend.id, values={"k": "v1"}),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            SecretCreate(name="my secret", backend_id=backend.id, values={"k": "v2"}),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
    assert exc_info.value.status_code == 400
    assert "already manages" in str(exc_info.value.detail)
    # The first secret's data was never overwritten.
    assert client.data["orgs/default/secrets/my-secret"] == {"k": "v1"}


@pytest.mark.asyncio
async def test_create_rejects_write_over_unmanaged_backend_data(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """A non-claim create must not clobber data Hegemony does not manage."""
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeStoreClient(data={"team/app/creds": {"password": "pre-existing"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.create_secret(
            SecretCreate(
                name="app-creds",
                backend_id=backend.id,
                folder="team/app/creds",
                values={"password": "new"},
            ),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
    assert exc_info.value.status_code == 409
    assert client.writes == []
    assert client.data["team/app/creds"] == {"password": "pre-existing"}


@pytest.mark.asyncio
async def test_create_still_writes_to_vacant_folder(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    await db_session.commit()

    client = _FakeStoreClient()
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    created = await secrets_router.create_secret(
        SecretCreate(name="fresh-secret", backend_id=backend.id, values={"k": "v"}),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )
    assert created.folder == "orgs/default/secrets/fresh-secret"
    assert created.claimed is False
    assert client.writes == [("orgs/default/secrets/fresh-secret", {"k": "v"})]


# --- metadata-only rename ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rename_keeps_folder_and_never_touches_backend(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="old-name",
            backend_id=backend.id,
            folder="orgs/default/secrets/old-name",
            claimed=False,
        )
    )
    await db_session.commit()

    async def _fail(_db, _backend):  # rename must not build a backend client at all
        raise AssertionError("rename must not touch the backend")

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _fail)

    row = (await db_session.execute(select(Secret).where(Secret.name == "old-name"))).scalar_one()
    updated = await secrets_router.update_secret(
        row.id, SecretUpdate(name="New Name"), mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert updated.name == "New Name"
    # References embed the folder; it must survive the rename untouched.
    assert updated.folder == "orgs/default/secrets/old-name"


@pytest.mark.asyncio
async def test_rename_claimed_secret_on_read_only_disabled_backend(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """Claimed secrets on frozen backends stay renameable: rename is metadata-only."""
    backend = _backend_row(enabled=False, read_only=True)
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="claimed-secret",
            backend_id=backend.id,
            folder="Engineering Team/db password",
            claimed=True,
        )
    )
    await db_session.commit()

    async def _fail(_db, _backend):
        raise AssertionError("rename must not touch the backend")

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _fail)

    row = (
        await db_session.execute(select(Secret).where(Secret.name == "claimed-secret"))
    ).scalar_one()
    updated = await secrets_router.update_secret(
        row.id,
        SecretUpdate(name="claimed-secret-renamed"),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )

    assert updated.name == "claimed-secret-renamed"
    assert updated.folder == "Engineering Team/db password"
    assert updated.claimed is True


@pytest.mark.asyncio
async def test_rename_to_duplicate_name_is_rejected(
    db_session: AsyncSession, mock_principal: Principal
):
    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="first",
            backend_id=backend.id,
            folder="orgs/default/secrets/first",
        )
    )
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="second",
            backend_id=backend.id,
            folder="orgs/default/secrets/second",
        )
    )
    await db_session.commit()

    row = (await db_session.execute(select(Secret).where(Secret.name == "second"))).scalar_one()
    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.update_secret(
            row.id, SecretUpdate(name="first"), mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400


# --- key deletion via update ---------------------------------------------------------------


def _secret_row(backend: SecretBackend, *, name: str = "kv-secret") -> Secret:
    return Secret(
        id=uuid4(),
        org_id=None,
        name=name,
        backend_id=backend.id,
        folder=f"orgs/default/secrets/{name}",
        claimed=False,
    )


@pytest.mark.asyncio
async def test_update_delete_keys_removes_keys_from_backend(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    row = _secret_row(backend)
    db_session.add_all([backend, row])
    await db_session.commit()

    client = _FakeStoreClient(data={row.folder: {"password": "x", "old_token": "y"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    await secrets_router.update_secret(
        row.id, SecretUpdate(delete_keys=["old_token"]), mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert client.data[row.folder] == {"password": "x"}
    await db_session.refresh(row)
    # Key removal is not a rotation.
    assert row.last_rotated_at is None


@pytest.mark.asyncio
async def test_update_and_delete_hold_the_path_steps_write_too(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    row = _secret_row(backend, name="locked-secret")
    db_session.add_all([backend, row])
    await db_session.commit()
    backend_id, row_id, folder = backend.id, row.id, row.folder

    client = _FakeStoreClient(data={folder: {"password": "old"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))
    held: list[tuple[Any, str, int, int]] = []

    async def _lock(_db, locked_backend_id, locked_folder):
        held.append((locked_backend_id, locked_folder, len(client.writes), len(client.deletes)))

    monkeypatch.setattr(secrets_router, "lock_backend_path", _lock)

    await secrets_router.update_secret(
        row_id,
        SecretUpdate(values={"password": "new"}),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )
    await secrets_router.delete_secret(row_id, mock_principal, DEFAULT_ORG_CTX, db_session)

    # Each before its backend call: a step's replacement never interleaves with them.
    assert held == [(backend_id, folder, 0, 0), (backend_id, folder, 1, 0)]
    assert client.deletes == [folder]


@pytest.mark.asyncio
async def test_update_values_and_delete_keys_in_one_request(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    row = _secret_row(backend, name="combo-secret")
    db_session.add_all([backend, row])
    await db_session.commit()

    client = _FakeStoreClient(data={row.folder: {"password": "old", "legacy": "y"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    await secrets_router.update_secret(
        row.id,
        SecretUpdate(values={"password": "new"}, delete_keys=["legacy"]),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )

    assert client.data[row.folder] == {"password": "new"}
    await db_session.refresh(row)
    assert row.last_rotated_at is not None


@pytest.mark.asyncio
async def test_update_delete_keys_rejects_missing_key(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    row = _secret_row(backend, name="missing-key-secret")
    db_session.add_all([backend, row])
    await db_session.commit()

    client = _FakeStoreClient(data={row.folder: {"password": "x"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.update_secret(
            row.id, SecretUpdate(delete_keys=["nope"]), mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 400
    assert "nope" in str(exc_info.value.detail)
    assert client.writes == []


@pytest.mark.asyncio
async def test_update_delete_keys_rejects_removing_all_keys(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    backend = _backend_row()
    row = _secret_row(backend, name="last-key-secret")
    db_session.add_all([backend, row])
    await db_session.commit()

    client = _FakeStoreClient(data={row.folder: {"password": "x"}})
    monkeypatch.setattr(secrets_router, "get_backend_client_for", _async_client(client))

    with pytest.raises(HTTPException) as exc_info:
        await secrets_router.update_secret(
            row.id,
            SecretUpdate(delete_keys=["password"]),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
    assert exc_info.value.status_code == 400
    assert "delete the secret instead" in str(exc_info.value.detail)
    assert client.writes == []


def test_update_schema_rejects_key_in_both_values_and_delete_keys():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="both values and delete_keys"):
        SecretUpdate(values={"password": "x"}, delete_keys=["password"])


@pytest.mark.asyncio
async def test_no_changes_agrees_with_the_snapshots_the_entry_carries(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    """A PATCH repeating the current description changed nothing, and must say so.

    ``no_changes`` used to be derived from whether a field was *present* in the
    request, so an entry could claim a change while carrying two identical
    snapshots — a record contradicting itself.
    """
    from apps.api.models import AuditLog

    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="stable",
            description="unchanged",
            backend_id=backend.id,
            folder="orgs/default/secrets/stable",
            claimed=False,
        )
    )
    await db_session.commit()

    async def _fail(_db, _backend):
        raise AssertionError("a metadata-only update must not touch the backend")

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _fail)

    row = (await db_session.execute(select(Secret).where(Secret.name == "stable"))).scalar_one()
    await secrets_router.update_secret(
        row.id,
        SecretUpdate(description="unchanged"),
        mock_principal,
        DEFAULT_ORG_CTX,
        db_session,
    )

    entry = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_type == "secret"))
    ).scalar_one()
    details = entry.details_json
    assert details["before"] == details["after"]
    assert details["no_changes"] is True, "the entry claimed a change its snapshots deny"


@pytest.mark.asyncio
async def test_a_real_edit_is_still_reported_as_a_change(
    db_session: AsyncSession, mock_principal: Principal, monkeypatch
):
    from apps.api.models import AuditLog

    backend = _backend_row()
    db_session.add(backend)
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=None,
            name="edited",
            description="before",
            backend_id=backend.id,
            folder="orgs/default/secrets/edited",
            claimed=False,
        )
    )
    await db_session.commit()

    async def _fail(_db, _backend):
        raise AssertionError("a metadata-only update must not touch the backend")

    monkeypatch.setattr(secrets_router, "get_backend_client_for", _fail)

    row = (await db_session.execute(select(Secret).where(Secret.name == "edited"))).scalar_one()
    await secrets_router.update_secret(
        row.id, SecretUpdate(description="after"), mock_principal, DEFAULT_ORG_CTX, db_session
    )

    entry = (
        await db_session.execute(select(AuditLog).where(AuditLog.resource_type == "secret"))
    ).scalar_one()
    assert entry.details_json["no_changes"] is False
    assert entry.details_json["changes"] == {"description": {"from": "before", "to": "after"}}
