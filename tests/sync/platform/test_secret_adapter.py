# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import Secret, SecretBackend
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.secret import (
    SecretAdapter,
    run_secret_backend_syncs,
)
from tests.tenancy_helpers import org_context_vars


def _vault_backend() -> SecretBackend:
    return SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )


class _FakeBackendClient:
    def __init__(self, initial_data: dict[str, dict[str, object] | None]):
        self._data = dict(initial_data)
        self.write_calls: list[tuple[str, dict[str, object]]] = []

    def read(self, path: str):
        return self._data.get(path)

    def write(self, path: str, values: dict[str, object]) -> None:
        self.write_calls.append((path, dict(values)))
        self._data[path] = dict(values)


class _FailingBackendClient:
    def read(self, path: str):
        raise RuntimeError(f"backend unavailable for {path}")

    def write(self, path: str, values: dict[str, object]) -> None:
        raise AssertionError("write should not be reached")


async def _commit_and_run_secret_backend_syncs(db_session, actions):
    await db_session.commit()
    return await run_secret_backend_syncs(db_session, actions or [])


@pytest.mark.asyncio
async def test_secret_adapter_missing_secret_with_keys_initializes_backend_stubs_and_preserves_values(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    db_session.add(backend)
    await db_session.commit()

    folder = "orgs/default/secrets/new-secret"
    fake_client = _FakeBackendClient({folder: {"existing": "keep-me"}})

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="new-secret",
        payload={
            "name": "new-secret",
            "backend_ref": "vault_sync",
            "folder": folder,
            "keys": [" new_b ", "existing", "new_a", "new_b", ""],
        },
    )
    assert fake_client.write_calls == []

    results = await _commit_and_run_secret_backend_syncs(db_session, actions)
    await db_session.commit()
    assert [result.wrote for result in results] == [True]

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "new-secret"))
    ).scalar_one_or_none()
    assert created is not None
    assert created.backend_id == backend.id
    assert created.folder == folder

    assert fake_client.write_calls == [
        (
            folder,
            {
                "existing": "keep-me",
                "new_a": "",
                "new_b": "",
            },
        )
    ]


@pytest.mark.asyncio
async def test_secret_adapter_missing_secret_with_values_uses_default_backend(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_default",
        scheme="vault",
        name="Default Vault",
        type="vault_kv2",
        enabled=True,
        is_default=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    db_session.add(backend)
    await db_session.commit()

    folder = "orgs/default/secrets/demo/default-import"
    fake_client = _FakeBackendClient({})

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="default-import",
        payload={
            "name": "default-import",
            "folder": folder,
            "values": {"username": "demo", "password": "synthetic-password"},
        },
    )
    assert fake_client.write_calls == []
    await db_session.commit()

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "default-import"))
    ).scalar_one()
    assert created.backend_id == backend.id
    assert created.folder == folder
    assert created.last_rotated_at is None

    results = await run_secret_backend_syncs(db_session, actions or [])
    await db_session.commit()
    await db_session.refresh(created)
    assert [result.wrote for result in results] == [True]
    assert created.last_rotated_at is not None
    assert fake_client.write_calls == [
        (folder, {"username": "demo", "password": "synthetic-password"})
    ]


@pytest.mark.asyncio
async def test_secret_adapter_existing_secret_with_keys_updates_metadata_and_backend_keys(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    existing = Secret(
        id=uuid4(),
        name="existing-secret",
        description="old description",
        backend_id=backend.id,
        folder="orgs/default/secrets/old-folder",
    )
    db_session.add_all([backend, existing])
    await db_session.commit()

    fake_client = _FakeBackendClient({"orgs/default/secrets/new-folder": {"api_key": "keep-me"}})

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="existing-secret",
        payload={
            "name": "existing-secret",
            "backend_ref": "vault_sync",
            "folder": "orgs/default/secrets/new-folder",
            "description": "updated description",
            "keys": ["api_key", "new_key"],
        },
    )
    assert fake_client.write_calls == []

    results = await _commit_and_run_secret_backend_syncs(db_session, actions)
    await db_session.commit()
    assert [result.wrote for result in results] == [True]

    updated = (
        await db_session.execute(select(Secret).where(Secret.name == "existing-secret"))
    ).scalar_one()

    assert fake_client.write_calls == [
        (
            "orgs/default/secrets/new-folder",
            {
                "api_key": "keep-me",
                "new_key": "",
            },
        )
    ]
    assert updated.description == "updated description"
    assert updated.folder == "orgs/default/secrets/new-folder"
    assert updated.backend_id == backend.id


@pytest.mark.asyncio
async def test_secret_adapter_existing_secret_with_values_merges_backend_values(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    existing = Secret(
        id=uuid4(),
        name="existing-secret",
        description="old description",
        backend_id=backend.id,
        folder="orgs/default/secrets/existing-secret",
    )
    db_session.add_all([backend, existing])
    await db_session.commit()

    fake_client = _FakeBackendClient(
        {"orgs/default/secrets/existing-secret": {"username": "keep-me"}}
    )

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="existing-secret",
        payload={
            "name": "existing-secret",
            "backend_ref": "vault_sync",
            "description": "updated description",
            "values": {"password": "synthetic-password"},
        },
    )
    assert fake_client.write_calls == []

    results = await _commit_and_run_secret_backend_syncs(db_session, actions)
    await db_session.commit()
    assert [result.wrote for result in results] == [True]

    updated = (
        await db_session.execute(select(Secret).where(Secret.name == "existing-secret"))
    ).scalar_one()

    assert fake_client.write_calls == [
        (
            "orgs/default/secrets/existing-secret",
            {"username": "keep-me", "password": "synthetic-password"},
        )
    ]
    assert updated.description == "updated description"
    assert updated.last_rotated_at is not None


@pytest.mark.asyncio
async def test_secret_adapter_existing_secret_with_same_values_preserves_rotation_timestamp(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    rotated_at = datetime(2026, 1, 2, 3, 4, 5)
    existing = Secret(
        id=uuid4(),
        name="existing-secret",
        description="old description",
        backend_id=backend.id,
        folder="orgs/default/secrets/existing-secret",
        last_rotated_at=rotated_at,
    )
    db_session.add_all([backend, existing])
    await db_session.commit()

    fake_client = _FakeBackendClient(
        {"orgs/default/secrets/existing-secret": {"password": "synthetic-password"}}
    )

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="existing-secret",
        payload={
            "name": "existing-secret",
            "backend_ref": "vault_sync",
            "values": {"password": "synthetic-password"},
        },
    )

    results = await _commit_and_run_secret_backend_syncs(db_session, actions)
    await db_session.commit()
    await db_session.refresh(existing)

    assert [result.wrote for result in results] == [False]
    assert fake_client.write_calls == []
    assert existing.last_rotated_at == rotated_at


@pytest.mark.asyncio
async def test_secret_adapter_backend_read_failure_is_backend_unavailable(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    db_session.add(backend)
    await db_session.commit()

    from apps.api.services import secret_clients

    monkeypatch.setattr(
        secret_clients, "get_backend_client", lambda _backend, **_kw: _FailingBackendClient()
    )

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="new-secret",
        payload={
            "name": "new-secret",
            "backend_ref": "vault_sync",
            "folder": "orgs/default/secrets/new-secret",
            "keys": ["api_key"],
        },
    )
    await db_session.commit()

    with pytest.raises(PlatformSyncError) as excinfo:
        await run_secret_backend_syncs(db_session, actions or [])

    assert excinfo.value.code == "SECRET_BACKEND_UNAVAILABLE"


@pytest.mark.asyncio
async def test_secret_adapter_missing_secret_with_keys_requires_usable_backend_client(
    db_session,
    monkeypatch,
):
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    db_session.add(backend)
    await db_session.commit()

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: None)

    adapter = SecretAdapter()
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="new-secret",
        payload={
            "name": "new-secret",
            "backend_ref": "vault_sync",
            "folder": "orgs/default/secrets/new-secret",
            "keys": ["api_key"],
        },
    )
    await db_session.commit()

    with pytest.raises(PlatformSyncError) as excinfo:
        await run_secret_backend_syncs(db_session, actions or [])

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "new-secret"))
    ).scalar_one()
    assert created.backend_id == backend.id


@pytest.mark.asyncio
async def test_secret_adapter_rejects_payload_name_mismatch(db_session) -> None:
    adapter = SecretAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="manifest-secret",
            payload={"name": "payload-secret"},
        )

    assert excinfo.value.code == "BUNDLE_INVALID"
    created = (
        await db_session.execute(select(Secret).where(Secret.name == "payload-secret"))
    ).scalar_one_or_none()
    assert created is None


@pytest.mark.asyncio
async def test_secret_adapter_rejects_unresolved_backend_selector_without_clearing_link(
    db_session,
) -> None:
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    existing = Secret(
        id=uuid4(),
        name="existing-secret",
        backend_id=backend.id,
        folder="orgs/default/secrets/existing-secret",
    )
    db_session.add_all([backend, existing])
    await db_session.commit()

    adapter = SecretAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="existing-secret",
            payload={"name": "existing-secret", "backend_ref": "missing_backend"},
        )

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    await db_session.refresh(existing)
    assert existing.backend_id == backend.id


@pytest.mark.asyncio
async def test_secret_adapter_round_trips_claimed_flag(db_session) -> None:
    """``claimed`` must survive export/import: a later delete of a claimed secret is
    metadata-only, so dropping the flag on sync would turn it back into a
    backend-data-destroying delete."""
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_sync",
        scheme="vault",
        name="Vault Sync",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200", "kv_mount": "hegemony"},
    )
    claimed_secret = Secret(
        id=uuid4(),
        name="claimed-secret",
        backend_id=backend.id,
        folder="Engineering/database",
        claimed=True,
    )
    db_session.add_all([backend, claimed_secret])
    await db_session.commit()

    adapter = SecretAdapter()

    exports = await adapter.export_items(db_session)
    payload = next(item.payload for item in exports if item.natural_key == "claimed-secret")
    assert payload["claimed"] is True
    # The export payload must validate against the adapter's import model.
    adapter.payload_model().model_validate(payload)

    # Importing a claimed payload for a new row registers it as claimed.
    await adapter.apply_upsert(
        db_session,
        natural_key="imported-claim",
        payload={
            "name": "imported-claim",
            "backend_ref": "vault_sync",
            "folder": "Engineering/other",
            "claimed": True,
        },
    )
    await db_session.commit()
    imported = (
        await db_session.execute(select(Secret).where(Secret.name == "imported-claim"))
    ).scalar_one()
    assert imported.claimed is True

    # Updating an existing row keeps its flag when the payload omits it.
    await adapter.apply_upsert(
        db_session,
        natural_key="claimed-secret",
        payload={
            "name": "claimed-secret",
            "backend_ref": "vault_sync",
            "folder": "Engineering/database",
        },
    )
    await db_session.commit()
    await db_session.refresh(claimed_secret)
    assert claimed_secret.claimed is True


@pytest.mark.asyncio
async def test_secret_adapter_rejects_traversal_folder(db_session) -> None:
    adapter = SecretAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="sneaky-secret",
            payload={"name": "sneaky-secret", "folder": "../outside/path"},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "traversal" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_secret_adapter_refuses_writes_to_read_only_backend(db_session, monkeypatch) -> None:
    """The admin read_only flag applies to sync imports; only actual writes are blocked
    (an import matching current backend state stays a no-op)."""
    backend = SecretBackend(
        id=uuid4(),
        tag="vault_ro",
        scheme="vault_ro",
        name="Read-only Vault",
        type="vault_kv2",
        enabled=True,
        read_only=True,
        config={"address": "http://vault:8200"},
    )
    db_session.add(backend)
    await db_session.commit()

    folder = "orgs/default/secrets/frozen"
    fake_client = _FakeBackendClient({folder: {"existing": "value"}})

    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()

    # A no-op import (values already match) passes even on a read-only backend.
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="frozen",
        payload={
            "name": "frozen",
            "backend_ref": "vault_ro",
            "folder": folder,
            "values": {"existing": "value"},
        },
    )
    results = await _commit_and_run_secret_backend_syncs(db_session, actions)
    assert [result.wrote for result in results] == [False]
    assert fake_client.write_calls == []

    # A changing import is refused before any write reaches the backend.
    actions = await adapter.apply_upsert(
        db_session,
        natural_key="frozen",
        payload={
            "name": "frozen",
            "backend_ref": "vault_ro",
            "folder": folder,
            "values": {"existing": "rotated"},
        },
    )
    await db_session.commit()
    with pytest.raises(PlatformSyncError) as excinfo:
        await run_secret_backend_syncs(db_session, actions or [])
    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "read-only" in str(excinfo.value.detail)
    assert fake_client.write_calls == []


@pytest.mark.asyncio
async def test_secret_adapter_rejects_foreign_org_folder_when_bound(db_session, default_org):
    """Import bound to one org cannot write a secret into another org's
    ``orgs/<slug>/`` Vault namespace (shared backends are cross-tenant, so the
    prefix is the boundary). Confinement runs before any backend I/O."""
    db_session.add(_vault_backend())
    await db_session.commit()

    adapter = SecretAdapter()
    with org_context_vars(default_org.id):  # active org == "default"
        with pytest.raises(PlatformSyncError, match="another organization"):
            await adapter.apply_upsert(
                db_session,
                natural_key="smuggled",
                payload={
                    "name": "smuggled",
                    "backend_ref": "vault_sync",
                    "folder": "orgs/other-tenant/secrets/prod-db",
                    "keys": ["k"],
                },
            )


@pytest.mark.asyncio
async def test_secret_adapter_rejects_a_folder_outside_orgs_for_another_org(
    db_session, default_org, second_org
):
    """Paths outside ``orgs/`` belong to the default organization, so an
    import bound to another organization cannot put a secret there."""
    db_session.add(_vault_backend())
    await db_session.commit()

    adapter = SecretAdapter()
    with org_context_vars(second_org.id):
        with pytest.raises(PlatformSyncError, match="belongs to the default organization"):
            await adapter.apply_upsert(
                db_session,
                natural_key="smuggled",
                payload={
                    "name": "smuggled",
                    "backend_ref": "vault_sync",
                    "folder": "legacy/prod-db",
                    "keys": ["k"],
                },
            )


@pytest.mark.asyncio
async def test_secret_adapter_allows_a_folder_outside_orgs_for_the_default_org(
    db_session, default_org, monkeypatch
):
    db_session.add(_vault_backend())
    await db_session.commit()

    folder = "legacy/prod-db"
    fake_client = _FakeBackendClient({folder: {}})
    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    with org_context_vars(default_org.id):
        await adapter.apply_upsert(
            db_session,
            natural_key="legacy",
            payload={
                "name": "legacy",
                "backend_ref": "vault_sync",
                "folder": folder,
                "keys": ["k"],
            },
        )
    await db_session.commit()

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "legacy"))
    ).scalar_one_or_none()
    assert created is not None
    assert created.folder == folder


@pytest.mark.asyncio
async def test_secret_adapter_allows_own_org_folder_when_bound(
    db_session, default_org, monkeypatch
):
    """The confinement does not over-reject: a folder under the import's own
    org namespace is accepted."""
    db_session.add(_vault_backend())
    await db_session.commit()

    folder = "orgs/default/secrets/mine"
    fake_client = _FakeBackendClient({folder: {}})
    from apps.api.services import secret_clients

    monkeypatch.setattr(secret_clients, "get_backend_client", lambda _backend, **_kw: fake_client)

    adapter = SecretAdapter()
    with org_context_vars(default_org.id):
        await adapter.apply_upsert(
            db_session,
            natural_key="mine",
            payload={
                "name": "mine",
                "backend_ref": "vault_sync",
                "folder": folder,
                "keys": ["k"],
            },
        )
    await db_session.commit()

    created = (
        await db_session.execute(select(Secret).where(Secret.name == "mine"))
    ).scalar_one_or_none()
    assert created is not None
    assert created.folder == folder
