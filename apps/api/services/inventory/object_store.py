# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic object store: materialize provider ``ObjectDescriptor``s into ``inventory_objects``.

Net-new (plugin-registered) object types are stored here, keyed by
``(object_type, provider_id, external_id)``. Device and site keep their dedicated tables
and their own materialization path (``materialization.py``); this module is the backend
for every other object type. Mirrors the device upsert: a transactional
``INSERT ... ON CONFLICT DO UPDATE`` on PostgreSQL with a row-by-row SQLite fallback.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryObject
from apps.api.services.inventory.materialization import (
    CONTENT_HASH_KEY,
    content_hash,
)
from apps.api.services.inventory.paging import key_pages, upsert_pages
from apps.api.services.inventory.tags import json_text_value
from apps.api.tenancy import require_current_org_id
from hegemony_inventory_sdk import ObjectDescriptor

#: What ``inventory_objects`` can hold. A provider's names are its own and can run to
#: any length -- a NetBox plugin family named by a PEM public key was one, before
#: hegemony-inventory-netbox 0.4.1 -- so a name is cut to fit, as a site's already is,
#: and the value it was cut from is kept under :data:`FULL_NAME_KEYS` in
#: ``descriptive`` (see :func:`_row_values`). An identity cannot be cut without folding
#: two objects into one, so an ``external_id`` that does not fit is refused, which fails
#: that object type alone instead of the database refusing the whole sync.
NAME_MAX_LENGTH = 255
EXTERNAL_ID_MAX_LENGTH = 1024
#: Where a cut name's full value is kept, by the column it was cut for.
FULL_NAME_KEYS = {"name": "full_name", "display_name": "full_display_name"}


@dataclass(slots=True)
class ObjectMaterializationResult:
    """Which inventory objects a sync wrote, and how many were new versus updated."""

    object_ids: set[UUID] = field(default_factory=set)
    created_count: int = 0
    updated_count: int = 0
    #: Existing rows the provider sent unchanged; the upsert skipped them.
    unchanged_count: int = 0


def _serialize_relationships(descriptor: ObjectDescriptor) -> list[dict[str, Any]]:
    return [
        {
            "rel": rel.rel,
            "target_object_type": rel.target_object_type,
            "target_external_id": rel.target_external_id,
        }
        for rel in descriptor.relationships
    ]


def _object_descriptive(descriptor: ObjectDescriptor) -> dict[str, Any]:
    descriptive = dict(descriptor.descriptive or {})
    if descriptor.source_version:
        descriptive["source_version"] = descriptor.source_version
    if descriptor.access_config:
        # Generic objects keep any access refs under descriptive; never resolved here.
        descriptive.setdefault("access_config", descriptor.access_config)
    descriptive["orphaned"] = False
    return descriptive


def _row_values(
    object_type: str,
    descriptor: ObjectDescriptor,
    *,
    external_id: str | None = None,
    org_id: UUID | None = None,
) -> dict[str, Any]:
    names = {"name": descriptor.name, "display_name": descriptor.display_name or descriptor.name}
    descriptive = _object_descriptive(descriptor)
    # Kept in descriptive, which the platform owns, rather than attributes, which
    # are the provider's own fields by the provider's own names and may already hold
    # one called ``name``. Nothing is kept for a name that fit, and a display name
    # that is only the name again is not kept twice.
    for column, full in names.items():
        if column == "display_name" and full == names["name"]:
            continue
        if len(full) > NAME_MAX_LENGTH:
            descriptive[FULL_NAME_KEYS[column]] = full
    values: dict[str, Any] = {
        "object_type": object_type,
        "provider_id": descriptor.provider_id,
        "external_id": external_id if external_id is not None else descriptor.external_id,
        "name": names["name"][:NAME_MAX_LENGTH],
        "display_name": names["display_name"][:NAME_MAX_LENGTH],
        "attributes": dict(descriptor.attributes or {}),
        "descriptive": descriptive,
        "relationships": _serialize_relationships(descriptor),
        "deleted_at": None,
        "deleted_by": None,
    }
    # The digest covers the provider-owned columns, like the device row's; org
    # and deletion markers stay out of it (see materialization._with_content_hash).
    hashed = {
        key: value for key, value in values.items() if key not in ("deleted_at", "deleted_by")
    }
    values["descriptive"] = {**values["descriptive"], CONTENT_HASH_KEY: content_hash(hashed)}
    if org_id is not None:
        values["org_id"] = org_id
    return values


@dataclass(frozen=True, slots=True)
class _ExistingObject:
    id: UUID
    content_hash: str | None
    deleted: bool


async def _existing_objects(
    object_type: str, descriptors: list[tuple[ObjectDescriptor, str]], db: AsyncSession
) -> dict[tuple[str, str, str], _ExistingObject]:
    keys = [
        (object_type, descriptor.provider_id, external_id)
        for descriptor, external_id in descriptors
    ]
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    found: dict[tuple[str, str, str], _ExistingObject] = {}
    for page in key_pages(keys):
        rows = (
            await db.execute(
                select(
                    InventoryObject.id,
                    InventoryObject.object_type,
                    InventoryObject.provider_id,
                    InventoryObject.external_id,
                    InventoryObject.deleted_at,
                    json_text_value(
                        InventoryObject.descriptive, CONTENT_HASH_KEY, dialect_name
                    ).label("content_hash"),
                ).where(
                    tuple_(
                        InventoryObject.object_type,
                        InventoryObject.provider_id,
                        InventoryObject.external_id,
                    ).in_(page)
                )
            )
        ).all()
        for r in rows:
            if r.external_id is None:
                continue
            found[(str(r.object_type), str(r.provider_id), str(r.external_id))] = _ExistingObject(
                id=r.id, content_hash=r.content_hash, deleted=r.deleted_at is not None
            )
    return found


def object_upsert_statement(rows: list[dict[str, Any]]) -> Any:
    """The PostgreSQL object upsert for one page of rows, returning the ids it wrote.

    Built per page: one bind per column per row against asyncpg's 32,767-bind
    ceiling, exactly as the device and site upserts are.
    """
    insert_stmt = pg_insert(InventoryObject).values(rows)
    excluded = insert_stmt.excluded
    return insert_stmt.on_conflict_do_update(
        index_elements=[
            InventoryObject.object_type,
            InventoryObject.provider_id,
            InventoryObject.external_id,
        ],
        set_={
            "name": excluded.name,
            "display_name": excluded.display_name,
            "attributes": excluded.attributes,
            "descriptive": excluded.descriptive,
            "relationships": excluded.relationships,
            "deleted_at": None,
            "deleted_by": None,
            "updated_at": datetime.now(UTC),
        },
    ).returning(InventoryObject.id)


async def materialize_objects(
    object_type: str,
    descriptors: list[ObjectDescriptor],
    db: AsyncSession,
) -> ObjectMaterializationResult:
    """Upsert generic object descriptors into ``inventory_objects``.

    External descriptors are keyed by ``(object_type, provider_id, external_id)``; an
    empty/duplicate ``external_id`` is a hard error (fail-closed, like the device path).
    Sync-status/last-seen bookkeeping is applied separately via :func:`restore_objects`
    and :func:`mark_objects_stale`.
    """
    result = ObjectMaterializationResult()
    rows: list[tuple[ObjectDescriptor, str]] = []
    seen: set[tuple[str, str]] = set()
    for descriptor in descriptors:
        external_id = (descriptor.external_id or "").strip()
        if not external_id:
            raise ValueError("provider object missing stable external_id")
        if len(external_id) > EXTERNAL_ID_MAX_LENGTH:
            raise ValueError(
                f"provider object external_id is longer than {EXTERNAL_ID_MAX_LENGTH} characters"
            )
        seen_key = (descriptor.provider_id, external_id)
        if seen_key in seen:
            raise ValueError("provider response contains duplicate external ids")
        seen.add(seen_key)
        rows.append((descriptor, external_id))

    if not rows:
        return result

    existing = await _existing_objects(object_type, rows, db)
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    org_id = (
        require_current_org_id("provider object materialization")
        if dialect_name == "postgresql"
        else None
    )
    # Classify before writing, like the device path: an existing, non-deleted
    # row whose stored content hash equals the incoming one is left alone.
    values_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    unchanged: set[tuple[str, str, str]] = set()
    for descriptor, external_id in rows:
        key = (object_type, descriptor.provider_id, external_id)
        values = _row_values(object_type, descriptor, external_id=external_id, org_id=org_id)
        values_by_key[key] = values
        current = existing.get(key)
        if (
            current is not None
            and not current.deleted
            and current.content_hash == values["descriptive"][CONTENT_HASH_KEY]
        ):
            unchanged.add(key)
            result.object_ids.add(current.id)
    result.created_count = len(set(values_by_key) - set(existing))
    result.unchanged_count = len(unchanged)
    result.updated_count = len(set(values_by_key) & set(existing)) - result.unchanged_count

    if dialect_name == "postgresql":
        rows_to_insert = [values for key, values in values_by_key.items() if key not in unchanged]
        for page in upsert_pages(rows_to_insert):
            for row in (await db.execute(object_upsert_statement(page))).all():
                result.object_ids.add(row.id)
        return result

    # SQLite/test fallback
    for descriptor, external_id in rows:
        key = (object_type, descriptor.provider_id, external_id)
        if key in unchanged:
            continue
        row = (
            await db.execute(
                select(InventoryObject).where(
                    InventoryObject.object_type == object_type,
                    InventoryObject.provider_id == descriptor.provider_id,
                    InventoryObject.external_id == external_id,
                )
            )
        ).scalar_one_or_none()
        values = values_by_key[key]
        if row is None:
            row = InventoryObject(**values)
            db.add(row)
        else:
            for key, value in values.items():
                setattr(row, key, value)
        await db.flush()
        result.object_ids.add(row.id)
    return result


async def restore_objects(db: AsyncSession, object_ids: set[UUID], seen_at: datetime) -> int:
    """Touch ``last_seen_at`` for just-seen objects and clear any prior stale mark.

    Returns the number restored from ``stale`` to ``active``.
    """
    restored = 0
    for page in key_pages(object_ids):
        stale_rows = (
            await db.execute(
                select(InventoryObject.id).where(
                    InventoryObject.id.in_(page),
                    InventoryObject.sync_status == "stale",
                )
            )
        ).all()
        restored += len(stale_rows)
        await db.execute(
            update(InventoryObject)
            .where(InventoryObject.id.in_(page))
            .values(sync_status="active", last_seen_at=seen_at)
        )
    return restored


async def mark_object_types_stale(
    db: AsyncSession,
    provider_id: str,
    object_types: set[str],
    seen_at: datetime,
) -> int:
    """Mark missing rows from several deselected families in one statement."""
    if not object_types:
        return 0
    stmt = (
        update(InventoryObject)
        .where(InventoryObject.provider_id == provider_id)
        .where(InventoryObject.object_type.in_(object_types))
        .where(InventoryObject.sync_status == "active")
        .where((InventoryObject.last_seen_at.is_(None)) | (InventoryObject.last_seen_at < seen_at))
        .values(sync_status="stale")
        .execution_options(synchronize_session="fetch")
    )
    result = await db.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def mark_objects_stale(
    db: AsyncSession, provider_id: str, object_type: str, seen_at: datetime
) -> int:
    """Mark every active object of this provider+type not seen during this sync as stale."""
    stmt = (
        update(InventoryObject)
        .where(InventoryObject.provider_id == provider_id)
        .where(InventoryObject.object_type == object_type)
        .where(InventoryObject.sync_status == "active")
        .where((InventoryObject.last_seen_at.is_(None)) | (InventoryObject.last_seen_at < seen_at))
        .values(sync_status="stale")
        .execution_options(synchronize_session="fetch")
    )
    result = await db.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)
