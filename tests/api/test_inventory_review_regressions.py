# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later


from datetime import UTC, datetime
from typing import cast

import pytest
from hegemony_inventory_netbox.bindings import bindings_for
from hegemony_inventory_netbox.config import NetBoxProviderConfig
from hegemony_inventory_netbox.provider import NetBoxInventoryProvider
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth import Principal
from apps.api.models import Device, InventoryObject, InventoryProviderConfig, InventorySyncWatermark
from apps.api.routers import inventory as router
from apps.api.services.inventory import registry as registry_mod, sync as sync_mod, token_resolver
from apps.api.services.inventory.discovery import discover_provider_object_types
from apps.api.services.inventory.projection import project_bound_families
from apps.api.services.inventory.registry import PluginRegistry
from apps.api.services.inventory.sync import run_provider_sync
from apps.api.services.inventory.token_resolver import resolved_provider_token
from apps.api.services.sync.serialization.adapters.inventory_provider_config import (
    InventoryProviderConfigAdapter,
)
from apps.api.tenancy import current_org_id
from hegemony_inventory_sdk import (
    Capability,
    DiscoveryResult,
    ObjectDescriptor,
    ObjectFieldMapping,
    ProviderCallContext,
)
from tests.api.test_inventory_projection import _DEVICE_BINDING, PROVIDER, _bound_spec, _object
from tests.api.test_inventory_router import (
    _insert_provider_config,
    _insert_provider_inventory_rows,
    _insert_watermark,
)
from tests.inventory_fakes import FakePlatformServices, TokenReferenceProviderConfig
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.mark.asyncio
@pytest.mark.parametrize("next_status", ["active", "custom-live-status"])
async def test_netbox_offline_then_active(db_session, next_status):
    binding = bindings_for(
        NetBoxProviderConfig.model_validate(
            {"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"}
        )
    )["/api/dcim/devices/"]
    await _object(
        db_session,
        "device",
        "41",
        "core",
        attributes={"primary_ip4": "10.0.0.1", "status": "offline"},
    )
    await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[binding], seen_at=datetime.now(UTC)
    )
    await db_session.commit()
    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    row.attributes = {**row.attributes, "status": next_status}
    await db_session.commit()
    await project_bound_families(
        db_session, provider_id=PROVIDER, bindings=[binding], seen_at=datetime.now(UTC)
    )
    await db_session.commit()
    db_session.expire_all()
    device = (await db_session.execute(select(Device))).scalar_one()
    assert device.maintenance_state == "active"


def test_saved_tenant_does_not_union_with_legacy_tenant():
    p = NetBoxInventoryProvider(
        provider_id=PROVIDER,
        services=FakePlatformServices(),
        config={
            "url": "https://netbox.example",
            "token_ref": "{{ env('NETBOX_TOKEN') }}",
            "device_query": "tenant=tenant-b",
            "inventory_scopes": [{"name": "A", "tenant_slug": "tenant-a"}],
            "active_inventory_scope": "A",
        },
    )
    plan = p._fetch_plan("device", ProviderCallContext(provider_id=PROVIDER, operation="test"))
    assert plan is not None
    with pytest.raises(ValueError, match="Conflicting"):
        p._object_path(plan, "")


@pytest.mark.asyncio
async def test_failed_projection_is_retried_before_advancing_marker(db_session, monkeypatch):
    provider_type = "reviewprojector"
    provider_id = provider_type + ":primary"
    records = [
        ObjectDescriptor(
            provider_id=provider_id,
            object_type="device",
            external_id=str(i),
            name=f"device{i}",
            attributes={"primary_ip4": {"address": f"10.0.0.{i}"}},
            source_version={"marker": f"2026-09-17T00:00:0{i}Z"},
        )
        for i in (1, 2)
    ]

    class Projector:
        id = provider_id
        supported_resources = frozenset({"device"})
        capabilities = frozenset({Capability.READ, Capability.DISCOVER, Capability.DELTA})

        async def discover(self, **kw):
            return DiscoveryResult(
                source_version="4.3",
                object_types=(_bound_spec("device"),),
                mappings={
                    "device": ObjectFieldMapping(
                        object_type="device", identity="id", name_field="name"
                    )
                },
                bindings=(_DEVICE_BINDING,),
            )

        async def list_objects(self, object_type, query=None, *, context):
            return [
                r
                for r in records
                if context.since is None or r.source_version["marker"] >= context.since
            ]

    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            config={"token_ref": "{{ env('NETBOX_TOKEN') }}"},
            config_version=1,
            object_types=[],
            delta_sync_enabled=True,
        )
    )
    await db_session.commit()
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Review",
        description="Review",
        capabilities=["read", "discover", "delta"],
        supported_resources=["device"],
        factory=lambda **kw: Projector(),
        config_model=TokenReferenceProviderConfig,
    )
    try:
        await discover_provider_object_types(db_session, provider_id=provider_id)
        original = sync_mod.project_bound_families

        async def failed(*args, **kwargs):
            raise RuntimeError("transient projection failure")

        monkeypatch.setattr(sync_mod, "project_bound_families", failed)
        first = await sync_mod.run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
        assert first.status == "error"
        monkeypatch.setattr(sync_mod, "project_bound_families", original)
        second = await sync_mod.run_provider_sync(
            db_session, provider_id=provider_id, trigger_source="manual"
        )
        assert second.status == "ok"
        actual = set((await db_session.execute(select(Device.external_id))).scalars())
        assert actual == {"1", "2"}
    finally:
        registry_mod._PROVIDER_TYPES.pop(provider_type, None)


@pytest.mark.asyncio
async def test_projection_lookup_respects_asyncpg_parameter_limit():
    from sqlalchemy.dialects.postgresql.asyncpg import dialect

    from apps.api.services.inventory.projection import _active_rows

    class DB:
        async def execute(self, statement):
            compiled = statement.compile(
                dialect=dialect(), compile_kwargs={"render_postcompile": True}
            )
            assert len(compiled.params) <= 32767, (
                f"{len(compiled.params)} parameters in one projection lookup"
            )

            class Result:
                def scalars(self):
                    return self

                def all(self):
                    return []

            return Result()

    await _active_rows(
        cast(AsyncSession, DB()),
        provider_id=PROVIDER,
        object_type="device",
        external_ids={str(i) for i in range(40000)},
    )


@pytest.fixture
def _netbox_registry(monkeypatch):
    registry_mod.ensure_provider_modules_loaded()
    monkeypatch.setattr(registry_mod, "_PROVIDER_TYPES", dict(registry_mod._PROVIDER_TYPES))
    registry_mod._PROVIDER_TYPES.pop("netbox", None)
    PluginRegistry().register_provider_type(
        provider_type="netbox",
        display_name="NetBox",
        description="review",
        capabilities=["read", "discover", "delta"],
        supported_resources=["device", "site", "vlan"],
        factory=lambda **kw: None,
        config_model=NetBoxProviderConfig,
    )


@pytest.mark.asyncio
async def test_inventory_tokens_cannot_read_another_org_namespace(db_session, monkeypatch):
    from uuid import uuid4

    calls = []

    class Backend:
        def read(self, path):
            calls.append(path)
            return {"token": "synthetic-other-org-secret"}

    async def backends(db, refs):
        return {"vault": Backend()}

    monkeypatch.setattr(token_resolver, "get_backend_clients", backends)
    token = current_org_id.set(uuid4())
    try:
        try:
            async with resolved_provider_token(
                db_session,
                "{{ secret('vault://orgs/other-org/netbox/token') }}",
                provider_id="netbox:review",
                provider_type="netbox",
                operation="test",
            ) as value:
                resolved = value
        except Exception:
            resolved = None
        assert calls == [], (calls, resolved)
    finally:
        current_org_id.reset(token)


@pytest.mark.asyncio
async def test_purge_discards_watermarks(db_session, _netbox_registry):
    row = await _insert_provider_config(db_session)
    row.deleted_at = datetime.now(UTC)
    row.enabled = False
    await _insert_watermark(db_session)
    await _insert_provider_inventory_rows(db_session, row.id)
    await router.purge_provider_inventory(
        row.id,
        principal=Principal(sub="review", username="review", realm_roles=["admin"]),
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
async def test_exchange_exports_delta_settings(db_session, _netbox_registry):
    row = await _insert_provider_config(db_session)
    row.delta_sync_enabled = True
    row.full_reconcile_interval_seconds = 3600
    await db_session.commit()
    exported = (await InventoryProviderConfigAdapter().export_items(db_session))[0].payload
    assert (
        exported.get("delta_sync_enabled") is True
        and exported.get("full_reconcile_interval_seconds") == 3600
    ), exported


@pytest.mark.asyncio
async def test_exchange_scope_edit_discards_watermarks(db_session, _netbox_registry):
    row = await _insert_provider_config(db_session)
    await _insert_watermark(db_session)
    await InventoryProviderConfigAdapter().apply_upsert(
        db_session,
        row.id,
        {
            "name": "primary",
            "provider_type": "netbox",
            "config": {**row.config, "device_query": "tenant=new-tenant"},
            "object_types": [],
        },
    )
    await db_session.commit()
    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
async def test_exchange_accepts_existing_discovered_selection(db_session, _netbox_registry):
    from apps.api.models import InventoryDiscoveredObjectType
    from apps.api.services.inventory.discovery import mapping_to_json, spec_to_json

    row = await _insert_provider_config(db_session)
    row.object_types = ["review.widgets"]
    db_session.add(
        InventoryDiscoveredObjectType(
            provider_config_id=row.id,
            object_type="review.widgets",
            spec=spec_to_json(_bound_spec("review.widgets")),
            mapping=mapping_to_json(
                ObjectFieldMapping(object_type="review.widgets", identity="id", name_field="name")
            ),
            discovered_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    exported = (await InventoryProviderConfigAdapter().export_items(db_session))[0]
    await InventoryProviderConfigAdapter().apply_upsert(
        db_session, exported.natural_key, exported.payload
    )


@pytest.mark.asyncio
async def test_removed_discovered_family_is_staled(db_session, monkeypatch):
    provider_type = "reviewdiscovery"
    provider_id = provider_type + ":primary"
    families = ["keep", "review.widgets"]

    class Provider:
        id = provider_id
        supported_resources = frozenset({"keep"})
        capabilities = frozenset({Capability.READ, Capability.DISCOVER})

        async def discover(self, **kw):
            return DiscoveryResult(
                object_types=tuple(_bound_spec(f) for f in families),
                mappings={
                    f: ObjectFieldMapping(object_type=f, identity="id", name_field="name")
                    for f in families
                },
            )

        async def list_objects(self, object_type, **kw):
            return [
                ObjectDescriptor(
                    provider_id=provider_id, object_type=object_type, external_id="1", name="one"
                )
            ]

    registry_mod.ensure_provider_modules_loaded()
    monkeypatch.setattr(registry_mod, "_PROVIDER_TYPES", dict(registry_mod._PROVIDER_TYPES))
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Review",
        description="review",
        capabilities=["read", "discover"],
        supported_resources=["keep"],
        factory=lambda **kw: Provider(),
        config_model=NetBoxProviderConfig,
    )
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            object_types=["review.widgets"],
        )
    )
    await db_session.commit()
    await discover_provider_object_types(db_session, provider_id=provider_id)
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    families.remove("review.widgets")
    await discover_provider_object_types(db_session, provider_id=provider_id)
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    db_session.expire_all()
    row = (
        await db_session.execute(
            select(InventoryObject).where(InventoryObject.object_type == "review.widgets")
        )
    ).scalar_one()
    assert row.sync_status == "stale"


@pytest.mark.asyncio
async def test_inflight_scope_edit_cannot_recreate_old_scope_marker(db_session, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from apps.api.schemas import InventoryProviderConfigUpdate

    provider_type = "reviewrace"
    provider_id = provider_type + ":primary"

    class Provider:
        id = provider_id
        supported_resources = frozenset({"widget"})
        capabilities = frozenset({Capability.READ, Capability.DELTA})

        async def list_objects(self, object_type, **kw):
            async with async_sessionmaker(db_session.bind, expire_on_commit=False)() as other:
                await router.update_provider_config(
                    provider_id,
                    InventoryProviderConfigUpdate(config={"device_query": "tenant=new"}),
                    principal=Principal(sub="review", username="review", realm_roles=["admin"]),
                    org=DEFAULT_ORG_CTX,
                    db=other,
                )
            return [
                ObjectDescriptor(
                    provider_id=provider_id,
                    object_type="widget",
                    external_id="1",
                    name="old-scope",
                    source_version={"marker": "2026-09-18T00:00:01Z"},
                )
            ]

    registry_mod.ensure_provider_modules_loaded()
    monkeypatch.setattr(registry_mod, "_PROVIDER_TYPES", dict(registry_mod._PROVIDER_TYPES))
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Review",
        description="review",
        capabilities=["read", "delta"],
        supported_resources=["widget"],
        factory=lambda **kw: Provider(),
        config_model=NetBoxProviderConfig,
    )
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            config={
                "url": "https://netbox.example",
                "token_ref": "{{ env('NETBOX_TOKEN') }}",
                "device_query": "tenant=old",
            },
            delta_sync_enabled=True,
            object_types=["widget"],
        )
    )
    await db_session.commit()
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert result.status == "error"
    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []
    assert await db_session.scalar(select(InventoryProviderConfig.next_sync_at)) is None


@pytest.mark.asyncio
async def test_each_fully_read_site_family_reconciles_its_projected_rows(db_session, monkeypatch):
    from datetime import timedelta

    from apps.api.models import Site
    from tests.api.test_inventory_projection import _REGION_BINDING, _SITE_BINDING

    provider_type = "reviewsite"
    provider_id = provider_type + ":primary"
    rows = {
        f: [
            ObjectDescriptor(
                provider_id=provider_id,
                object_type=f,
                external_id="1",
                name=f,
                source_version={"marker": "2026-09-18T00:00:01Z"},
            )
        ]
        for f in ("site", "region")
    }

    class Provider:
        id = provider_id
        supported_resources = frozenset({"site", "region"})
        capabilities = frozenset({Capability.READ, Capability.DISCOVER, Capability.DELTA})

        async def discover(self, **kw):
            return DiscoveryResult(
                object_types=tuple(_bound_spec(f) for f in rows),
                mappings={
                    f: ObjectFieldMapping(object_type=f, identity="id", name_field="name")
                    for f in rows
                },
                bindings=(_SITE_BINDING, _REGION_BINDING),
            )

        async def list_objects(self, object_type, **kw):
            return rows[object_type]

    registry_mod.ensure_provider_modules_loaded()
    monkeypatch.setattr(registry_mod, "_PROVIDER_TYPES", dict(registry_mod._PROVIDER_TYPES))
    PluginRegistry().register_provider_type(
        provider_type=provider_type,
        display_name="Review",
        description="review",
        capabilities=["read", "discover", "delta"],
        supported_resources=["site", "region"],
        factory=lambda **kw: Provider(),
        config_model=NetBoxProviderConfig,
    )
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type=provider_type,
            name="primary",
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            delta_sync_enabled=True,
            object_types=[],
        )
    )
    await db_session.commit()
    await discover_provider_object_types(db_session, provider_id=provider_id)
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    watermark = (
        await db_session.execute(
            select(InventorySyncWatermark).where(InventorySyncWatermark.object_type == "site")
        )
    ).scalar_one()
    watermark.full_sync_at = datetime.now(UTC) - timedelta(hours=25)
    await db_session.commit()
    rows["site"] = []
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    db_session.expire_all()
    site = (await db_session.execute(select(Site).where(Site.external_id == "1"))).scalar_one()
    assert site.sync_status == "stale"


@pytest.mark.asyncio
async def test_exchange_restores_discovered_selection_and_sync_settings_before_discovery(
    db_session, _netbox_registry
):
    adapter = InventoryProviderConfigAdapter()
    payload = {
        "name": "restored",
        "provider_type": "netbox",
        "config": {"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
        "object_types": ["review.widgets"],
        "delta_sync_enabled": True,
        "full_reconcile_interval_seconds": 3600,
    }
    for _ in range(2):
        await adapter.apply_upsert(db_session, "netbox:restored", payload)
        await db_session.commit()
    row = await db_session.get(InventoryProviderConfig, "netbox:restored")
    assert row.object_types == ["review.widgets"]
    assert row.delta_sync_enabled is True
    assert row.full_reconcile_interval_seconds == 3600
    assert row.config_version == 1
    exported = (await adapter.export_items(db_session))[0].payload
    assert exported["object_types"] == payload["object_types"]
    assert exported["delta_sync_enabled"] is True
    assert exported["full_reconcile_interval_seconds"] == 3600


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace, allowed", [("default", True), ("other-org", False)])
async def test_inventory_secret_scope_is_the_provider_owner(
    db_session, _netbox_registry, monkeypatch, namespace, allowed
):
    from apps.api.services.inventory.errors import InventoryProviderError

    row = await _insert_provider_config(db_session)
    calls = []

    class Backend:
        def read(self, path):
            calls.append(path)
            return {"token": "synthetic-token"}

    async def backends(db, refs):
        return {"vault": Backend()}

    monkeypatch.setattr(token_resolver, "get_backend_clients", backends)
    ref = "{{ secret('vault://orgs/" + namespace + "/inventory/token') }}"

    async def resolve():
        async with resolved_provider_token(
            db_session, ref, provider_id=row.id, provider_type="netbox", operation="test"
        ) as token:
            return token

    if allowed:
        assert await resolve() == "synthetic-token"
        assert calls == ["orgs/default/inventory"]
    else:
        with pytest.raises(InventoryProviderError, match="reference resolution failed"):
            await resolve()
        assert calls == []


@pytest.mark.asyncio
async def test_removed_binding_stales_only_its_provider_and_prefixed_rows(db_session):
    from apps.api.models import Site
    from apps.api.services.inventory.projection import stale_removed_bindings
    from tests.api.test_inventory_projection import _REGION_BINDING, _SITE_BINDING

    await _object(db_session, "site", "1", "Site")
    await _object(db_session, "region", "1", "Region")
    await project_bound_families(
        db_session,
        provider_id=PROVIDER,
        bindings=[_SITE_BINDING, _REGION_BINDING],
        seen_at=datetime.now(UTC),
    )
    db_session.add(Site(provider_id="netbox:other", external_id="region:1", name="Other region"))
    await db_session.commit()
    await stale_removed_bindings(db_session, provider_id=PROVIDER, bindings=[_REGION_BINDING])
    await db_session.commit()
    db_session.expire_all()
    rows = (await db_session.execute(select(Site))).scalars().all()
    assert {(row.provider_id, row.external_id): row.sync_status for row in rows} == {
        (PROVIDER, "1"): "active",
        (PROVIDER, "region:1"): "stale",
        ("netbox:other", "region:1"): "active",
    }


@pytest.mark.asyncio
async def test_first_discovery_drops_unavailable_imported_selections(
    db_session, _netbox_registry, monkeypatch
):
    from apps.api.services.inventory import discovery

    row = await _insert_provider_config(db_session)
    row.object_types = ["review.missing"]
    await db_session.commit()

    class Provider:
        capabilities = frozenset({Capability.DISCOVER})

        async def discover(self, **kwargs):
            return DiscoveryResult(
                object_types=(_bound_spec("vlan"),),
                mappings={
                    "vlan": ObjectFieldMapping(object_type="vlan", identity="id", name_field="name")
                },
            )

    async def provider(*args, **kwargs):
        return Provider()

    monkeypatch.setattr(discovery, "get_provider", provider)
    await discover_provider_object_types(db_session, provider_id=row.id)
    await db_session.commit()
    await db_session.refresh(row)
    assert row.object_types == []
