# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Targeted tests for inventory router provider invocation semantics."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth import Principal
from apps.api.models import (
    AuditLog,
    Device,
    InventoryObject,
    InventoryProviderConfig,
    InventorySyncHistory,
    InventorySyncWatermark,
    Site,
)
from apps.api.routers import inventory as inventory_router
from apps.api.schemas import InventoryProviderConfigCreate, InventoryProviderConfigUpdate
from apps.api.services.inventory.cache import get_preview_cache
from apps.api.services.inventory.errors import InventoryProviderError, ProviderErrorEnvelope
from apps.api.services.inventory.provider import DeviceDescriptor, ProviderTestResult, SiteRef
from apps.api.services.inventory.sync import SyncProviderNotFoundError, _claim_provider
from hegemony_inventory_sdk import ObjectTypeSpec, ProviderErrorCode
from tests.inventory_fakes import (
    registered_access_defaults_provider_type,
    registered_object_type_provider_type,
    registered_token_provider_type,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_ctx


@pytest.fixture(autouse=True)
def _reset_inventory_preview_cache() -> Iterator[None]:
    cache = get_preview_cache()
    cache.clear()
    yield
    cache.clear()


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


async def _insert_provider_config(
    db_session: AsyncSession,
    *,
    enabled: bool = True,
    last_sync_error: str | None = None,
) -> InventoryProviderConfig:
    row = InventoryProviderConfig(
        id="netbox:primary",
        provider_type="netbox",
        name="primary",
        enabled=enabled,
        config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
        config_version=3,
        last_sync_error=last_sync_error,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


async def _insert_watermark(db_session: AsyncSession, *, object_type: str = "vlan") -> None:
    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id="netbox:primary",
            object_type=object_type,
            marker="2026-09-16T00:00:00Z",
            updated_at=now,
            full_sync_at=now,
        )
    )
    await db_session.commit()


async def _insert_provider_inventory_rows(
    db_session: AsyncSession,
    provider_id: str,
) -> None:
    site = Site(
        provider_id=provider_id,
        external_id="site-1",
        name="Site 1",
        display_name="Site 1",
    )
    db_session.add(site)
    await db_session.flush()
    db_session.add_all(
        [
            Device(
                provider_id=provider_id,
                external_id="device-1",
                name="router-1",
                display_name="Router 1",
                mgmt_host="192.0.2.10",
                site_id=site.id,
            ),
            InventoryObject(
                object_type="ip_prefix",
                provider_id=provider_id,
                external_id="prefix-1",
                name="10.0.0.0/24",
                display_name="10.0.0.0/24",
            ),
        ]
    )
    await db_session.commit()


@pytest.mark.parametrize("provider_type", ["netbox", "custom-token"])
def test_provider_config_read_preserves_secret_reference_metadata(provider_type: str) -> None:
    token_ref = "{{ secret('vault://inventory/api/token') }}"
    with registered_token_provider_type(provider_type):
        row = InventoryProviderConfig(
            id=f"{provider_type}:primary",
            provider_type=provider_type,
            name="primary",
            enabled=True,
            config={"url": "https://inventory.local", "token_ref": token_ref},
            config_version=1,
            created_at=datetime.now(UTC),
        )

        response = inventory_router._serialize_provider_config(row)

    assert response.config_redacted["token_ref"] == token_ref
    assert "token_ref_set" not in response.config_redacted


def test_object_type_manifest_keeps_query_schema_separate_from_response_fields() -> None:
    spec = ObjectTypeSpec(
        id="vendor.widgets",
        display_name="Widget",
        field_schema={"type": "object", "properties": {"name": {"type": "string"}}},
        query_schema={
            "type": "object",
            "properties": {"tenant": {"type": "string"}, "q": {"type": "string"}},
        },
    )

    manifest = inventory_router._object_type_manifest(spec)

    assert manifest.field_schema["properties"] == {"name": {"type": "string"}}
    assert manifest.query_schema["properties"] == {
        "tenant": {"type": "string"},
        "q": {"type": "string"},
    }


def test_provider_config_create_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        InventoryProviderConfigCreate.model_validate(
            {
                "provider_type": "netbox",
                "name": "primary",
                "config": {},
                "sync_interval_seconds": 1800,
                "sync_interval_secondz": 30,
            }
        )


@pytest.mark.asyncio
async def test_update_provider_config_merges_partial_config_payload(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)

    with registered_token_provider_type("netbox"):
        response = await inventory_router.update_provider_config(
            "netbox:primary",
            InventoryProviderConfigUpdate(config={"url": "https://netbox.example"}),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )

    assert response.config_version == 4
    row = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:primary")
        )
    ).scalar_one()
    assert row.config == {
        "url": "https://netbox.example",
        "token_ref": "{{ secret('vault://x/y') }}",
    }


@pytest.mark.asyncio
async def test_letting_flows_sync_a_provider_is_audited_and_changes_no_sync_settings(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)
    await _insert_watermark(db_session)

    with registered_token_provider_type("netbox"):
        response = await inventory_router.update_provider_config(
            "netbox:primary",
            InventoryProviderConfigUpdate(step_sync_enabled=True),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )

    assert response.step_sync_enabled is True
    # Who may start a sync is not what a sync reads.
    assert response.config_version == 3
    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() != []
    audit = (
        (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.event_type == "entity.updated",
                    AuditLog.resource_id == "netbox:primary",
                )
            )
        )
        .scalars()
        .one()
    )
    assert audit.details_json["before"]["step_sync_enabled"] is False
    assert audit.details_json["after"]["step_sync_enabled"] is True


@pytest.mark.asyncio
async def test_config_change_forgets_delta_watermarks(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)
    await _insert_watermark(db_session)

    with registered_token_provider_type("netbox"):
        await inventory_router.update_provider_config(
            "netbox:primary",
            InventoryProviderConfigUpdate(config={"url": "https://netbox.example"}),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )

    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
async def test_object_type_selection_change_forgets_delta_watermarks(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)
    await _insert_watermark(db_session)

    with registered_object_type_provider_type("netbox", "ip_prefix", "vlan"):
        await inventory_router.update_provider_config(
            "netbox:primary",
            InventoryProviderConfigUpdate(object_types=["vlan"]),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )

    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
async def test_provider_types_excludes_local_internal_provider() -> None:
    response = await inventory_router.get_provider_types()

    assert "local" not in {item.provider_type for item in response.items}


@pytest.mark.asyncio
async def test_get_provider_config_treats_soft_deleted_rows_as_not_found(
    db_session: AsyncSession,
) -> None:
    row = InventoryProviderConfig(
        id="netbox:deleted",
        provider_type="netbox",
        name="deleted",
        enabled=False,
        config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
        config_version=1,
        deleted_at=datetime.now(UTC),
    )
    db_session.add(row)
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.get_provider_config("netbox:deleted", DEFAULT_ORG_CTX, db_session)

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_restore_provider_config_recovers_soft_deleted_row(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    row = InventoryProviderConfig(
        id="netbox:deleted",
        provider_type="netbox",
        name="deleted",
        enabled=False,
        config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
        config_version=1,
        deleted_at=datetime.now(UTC),
        deleted_by="old-user",
    )
    db_session.add(row)
    await db_session.commit()

    response = await inventory_router.restore_provider_config(
        "netbox:deleted", mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert response.id == "netbox:deleted"
    assert response.deleted_at is None
    assert response.enabled is False

    restored = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:deleted")
        )
    ).scalar_one()
    assert restored.deleted_at is None
    assert restored.deleted_by is None
    assert restored.enabled is False


@pytest.mark.asyncio
async def test_permanent_delete_provider_config_requires_soft_delete(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.permanent_delete_provider_config(
            "netbox:primary", mock_principal, DEFAULT_ORG_CTX, db_session
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_permanent_delete_provider_config_removes_soft_deleted_row(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    row = InventoryProviderConfig(
        id="netbox:deleted",
        provider_type="netbox",
        name="deleted",
        enabled=False,
        config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
        config_version=1,
        deleted_at=datetime.now(UTC),
        deleted_by="old-user",
    )
    db_session.add(row)
    await db_session.commit()

    await inventory_router.permanent_delete_provider_config(
        "netbox:deleted", mock_principal, DEFAULT_ORG_CTX, db_session
    )

    remaining = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:deleted")
        )
    ).scalar_one_or_none()
    assert remaining is None


@pytest.mark.asyncio
async def test_provider_inventory_summaries_include_orphaned_provider_id(
    db_session: AsyncSession,
) -> None:
    await _insert_provider_inventory_rows(db_session, "netbox:orphaned")

    response = await inventory_router.list_provider_inventory_summaries(DEFAULT_ORG_CTX, db_session)

    summary = next(item for item in response.items if item.provider_id == "netbox:orphaned")
    assert summary.provider_exists is False
    assert summary.device_count == 1
    assert summary.site_count == 1
    assert summary.object_count == 1
    assert summary.total_count == 3


@pytest.mark.asyncio
async def test_purge_provider_inventory_requires_deleted_or_orphaned_provider(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)
    await _insert_provider_inventory_rows(db_session, "netbox:primary")

    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.purge_provider_inventory(
            "netbox:primary", mock_principal, DEFAULT_ORG_CTX, db_session
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_purge_provider_inventory_removes_orphaned_rows(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    await _insert_provider_inventory_rows(db_session, "netbox:orphaned")

    response = await inventory_router.purge_provider_inventory(
        "netbox:orphaned", mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert response.provider_id == "netbox:orphaned"
    assert response.provider_exists is False
    assert response.total_count == 3
    assert (
        await db_session.scalar(select(Device).where(Device.provider_id == "netbox:orphaned"))
        is None
    )
    assert (
        await db_session.scalar(select(Site).where(Site.provider_id == "netbox:orphaned")) is None
    )
    assert (
        await db_session.scalar(
            select(InventoryObject).where(InventoryObject.provider_id == "netbox:orphaned")
        )
        is None
    )


@pytest.mark.asyncio
async def test_purge_provider_inventory_removes_soft_deleted_provider_sync_history(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    provider = await _insert_provider_config(db_session, enabled=False)
    provider.deleted_at = datetime.now(UTC)
    db_session.add(
        InventorySyncHistory(
            provider_config_id=provider.id,
            trigger_source="manual",
            status="ok",
        )
    )
    await _insert_provider_inventory_rows(db_session, provider.id)

    response = await inventory_router.purge_provider_inventory(
        provider.id, mock_principal, DEFAULT_ORG_CTX, db_session
    )

    assert response.provider_exists is True
    assert response.provider_deleted is True
    assert response.sync_history_count == 1
    assert (
        await db_session.scalar(
            select(InventorySyncHistory).where(
                InventorySyncHistory.provider_config_id == provider.id
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_purge_provider_inventory_is_org_scoped(
    db_session: AsyncSession,
    mock_principal: Principal,
    second_org,
) -> None:
    # Orphaned rows owned by another org are invisible to a purge issued from
    # the default org: it reads as 404 and the foreign rows survive intact.
    site = Site(
        provider_id="netbox:foreign",
        external_id="s-1",
        name="Foreign Site",
        display_name="Foreign Site",
        org_id=second_org.id,
    )
    db_session.add(site)
    await db_session.flush()
    db_session.add(
        Device(
            provider_id="netbox:foreign",
            external_id="d-1",
            name="foreign-router",
            display_name="Foreign Router",
            mgmt_host="192.0.2.20",
            site_id=site.id,
            org_id=second_org.id,
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await inventory_router.purge_provider_inventory(
            "netbox:foreign", mock_principal, DEFAULT_ORG_CTX, db_session
        )
    assert exc_info.value.status_code == 404
    assert (
        await db_session.scalar(select(Device).where(Device.provider_id == "netbox:foreign"))
        is not None
    )


@pytest.mark.asyncio
async def test_trigger_sync_materializes_provider_inventory(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)

    captured: dict[str, Any] = {}

    class StubProvider:
        async def list_sites(self, *, limit: int | None = None, context):
            captured["site_context"] = context
            return [
                SiteRef(
                    provider_id="netbox:primary",
                    external_id="site-1",
                    name="Prague DC",
                    location="Prague",
                    tags={"region": "emea"},
                    descriptive={"slug": "prg-dc"},
                )
            ]

        async def query_devices(self, expr: str, *, limit: int | None = None, context):
            captured["expr"] = expr
            captured["context"] = context
            return [
                DeviceDescriptor(
                    provider_id="netbox:primary",
                    external_id="nb-1",
                    name="edge-1",
                    display_name="Edge 1",
                    mgmt_host="10.0.0.10",
                    platform="cisco-ios",
                    site=SiteRef(
                        provider_id="netbox:primary",
                        external_id="site-1",
                        name="Prague DC",
                    ),
                    role="core",
                    tags={"role": "core"},
                    access_config={"ssh": {"username_ref": "{{ secret('vault://nb/edge/user') }}"}},
                )
            ]

    async def fake_get_provider(*_args, **_kwargs):
        return StubProvider()

    # Patch where the sync engine looks up providers.
    from apps.api.services.inventory import sync as sync_module

    monkeypatch.setattr(sync_module, "get_provider", fake_get_provider)

    response = await inventory_router.trigger_provider_sync(
        provider_id="netbox:primary",
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.status == "ok"
    assert response.items_added == 1
    assert response.items_stale == 0
    assert response.items_restored == 0
    assert response.sites_added == 1
    assert captured["expr"] == ""
    assert captured["context"].operation == "auto_sync_devices"
    assert captured["site_context"].operation == "auto_sync_sites"

    materialized_site = (
        await db_session.execute(
            select(Site).where(
                Site.provider_id == "netbox:primary",
                Site.external_id == "site-1",
            )
        )
    ).scalar_one()
    assert materialized_site.name == "Prague DC"
    assert materialized_site.location == "Prague"
    assert materialized_site.tags["region"] == "emea"

    materialized = (
        await db_session.execute(
            select(Device).where(
                Device.provider_id == "netbox:primary",
                Device.external_id == "nb-1",
            )
        )
    ).scalar_one()
    assert materialized.platform == "cisco-ios"
    assert materialized.site_id == materialized_site.id
    assert materialized.sync_status == "active"
    assert materialized.last_seen_at is not None

    config = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:primary")
        )
    ).scalar_one()
    assert config.last_sync_status == "ok"
    assert config.last_sync_at is not None
    assert config.last_sync_error is None


@pytest.mark.asyncio
async def test_trigger_sync_provider_error_records_failure(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)

    class StubProvider:
        async def list_sites(self, *, limit: int | None = None, context):
            return []

        async def query_devices(self, expr: str, *, limit: int | None = None, context):
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id="netbox:primary",
                    provider_type="netbox",
                    operation="auto_sync_devices",
                    code=ProviderErrorCode.UNAVAILABLE,
                    message="Provider unavailable",
                    retryable=True,
                )
            )

    async def fake_get_provider(*_args, **_kwargs):
        return StubProvider()

    from apps.api.services.inventory import sync as sync_module

    monkeypatch.setattr(sync_module, "get_provider", fake_get_provider)

    response = await inventory_router.trigger_provider_sync(
        provider_id="netbox:primary",
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.status == "error"
    assert response.items_added == 0
    assert response.error_message is not None
    assert "unavailable" in response.error_message.lower()

    config = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == "netbox:primary")
        )
    ).scalar_one()
    assert config.last_sync_status == "error"
    assert config.last_sync_error is not None


@pytest.mark.asyncio
async def test_claim_provider_excludes_disabled_configs(db_session: AsyncSession) -> None:
    await _insert_provider_config(db_session, enabled=False)

    with pytest.raises(SyncProviderNotFoundError):
        await _claim_provider(db_session, "netbox:primary")


@pytest.mark.asyncio
async def test_claim_provider_clears_stale_sync_error(db_session: AsyncSession) -> None:
    await _insert_provider_config(db_session, last_sync_error="previous failure")

    claimed, token = await _claim_provider(db_session, "netbox:primary")

    assert claimed.last_sync_status == "running"
    assert claimed.last_sync_error is None
    assert claimed.sync_claim_token == token
    assert claimed.sync_lease_expires_at is not None


@pytest.mark.asyncio
async def test_trigger_sync_validation_error_records_safe_failure(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mock_principal: Principal,
) -> None:
    await _insert_provider_config(db_session)

    class StubProvider:
        async def list_sites(self, *, limit: int | None = None, context):
            return []

        async def query_devices(self, expr: str, *, limit: int | None = None, context):
            return [
                DeviceDescriptor(
                    provider_id="netbox:primary",
                    external_id="duplicate-id",
                    name="edge-1",
                    mgmt_host="10.0.0.1",
                    platform="ios-xe",
                ),
                DeviceDescriptor(
                    provider_id="netbox:primary",
                    external_id="duplicate-id",
                    name="edge-2",
                    mgmt_host="10.0.0.2",
                    platform="ios-xe",
                ),
            ]

    async def fake_get_provider(*_args, **_kwargs):
        return StubProvider()

    from apps.api.services.inventory import sync as sync_module

    monkeypatch.setattr(sync_module, "get_provider", fake_get_provider)

    response = await inventory_router.trigger_provider_sync(
        provider_id="netbox:primary",
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.status == "error"
    assert response.error_message is not None
    assert response.error_message.startswith("schema_validation_failed:")
    assert "duplicate external ids" in response.error_message


@pytest.mark.asyncio
async def test_test_connection_passes_context(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _insert_provider_config(db_session)

    captured: dict[str, Any] = {}

    class StubProvider:
        async def test_connection(self, *, context):
            captured["context"] = context
            return ProviderTestResult(
                ok=True,
                provider_id="netbox:primary",
                provider_type="netbox",
                message="ok",
                safe_details={"probe": "done"},
            )

    async def fake_get_provider(*_args, **_kwargs):
        return StubProvider()

    monkeypatch.setattr(inventory_router, "get_provider", fake_get_provider)

    response = await inventory_router.test_provider_connection(
        provider_id="netbox:primary",
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.ok is True
    assert response.message == "ok"
    assert captured["context"].operation == "test_connection"
    assert captured["context"].provider_id == "netbox:primary"
    assert captured["context"].config_version == 3


@pytest.mark.asyncio
async def test_test_connection_provider_error_uses_envelope(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _insert_provider_config(db_session)

    class StubProvider:
        async def test_connection(self, *, context):
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id="netbox:primary",
                    provider_type="netbox",
                    operation="test_connection",
                    code=ProviderErrorCode.AUTH_FAILED,
                    message="bad credentials",
                    retryable=False,
                )
            )

    async def fake_get_provider(*_args, **_kwargs):
        return StubProvider()

    monkeypatch.setattr(inventory_router, "get_provider", fake_get_provider)

    response = await inventory_router.test_provider_connection(
        provider_id="netbox:primary",
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.ok is False
    assert response.error is not None
    assert getattr(response.error, "code", None) == "auth_failed"


@pytest.mark.asyncio
async def test_trigger_provider_sync_is_scoped_to_the_active_org(
    db_session: AsyncSession, mock_principal, second_org
) -> None:
    """A provider in another org is 404, not synced: the id is guessable.

    Default-org ids are the plain ``{type}:{name}`` form, so without the org
    filter an admin bound to one organization could start another's sync and
    the audit row would land in the caller's org.
    """
    foreign = InventoryProviderConfig(
        id="netbox:foreign",
        org_id=second_org.id,
        provider_type="netbox",
        name="foreign",
        enabled=True,
        config={"url": "https://netbox.local", "token_ref": "{{ secret('vault://x/y') }}"},
        config_version=1,
    )
    db_session.add(foreign)
    await db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await inventory_router.trigger_provider_sync(
            provider_id="netbox:foreign",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 404
    history = (
        (
            await db_session.execute(
                select(InventorySyncHistory).where(
                    InventorySyncHistory.provider_config_id == "netbox:foreign"
                )
            )
        )
        .scalars()
        .all()
    )
    assert history == []


@pytest.mark.asyncio
async def test_trigger_provider_sync_of_a_disabled_provider_says_so(
    db_session: AsyncSession, mock_principal
) -> None:
    """Disabled is 409 with a reason, not 404 for a provider the operator can see."""
    await _insert_provider_config(db_session, enabled=False)

    with pytest.raises(HTTPException) as excinfo:
        await inventory_router.trigger_provider_sync(
            provider_id="netbox:primary",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 409
    assert "disabled" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_trigger_provider_sync_refuses_descriptors_for_another_provider(
    db_session: AsyncSession, mock_principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """provider_id is a trust boundary in materialization, as it is for objects.

    A plugin that reports another provider's id must not upsert into, or
    re-parent, rows it does not own; the sync fails as a validation error and
    nothing is written under the foreign id.
    """
    await _insert_provider_config(db_session)

    class ForeignProvider:
        async def list_sites(self, *, context, limit=None):
            return [SiteRef(provider_id="netbox:other", external_id="site-x", name="Elsewhere")]

        async def query_devices(self, expr: str, *, limit: int | None = None, context):
            return [
                DeviceDescriptor(
                    provider_id="netbox:other",
                    external_id="dev-x",
                    name="not-mine",
                    mgmt_host="10.0.0.99",
                )
            ]

    async def fake_get_provider(*_args, **_kwargs):
        return ForeignProvider()

    from apps.api.services.inventory import sync as sync_module

    monkeypatch.setattr(sync_module, "get_provider", fake_get_provider)

    response = await inventory_router.trigger_provider_sync(
        provider_id="netbox:primary",
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert response.status == "error"
    assert response.error_message is not None
    assert response.error_message.startswith("schema_validation_failed")
    assert "netbox:other" in response.error_message
    foreign_rows = (
        (await db_session.execute(select(Device).where(Device.provider_id == "netbox:other")))
        .scalars()
        .all()
    )
    assert foreign_rows == []
    foreign_sites = (
        (await db_session.execute(select(Site).where(Site.provider_id == "netbox:other")))
        .scalars()
        .all()
    )
    assert foreign_sites == []


@pytest.mark.asyncio
async def test_provider_inventory_summaries_are_scoped_to_the_active_org(
    db_session: AsyncSession, second_org
) -> None:
    """An admin request totals its own organization's inventory, not everyone's."""
    await _insert_provider_inventory_rows(db_session, "netbox:mine")
    db_session.add(
        Device(
            org_id=second_org.id,
            provider_id="netbox:theirs",
            external_id="device-9",
            name="router-9",
            display_name="Router 9",
            mgmt_host="192.0.2.99",
        )
    )
    await db_session.commit()

    mine = await inventory_router.list_provider_inventory_summaries(DEFAULT_ORG_CTX, db_session)
    theirs = await inventory_router.list_provider_inventory_summaries(
        org_ctx(second_org), db_session
    )

    assert {item.provider_id for item in mine.items} >= {"netbox:mine"}
    assert "netbox:theirs" not in {item.provider_id for item in mine.items}
    assert {item.provider_id for item in theirs.items} == {"netbox:theirs"}


def test_provider_config_validation_errors_name_the_field() -> None:
    """The plugin's own validator text reaches the caller, not a fixed string."""
    with registered_token_provider_type("tokenprov"):
        with pytest.raises(HTTPException) as excinfo:
            inventory_router._validate_provider_config(
                "tokenprov", {"url": "https://x", "extra": 1}
            )

    assert excinfo.value.status_code == 400
    detail = str(excinfo.value.detail)
    assert detail.startswith("Invalid provider config: ")
    assert "token_ref" in detail
    assert "extra" in detail


def test_a_stored_config_that_no_longer_validates_is_reported_not_blanked() -> None:
    """A legacy key is shown as an invalid config with its errors, never as {}.

    Raw keys are not rendered either: a legacy key may hold a credential-shaped
    value the current schema cannot mark as secret.
    """
    with registered_token_provider_type("tokenprov"):
        row = InventoryProviderConfig(
            id="tokenprov:legacy",
            provider_type="tokenprov",
            name="legacy",
            enabled=True,
            config={"url": "https://x", "token_ref": "vault://t", "legacy_secret": "hunter2"},
            config_version=1,
            created_at=datetime.now(UTC),
        )
        response = inventory_router._serialize_provider_config(row)

    assert response.config_valid is False
    assert response.config_redacted == {}
    assert any("legacy_secret" in error for error in response.config_errors)
    assert "hunter2" not in " ".join(response.config_errors)


def test_a_provider_type_with_no_plugin_installed_is_reported_as_such() -> None:
    row = InventoryProviderConfig(
        id="nosuch:one",
        provider_type="nosuch",
        name="one",
        enabled=True,
        config={"url": "https://x"},
        config_version=1,
        created_at=datetime.now(UTC),
    )
    response = inventory_router._serialize_provider_config(row)

    assert response.config_valid is False
    assert response.config_redacted == {}
    assert any("no plugin installed" in error for error in response.config_errors)


_SCOPED_CONFIG = {"url": "https://netbox.example", "token_ref": "vault://netbox/token"}


@pytest.mark.asyncio
async def test_create_provider_config_keeps_only_served_object_types(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    with registered_object_type_provider_type("netbox", "ip_prefix", "vlan"):
        created = await inventory_router.create_provider_config(
            InventoryProviderConfigCreate(
                provider_type="netbox",
                name="scoped",
                config=dict(_SCOPED_CONFIG),
                object_types=["vlan", " ip_prefix ", "vlan"],
            ),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
        assert created.object_types == ["ip_prefix", "vlan"]

        with pytest.raises(HTTPException) as excinfo:
            await inventory_router.create_provider_config(
                InventoryProviderConfigCreate(
                    provider_type="netbox",
                    name="bad",
                    config=dict(_SCOPED_CONFIG),
                    object_types=["rack"],
                ),
                mock_principal,
                DEFAULT_ORG_CTX,
                db_session,
            )
    assert excinfo.value.status_code == 400
    assert "rack" in str(excinfo.value.detail)
    assert "ip_prefix, vlan" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_update_provider_config_object_types_omit_restrict_clear_and_reset(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    row = await _insert_provider_config(db_session)
    row.next_sync_at = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()

    async def update(payload: InventoryProviderConfigUpdate):
        return await inventory_router.update_provider_config(
            "netbox:primary", payload, mock_principal, DEFAULT_ORG_CTX, db_session
        )

    with registered_object_type_provider_type("netbox", "ip_prefix", "vlan"):
        # Omitted: left alone (still "every served type").
        untouched = await update(InventoryProviderConfigUpdate(enabled=True))
        assert untouched.object_types is None
        await db_session.refresh(row)
        assert row.next_sync_at is not None

        # Restricted: stored normalized, and the schedule re-evaluates so the
        # next sync applies it.
        restricted = await update(InventoryProviderConfigUpdate(object_types=["vlan", "vlan"]))
        assert restricted.object_types == ["vlan"]
        await db_session.refresh(row)
        assert row.next_sync_at is None

        # Empty: devices and sites only.
        nothing = await update(InventoryProviderConfigUpdate(object_types=[]))
        assert nothing.object_types == []

        # Explicit null: back to every type the provider serves.
        everything = await update(InventoryProviderConfigUpdate(object_types=None))
        assert everything.object_types is None

        with pytest.raises(HTTPException) as excinfo:
            await update(InventoryProviderConfigUpdate(object_types=["rack"]))
    assert excinfo.value.status_code == 400
    assert "rack" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_discover_provider_stores_the_instances_own_object_types(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    """The route is how an operator asks a provider what its instance actually serves."""
    from apps.api.services.inventory.discovery import discovered_object_types
    from hegemony_inventory_sdk import DiscoveryResult, ObjectFieldMapping, ObjectTypeSpec
    from tests.inventory_fakes import registered_discovering_provider_type

    await _insert_provider_config(db_session)
    result = DiscoveryResult(
        source_version="4.3.0",
        object_types=(ObjectTypeSpec(id="netbox_dns.records", display_name="DNS Record"),),
        mappings={
            "netbox_dns.records": ObjectFieldMapping(
                object_type="netbox_dns.records", identity="id", name_field="name"
            )
        },
    )

    with registered_discovering_provider_type("netbox", result):
        response = await inventory_router.discover_provider(
            provider_id="netbox:primary",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert response.provider_id == "netbox:primary"
    assert response.source_version == "4.3.0"
    assert response.added == ["netbox_dns.records"]
    assert set(await discovered_object_types(db_session, provider_id="netbox:primary")) == {
        "netbox_dns.records"
    }

    from apps.api.models import AuditLog

    audit = (
        (await db_session.execute(select(AuditLog).where(AuditLog.resource_id == "netbox:primary")))
        .scalars()
        .all()
    )
    assert any(entry.action == "discover" for entry in audit)


@pytest.mark.asyncio
async def test_discover_provider_refuses_a_type_that_cannot_describe_itself(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    """A source of truth with a fixed shape has nothing to describe, and says so as 409."""
    from hegemony_inventory_sdk import DiscoveryResult
    from tests.inventory_fakes import registered_discovering_provider_type

    await _insert_provider_config(db_session)

    with registered_discovering_provider_type("netbox", DiscoveryResult(), discovers=False):
        with pytest.raises(HTTPException) as raised:
            await inventory_router.discover_provider(
                provider_id="netbox:primary",
                principal=mock_principal,
                org=DEFAULT_ORG_CTX,
                db=db_session,
            )

    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_discover_provider_records_what_the_instance_served_before(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    """The audit entry carries both sides, so one entry says what the set moved between.

    Discovery replaces the stored set rather than adding to it, so an entry that reports
    only the result cannot answer "what did this provider serve before?" -- and the delta
    alone cannot either, because it names what moved, not what stayed.
    """
    from apps.api.models import AuditLog
    from hegemony_inventory_sdk import DiscoveryResult, ObjectFieldMapping, ObjectTypeSpec
    from tests.inventory_fakes import registered_discovering_provider_type

    await _insert_provider_config(db_session)

    def _answer(version: str, *type_ids: str) -> DiscoveryResult:
        return DiscoveryResult(
            source_version=version,
            object_types=tuple(ObjectTypeSpec(id=i, display_name=i) for i in type_ids),
            mappings={
                i: ObjectFieldMapping(object_type=i, identity="id", name_field="name")
                for i in type_ids
            },
        )

    with registered_discovering_provider_type("netbox", _answer("4.3.0", "a.one", "a.two")):
        await inventory_router.discover_provider(
            provider_id="netbox:primary",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )
    with registered_discovering_provider_type("netbox", _answer("4.4.0", "a.two", "a.three")):
        await inventory_router.discover_provider(
            provider_id="netbox:primary",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    entries = [
        entry
        for entry in (
            (
                await db_session.execute(
                    select(AuditLog).where(AuditLog.resource_id == "netbox:primary")
                )
            )
            .scalars()
            .all()
        )
        if entry.action == "discover"
    ]
    assert len(entries) == 2
    second = entries[-1].details_json or {}
    assert second["before"] == {
        "source_version": "4.3.0",
        "object_types": ["a.one", "a.two"],
    }
    assert second["after"]["object_types"] == ["a.three", "a.two"]
    assert second["after"]["source_version"] == "4.4.0"
    assert second["after"]["removed"] == ["a.one"]
    # Giving both sides is also what lets the emitter compute a changes map; with only
    # an after_state it has nothing to compare and the entry carries none.
    assert second["changes"]["source_version"] == {"from": "4.3.0", "to": "4.4.0"}


@pytest.mark.asyncio
async def test_discover_provider_locks_the_provider_before_reading_what_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two operators discovering at once must not commit a union of both answers.

    Each pass reads the stored set and deletes only what its own answer lacks, so
    without a per-provider lock two concurrent passes each keep what the other dropped.
    The guarantee is a row lock taken before that read and held to commit; PostgreSQL is
    where it has an effect and the suite runs on SQLite, so what is pinned here is that
    the lock is requested, and requested first.
    """
    from apps.api.models import InventoryDiscoveredObjectType, InventoryProviderConfig
    from apps.api.services.inventory import discovery as discovery_mod
    from hegemony_inventory_sdk import Capability, DiscoveryResult

    statements: list[Any] = []

    class _RecordingSession:
        async def get(self, model: Any, identity: Any) -> None:
            return None

        def get_bind(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        def __init__(self) -> None:
            self.added: list[Any] = []

        async def execute(self, statement: Any) -> Any:
            statements.append(statement)

            class _Empty:
                def scalars(self) -> list[Any]:
                    return []

            return _Empty()

        async def scalar(self, statement: Any) -> Any:
            await self.execute(statement)
            return None

        def add(self, instance: Any) -> None:
            self.added.append(instance)

    class _Provider:
        capabilities = frozenset({Capability.DISCOVER})

        async def discover(self, *, context: Any) -> DiscoveryResult:
            return DiscoveryResult(source_version="4.3.0")

    async def _fake_get_provider(db: Any, provider_id: str, **kwargs: Any) -> Any:
        return _Provider()

    monkeypatch.setattr(discovery_mod, "get_provider", _fake_get_provider)
    await discovery_mod.discover_provider_object_types(
        cast(AsyncSession, _RecordingSession()),
        provider_id="netbox:primary",
    )

    def _touches(statement: Any, model: Any) -> bool:
        return model.__tablename__ in str(statement.compile())

    locks = [
        index
        for index, statement in enumerate(statements)
        if getattr(statement, "_for_update_arg", None) is not None
        and _touches(statement, InventoryProviderConfig)
    ]
    reads = [
        index
        for index, statement in enumerate(statements)
        if _touches(statement, InventoryDiscoveredObjectType)
    ]
    assert locks, "discovery read the stored set without locking the provider first"
    assert reads, "discovery never read the stored set"
    assert min(locks) < min(reads)


def test_the_discover_route_publishes_the_failures_it_returns() -> None:
    """A generated client cannot handle a status the specification never mentions.

    The route answers 409 for a provider type that cannot describe itself and 502 for one
    that failed trying, and both are expected outcomes an operator's tooling should be
    able to tell apart from a 500.
    """
    from apps.api.main import app

    responses = app.openapi()["paths"]["/inventory/providers/{provider_id}/discover"]["post"][
        "responses"
    ]
    assert "409" in responses
    assert "502" in responses


_RAW_DEFAULTS = {"ssh": {"username_ref": "plaintext-user"}}
_SECRET_DEFAULTS = {"ssh": {"username_ref": "{{ secret('vault://netbox/ssh-user') }}"}}


@pytest.mark.asyncio
async def test_provider_default_access_config_is_held_to_the_secret_only_rule_on_save(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    """Learn at save time, with the field named, rather than from a partial sync.

    ``default_access_config`` is what every projected device's access config starts
    from, and projection refuses anything but a ``secret()`` reference in a credential
    field. A config accepted here and refused per device on every sync afterwards is a
    provider that can never fully sync and a form that never said why.
    """
    with registered_access_defaults_provider_type("netbox"):
        with pytest.raises(HTTPException) as refused:
            await inventory_router.create_provider_config(
                InventoryProviderConfigCreate(
                    provider_type="netbox",
                    name="defaults",
                    config={**_SCOPED_CONFIG, "default_access_config": _RAW_DEFAULTS},
                ),
                mock_principal,
                DEFAULT_ORG_CTX,
                db_session,
            )
        assert refused.value.status_code == 400
        detail = str(refused.value.detail)
        assert "default_access_config" in detail
        assert "ssh.username_ref" in detail
        # Named by field, never by value.
        assert "plaintext-user" not in detail

        created = await inventory_router.create_provider_config(
            InventoryProviderConfigCreate(
                provider_type="netbox",
                name="defaults",
                config={**_SCOPED_CONFIG, "default_access_config": _SECRET_DEFAULTS},
            ),
            mock_principal,
            DEFAULT_ORG_CTX,
            db_session,
        )
        version_before = created.config_version

        # env()/file()/vars references are not secrets either: the rule is the one
        # projection applies, not a looser one for the form.
        with pytest.raises(HTTPException) as patched:
            await inventory_router.update_provider_config(
                created.id,
                InventoryProviderConfigUpdate(
                    config={
                        "default_access_config": {
                            "ssh": {"password_ref": "{{ env('NETBOX_SSH_PASSWORD') }}"}
                        }
                    }
                ),
                mock_principal,
                DEFAULT_ORG_CTX,
                db_session,
            )
        assert patched.value.status_code == 400
        assert "ssh.password_ref" in str(patched.value.detail)

    row = (
        await db_session.execute(
            select(InventoryProviderConfig).where(InventoryProviderConfig.id == created.id)
        )
    ).scalar_one()
    assert row.config_version == version_before
    assert row.config["default_access_config"] == _SECRET_DEFAULTS


@pytest.mark.asyncio
async def test_explicit_discovery_still_answers_with_a_projection_plan(
    db_session: AsyncSession,
    mock_principal: Principal,
) -> None:
    """The discover route is the one caller that wants the plan, and still gets it."""
    from apps.api.models import InventoryObject
    from hegemony_inventory_sdk import DiscoveryResult, ObjectFieldMapping, ProjectionBinding
    from tests.inventory_fakes import registered_discovering_provider_type

    await _insert_provider_config(db_session)
    db_session.add(
        InventoryObject(
            provider_id="netbox:primary",
            object_type="device",
            external_id="41",
            name="core-01",
            attributes={"primary_ip4": {"address": "10.0.0.1"}},
        )
    )
    await db_session.commit()
    result = DiscoveryResult(
        source_version="4.3.0",
        object_types=(ObjectTypeSpec(id="device", display_name="Device"),),
        mappings={
            "device": ObjectFieldMapping(object_type="device", identity="id", name_field="name")
        },
        bindings=(
            ProjectionBinding(
                target="device", object_type="device", hostname="primary_ip4.address"
            ),
        ),
    )

    with registered_discovering_provider_type("netbox", result):
        response = await inventory_router.discover_provider(
            provider_id="netbox:primary",
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    (entry,) = response.projection_plan.entries
    assert (entry.object_type, entry.source_objects, entry.projects) == ("device", 1, 1)


@pytest.mark.parametrize("status", ["running", "ok", "partial", "error", None])
def test_provider_read_preserves_sync_outcome(status: str | None) -> None:
    """A partial attempt must not become the null/never-synced API state."""
    finished = datetime.now(UTC) if status else None
    error = "partial: extras.object_types: not_found" if status == "partial" else None
    with registered_token_provider_type("tokenprov"):
        row = InventoryProviderConfig(
            id="tokenprov:primary",
            provider_type="tokenprov",
            name="primary",
            enabled=True,
            config={"url": "https://inventory.local", "token_ref": "vault://t"},
            config_version=1,
            created_at=datetime.now(UTC),
            last_sync_status=status,
            last_sync_at=finished,
            last_sync_error=error,
        )
        response = inventory_router._serialize_provider_config(row).model_dump(mode="json")
    assert response["last_sync_status"] == status
    assert response["last_sync_error"] == error
    assert bool(response["last_sync_at"]) == bool(finished)
