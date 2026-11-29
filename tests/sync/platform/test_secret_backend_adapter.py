# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secret-backend adapter validation parity with the settings API.

Platform-sync bundles must not bypass the invariants the settings endpoints enforce:
no plaintext credentials in configs, no reserved or duplicate schemes, tier-0
reference rules, and the admin ``read_only`` flag must survive export/import.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import SecretBackend
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.secret_backend import SecretBackendAdapter


def _backend_row(**overrides) -> SecretBackend:
    defaults = dict(
        id=uuid4(),
        tag=f"tag_{uuid4().hex[:8]}",
        scheme=f"scheme_{uuid4().hex[:8]}",
        name="Existing Backend",
        type="vault_kv2",
        enabled=True,
        config={"address": "http://vault:8200"},
    )
    defaults.update(overrides)
    return SecretBackend(**defaults)


@pytest.mark.asyncio
async def test_backend_adapter_rejects_plaintext_sensitive_field(db_session) -> None:
    adapter = SecretBackendAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="vault_plain",
            payload={
                "tag": "vault_plain",
                "scheme": "vault_plain",
                "type": "vault_kv2",
                "config": {"address": "http://vault:8200", "token": "hvs.plaintext-token"},
            },
        )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "token" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_backend_adapter_rejects_reserved_scheme(db_session) -> None:
    adapter = SecretBackendAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="sneaky",
            payload={"tag": "sneaky", "scheme": "env", "type": "vault_kv2", "config": {}},
        )
    assert excinfo.value.code == "BUNDLE_INVALID"
    assert "reserved" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_backend_adapter_rejects_duplicate_scheme(db_session) -> None:
    existing = _backend_row(scheme="shared_scheme")
    db_session.add(existing)
    await db_session.commit()

    adapter = SecretBackendAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="other_tag",
            payload={
                "tag": "other_tag",
                "scheme": "shared_scheme",
                "type": "vault_kv2",
                "config": {},
            },
        )
    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "already in use" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_backend_adapter_allows_updating_own_scheme(db_session) -> None:
    """The uniqueness check must exclude the row being updated."""
    existing = _backend_row(tag="self_update", scheme="self_scheme")
    db_session.add(existing)
    await db_session.commit()

    adapter = SecretBackendAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="self_update",
        payload={
            "tag": "self_update",
            "scheme": "self_scheme",
            "type": "vault_kv2",
            "name": "Renamed",
            "config": {"address": "http://vault:8200"},
        },
    )
    await db_session.commit()
    await db_session.refresh(existing)
    assert existing.name == "Renamed"


@pytest.mark.asyncio
async def test_backend_adapter_rejects_tier1_ref_to_non_tier0_target(db_session) -> None:
    tier1_target = _backend_row(
        tag="not_tier0",
        scheme="not_tier0",
        config={"token": "{{ secret('elsewhere://a/b') }}"},
    )
    db_session.add(tier1_target)
    await db_session.commit()

    adapter = SecretBackendAdapter()
    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="dependent",
            payload={
                "tag": "dependent",
                "scheme": "dependent",
                "type": "vault_kv2",
                "config": {"token": "{{ secret('not_tier0://path/key') }}"},
            },
        )
    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "env()/file() exclusively" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_backend_adapter_tolerates_ref_to_scheme_arriving_later_in_bundle(
    db_session,
) -> None:
    """Bundles apply backends one at a time; a tier-1 config may reference a tier-0
    backend that has not been imported yet."""
    adapter = SecretBackendAdapter()
    await adapter.apply_upsert(
        db_session,
        natural_key="tier1_first",
        payload={
            "tag": "tier1_first",
            "scheme": "tier1_first",
            "type": "vault_kv2",
            "config": {"token": "{{ secret('arrives_later://path/key') }}"},
        },
    )
    await db_session.commit()
    created = (
        await db_session.execute(select(SecretBackend).where(SecretBackend.tag == "tier1_first"))
    ).scalar_one()
    assert created.scheme == "tier1_first"


@pytest.mark.asyncio
async def test_backend_adapter_round_trips_read_only(db_session) -> None:
    row = _backend_row(tag="ro_backend", read_only=True)
    db_session.add(row)
    await db_session.commit()

    adapter = SecretBackendAdapter()
    exports = await adapter.export_items(db_session)
    payload = next(item.payload for item in exports if item.natural_key == "ro_backend")
    assert payload["read_only"] is True
    adapter.payload_model().model_validate(payload)

    # Import into a fresh row preserves the flag.
    await adapter.apply_upsert(
        db_session,
        natural_key="ro_imported",
        payload={
            "tag": "ro_imported",
            "scheme": "ro_imported",
            "type": "vault_kv2",
            "read_only": True,
            "config": {"address": "http://vault:8200"},
        },
    )
    await db_session.commit()
    imported = (
        await db_session.execute(select(SecretBackend).where(SecretBackend.tag == "ro_imported"))
    ).scalar_one()
    assert imported.read_only is True

    # Updating with the flag omitted keeps the stored value.
    await adapter.apply_upsert(
        db_session,
        natural_key="ro_backend",
        payload={
            "tag": "ro_backend",
            "scheme": row.scheme,
            "type": "vault_kv2",
            "config": {"address": "http://vault:8200"},
        },
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.read_only is True
