# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The site adapter leaves provider-sourced sites alone.

Provider-sourced sites are read-only through the API; Configuration Exchange
must not be the back door. These pin that a provider tree is never exported
as local YAML, and that a bundle path landing on a provider site or naming a
provider parent is refused rather than applied -- the same rule
``DeviceAdapter`` already enforces for devices.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Site
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.site import SiteAdapter

PROVIDER = "netbox:primary"


async def _seed(db: AsyncSession) -> dict[str, Site]:
    """One local tree (Global/Europe) and one provider tree (Gondor/Minas Tirith)."""
    local_root = Site(id=uuid4(), name="Global", provider_id="local")
    local_child = Site(id=uuid4(), name="Europe", provider_id="local", parent_id=local_root.id)
    region = Site(id=uuid4(), name="Gondor", provider_id=PROVIDER, external_id="region:gondor")
    city = Site(
        id=uuid4(),
        name="Minas Tirith",
        provider_id=PROVIDER,
        external_id="mt1",
        parent_id=region.id,
        tags={"node_type": "site"},
    )
    db.add_all([local_root, local_child, region, city])
    await db.commit()
    return {"root": local_root, "child": local_child, "region": region, "city": city}


@pytest.mark.asyncio
async def test_export_carries_only_local_sites(db_session: AsyncSession) -> None:
    await _seed(db_session)

    items = await SiteAdapter().export_items(db_session)

    assert [item.natural_key for item in items] == ["Global", "Global/Europe"]
    live = await SiteAdapter().load_live_payloads(db_session)
    assert set(live) == {"Global", "Global/Europe"}


@pytest.mark.asyncio
async def test_a_bundle_path_landing_on_a_provider_site_is_refused(
    db_session: AsyncSession,
) -> None:
    rows = await _seed(db_session)

    with pytest.raises(PlatformSyncError) as excinfo:
        await SiteAdapter().apply_upsert(
            db_session, "Gondor/Minas Tirith", {"name": "Renamed", "parent": "Gondor"}
        )

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert PROVIDER in str(excinfo.value.detail)
    await db_session.refresh(rows["city"])
    assert rows["city"].name == "Minas Tirith"


@pytest.mark.asyncio
async def test_a_local_site_cannot_be_placed_under_a_provider_parent(
    db_session: AsyncSession,
) -> None:
    await _seed(db_session)

    with pytest.raises(PlatformSyncError) as excinfo:
        await SiteAdapter().apply_upsert(db_session, "Gondor/Osgiliath", {"parent": "Gondor"})

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"
    assert "provider-sourced" in str(excinfo.value.detail)
    created = (
        await db_session.execute(select(Site).where(Site.name == "Osgiliath"))
    ).scalar_one_or_none()
    assert created is None
