# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PostgreSQL only: the "referenced by" read behind inventory and site pages.

``apps/api/services/inventory/references.py`` finds the objects whose edges point at
one object. On PostgreSQL that is a JSONB containment test (``relationships @>``)
joined to ``jsonb_array_elements``; the rest of the suite runs the SQLite spelling
(``tests/api/test_inventory_references.py``). This runs the PostgreSQL one against
the migrated database ``HEGEMONY_TEST_DATABASE_URL`` names, checks that the planner
can use the ``jsonb_path_ops`` index the migration adds, and skips otherwise.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.models import InventoryObject, Organization
from apps.api.services.inventory.references import referenced_by_groups, referencing_page
from apps.api.tenancy import DEFAULT_ORG_ID

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _PG_URL.startswith("postgresql"),
    reason="set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run",
)


@pytest_asyncio.fixture
async def db() -> AsyncIterator[tuple[AsyncSession, str]]:
    """A session and a provider id of its own; deletes that provider's objects after."""
    engine = create_async_engine(_PG_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    provider_id = f"netbox:refs-{uuid4().hex[:8]}"
    try:
        async with factory() as session:
            assert await session.get(Organization, DEFAULT_ORG_ID) is not None, (
                "HEGEMONY_TEST_DATABASE_URL must name a migrated database"
            )
            yield session, provider_id
    finally:
        async with factory() as session:
            await session.execute(
                delete(InventoryObject).where(InventoryObject.provider_id == provider_id)
            )
            await session.commit()
        await engine.dispose()


def _edge(rel: str, object_type: str, external_id: str) -> dict[str, str]:
    return {"rel": rel, "target_object_type": object_type, "target_external_id": external_id}


@pytest.mark.asyncio
async def test_referenced_by_groups_and_pages_on_postgresql(
    db: tuple[AsyncSession, str],
) -> None:
    session, provider_id = db

    def add(object_type: str, external_id: str, edges: list[dict[str, str]]) -> InventoryObject:
        row = InventoryObject(
            object_type=object_type,
            provider_id=provider_id,
            external_id=external_id,
            name=f"{object_type}-{external_id}",
            attributes={},
            relationships=edges,
            org_id=DEFAULT_ORG_ID,
        )
        session.add(row)
        return row

    tenant = add("netbox.tenant", "7", [])
    for index in range(3):
        add("netbox.device", f"d{index}", [_edge("tenant", "netbox.tenant", "7")])
    add(
        "netbox.cable",
        "c1",
        [_edge("tenant", "netbox.tenant", "7"), _edge("owner", "netbox.tenant", "7")],
    )
    add("netbox.device", "x", [_edge("tenant", "netbox.tenant", "8")])
    await session.commit()

    groups, total = await referenced_by_groups(session, tenant)
    assert [(g.object_type, g.rel, g.count) for g in groups] == [
        ("netbox.device", "tenant", 3),
        ("netbox.cable", "owner", 1),
        ("netbox.cable", "tenant", 1),
    ]
    assert total == 4

    rows, count = await referencing_page(
        session, tenant, object_type="netbox.device", rel="tenant", page=2, per_page=2
    )
    assert ([item.row.external_id for item in rows], count) == (["d2"], 3)


@pytest.mark.asyncio
async def test_the_containment_query_can_use_the_edge_index(
    db: tuple[AsyncSession, str],
) -> None:
    """With sequential scans off, the plan reads the jsonb_path_ops GIN index."""
    session, _ = db
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(
        row[0]
        for row in (
            await session.execute(
                text(
                    "EXPLAIN SELECT id FROM inventory_objects WHERE relationships @> "
                    """'[{"target_object_type": "netbox.tenant", "target_external_id": "7"}]'"""
                )
            )
        ).all()
    )
    assert "ix_inventory_objects_relationships_gin" in plan, plan
