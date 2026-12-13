# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What points at an inventory object: its incoming edges, the reverse of relationships.

An object stores only the edges it carries (a device's ``site``, ``tenant``, ...). The
other direction -- the devices at a site, the prefixes of a tenant -- is a read across
every object that carries an edge to it. Edges never cross providers or orgs: a provider
links objects it stored itself, so the read is bounded to the target's provider and org.

On PostgreSQL the read is a JSONB containment test, ``relationships @> '[{...}]'``,
which the ``jsonb_path_ops`` GIN index on ``inventory_objects.relationships`` serves.
SQLite (the unit tests) has no such operator, so there the same test is spelled with
``json_each``; both find exactly the objects with an edge whose target type and target
external id are the object's own.

Only active, not-deleted objects count: a stale object is one its provider stopped
reporting, and the list pages leave those out by default too.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import column, distinct, exists, func, literal, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, InventoryObject, Site


@dataclass(frozen=True, slots=True)
class ReferenceGroup:
    """Objects of one type pointing at the target through one relationship."""

    object_type: str
    rel: str
    count: int


@dataclass(frozen=True, slots=True)
class ReferencingRow:
    """One object pointing at the target, and what was projected from it."""

    row: InventoryObject
    device_id: UUID | None
    site_id: UUID | None


def _dialect(db: AsyncSession) -> str:
    bind = db.get_bind()
    return bind.dialect.name if bind is not None else "postgresql"


def _edges(dialect: str) -> Any:
    """The edges of each object, one row per edge, as a table function in FROM."""
    if dialect == "sqlite":
        return func.json_each(InventoryObject.relationships).table_valued("value").alias("edge")
    return (
        func.jsonb_array_elements(InventoryObject.relationships)
        .table_valued(column("value", JSONB))
        .alias("edge")
    )


def _edge_field(edges: Any, key: str, dialect: str) -> Any:
    if dialect == "sqlite":
        return func.json_extract(edges.c.value, f"$.{key}")
    return edges.c.value[key].astext


def _edge_matches(edges: Any, target: InventoryObject, dialect: str, rel: str | None) -> list[Any]:
    conditions = [
        _edge_field(edges, "target_object_type", dialect) == target.object_type,
        _edge_field(edges, "target_external_id", dialect) == target.external_id,
    ]
    if rel is not None:
        conditions.append(_edge_field(edges, "rel", dialect) == rel)
    return conditions


def _points_at(target: InventoryObject, dialect: str, rel: str | None) -> Any:
    """True for an object carrying an edge to ``target`` (through ``rel``, if given)."""
    if dialect != "sqlite":
        edge: dict[str, str] = {
            "target_object_type": target.object_type,
            "target_external_id": target.external_id,
        }
        if rel is not None:
            edge["rel"] = rel
        return InventoryObject.relationships.contains([edge])
    edges = _edges(dialect)
    return exists(
        select(literal(1)).select_from(edges).where(*_edge_matches(edges, target, dialect, rel))
    )


def _scope(target: InventoryObject) -> list[Any]:
    return [
        InventoryObject.provider_id == target.provider_id,
        InventoryObject.org_id == target.org_id,
        InventoryObject.deleted_at.is_(None),
        InventoryObject.sync_status == "active",
        InventoryObject.id != target.id,
    ]


async def referenced_by_groups(
    db: AsyncSession, target: InventoryObject
) -> tuple[list[ReferenceGroup], int]:
    """Counts of the objects pointing at ``target``, by their type and relationship.

    Returns the groups, largest first, and the number of distinct objects: one object
    with two edges to the target (a cable's two ends at one device, say) is in two
    groups but counted once in the total.
    """
    dialect = _dialect(db)
    edges = _edges(dialect)
    rel = _edge_field(edges, "rel", dialect)
    count = func.count(distinct(InventoryObject.id))
    query = (
        select(InventoryObject.object_type, rel.label("rel"), count.label("count"))
        .select_from(InventoryObject)
        .join(edges, true())
        .where(
            *_scope(target),
            _points_at(target, dialect, None),
            *_edge_matches(edges, target, dialect, None),
        )
        .group_by(InventoryObject.object_type, rel)
        .order_by(count.desc(), InventoryObject.object_type, rel)
    )
    groups = [
        ReferenceGroup(object_type=str(object_type), rel=str(rel_name), count=int(total))
        for object_type, rel_name, total in (await db.execute(query)).all()
        if rel_name is not None
    ]
    total = int(
        (
            await db.execute(
                select(func.count(InventoryObject.id)).where(
                    *_scope(target), _points_at(target, dialect, None)
                )
            )
        ).scalar_one()
        or 0
    )
    return groups, total


async def referencing_page(
    db: AsyncSession,
    target: InventoryObject,
    *,
    object_type: str,
    rel: str | None,
    page: int,
    per_page: int,
) -> tuple[list[ReferencingRow], int]:
    """One page, by name, of the ``object_type`` objects pointing at ``target``."""
    dialect = _dialect(db)
    filters = [
        *_scope(target),
        InventoryObject.object_type == object_type,
        _points_at(target, dialect, rel),
    ]
    total = int(
        (await db.execute(select(func.count(InventoryObject.id)).where(*filters))).scalar_one() or 0
    )
    rows: Sequence[InventoryObject] = (
        (
            await db.execute(
                select(InventoryObject)
                .where(*filters)
                .order_by(InventoryObject.name, InventoryObject.id)
                .offset((page - 1) * per_page)
                .limit(per_page)
            )
        )
        .scalars()
        .all()
    )
    ids = [row.id for row in rows]
    devices: dict[UUID, UUID] = {}
    sites: dict[UUID, UUID] = {}
    if ids:
        for source_id, device_id in (
            await db.execute(
                select(Device.source_object_id, Device.id).where(
                    Device.source_object_id.in_(ids), Device.deleted_at.is_(None)
                )
            )
        ).all():
            devices.setdefault(source_id, device_id)
        for source_id, site_id in (
            await db.execute(
                select(Site.source_object_id, Site.id).where(
                    Site.source_object_id.in_(ids), Site.deleted_at.is_(None)
                )
            )
        ).all():
            sites.setdefault(source_id, site_id)
    return [
        ReferencingRow(row=row, device_id=devices.get(row.id), site_id=sites.get(row.id))
        for row in rows
    ], total
