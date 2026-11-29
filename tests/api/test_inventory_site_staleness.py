# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Provider-driven site staleness: stale/restore lifecycle and local-site safety.

Devices and inventory_objects have always been marked stale when a provider stops
reporting them; sites had no ``sync_status`` column at all, so a site deleted
upstream stayed in the local inventory forever.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryProviderConfig, Site
from apps.api.services.inventory.materialization import materialize_device_descriptors
from apps.api.services.inventory.sync import (
    _mark_missing_sites_stale,
    _restore_and_touch_sites,
    run_provider_sync,
)
from hegemony_inventory_sdk import (
    Capability,
    InventoryProvider,
    ProviderTestResult,
    ResourceType,
    SiteRef,
)

PROVIDER = "netbox:primary"

#: Mutated between syncs to simulate a site disappearing upstream.
_PROVIDER_SITES: list[str] = []


def _site(external_id: str, name: str | None = None) -> SiteRef:
    return SiteRef(provider_id=PROVIDER, external_id=external_id, name=name or external_id)


async def _sync(db: AsyncSession, sites: list[SiteRef], seen_at: datetime) -> tuple[int, int]:
    """Run one site-only materialization pass and return (restored, stale)."""
    result = await materialize_device_descriptors(
        [], db, sites=sites, selector_type="provider_auto_sync", selector_index=0
    )
    restored = await _restore_and_touch_sites(db, PROVIDER, result.site_ids, seen_at)
    stale = await _mark_missing_sites_stale(db, PROVIDER, seen_at)
    await db.commit()
    return restored, stale


async def _statuses(db: AsyncSession) -> dict[str, str]:
    rows = (await db.execute(select(Site))).scalars().all()
    return {str(row.external_id): row.sync_status for row in rows}


@pytest.mark.asyncio
async def test_site_stale_then_restore_lifecycle(db_session: AsyncSession) -> None:
    seen1 = datetime.now(UTC)
    _, stale = await _sync(db_session, [_site("prg1"), _site("ams1")], seen1)
    assert stale == 0
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "active"}

    # ams1 disappears upstream -> marked stale, never deleted.
    seen2 = seen1 + timedelta(seconds=1)
    _, stale = await _sync(db_session, [_site("prg1")], seen2)
    assert stale == 1
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "stale"}

    # ams1 comes back -> restored.
    seen3 = seen2 + timedelta(seconds=1)
    restored, stale = await _sync(db_session, [_site("prg1"), _site("ams1")], seen3)
    assert restored == 1
    assert stale == 0
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "active"}


@pytest.mark.asyncio
async def test_materialized_sites_are_stamped_active_and_seen(db_session: AsyncSession) -> None:
    seen_at = datetime.now(UTC)
    await _sync(db_session, [_site("prg1")], seen_at)

    row = (await db_session.execute(select(Site))).scalar_one()
    assert row.sync_status == "active"
    assert row.last_seen_at is not None


@pytest.mark.asyncio
async def test_local_sites_are_never_marked_stale(db_session: AsyncSession) -> None:
    """A provider has no authority over hand-created sites.

    Local sites carry ``provider_id == 'local'``, which a provider id can never
    equal, so the provider-scoped filter is what protects them.
    """
    db_session.add(Site(provider_id="local", external_id=None, name="hand-made"))
    await db_session.commit()

    seen_at = datetime.now(UTC)
    _, stale = await _sync(db_session, [_site("prg1")], seen_at)

    assert stale == 0
    local = (await db_session.execute(select(Site).where(Site.provider_id == "local"))).scalar_one()
    assert local.sync_status == "active"


@pytest.mark.asyncio
async def test_another_providers_sites_are_untouched(db_session: AsyncSession) -> None:
    """Stale-marking is scoped to the provider that just synced."""
    other = SiteRef(provider_id="git:main", external_id="lon1", name="London")
    await materialize_device_descriptors(
        [], db_session, sites=[other], selector_type="provider_auto_sync", selector_index=0
    )
    await db_session.commit()

    seen_at = datetime.now(UTC)
    _, stale = await _sync(db_session, [_site("prg1")], seen_at)

    assert stale == 0
    row = (
        await db_session.execute(select(Site).where(Site.provider_id == "git:main"))
    ).scalar_one()
    assert row.sync_status == "active"


class _SiteProvider(InventoryProvider):
    """Minimal device+site provider whose site listing is swappable per sync."""

    provider_type = "netbox"
    capabilities = frozenset({Capability.READ})
    supported_resources = frozenset({ResourceType.DEVICE, ResourceType.SITE})
    config_schema: dict = {}

    def __init__(self, **_kwargs: object) -> None:
        self.id = PROVIDER

    async def list(self, resource_type, query=None, *, limit=None, cursor=None, context):
        return []

    async def get(self, resource_type, external_id, *, context):
        raise NotImplementedError

    async def query_devices(self, expr, *, limit=None, context):
        return []

    async def list_sites(self, *, limit=None, context):
        return [_site(external_id) for external_id in _PROVIDER_SITES]

    async def test_connection(self, *, context):
        return ProviderTestResult(ok=True, provider_id=self.id, provider_type=self.provider_type)


@pytest.mark.asyncio
async def test_full_provider_sync_marks_a_vanished_site_stale(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end through ``run_provider_sync``: the wiring, not just the helpers.

    Sites had no staleness at all, so a site deleted upstream stayed active in the
    local inventory forever no matter how many syncs ran.
    """
    from apps.api.services.inventory import sync as sync_module

    db_session.add(
        InventoryProviderConfig(
            id=PROVIDER,
            provider_type="netbox",
            name="primary",
            enabled=True,
            config={},
            config_version=1,
        )
    )
    await db_session.commit()

    async def fake_get_provider(*_args: object, **_kwargs: object) -> _SiteProvider:
        return _SiteProvider()

    monkeypatch.setattr(sync_module, "get_provider", fake_get_provider)

    _PROVIDER_SITES[:] = ["prg1", "ams1"]
    first = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="manual")
    assert first.status == "ok"
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "active"}

    # ams1 is removed upstream.
    _PROVIDER_SITES[:] = ["prg1"]
    second = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="manual")
    assert second.status == "ok"
    assert second.counts.sites_stale == 1
    # Site transitions stay out of the device counters: an audit entry reading
    # items_stale=1 must mean a device, never a site.
    assert second.counts.items_stale == 0
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "stale"}

    # ...and comes back.
    _PROVIDER_SITES[:] = ["prg1", "ams1"]
    third = await run_provider_sync(db_session, provider_id=PROVIDER, trigger_source="manual")
    assert third.counts.sites_restored == 1
    assert third.counts.items_restored == 0
    assert await _statuses(db_session) == {"prg1": "active", "ams1": "active"}


@pytest.mark.asyncio
async def test_a_foreign_site_ref_cannot_reactivate_another_providers_site(
    db_session: AsyncSession,
) -> None:
    """Restoring is scoped by provider, not by row id alone.

    Site ids come from descriptors the provider supplied, so a provider that
    reports a ``SiteRef`` carrying another provider's id would otherwise be able
    to clear that provider's stale mark and re-stamp its ``last_seen_at``.
    """
    foreign = SiteRef(provider_id="git:main", external_id="lon1", name="London")
    result = await materialize_device_descriptors(
        [], db_session, sites=[foreign], selector_type="provider_auto_sync", selector_index=0
    )
    foreign_id = next(iter(result.site_ids))
    await db_session.execute(update(Site).where(Site.id == foreign_id).values(sync_status="stale"))
    await db_session.commit()

    # PROVIDER claims the other provider's row id.
    restored = await _restore_and_touch_sites(db_session, PROVIDER, {foreign_id}, datetime.now(UTC))
    await db_session.commit()

    assert restored == 0
    row = (await db_session.execute(select(Site).where(Site.id == foreign_id))).scalar_one()
    assert row.sync_status == "stale"
    assert row.last_seen_at is None
