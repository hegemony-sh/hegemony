# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run's device snapshot carries the device's site and display name.

The worker never queries inventory, so tools that group devices by site (the
Ansible inventory's ``site_*`` groups) read the site from the snapshot. The
path spells the site tree from the root, as Configuration Exchange does.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, Site
from apps.api.services.runs import build_device_data, device_site_refs


async def _site(db_session: AsyncSession, name: str, parent_id: UUID | None = None) -> Site:
    site = Site(
        id=uuid4(),
        provider_id="local",
        external_id=None,
        display_name=name,
        name=name,
        description=None,
        location=None,
        tags={},
        descriptive={},
        parent_id=parent_id,
    )
    db_session.add(site)
    await db_session.commit()
    await db_session.refresh(site)
    return site


def _device(name: str, site_id: UUID | None) -> Device:
    return Device(
        id=uuid4(),
        name=name,
        display_name=f"{name} (core)",
        mgmt_host="192.0.2.10",
        mgmt_port=22,
        platform="ios-xe",
        site_id=site_id,
        access_config={},
        tags={},
        descriptive={},
        tags_local={},
    )


@pytest.mark.asyncio
async def test_site_refs_spell_the_tree_from_the_root(db_session: AsyncSession) -> None:
    emea = await _site(db_session, "emea")
    nl = await _site(db_session, "nl", emea.id)
    ams = await _site(db_session, "ams01", nl.id)
    devices = [_device("r1", ams.id), _device("r2", emea.id), _device("r3", None)]

    refs = await device_site_refs(db_session, devices)

    assert refs == {
        ams.id: {"id": str(ams.id), "name": "ams01", "path": "emea/nl/ams01"},
        emea.id: {"id": str(emea.id), "name": "emea", "path": "emea"},
    }


@pytest.mark.asyncio
async def test_site_refs_without_sites_query_nothing(db_session: AsyncSession) -> None:
    assert await device_site_refs(db_session, [_device("r1", None)]) == {}


def test_snapshot_carries_site_and_display_name() -> None:
    site = {"id": "s1", "name": "ams01", "path": "emea/nl/ams01"}
    device = _device("r1", uuid4())

    payload = build_device_data(device, site=site)

    assert payload["site"] == site
    assert payload["site"] is not site
    assert payload["display_name"] == "r1 (core)"
    assert build_device_data(_device("r2", None))["site"] is None
