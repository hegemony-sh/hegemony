# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Materialize provider inventory descriptors into local identity rows."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device, Site
from apps.api.services.inventory.paging import key_pages, upsert_pages
from apps.api.services.inventory.provider import DeviceDescriptor, SiteRef
from apps.api.services.inventory.tags import json_text_value
from apps.api.tenancy import require_current_org_id
from packages.core.defaults import DEFAULT_DEVICE_MGMT_PORT, DEFAULT_DEVICE_PLATFORM
from packages.core.enums import MaintenanceState

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DeviceMaterializationResult:
    """Summary of materialized provider site and device descriptors."""

    device_ids: set[UUID] = field(default_factory=set)
    resolved_targets: list[dict[str, Any]] = field(default_factory=list)
    site_ids: set[UUID] = field(default_factory=set)
    created_count: int = 0
    updated_count: int = 0
    #: Existing rows whose provider-owned content matched what the provider sent,
    #: so the upsert skipped them. "Updated" therefore means changed, not merely
    #: pre-existing.
    unchanged_count: int = 0
    site_created_count: int = 0
    #: Existing sites this pass changed; one the provider sent as stored is not counted.
    site_updated_count: int = 0
    # Target state -> how many existing devices moved to it this sync. States
    # nothing moved to are absent rather than zero.
    devices_maintenance_by_state: dict[str, int] = field(default_factory=dict)

    @property
    def devices_maintenance_changed(self) -> int:
        """How many existing devices changed state, across all target states.

        Derived rather than tracked separately, so the total and the breakdown
        cannot disagree -- which is exactly the drift a second counter invites.
        """
        return sum(self.devices_maintenance_by_state.values())

    @property
    def total_count(self) -> int:
        """Total number of distinct materialized devices."""
        return len(self.device_ids)

    @property
    def site_total_count(self) -> int:
        """Total number of distinct materialized sites."""
        return len(self.site_ids)


def serialize_site_ref(site: SiteRef | None) -> dict[str, Any] | None:
    """Serialize a provider site ref into safe JSON metadata."""
    if site is None:
        return None
    return {
        "provider_id": site.provider_id,
        "external_id": site.external_id,
        "name": site.name,
        "parent_external_id": site.parent_external_id,
        "location": site.location,
        "tags": site.tags,
        "descriptive": site.descriptive,
    }


def _descriptor_platform_value(platform: str | None) -> str:
    value = (platform or DEFAULT_DEVICE_PLATFORM).strip()
    return value[:100] if value else DEFAULT_DEVICE_PLATFORM


def _descriptor_maintenance_state(descriptor: DeviceDescriptor) -> MaintenanceState | None:
    """The source system's lifecycle state for a device, when it models one.

    ``getattr`` rather than attribute access: the field arrived in inventory SDK
    0.3.1, and a deployment may still have a 0.3.0 provider wheel installed.
    ``None`` means "the provider has no opinion" and leaves the row's existing
    state alone — the column is a local marker as well as a provider signal.
    """
    value = getattr(descriptor, "maintenance_state", None)
    if value is None:
        return None
    try:
        return MaintenanceState(getattr(value, "value", value))
    except ValueError:
        logger.warning(
            "Ignoring unknown maintenance_state from provider",
            extra={"provider_id": descriptor.provider_id, "maintenance_state": str(value)},
        )
        return None


async def _apply_provider_maintenance_states(
    descriptors: list[DeviceDescriptor], db: AsyncSession
) -> dict[str, int]:
    """Apply provider lifecycle states, returning how many rows moved to each.

    Deliberately a separate pass rather than part of the upsert. The column is a
    local marker as well as a provider signal, so a descriptor carrying no
    opinion must leave the row's state alone — and an upsert cannot express
    "skip this column for these rows only". Its ``excluded`` value is whatever
    the insert supplied, which is never NULL because the column is NOT NULL, so
    a coalesce against it would always take the provider's value and quietly
    reset a locally-set state to active.

    New rows get their state from the insert; this pass only has to correct rows
    the upsert left untouched. Runs identically on both dialects, so the SQLite
    test suite exercises the same code the PostgreSQL path uses.

    A row with a local override is skipped: the operator's state is the
    effective one for as long as the override stands, and the provider's
    opinion still reaches the row through ``descriptive`` (see
    :func:`_descriptor_descriptive`), so nothing is lost by not applying it.

    The ``maintenance_state != state`` predicate is what makes the counts mean
    *changed* rather than *matched*: without it every device a provider reports
    would be rewritten to the value it already held, and the count would say a
    fleet moved when nothing did.

    Broken down by target state rather than summed, because the summed form
    cannot answer the question the audit entry exists for. A device flipped to
    ``disabled`` by an upstream system is the change an auditor has to see, and
    "3 devices changed" does not say whether any of them was that. The grouping
    is already built here to drive the updates, so reporting it costs nothing;
    the total is a sum the caller can take.
    """
    by_state: dict[MaintenanceState, list[tuple[str, str]]] = {}
    for descriptor in descriptors:
        state = _descriptor_maintenance_state(descriptor)
        if state is None or not descriptor.external_id:
            continue
        by_state.setdefault(state, []).append((descriptor.provider_id, descriptor.external_id))
    changed: dict[str, int] = {}
    for state, keys in by_state.items():
        moved = 0
        for page in key_pages(keys):
            result = await db.execute(
                update(Device)
                .where(tuple_(Device.provider_id, Device.external_id).in_(page))
                .where(Device.maintenance_state != state)
                .where(Device.maintenance_state_override.is_(None))
                .values(maintenance_state=state)
            )
            moved += int(getattr(result, "rowcount", 0) or 0)
        # States nothing moved to are left out rather than recorded as zero: the
        # audit entry should read as what happened, not as a census of the enum.
        if moved:
            changed[state.value] = changed.get(state.value, 0) + moved
    return changed


def _descriptor_mgmt_port_value(mgmt_port: int | None) -> int:
    """Fill the core default management port when a provider omits it."""
    return DEFAULT_DEVICE_MGMT_PORT if mgmt_port is None else mgmt_port


def _descriptor_effective_mgmt_port(descriptor: DeviceDescriptor) -> int:
    """Use descriptor.mgmt_port, then the legacy access_config.ssh.port input."""
    if descriptor.mgmt_port is not None:
        return _descriptor_mgmt_port_value(descriptor.mgmt_port)
    ssh = (
        descriptor.access_config.get("ssh") if isinstance(descriptor.access_config, dict) else None
    )
    legacy = ssh.get("port") if isinstance(ssh, dict) else None
    if isinstance(legacy, int) and not isinstance(legacy, bool) and 1 <= legacy <= 65535:
        return legacy
    return DEFAULT_DEVICE_MGMT_PORT


def _descriptor_descriptive(descriptor: DeviceDescriptor) -> dict[str, Any]:
    descriptive = dict(descriptor.descriptive or {})
    if descriptor.platform:
        descriptive.setdefault("source_platform", descriptor.platform)
    if descriptor.site is not None:
        descriptive["site"] = serialize_site_ref(descriptor.site)
    if descriptor.native_tags and "native_tags" not in descriptive:
        descriptive["native_tags"] = list(descriptor.native_tags)
    if descriptor.source_version:
        descriptive["source_version"] = descriptor.source_version
    # The provider's lifecycle opinion, kept beside the effective state on every
    # sync: while a local override stands the column is not written, and this
    # is what clearing the override restores without waiting for the next sync.
    state = _descriptor_maintenance_state(descriptor)
    descriptive["provider_maintenance_state"] = state.value if state is not None else None
    # No wall-clock stamp here: Device.last_seen_at is the column the sync
    # touches, and a timestamp inside the JSON made every row differ on every
    # pass, which is what kept unchanged rows from ever being detected.
    descriptive["orphaned"] = False
    return descriptive


CONTENT_HASH_KEY = "content_hash"


def content_hash(values: dict[str, Any]) -> str:
    """A stable digest of provider-owned column values, for unchanged detection."""
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def _with_content_hash(values: dict[str, Any]) -> dict[str, Any]:
    """Stamp ``descriptive[content_hash]`` over the provider-owned columns in ``values``.

    The hash covers exactly what a sync writes for the row, so a row whose
    stored hash equals the incoming one has nothing to rewrite. Identity and
    bookkeeping columns (org, deletion markers) stay out of it: a soft-deleted
    row that reappears is restored by the upsert whatever its hash says, and
    the caller treats it as updated.
    """
    hashed = {
        key: (value.value if isinstance(value, MaintenanceState) else value)
        for key, value in values.items()
        if key not in ("org_id", "deleted_at", "deleted_by")
    }
    descriptive = dict(values.get("descriptive") or {})
    descriptive.pop(CONTENT_HASH_KEY, None)
    hashed["descriptive"] = descriptive
    values["descriptive"] = {**descriptive, CONTENT_HASH_KEY: content_hash(hashed)}
    return values


def provider_maintenance_state(device: Device) -> MaintenanceState | None:
    """The provider's last stamped lifecycle opinion for ``device``, if it had one."""
    descriptive = device.descriptive if isinstance(device.descriptive, dict) else {}
    value = descriptive.get("provider_maintenance_state")
    if value is None:
        return None
    try:
        return MaintenanceState(str(value))
    except ValueError:
        return None


def apply_maintenance_state_override(
    device: Device, override: MaintenanceState | str | None
) -> None:
    """Set or clear the operator's lifecycle override on ``device``.

    The one rule for who owns ``maintenance_state``: while an override is set it
    is the effective state and the sync leaves the row alone; clearing it puts
    the provider's last stamped opinion back in effect at once (``active`` when
    the provider never had one), so an operator taking a device out of local
    maintenance sees the source of truth's state immediately, not after the
    next sync. ``override`` may be the core enum, the SDK's twin of it, or the
    plain value an API request carries; anything else raises ``ValueError``.
    """
    if override is not None:
        state = MaintenanceState(str(getattr(override, "value", override)))
        device.maintenance_state_override = state.value
        device.maintenance_state = state
        return
    device.maintenance_state_override = None
    device.maintenance_state = provider_maintenance_state(device) or MaintenanceState.ACTIVE


def _descriptor_tags(descriptor: DeviceDescriptor) -> dict[str, str]:
    tags = {str(key): str(value) for key, value in (descriptor.tags or {}).items()}
    if descriptor.role and "role" not in tags:
        tags["role"] = descriptor.role
    return tags


def _site_key(site: SiteRef) -> tuple[str, str]:
    external_id = (site.external_id or "").strip()
    if not external_id:
        raise ValueError("provider site missing stable external_id")
    return (site.provider_id, external_id)


def _site_name(site: SiteRef) -> str:
    value = (site.name or site.external_id or "").strip()
    if not value:
        raise ValueError("provider site missing stable name")
    return value[:255]


def _site_tags(site: SiteRef) -> dict[str, str]:
    return {str(key): str(value) for key, value in (site.tags or {}).items()}


def _site_descriptive(site: SiteRef) -> dict[str, Any]:
    descriptive = dict(site.descriptive or {})
    if site.parent_external_id:
        descriptive["parent_external_id"] = site.parent_external_id
    descriptive["orphaned"] = False
    return descriptive


def _site_content(site: SiteRef) -> dict[str, Any]:
    """The provider-owned columns of a site row, as the sync writes them."""
    return {
        "display_name": _site_name(site),
        "name": _site_name(site),
        "description": site.descriptive.get("description")
        if isinstance(site.descriptive, dict)
        else None,
        "location": site.location,
        "tags": _site_tags(site),
        "descriptive": _site_descriptive(site),
        "deleted_at": None,
        "deleted_by": None,
    }


def _site_row_values(site: SiteRef, *, org_id: UUID) -> dict[str, Any]:
    """Build one tenant-stamped row for the PostgreSQL site upsert."""
    return {
        "org_id": org_id,
        "provider_id": site.provider_id,
        "external_id": site.external_id,
        **_site_content(site),
    }


def _site_id_for_descriptor(
    descriptor: DeviceDescriptor, site_ids_by_key: dict[tuple[str, str], UUID]
) -> UUID | None:
    if descriptor.site is None:
        return None
    return site_ids_by_key.get(_site_key(descriptor.site))


def _device_row_values(
    descriptor: DeviceDescriptor,
    site_ids_by_key: dict[tuple[str, str], UUID],
    *,
    org_id: UUID,
) -> dict[str, Any]:
    """Build one tenant-stamped row for the PostgreSQL device upsert."""
    return _with_content_hash({"org_id": org_id, **_device_content(descriptor, site_ids_by_key)})


def _device_content(
    descriptor: DeviceDescriptor, site_ids_by_key: dict[tuple[str, str], UUID]
) -> dict[str, Any]:
    """The provider-owned columns of a device row, as the sync would write them."""
    tags = _descriptor_tags(descriptor)
    return {
        "provider_id": descriptor.provider_id,
        "external_id": descriptor.external_id,
        "display_name": descriptor.safe_display_name,
        "name": descriptor.name,
        "hostname": descriptor.hostname,
        "mgmt_host": descriptor.mgmt_host,
        "mgmt_port": _descriptor_effective_mgmt_port(descriptor),
        "platform": _descriptor_platform_value(descriptor.platform),
        "attributes": descriptor.attributes,
        "site_id": _site_id_for_descriptor(descriptor, site_ids_by_key),
        "maintenance_state": _descriptor_maintenance_state(descriptor) or MaintenanceState.ACTIVE,
        # tags_local is deliberately absent, here and from the ON CONFLICT
        # refresh below: it is the operator-owned local overlay beside the
        # provider's own tags, and a provider sync never writes it. A new row
        # takes {} from the column default, which is what "no local
        # annotation" means.
        "tags": tags,
        "descriptive": _descriptor_descriptive(descriptor),
        "access_config": descriptor.access_config or {},
        "deleted_at": None,
        "deleted_by": None,
    }


def _dedupe_site_refs(sites: list[SiteRef]) -> list[SiteRef]:
    deduped: dict[tuple[str, str], SiteRef] = {}
    for site in sites:
        key = _site_key(site)
        if key not in deduped:
            deduped[key] = site
    return list(deduped.values())


def _resolved_target_from_device(
    device: Device,
    *,
    selector_type: str,
    selector_index: int,
) -> dict[str, Any]:
    return {
        "device_id": str(device.id),
        "provider_id": getattr(device, "provider_id", "local"),
        "external_id": getattr(device, "external_id", None),
        "display_name": getattr(device, "display_name", None) or device.name,
        "selector_type": selector_type,
        "selector_index": selector_index,
        "attrs": {},
    }


def _resolved_target_from_row(
    row: Any,
    *,
    selector_type: str,
    selector_index: int,
) -> dict[str, Any]:
    return {
        "device_id": str(row.id),
        "provider_id": row.provider_id,
        "external_id": row.external_id,
        "display_name": row.display_name or row.name,
        "selector_type": selector_type,
        "selector_index": selector_index,
        "attrs": {},
    }


@dataclass(frozen=True, slots=True)
class _ExistingDevice:
    """What the upsert needs to know about a row that is already there."""

    id: UUID
    provider_id: str
    external_id: str
    display_name: str | None
    name: str
    content_hash: str | None
    deleted: bool

    def unchanged_by(self, values: dict[str, Any]) -> bool:
        """Whether ``values`` (a hashed row) would write nothing new to this row."""
        incoming = (values.get("descriptive") or {}).get(CONTENT_HASH_KEY)
        return not self.deleted and incoming is not None and incoming == self.content_hash


async def _existing_devices(
    descriptors: list[DeviceDescriptor], db: AsyncSession
) -> dict[tuple[str, str], _ExistingDevice]:
    keys = [(descriptor.provider_id, descriptor.external_id) for descriptor in descriptors]
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    found: dict[tuple[str, str], _ExistingDevice] = {}
    for page in key_pages(keys):
        rows = (
            await db.execute(
                select(
                    Device.id,
                    Device.provider_id,
                    Device.external_id,
                    Device.display_name,
                    Device.name,
                    Device.deleted_at,
                    json_text_value(Device.descriptive, CONTENT_HASH_KEY, dialect_name).label(
                        "content_hash"
                    ),
                ).where(tuple_(Device.provider_id, Device.external_id).in_(page))
            )
        ).all()
        for row in rows:
            if row.external_id is None:
                continue
            found[(str(row.provider_id), str(row.external_id))] = _ExistingDevice(
                id=row.id,
                provider_id=str(row.provider_id),
                external_id=str(row.external_id),
                display_name=row.display_name,
                name=row.name,
                content_hash=row.content_hash,
                deleted=row.deleted_at is not None,
            )
    return found


SITE_UPSERT_REFRESHED_COLUMNS = (
    "display_name",
    "name",
    "description",
    "location",
    "tags",
    "descriptive",
    "deleted_at",
    "deleted_by",
)
"""The columns a provider re-sync writes on an existing site row."""


async def _existing_site_values(
    sites: list[SiteRef], db: AsyncSession
) -> dict[tuple[str, str], dict[str, Any]]:
    """The provider-owned columns of each site that already has a row."""
    columns = [getattr(Site, name) for name in SITE_UPSERT_REFRESHED_COLUMNS]
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for page in key_pages([_site_key(site) for site in sites]):
        rows = (
            await db.execute(
                select(Site.provider_id, Site.external_id, *columns).where(
                    tuple_(Site.provider_id, Site.external_id).in_(page)
                )
            )
        ).all()
        for row in rows:
            if row.external_id is not None:
                found[(str(row.provider_id), str(row.external_id))] = {
                    name: getattr(row, name) for name in SITE_UPSERT_REFRESHED_COLUMNS
                }
    return found


def _site_changed(site: SiteRef, stored: dict[str, Any]) -> bool:
    """Whether the upsert would change the stored columns of an existing site.

    The incoming values go through JSON first, as the ``tags`` and
    ``descriptive`` columns store them.
    """
    incoming = json.loads(json.dumps(_site_content(site)))
    return any(incoming[name] != stored[name] for name in SITE_UPSERT_REFRESHED_COLUMNS)


async def _site_ids_by_external_key(
    keys: set[tuple[str, str]], db: AsyncSession
) -> dict[tuple[str, str], UUID]:
    found: dict[tuple[str, str], UUID] = {}
    for page in key_pages(keys):
        rows = (
            await db.execute(
                select(Site.id, Site.provider_id, Site.external_id).where(
                    tuple_(Site.provider_id, Site.external_id).in_(page)
                )
            )
        ).all()
        found.update(
            {
                (str(row.provider_id), str(row.external_id)): row.id
                for row in rows
                if row.external_id is not None
            }
        )
    return found


async def _apply_site_parent_links(
    sites: list[SiteRef], site_ids_by_key: dict[tuple[str, str], UUID], db: AsyncSession
) -> set[tuple[str, str]]:
    """Link each site to its parent; returns the keys of the sites whose parent changed."""
    changed: set[tuple[str, str]] = set()
    if not sites or not site_ids_by_key:
        return changed
    rows: list[Site] = []
    for page in key_pages([_site_key(site) for site in sites]):
        rows.extend(
            (
                await db.execute(
                    select(Site).where(tuple_(Site.provider_id, Site.external_id).in_(page))
                )
            )
            .scalars()
            .all()
        )
    sites_by_key = {_site_key(site): site for site in sites}
    for row in rows:
        if row.external_id is None:
            continue
        site = sites_by_key.get((row.provider_id, row.external_id))
        if site is None:
            continue
        parent_id = None
        if site.parent_external_id:
            parent_id = site_ids_by_key.get((site.provider_id, site.parent_external_id))
            if parent_id == row.id:
                parent_id = None
        if row.parent_id != parent_id:
            row.parent_id = parent_id
            changed.add((row.provider_id, row.external_id))
    if changed:
        await db.flush()
    return changed


def site_upsert_statement(rows: list[dict[str, Any]]) -> Any:
    """The PostgreSQL site upsert for one page of rows, returning the keys it wrote.

    Built per page rather than once over every row: the statement spends one
    bind per column per row, and asyncpg caps a statement at 32,767 binds.
    """
    insert_stmt = pg_insert(Site).values(rows)
    excluded = insert_stmt.excluded
    return insert_stmt.on_conflict_do_update(
        index_elements=[Site.provider_id, Site.external_id],
        set_={name: excluded[name] for name in SITE_UPSERT_REFRESHED_COLUMNS},
    ).returning(Site.id, Site.provider_id, Site.external_id)


async def _materialize_site_refs(
    sites: list[SiteRef], db: AsyncSession, result: DeviceMaterializationResult
) -> dict[tuple[str, str], UUID]:
    site_refs = _dedupe_site_refs(sites)
    if not site_refs:
        return {}

    # Read before the upsert, which returns a row whether or not it changed it.
    existing = await _existing_site_values(site_refs, db)
    site_keys = {_site_key(site) for site in site_refs}
    changed_keys = {
        key
        for site in site_refs
        if (key := _site_key(site)) in existing and _site_changed(site, existing[key])
    }
    result.site_created_count = len(site_keys - existing.keys())

    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    if dialect_name == "postgresql":
        org_id = require_current_org_id("provider site materialization")
        rows_to_insert = [_site_row_values(site, org_id=org_id) for site in site_refs]
        site_ids_by_key = {}
        for page in upsert_pages(rows_to_insert):
            rows = (await db.execute(site_upsert_statement(page))).all()
            site_ids_by_key.update(
                {
                    (str(row.provider_id), str(row.external_id)): row.id
                    for row in rows
                    if row.external_id is not None
                }
            )
    else:
        site_ids_by_key = {}
        for site in site_refs:
            row = (
                await db.execute(
                    select(Site).where(
                        Site.provider_id == site.provider_id,
                        Site.external_id == site.external_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = Site(
                    provider_id=site.provider_id,
                    external_id=site.external_id,
                    display_name=_site_name(site),
                    name=_site_name(site),
                    description=site.descriptive.get("description")
                    if isinstance(site.descriptive, dict)
                    else None,
                    location=site.location,
                    tags=_site_tags(site),
                    descriptive=_site_descriptive(site),
                )
                db.add(row)
                await db.flush()
            else:
                row.display_name = _site_name(site)
                row.name = _site_name(site)
                row.description = (
                    site.descriptive.get("description")
                    if isinstance(site.descriptive, dict)
                    else None
                )
                row.location = site.location
                row.tags = _site_tags(site)
                row.descriptive = _site_descriptive(site)
                row.deleted_at = None
                row.deleted_by = None
                await db.flush()
            site_ids_by_key[_site_key(site)] = row.id

    parent_keys = {
        (site.provider_id, site.parent_external_id) for site in site_refs if site.parent_external_id
    }
    if parent_keys:
        site_ids_by_key.update(await _site_ids_by_external_key(parent_keys, db))
    relinked_keys = await _apply_site_parent_links(site_refs, site_ids_by_key, db)
    result.site_updated_count = len(changed_keys | (relinked_keys & existing.keys()))
    for key in site_keys:
        site_id = site_ids_by_key.get(key)
        if site_id is not None:
            result.site_ids.add(site_id)
    return site_ids_by_key


DEVICE_UPSERT_UNTOUCHED_COLUMNS = frozenset(
    {
        "id",
        "org_id",
        "provider_id",
        "external_id",
        "mgmt_ips",
        "source_object_id",
        "maintenance_state",
        "maintenance_state_override",
        "tags_local",
        "sync_status",
        "last_seen_at",
        "created_at",
        "created_by",
        "updated_at",
        "updated_by",
    }
)
"""A provider re-sync must not touch these columns of an existing device row.

Each is owned by something other than the descriptor being materialized:

``id``/``org_id``/``provider_id``/``external_id``/``created_at``
    identity, fixed when the row was created.
``mgmt_ips``
    filled by address-discovery passes rather than provider descriptors.
``maintenance_state``
    applied after the upsert by ``_apply_provider_maintenance_states``, because
    a descriptor with no opinion must leave a locally-set state alone and
    ``excluded`` is never NULL for a NOT NULL column.
``maintenance_state_override``
    the operator's lifecycle state; the sync neither writes nor reads it
    except to skip the rows it is set on.
``tags_local``
    the operator-owned overlay beside the provider's own ``tags``.
``sync_status``/``last_seen_at``
    staleness bookkeeping, stamped by the sync service.
``created_by``/``updated_at``/``updated_by``
    row bookkeeping; a sync is not an actor and does not claim authorship.
    This holds for the PostgreSQL upsert, which is the production path. The
    SQLite fallback below updates rows through the ORM, whose ``onupdate``
    hook bumps ``updated_at`` whenever another column changes; that is a
    known difference between the two paths, not part of the contract.

This list is the canonical statement of that contract. The suite runs on
SQLite, where ``ON CONFLICT DO UPDATE`` is never exercised, so
``tests/api/test_inventory_provider_tag_overlay.py`` pins it from here instead.
"""


def device_upsert_refresh(excluded: Any) -> dict[str, Any]:
    """Build the ``ON CONFLICT DO UPDATE SET`` mapping for the device upsert.

    Every column the provider owns is refreshed from ``excluded``; every column
    in :data:`DEVICE_UPSERT_UNTOUCHED_COLUMNS` is left out, and PostgreSQL keeps
    the stored value for anything a DO UPDATE SET does not name.
    """
    return {
        "display_name": excluded.display_name,
        "name": excluded.name,
        "hostname": excluded.hostname,
        "mgmt_host": excluded.mgmt_host,
        "mgmt_port": excluded.mgmt_port,
        "platform": excluded.platform,
        "attributes": excluded.attributes,
        "site_id": excluded.site_id,
        "tags": excluded.tags,
        "descriptive": excluded.descriptive,
        "access_config": excluded.access_config,
        # A row the provider stopped reporting and now reports again is
        # restored rather than left soft-deleted.
        "deleted_at": None,
        "deleted_by": None,
    }


def device_upsert_statement(rows: list[dict[str, Any]]) -> Any:
    """The PostgreSQL device upsert for one page of rows, returning what it wrote.

    Built per page for the same reason as :func:`site_upsert_statement`: a device
    row is the widest of the three, so it is the one that set the page size.
    """
    insert_stmt = pg_insert(Device).values(rows)
    excluded = insert_stmt.excluded
    return insert_stmt.on_conflict_do_update(
        index_elements=[Device.provider_id, Device.external_id],
        set_=device_upsert_refresh(excluded),
    ).returning(Device.id, Device.provider_id, Device.external_id, Device.display_name, Device.name)


def _require_provider_ownership(
    provider_id: str, descriptors: list[DeviceDescriptor], sites: list[SiteRef]
) -> None:
    """Refuse a descriptor or site reference that names a different provider."""
    for descriptor in descriptors:
        if descriptor.provider_id != provider_id:
            raise ValueError(
                f"provider returned device descriptor for a different provider_id "
                f"({descriptor.provider_id!r} != {provider_id!r})"
            )
        if descriptor.site is not None and descriptor.site.provider_id != provider_id:
            raise ValueError(
                f"provider returned a site reference for a different provider_id "
                f"({descriptor.site.provider_id!r} != {provider_id!r})"
            )
    for site in sites:
        if site.provider_id != provider_id:
            raise ValueError(
                f"provider returned a site for a different provider_id "
                f"({site.provider_id!r} != {provider_id!r})"
            )


async def materialize_device_descriptors(
    descriptors: list[DeviceDescriptor],
    db: AsyncSession,
    *,
    sites: list[SiteRef] | None = None,
    selector_type: str = "provider_sync",
    selector_index: int = 0,
    provider_id: str | None = None,
) -> DeviceMaterializationResult:
    """Upsert provider descriptors into local ``sites`` and ``devices`` identity rows.

    When ``provider_id`` is given, every descriptor and every ``SiteRef`` must
    carry that id: a provider sync stamps rows with the id the *plugin* put in
    the descriptor, and a plugin that reports another provider's id would
    otherwise upsert into, or re-parent, rows it does not own. The generic
    object path has always refused this; devices and sites now do too. The
    ``ValueError`` lands as a ``schema_validation_failed`` sync error with the
    whole transaction rolled back.

    External descriptors are keyed by ``(provider_id, external_id)``. Existing
    identity rows have authoritative/provider fields refreshed, including
    ``access_config``. Local device updates cannot silently override provider-owned
    credentials; provider configuration is the source of truth.
    """
    result = DeviceMaterializationResult()

    if provider_id is not None:
        _require_provider_ownership(provider_id, descriptors, sites or [])

    local_descriptor_ids: set[UUID] = set()
    external_descriptors: list[DeviceDescriptor] = []
    external_seen: set[tuple[str, str]] = set()

    for descriptor in descriptors:
        if descriptor.provider_id == "local":
            if descriptor.external_id:
                try:
                    local_descriptor_ids.add(UUID(descriptor.external_id))
                except ValueError:
                    logger.warning(
                        "Ignoring local provider descriptor with invalid external_id",
                        extra={
                            "provider_id": descriptor.provider_id,
                            "external_id": descriptor.external_id,
                        },
                    )
            continue

        external_id = (descriptor.external_id or "").strip()
        if not external_id:
            raise ValueError("provider descriptor missing stable external_id")
        key = (descriptor.provider_id, external_id)
        if key in external_seen:
            raise ValueError("provider response contains duplicate external ids")
        external_seen.add(key)
        external_descriptors.append(descriptor)

    site_refs = [site for site in (sites or [])]
    site_refs.extend(descriptor.site for descriptor in external_descriptors if descriptor.site)
    site_ids_by_key = await _materialize_site_refs(site_refs, db, result)

    if local_descriptor_ids:
        rows = []
        for page in key_pages(local_descriptor_ids):
            rows.extend(
                (await db.execute(select(Device).where(Device.id.in_(page)))).scalars().all()
            )
        for row in rows:
            result.device_ids.add(row.id)
            result.resolved_targets.append(
                _resolved_target_from_device(
                    row,
                    selector_type=selector_type,
                    selector_index=selector_index,
                )
            )

    if not external_descriptors:
        return result

    existing = await _existing_devices(external_descriptors, db)
    descriptors_by_key = {
        (descriptor.provider_id, str(descriptor.external_id)): descriptor
        for descriptor in external_descriptors
        if descriptor.external_id is not None
    }
    # Classify before writing: a row whose stored content hash equals the
    # incoming one, and is not soft-deleted, has nothing to rewrite. Skipping it
    # is what makes "updated" mean changed rather than pre-existing, and what
    # keeps a 50,000-device sync from rewriting 50,000 rows every pass.
    contents = {
        key: _with_content_hash(_device_content(descriptor, site_ids_by_key))
        for key, descriptor in descriptors_by_key.items()
    }
    unchanged_keys = {
        key
        for key, values in contents.items()
        if key in existing and existing[key].unchanged_by(values)
    }
    result.created_count = len(set(descriptors_by_key) - set(existing))
    result.unchanged_count = len(unchanged_keys)
    result.updated_count = len(set(descriptors_by_key) & set(existing)) - result.unchanged_count
    for key in unchanged_keys:
        row = existing[key]
        result.device_ids.add(row.id)
        result.resolved_targets.append(
            _resolved_target_from_row(
                row, selector_type=selector_type, selector_index=selector_index
            )
        )

    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    if dialect_name == "postgresql":
        org_id = require_current_org_id("provider device materialization")
        rows_to_insert = [
            {"org_id": org_id, **values}
            for key, values in contents.items()
            if key not in unchanged_keys
        ]
        rows = []
        for page in upsert_pages(rows_to_insert):
            rows.extend((await db.execute(device_upsert_statement(page))).all())
        result.devices_maintenance_by_state = await _apply_provider_maintenance_states(
            external_descriptors, db
        )
        for row in rows:
            result.device_ids.add(row.id)
            result.resolved_targets.append(
                _resolved_target_from_row(
                    row,
                    selector_type=selector_type,
                    selector_index=selector_index,
                )
            )
        return result

    # SQLite/test fallback
    for descriptor in external_descriptors:
        key = (descriptor.provider_id, str(descriptor.external_id))
        if key in unchanged_keys:
            continue
        tags = _descriptor_tags(descriptor)
        content = contents[key]
        row = (
            await db.execute(
                select(Device).where(
                    Device.provider_id == descriptor.provider_id,
                    Device.external_id == descriptor.external_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = Device(
                provider_id=descriptor.provider_id,
                external_id=descriptor.external_id,
                display_name=descriptor.safe_display_name,
                name=descriptor.name,
                hostname=descriptor.hostname,
                mgmt_host=descriptor.mgmt_host,
                mgmt_port=_descriptor_effective_mgmt_port(descriptor),
                platform=_descriptor_platform_value(descriptor.platform),
                attributes=descriptor.attributes,
                site_id=_site_id_for_descriptor(descriptor, site_ids_by_key),
                maintenance_state=_descriptor_maintenance_state(descriptor)
                or MaintenanceState.ACTIVE,
                tags=tags,
                descriptive=content["descriptive"],
                access_config=descriptor.access_config or {},
            )
            db.add(row)
            await db.flush()
        else:
            row.display_name = descriptor.safe_display_name
            row.name = descriptor.name
            row.hostname = descriptor.hostname
            row.mgmt_host = descriptor.mgmt_host
            row.mgmt_port = _descriptor_effective_mgmt_port(descriptor)
            row.platform = _descriptor_platform_value(descriptor.platform)
            row.attributes = descriptor.attributes
            row.site_id = _site_id_for_descriptor(descriptor, site_ids_by_key)
            row.tags = tags
            # tags_local is deliberately not assigned: see _device_row_values.
            row.descriptive = content["descriptive"]
            row.access_config = descriptor.access_config or {}
            row.deleted_at = None
            row.deleted_by = None
            await db.flush()
        result.device_ids.add(row.id)
        result.resolved_targets.append(
            _resolved_target_from_device(
                row,
                selector_type=selector_type,
                selector_index=selector_index,
            )
        )
    result.devices_maintenance_by_state = await _apply_provider_maintenance_states(
        external_descriptors, db
    )
    return result
