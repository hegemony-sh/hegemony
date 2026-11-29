# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared schema freshness and provider-local discovery state."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from apps.api.models import (
    AuditLog,
    InventoryProviderConfig,
    InventorySchemaCache,
    Organization,
)
from apps.api.routers import inventory as inventory_router
from apps.api.services.inventory import discovery
from apps.api.services.inventory.schema_cache import SchemaCache
from apps.api.tenancy import current_org_id
from hegemony_inventory_sdk import Capability, DiscoveryResult, ObjectFieldMapping, ObjectTypeSpec
from tests.tenancy_helpers import org_ctx


@pytest.mark.asyncio
async def test_shared_schema_is_global_but_adoption_and_config_changes_are_provider_local(
    db_session, monkeypatch
):
    key = "a" * 64
    org_ids = [uuid4(), uuid4()]
    for index, org_id in enumerate(org_ids):
        db_session.add(Organization(id=org_id, slug=f"realm-{index}", name=f"Realm {index}"))
        await db_session.flush()
        db_session.add(
            InventoryProviderConfig(
                id=f"netbox:realm-{index}",
                name=f"realm-{index}",
                provider_type="netbox",
                org_id=org_id,
                enabled=True,
                config={},
                config_version=1,
            )
        )
    await db_session.commit()
    fetched = []
    adopted = []

    class Provider:
        discovery_cache_key = key
        capabilities = frozenset({Capability.DISCOVER})

        def __init__(self, provider_id):
            self.id = provider_id

        async def discover(self, *, context):
            cache = SchemaCache(db_session)
            schema: dict[str, Any] | None = await cache.get(key)
            if schema is None or context.operation == "discover":
                schema = {"openapi": "3.0.3", "info": {"version": str(len(fetched) + 1)}}
                await cache.put(key, schema)
                fetched.append(self.id)
            adopted.append(self.id)
            # A different binding for each provider must not come from the cache.
            return DiscoveryResult(
                source_version=schema["info"]["version"],
                object_types=(ObjectTypeSpec(id="widgets", display_name=self.id),),
                mappings={
                    "widgets": ObjectFieldMapping(
                        object_type="widgets", identity="id", name_field=self.id
                    )
                },
            )

    async def get_provider(db, provider_id, **kwargs):
        return Provider(provider_id)

    monkeypatch.setattr(discovery, "get_provider", get_provider)

    async def adopt(index):
        token = current_org_id.set(org_ids[index])
        try:
            await discovery.ensure_provider_discovery(
                db_session, provider_id=f"netbox:realm-{index}"
            )
            await db_session.commit()
        finally:
            current_org_id.reset(token)

    await adopt(0)
    await adopt(1)
    await adopt(0)
    assert fetched == ["netbox:realm-0"]
    assert adopted == ["netbox:realm-0", "netbox:realm-1"]
    assert len((await db_session.scalars(select(InventorySchemaCache))).all()) == 1
    for index in (0, 1):
        rows = await discovery.discovered_object_types(
            db_session, provider_id=f"netbox:realm-{index}"
        )
        assert rows["widgets"][1].name_field == f"netbox:realm-{index}"

    row = await db_session.get(InventoryProviderConfig, "netbox:realm-1")
    row.config_version += 1
    await adopt(1)
    assert adopted.count("netbox:realm-1") == 2
    assert len(fetched) == 1

    await discovery.discover_provider_object_types(db_session, provider_id="netbox:realm-0")
    await db_session.commit()
    await adopt(1)
    assert len(fetched) == 2
    assert adopted.count("netbox:realm-1") == 3

    cached = await db_session.get(InventorySchemaCache, key)
    cached.updated_at = datetime.now(UTC) - timedelta(days=2)
    await db_session.commit()
    await adopt(0)
    await adopt(1)
    assert len(fetched) == 3


@pytest.mark.asyncio
async def test_cache_write_rolls_back_with_failed_discovery_transaction(db_session):
    cache = SchemaCache(db_session)
    key = "b" * 64
    with pytest.raises(IntegrityError):
        # A savepoint models the editor's best-effort discovery boundary.
        async with db_session.begin_nested():
            await cache.put(key, {"openapi": "3.0.3"})
            # A duplicate insert fails after the cache write was flushed, exercising
            # a real database rollback while leaving the assertion below reachable.
            await db_session.execute(
                insert(InventorySchemaCache).values(
                    key=key, schema={"openapi": "3.0.3"}, updated_at=datetime.now(UTC)
                )
            )
    assert await cache.get(key) is None


@pytest.mark.asyncio
async def test_an_automatic_adoption_is_audited_once_and_a_no_op_read_is_not(
    db_session, monkeypatch
):
    """The object-types listing can change a provider; when it does, the audit log says so.

    Reading a NetBox provider's object types adopts a refreshed shared schema, which
    bumps the config version, can rewrite the selection and stale rows. That is a state
    change nobody asked for, recorded under a system actor. A read that adopts nothing
    -- the schema it holds is the schema in the cache -- bumps nothing and records
    nothing, however often it is repeated.
    """
    key = "c" * 64
    org_ids = [uuid4(), uuid4()]
    orgs = []
    for index, org_id in enumerate(org_ids):
        org = Organization(id=org_id, slug=f"adopt-{index}", name=f"Adopt {index}")
        orgs.append(org)
        db_session.add(org)
        await db_session.flush()
        db_session.add(
            InventoryProviderConfig(
                id=f"netbox:adopt-{index}",
                name=f"adopt-{index}",
                provider_type="netbox",
                org_id=org_id,
                enabled=True,
                config={},
                config_version=1,
            )
        )
    await db_session.commit()
    fetched: list[str] = []

    class Provider:
        discovery_cache_key = key
        capabilities = frozenset({Capability.DISCOVER})

        def __init__(self, provider_id):
            self.id = provider_id

        async def discover(self, *, context):
            cache = SchemaCache(db_session)
            schema: dict[str, Any] | None = await cache.get(key)
            if schema is None or context.operation == "discover":
                schema = {"openapi": "3.0.3", "info": {"version": str(len(fetched) + 1)}}
                await cache.put(key, schema)
                fetched.append(self.id)
            return DiscoveryResult(
                source_version=schema["info"]["version"],
                object_types=(ObjectTypeSpec(id="widgets", display_name=self.id),),
                mappings={
                    "widgets": ObjectFieldMapping(
                        object_type="widgets", identity="id", name_field=self.id
                    )
                },
            )

    async def get_provider(db, provider_id, **kwargs):
        return Provider(provider_id)

    monkeypatch.setattr(discovery, "get_provider", get_provider)

    async def read(index: int) -> None:
        token = current_org_id.set(org_ids[index])
        try:
            await inventory_router.get_object_types(
                org=org_ctx(orgs[index]), db=db_session, provider_id=f"netbox:adopt-{index}"
            )
        finally:
            current_org_id.reset(token)

    async def version(index: int) -> int:
        return await db_session.scalar(
            select(InventoryProviderConfig.config_version).where(
                InventoryProviderConfig.id == f"netbox:adopt-{index}"
            )
        )

    async def adoption_entries(index: int) -> list[AuditLog]:
        rows = await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.resource_id == f"netbox:adopt-{index}")
            .order_by(AuditLog.ts)
        )
        return list(rows)

    # First read: the provider adopts the shared schema (its first discovery).
    await read(1)
    assert await version(1) == 2
    (first,) = await adoption_entries(1)
    assert (first.action, first.event_type, first.outcome) == (
        "discover",
        "entity.discovered",
        "success",
    )
    assert first.actor_sub == "system:inventory-discovery"
    assert first.actor_auth_method == "system"
    assert first.org_id == org_ids[1]
    assert first.details_json["reason"] == "shared schema adopted"
    assert first.details_json["schema_version"] == "1"
    assert first.details_json["before"]["object_types"] == []
    assert first.details_json["after"]["object_types"] == ["widgets"]

    # Repeated reads adopt nothing: no version bump, no entry.
    await read(1)
    await read(1)
    assert await version(1) == 2
    assert len(await adoption_entries(1)) == 1

    # A peer's explicit discovery refreshes the shared cache...
    token = current_org_id.set(org_ids[0])
    try:
        await discovery.discover_provider_object_types(db_session, provider_id="netbox:adopt-0")
        await db_session.commit()
    finally:
        current_org_id.reset(token)
    # ...and the next read adopts it, exactly once.
    await read(1)
    await read(1)
    assert await version(1) == 3
    entries = await adoption_entries(1)
    assert len(entries) == 2
    assert entries[1].details_json["previous_schema_version"] == "1"
    assert entries[1].details_json["schema_version"] == "2"
    assert entries[1].details_json["before"]["source_version"] == "1"
    assert entries[1].details_json["after"]["source_version"] == "2"
