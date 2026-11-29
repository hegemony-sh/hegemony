# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic object store: materialize_objects, stale/restore lifecycle, and sync wiring."""

from __future__ import annotations

import builtins
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryObject
from apps.api.services.inventory.object_store import (
    EXTERNAL_ID_MAX_LENGTH,
    FULL_NAME_KEYS,
    NAME_MAX_LENGTH,
    _row_values,
    mark_objects_stale,
    materialize_objects,
    restore_objects,
)
from apps.api.services.inventory.sync import _sync_generic_object_types
from hegemony_inventory_sdk import (
    DeviceDescriptor,
    InventoryProvider,
    ObjectDescriptor,
    ObjectRelationship,
    ProviderCallContext,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
)


def _prefix(
    external_id: str = "p1", name: str = "10.0.0.0/24", provider_id: str = "acme:1"
) -> ObjectDescriptor:
    return ObjectDescriptor(
        provider_id=provider_id,
        object_type="ip_prefix",
        external_id=external_id,
        name=name,
        attributes={"prefix": name},
    )


def test_postgresql_object_row_includes_active_org() -> None:
    org_id = uuid4()
    values = _row_values("ip_prefix", _prefix(), org_id=org_id)
    assert values["org_id"] == org_id


@pytest.mark.asyncio
async def test_materialize_objects_inserts_then_updates(db_session: AsyncSession) -> None:
    res1 = await materialize_objects("ip_prefix", [_prefix(name="10.0.0.0/24")], db_session)
    await db_session.commit()
    assert (res1.created_count, res1.updated_count) == (1, 0)
    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.object_type == "ip_prefix"
    assert row.attributes["prefix"] == "10.0.0.0/24"
    assert "last_seen_at" not in row.descriptive

    res2 = await materialize_objects("ip_prefix", [_prefix(name="10.0.0.0/25")], db_session)
    await db_session.commit()
    assert (res2.created_count, res2.updated_count) == (0, 1)
    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.attributes["prefix"] == "10.0.0.0/25"


@pytest.mark.asyncio
async def test_materialize_objects_uses_normalized_external_id(
    db_session: AsyncSession,
) -> None:
    res1 = await materialize_objects(
        "ip_prefix", [_prefix(external_id=" p1 ", name="10.0.0.0/24")], db_session
    )
    await db_session.commit()
    assert (res1.created_count, res1.updated_count) == (1, 0)

    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.external_id == "p1"

    res2 = await materialize_objects(
        "ip_prefix", [_prefix(external_id="p1", name="10.0.0.0/25")], db_session
    )
    await db_session.commit()
    assert (res2.created_count, res2.updated_count) == (0, 1)

    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.external_id == "p1"
    assert row.attributes["prefix"] == "10.0.0.0/25"


@pytest.mark.asyncio
async def test_materialize_objects_rejects_missing_external_id(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="stable external_id"):
        await materialize_objects("ip_prefix", [_prefix(external_id="   ")], db_session)


@pytest.mark.asyncio
async def test_materialize_objects_rejects_duplicate_external_id(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="duplicate external ids"):
        await materialize_objects(
            "ip_prefix", [_prefix(external_id="x"), _prefix(external_id="x")], db_session
        )


def test_the_length_limits_are_the_columns() -> None:
    def length(column: str) -> int | None:
        column_type = InventoryObject.__table__.c[column].type
        assert isinstance(column_type, String)
        return column_type.length

    assert length("name") == NAME_MAX_LENGTH
    assert length("display_name") == NAME_MAX_LENGTH
    assert length("external_id") == EXTERNAL_ID_MAX_LENGTH


def test_a_name_too_long_for_its_column_is_cut_to_fit() -> None:
    """A NetBox plugin family named by a PEM key once failed the whole sync in PostgreSQL."""
    pem = "-----BEGIN PUBLIC KEY-----" + "A" * 400 + "-----END PUBLIC KEY-----"

    def row(name: str, display_name: str | None = None) -> dict[str, Any]:
        # No attributes: nothing but the row itself can keep the full value.
        return _row_values(
            "secrets.user_keys",
            ObjectDescriptor(
                provider_id="acme:1",
                object_type="secrets.user_keys",
                external_id="1",
                name=name,
                display_name=display_name,
            ),
        )

    named = row(pem)
    assert named["name"] == pem[:NAME_MAX_LENGTH]
    assert named["display_name"] == pem[:NAME_MAX_LENGTH]
    # Cut to fit, not lost; and a display name that is only the name is kept once.
    assert named["descriptive"][FULL_NAME_KEYS["name"]] == pem
    assert FULL_NAME_KEYS["display_name"] not in named["descriptive"]
    assert named["attributes"] == {}

    shown = row("superadmin", "x" * 300)
    assert shown["name"] == "superadmin"
    assert shown["display_name"] == "x" * NAME_MAX_LENGTH
    assert shown["descriptive"][FULL_NAME_KEYS["display_name"]] == "x" * 300
    assert FULL_NAME_KEYS["name"] not in shown["descriptive"]

    both = row(pem, "y" * 300)
    assert both["descriptive"][FULL_NAME_KEYS["name"]] == pem
    assert both["descriptive"][FULL_NAME_KEYS["display_name"]] == "y" * 300

    # A name that fits exactly keeps nothing extra.
    fits = row("n" * NAME_MAX_LENGTH, "d" * NAME_MAX_LENGTH)
    assert set(FULL_NAME_KEYS.values()).isdisjoint(fits["descriptive"])


@pytest.mark.asyncio
async def test_materialize_objects_rejects_an_external_id_too_long_to_store(
    db_session: AsyncSession,
) -> None:
    with pytest.raises(ValueError, match="longer than 1024 characters"):
        await materialize_objects(
            "ip_prefix", [_prefix(external_id="x" * (EXTERNAL_ID_MAX_LENGTH + 1))], db_session
        )
    # A key that fits exactly is still stored.
    result = await materialize_objects(
        "ip_prefix", [_prefix(external_id="x" * EXTERNAL_ID_MAX_LENGTH)], db_session
    )
    assert result.created_count == 1


@pytest.mark.asyncio
async def test_materialize_objects_allows_duplicate_external_id_across_providers(
    db_session: AsyncSession,
) -> None:
    result = await materialize_objects(
        "ip_prefix",
        [
            _prefix(external_id="shared", provider_id="acme:1"),
            _prefix(external_id="shared", provider_id="acme:2", name="10.0.1.0/24"),
        ],
        db_session,
    )
    await db_session.commit()

    assert result.created_count == 2
    rows = (await db_session.execute(select(InventoryObject))).scalars().all()
    assert {(row.provider_id, row.external_id) for row in rows} == {
        ("acme:1", "shared"),
        ("acme:2", "shared"),
    }


@pytest.mark.asyncio
async def test_stale_then_restore_lifecycle(db_session: AsyncSession) -> None:
    seen1 = datetime.now(UTC)
    res = await materialize_objects(
        "ip_prefix", [_prefix(external_id="p1"), _prefix(external_id="p2")], db_session
    )
    await restore_objects(db_session, res.object_ids, seen1)
    await db_session.commit()

    # Next sync only returns p1 -> p2 should be marked stale.
    seen2 = seen1 + timedelta(seconds=1)
    res2 = await materialize_objects("ip_prefix", [_prefix(external_id="p1")], db_session)
    await restore_objects(db_session, res2.object_ids, seen2)
    stale = await mark_objects_stale(db_session, "acme:1", "ip_prefix", seen2)
    await db_session.commit()
    assert stale == 1
    statuses = {
        r.external_id: r.sync_status
        for r in (await db_session.execute(select(InventoryObject))).scalars()
    }
    assert statuses == {"p1": "active", "p2": "stale"}

    # p2 reappears -> restored from stale.
    seen3 = seen2 + timedelta(seconds=1)
    res3 = await materialize_objects(
        "ip_prefix", [_prefix(external_id="p1"), _prefix(external_id="p2")], db_session
    )
    restored = await restore_objects(db_session, res3.object_ids, seen3)
    await db_session.commit()
    assert restored == 1


class _PrefixProvider(InventoryProvider):
    """A provider that serves a net-new object type (ip_prefix) via list_objects."""

    id = "acme:1"
    provider_type = "acme"
    capabilities = frozenset()
    supported_resources = frozenset({ResourceType.IP_PREFIX})
    config_schema: Mapping[str, Any] = {}

    async def list(
        self,
        resource_type: ResourceType,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ResourceRef]:
        return []

    async def get(
        self, resource_type: ResourceType, external_id: str, *, context: ProviderCallContext
    ) -> DeviceDescriptor | SiteRef | ResourceRef:
        raise NotImplementedError

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        return []

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        return []

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        return ProviderTestResult(ok=True, provider_id=self.id, provider_type=self.provider_type)

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        return [
            ObjectDescriptor(
                provider_id=self.id,
                object_type="ip_prefix",
                external_id="p1",
                name="10.0.0.0/24",
                attributes={"prefix": "10.0.0.0/24"},
                relationships=(
                    ObjectRelationship(
                        rel="site", target_object_type="site", target_external_id="s1"
                    ),
                ),
            )
        ]


class _WrongProviderIdProvider(_PrefixProvider):
    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        return [
            ObjectDescriptor(
                provider_id="acme:other",
                object_type="ip_prefix",
                external_id="p1",
                name="10.0.0.0/24",
            )
        ]


class _PagedPrefixProvider(_PrefixProvider):
    duplicate = False

    async def iter_object_pages(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        context: ProviderCallContext,
    ) -> AsyncIterator[builtins.list[ObjectDescriptor]]:
        yield [_prefix(external_id="p1")]
        second_external_id = "p1" if self.duplicate else "p2"
        yield [_prefix(external_id=second_external_id, name="10.0.1.0/24")]


class _DuplicatePagedPrefixProvider(_PagedPrefixProvider):
    duplicate = True


class _OversizedPrefixProvider(_PrefixProvider):
    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        return [
            _prefix(external_id="long-name", name="n" * 1000),
            _prefix(external_id="i" * (EXTERNAL_ID_MAX_LENGTH + 1)),
        ]


@pytest.mark.asyncio
async def test_sync_generic_object_types_materializes_custom_type(
    db_session: AsyncSession,
) -> None:
    outcome = await _sync_generic_object_types(
        _PrefixProvider(),
        db_session,
        provider_id="acme:1",
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="x",
    )
    assert (outcome.added, outcome.updated) == (1, 0)
    assert outcome.failures == {}
    row = (
        await db_session.execute(
            select(InventoryObject).where(InventoryObject.object_type == "ip_prefix")
        )
    ).scalar_one()
    assert row.external_id == "p1"
    assert row.relationships[0]["rel"] == "site"


@pytest.mark.asyncio
async def test_sync_generic_object_types_materializes_page_streams(
    db_session: AsyncSession,
) -> None:
    outcome = await _sync_generic_object_types(
        _PagedPrefixProvider(),
        db_session,
        provider_id="acme:1",
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="x",
    )
    assert (outcome.added, outcome.updated, outcome.failures) == (2, 0, {})
    rows = (await db_session.execute(select(InventoryObject))).scalars().all()
    assert {row.external_id for row in rows} == {"p1", "p2"}


@pytest.mark.asyncio
async def test_sync_page_stream_rejects_cross_page_duplicates_atomically(
    db_session: AsyncSession,
) -> None:
    outcome = await _sync_generic_object_types(
        _DuplicatePagedPrefixProvider(),
        db_session,
        provider_id="acme:1",
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="x",
    )
    failure = outcome.failures["ip_prefix"]
    assert "duplicate external ids" in failure["message"]
    assert (await db_session.execute(select(InventoryObject))).scalars().all() == []


@pytest.mark.asyncio
async def test_an_identity_too_long_to_store_fails_only_its_object_type(
    db_session: AsyncSession,
) -> None:
    """Refused as a per-type failure, not left for the database to fail the sync with."""
    outcome = await _sync_generic_object_types(
        _OversizedPrefixProvider(),
        db_session,
        provider_id="acme:1",
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="x",
    )
    failure = outcome.failures["ip_prefix"]
    assert failure["code"] == "schema_validation_failed"
    assert "longer than 1024 characters" in failure["message"]
    assert (await db_session.execute(select(InventoryObject))).scalars().all() == []


@pytest.mark.asyncio
async def test_sync_generic_object_types_rejects_cross_provider_descriptors(
    db_session: AsyncSession,
) -> None:
    outcome = await _sync_generic_object_types(
        _WrongProviderIdProvider(),
        db_session,
        provider_id="acme:1",
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="x",
    )

    # Refused per type rather than raised: the type is recorded as failed with
    # the validation code, nothing of it is written, and other types still sync.
    failure = outcome.failures["ip_prefix"]
    assert failure["code"] == "schema_validation_failed"
    assert "different provider_id" in failure["message"]
    assert failure["retryable"] is False
    assert (await db_session.execute(select(InventoryObject))).scalars().all() == []


@pytest.mark.asyncio
async def test_sync_generic_object_types_honours_the_provider_selection(
    db_session: AsyncSession,
) -> None:
    provider = _PrefixProvider()
    common: dict[str, Any] = {"provider_id": "acme:1", "config_version": 1, "query_hash": "x"}

    first = await _sync_generic_object_types(
        provider, db_session, seen_at=datetime.now(UTC), **common
    )
    assert first.added == 1

    # Deselected in the provider config: nothing is fetched, and the row the
    # earlier sync stored reads stale rather than active for ever.
    later = datetime.now(UTC) + timedelta(seconds=1)
    skipped = await _sync_generic_object_types(
        provider, db_session, seen_at=later, enabled_object_types=[], **common
    )
    assert (skipped.added, skipped.updated, skipped.stale) == (0, 0, 1)
    assert skipped.failures == {}
    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.sync_status == "stale"

    # Selected again: fetched and restored.
    restored = await _sync_generic_object_types(
        provider,
        db_session,
        seen_at=later + timedelta(seconds=1),
        enabled_object_types=["ip_prefix"],
        **common,
    )
    assert restored.restored == 1
    row = (await db_session.execute(select(InventoryObject))).scalar_one()
    assert row.sync_status == "active"
