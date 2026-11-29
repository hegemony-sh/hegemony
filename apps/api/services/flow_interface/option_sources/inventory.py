# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory-backed option sources for the Flow Interface Builder.

``inventory.devices`` backs device-target fields: it returns selectable devices
(value = device id, label = display name) for the run-time device picker and the
designer preview.  It honours optional ``site_id`` / ``provider_id`` / ``tag.*``
filters supplied via the field's option-source filters.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, distinct, func, or_, select

from ....schemas import InterfaceOptionItem, OptionSourceManifest
from ...inventory.tags import effective_tag_value
from ..base import NULL_FILTER_VALUE, OptionSource, OptionSourceFetchResult, RequestContext

logger = logging.getLogger(__name__)


def _json_text_value(column: Any, key: str, dialect_name: str) -> Any:
    """Return a JSON object key as text for the active SQL dialect."""
    if dialect_name == "sqlite":
        return func.json_extract(column, f"$.{json.dumps(key)}")
    return column[key].astext


def _like_pattern(term: str) -> str:
    """Escape LIKE wildcards so a literal '%'/'_' matches itself."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _query_text(search: str | None, filters: dict[str, Any]) -> str:
    """Resolve the free-text search term from ``search`` or a ``q`` filter.

    A cascading edge can feed ``q`` any submitted value, so non-string values
    are ignored rather than crashing the request.
    """
    if isinstance(search, str) and search.strip():
        return search.strip()
    raw_q = filters.get("q")
    return raw_q.strip() if isinstance(raw_q, str) else ""


def _coerce_str_list(value: Any) -> list[str] | None:
    """Coerce a scalar-or-collection filter value to non-empty strings.

    Multi-select parents submit lists, so cascading filter values may be
    scalars or collections. Returns ``[]`` for an absent/empty filter, the
    stripped strings otherwise, or ``None`` for unsupported element types —
    callers must fail closed (empty result) on ``None`` rather than silently
    dropping the filter.
    """
    items = value if isinstance(value, (list, tuple, set)) else [value]
    result: list[str] = []
    for item in items:
        if item is None or item == "":
            continue
        if not isinstance(item, str):
            return None
        if item.strip():
            result.append(item.strip())
    return result


def _coerce_uuid_list(value: Any) -> list[UUID] | None:
    """Coerce a scalar-or-collection filter value to UUIDs.

    Same contract as :func:`_coerce_str_list`: ``[]`` = no filter, ``None`` =
    malformed (fail closed).
    """
    items = value if isinstance(value, (list, tuple, set)) else [value]
    result: list[UUID] = []
    for item in items:
        if item is None or item == "":
            continue
        if isinstance(item, UUID):
            result.append(item)
            continue
        if not isinstance(item, str):
            return None
        try:
            result.append(UUID(item.strip()))
        except (ValueError, TypeError):
            return None
    return result


def _explicit_false(value: Any) -> bool:
    """Whether an authored filter value explicitly means false.

    Mirrors the case-insensitive convention of ``coerce_has_header`` so builder-
    authored strings like "False", "no", or "off" behave as expected.
    """
    if isinstance(value, str):
        return value.strip().lower() in ("false", "0", "no", "off")
    return value is False or (isinstance(value, (int, float)) and value == 0)


async def _matching_ids_by_uuid(
    db: Any, model: Any, clauses: list[Any] | None, values: list[str]
) -> dict[str, bool]:
    """Which of ``values`` (UUID strings) match ``model`` under ``clauses``.

    Non-UUID values and malformed clause sets (``None``) fail closed. All
    candidates are answered with a single IN query.
    """
    if clauses is None:
        return {value: False for value in values}
    ids: dict[str, UUID] = {}
    for value in values:
        try:
            ids[value] = UUID(str(value).strip())
        except (ValueError, TypeError):
            continue
    if not ids:
        return {value: False for value in values}
    result = await db.execute(select(model.id).where(*clauses, model.id.in_(list(ids.values()))))
    found = set(result.scalars().all())
    return {value: ids.get(value) in found for value in values}


async def _names_by_uuid(db: Any, model: Any, values: list[str]) -> dict[str, str]:
    """Map UUID-string ``values`` to ``model.name``, for error messages.

    Unparsable or unknown values are simply absent from the result; the caller
    falls back to showing the raw value. No filters are applied — the point is
    to name a row that just failed a filtered check.
    """
    if db is None:
        return {}
    ids: dict[str, UUID] = {}
    for value in values:
        try:
            ids[value] = UUID(str(value).strip())
        except (ValueError, TypeError):
            continue
    if not ids:
        return {}
    result = await db.execute(select(model.id, model.name).where(model.id.in_(list(ids.values()))))
    names = {row[0]: row[1] for row in result.all()}
    return {value: names[uuid] for value, uuid in ids.items() if names.get(uuid)}


def _tag_clauses(
    tags_column: Any,
    filters: dict[str, Any],
    dialect_name: str,
    *,
    overlay_column: Any | None = None,
) -> list[Any]:
    """Build clauses for every ``tag.<name>`` filter key present.

    Scalar values match by equality; list values (multi-select parents) match
    any of the submitted entries. With ``overlay_column`` the match is against
    the effective value (overlay first, then ``tags_column``), the same rule
    device search applies, so a run form and the device list agree on which
    devices carry a tag.
    """
    clauses: list[Any] = []
    for filter_key, filter_value in filters.items():
        if not filter_key.startswith("tag."):
            continue
        tag_name = filter_key[4:].strip()
        if not tag_name or filter_value in (None, ""):
            continue
        column = (
            effective_tag_value(tags_column, overlay_column, tag_name, dialect_name)
            if overlay_column is not None
            else _json_text_value(tags_column, tag_name, dialect_name)
        )
        if isinstance(filter_value, (list, tuple, set)):
            values = [str(v).strip() for v in filter_value if v not in (None, "")]
            if values:
                clauses.append(column.in_(values))
        else:
            clauses.append(column == str(filter_value).strip())
    return clauses


class InventoryDevicesOptionSource(OptionSource):
    """Serves inventory devices as selectable options for device-target fields."""

    kind_id = "inventory.devices"

    def manifest(self) -> OptionSourceManifest:
        """Return the ``inventory.devices`` manifest, advertising cascading and search."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="Inventory devices",
            category="Inventory",
            supports_cascading=True,
            supports_search=True,
        )

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Fetch matching devices ordered by name.

        Free text (``search`` or a ``q`` filter) matches name, display name,
        hostname, and management host. Returns an empty result when no DB
        session is available or a filter is malformed (fail closed).
        """
        if context.db is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        from ....models import Device

        dialect_name = context.db.get_bind().dialect.name
        clauses = self._filter_clauses(filters, dialect_name)
        if clauses is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        query_text = _query_text(search, filters)
        if query_text:
            pattern = _like_pattern(query_text)
            clauses.append(
                or_(
                    Device.name.ilike(pattern, escape="\\"),
                    Device.display_name.ilike(pattern, escape="\\"),
                    Device.hostname.ilike(pattern, escape="\\"),
                    Device.mgmt_host.ilike(pattern, escape="\\"),
                )
            )

        total = (
            await context.db.execute(select(func.count()).select_from(Device).where(*clauses))
        ).scalar_one()

        result = await context.db.execute(
            select(Device).where(*clauses).order_by(Device.name.asc()).limit(limit)
        )
        devices = result.scalars().all()

        return OptionSourceFetchResult(
            options=[
                InterfaceOptionItem(
                    value=str(device.id),
                    label=device.display_name or device.name,
                    description=device.mgmt_host or device.hostname,
                    metadata={
                        "platform": device.platform,
                        "vendor": (device.attributes or {}).get("vendor"),
                        "site_id": str(device.site_id) if device.site_id else None,
                        # Why a device may deserve a second look before it is
                        # targeted: its provider stopped reporting it, or the
                        # source of truth says it is not in service.
                        "sync_status": device.sync_status,
                        "maintenance_state": getattr(
                            device.maintenance_state, "value", device.maintenance_state
                        ),
                    },
                )
                for device in devices
            ],
            total=total,
            truncated=total > len(devices),
        )

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Whether ``value`` is a matching device; delegates to :meth:`contains_many`."""
        return (await self.contains_many([value], filters, context))[value]

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Batch membership check answered with a single IN query on device ids.

        Verdicts are ``None`` when no DB session is available; malformed
        values or filters fail closed to ``False``.
        """
        if context.db is None:
            return {value: None for value in values}

        from ....models import Device

        clauses = self._filter_clauses(filters, context.db.get_bind().dialect.name)
        found = await _matching_ids_by_uuid(context.db, Device, clauses, values)
        return {value: found.get(value, False) for value in values}

    async def describe_many(
        self,
        values: list[str],
        context: RequestContext,
    ) -> dict[str, str]:
        """Map device ids to device names for validation error messages."""
        from ....models import Device

        return await _names_by_uuid(context.db, Device, values)

    @staticmethod
    def _filter_clauses(filters: dict[str, Any], dialect_name: str) -> list[Any] | None:
        """WHERE clauses for the given filters; ``None`` = malformed (fail closed).

        Shared by :meth:`fetch` and :meth:`contains` so membership honours
        exactly the constraints the option list is built from.
        """
        from packages.core.enums import MaintenanceState

        from ....models import Device

        clauses: list[Any] = [Device.deleted_at.is_(None)]

        site_filter = filters.get("site_id")
        if site_filter == NULL_FILTER_VALUE:
            # Authored static filter "site_id: null" — devices without a site.
            # (No provider_id equivalent: Device.provider_id is non-nullable.)
            clauses.append(Device.site_id.is_(None))
        else:
            site_ids = _coerce_uuid_list(site_filter)
            if site_ids is None:
                return None
            if site_ids:
                clauses.append(Device.site_id.in_(site_ids))

        provider_ids = _coerce_str_list(filters.get("provider_id"))
        if provider_ids is None:
            return None
        if provider_ids:
            clauses.append(Device.provider_id.in_(provider_ids))

        platforms = _coerce_str_list(filters.get("platform"))
        if platforms is None:
            return None
        if platforms:
            clauses.append(
                or_(
                    *[
                        Device.platform.ilike(_like_pattern(platform), escape="\\")
                        for platform in platforms
                    ]
                )
            )

        states = _coerce_str_list(filters.get("maintenance_state"))
        if states is None:
            return None
        if states:
            try:
                clauses.append(
                    Device.maintenance_state.in_([MaintenanceState(state) for state in states])
                )
            except ValueError:
                # Fail closed on an unknown state, like every other malformed filter.
                return None

        sync_states = _coerce_str_list(filters.get("sync_status"))
        if sync_states is None:
            return None
        if sync_states:
            if any(state not in ("active", "stale") for state in sync_states):
                return None
            clauses.append(Device.sync_status.in_(sync_states))

        clauses.extend(
            _tag_clauses(Device.tags, filters, dialect_name, overlay_column=Device.tags_local)
        )
        return clauses


class InventorySitesOptionSource(OptionSource):
    """Serves inventory sites as selectable options.

    Backs site-picker fields and cascading parents (e.g. a site select that
    filters a device select via the ``site_id`` filter key). Honours optional
    ``parent_id`` (hierarchy), ``provider_id`` and ``tag.*`` filters.
    """

    kind_id = "inventory.sites"

    def manifest(self) -> OptionSourceManifest:
        """Return the ``inventory.sites`` manifest, advertising cascading and search."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="Inventory sites",
            category="Inventory",
            supports_cascading=True,
            supports_search=True,
        )

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Fetch matching sites ordered by name.

        Free text (``search`` or a ``q`` filter) matches name and display
        name. Returns an empty result when no DB session is available or a
        filter is malformed (fail closed).
        """
        if context.db is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        from ....models import Site

        dialect_name = context.db.get_bind().dialect.name
        clauses = self._filter_clauses(filters, dialect_name)
        if clauses is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        query_text = _query_text(search, filters)
        if query_text:
            pattern = _like_pattern(query_text)
            clauses.append(
                or_(
                    Site.name.ilike(pattern, escape="\\"),
                    Site.display_name.ilike(pattern, escape="\\"),
                )
            )

        total = (
            await context.db.execute(select(func.count()).select_from(Site).where(*clauses))
        ).scalar_one()

        result = await context.db.execute(
            select(Site).where(*clauses).order_by(Site.name.asc()).limit(limit)
        )
        sites = result.scalars().all()

        return OptionSourceFetchResult(
            options=[
                InterfaceOptionItem(
                    value=str(site.id),
                    label=site.display_name or site.name,
                    description=site.location,
                    metadata={
                        "provider_id": site.provider_id,
                        "parent_id": str(site.parent_id) if site.parent_id else None,
                    },
                )
                for site in sites
            ],
            total=total,
            truncated=total > len(sites),
        )

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Whether ``value`` is a matching site; delegates to :meth:`contains_many`."""
        return (await self.contains_many([value], filters, context))[value]

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Batch membership check answered with a single IN query on site ids.

        Verdicts are ``None`` when no DB session is available; malformed
        values or filters fail closed to ``False``.
        """
        if context.db is None:
            return {value: None for value in values}

        from ....models import Site

        clauses = self._filter_clauses(filters, context.db.get_bind().dialect.name)
        found = await _matching_ids_by_uuid(context.db, Site, clauses, values)
        return {value: found.get(value, False) for value in values}

    async def describe_many(
        self,
        values: list[str],
        context: RequestContext,
    ) -> dict[str, str]:
        """Map site ids to site names for validation error messages."""
        from ....models import Site

        return await _names_by_uuid(context.db, Site, values)

    @staticmethod
    def _filter_clauses(filters: dict[str, Any], dialect_name: str) -> list[Any] | None:
        """WHERE clauses for the given filters; ``None`` = malformed (fail closed)."""
        from ....models import Site

        clauses: list[Any] = [Site.deleted_at.is_(None)]

        parent_filter = filters.get("parent_id")
        if parent_filter == NULL_FILTER_VALUE:
            # Authored static filter "parent_id: null" — top-level sites only.
            clauses.append(Site.parent_id.is_(None))
        else:
            parent_ids = _coerce_uuid_list(parent_filter)
            if parent_ids is None:
                return None
            if parent_ids:
                clauses.append(Site.parent_id.in_(parent_ids))

        provider_ids = _coerce_str_list(filters.get("provider_id"))
        if provider_ids is None:
            return None
        if provider_ids:
            clauses.append(Site.provider_id.in_(provider_ids))

        clauses.extend(_tag_clauses(Site.tags, filters, dialect_name))
        return clauses


# ── inventory.objects ─────────────────────────────────────────────────────────

_OBJECT_VALUE_FIELDS = ("id", "external_id", "name")
_ATTRIBUTE_PREFIX = "attr."


def _object_type_from_config(config: Any) -> str | None:
    """The ``object_type`` an ``inventory.objects`` source is configured for."""
    raw = config.get("object_type") if isinstance(config, dict) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _object_value_field(config: Any) -> str:
    """The configured ``value_field`` of an ``inventory.objects`` source (default ``id``)."""
    raw = config.get("value_field") if isinstance(config, dict) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else "id"


def _valid_object_value_field(value_field: str) -> bool:
    return value_field in _OBJECT_VALUE_FIELDS or (
        value_field.startswith(_ATTRIBUTE_PREFIX) and len(value_field) > len(_ATTRIBUTE_PREFIX)
    )


def _object_value_expression(model: Any, value_field: str, dialect_name: str) -> Any:
    """SQL text expression of ``value_field`` on ``model`` (not for ``id``)."""
    if value_field == "external_id":
        return model.external_id
    if value_field == "name":
        return model.name
    return cast(
        _json_text_value(model.attributes, value_field[len(_ATTRIBUTE_PREFIX) :], dialect_name),
        String,
    )


def _coerce_attribute_list(value: Any) -> list[str] | None:
    """Like :func:`_coerce_str_list`, but numbers are welcome too.

    An ``attr.*`` filter is often fed by a numeric field (a VID, a VRF id), and
    JSON attributes compare as text, so ``200`` and ``"200"`` must both match.
    """
    items = value if isinstance(value, (list, tuple, set)) else [value]
    result: list[str] = []
    for item in items:
        if item is None or item == "":
            continue
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            return None
        text = str(item).strip()
        if text:
            result.append(text)
    return result


class InventoryObjectsOptionSource(OptionSource):
    """Serves generic inventory objects (prefixes, VLANs, ...) of one registered type.

    The field's ``option_source.config`` names the type (``object_type``) and,
    optionally, which field becomes the submitted value (``value_field``):
    ``id`` (default), ``external_id``, ``name``, or ``attr.<key>`` for a
    manifest attribute, so a picked VLAN can reach a step as its VID rather
    than as a UUID. Honours ``provider_id``, ``sync_status`` (active rows only
    unless given) and ``attr.<key>`` equality filters; free text matches name,
    display name, external id and the manifest's search fields.
    """

    kind_id = "inventory.objects"

    def manifest(self) -> OptionSourceManifest:
        """Return the ``inventory.objects`` manifest, advertising cascading and search."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="Inventory objects",
            category="Inventory",
            supports_cascading=True,
            supports_search=True,
        )

    def validate_config(self, config: dict[str, Any] | None) -> list[str]:
        """Require ``object_type``; check ``value_field`` names a supported field.

        Whether the type is registered on this instance depends on the
        installed plugins, so the validate endpoint reports that instead.
        """
        if _object_type_from_config(config) is None:
            return ["inventory.objects needs a configured object_type"]
        if not _valid_object_value_field(_object_value_field(config)):
            return ["value_field must be id, external_id, name, or attr.<attribute>"]
        return []

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Fetch matching objects of the configured type ordered by name.

        Options are deduplicated by value, which matters when ``value_field``
        is not ``id``: the same VLAN reported by two providers is one option.
        The deduplication happens in SQL, so ``limit`` bounds options rather
        than rows and ``total`` counts selectable values — otherwise a run of
        duplicates could hide a value with no way to reach it. Returns an empty
        result when the source is unconfigured, no DB session is available, or a
        filter is malformed (fail closed).
        """
        empty = OptionSourceFetchResult(options=[], total=0, truncated=False)
        config = filters.get("__source_config")
        object_type = _object_type_from_config(config)
        if context.db is None or object_type is None:
            return empty

        from ....models import InventoryObject
        from ...inventory.registry import get_object_type

        dialect_name = context.db.get_bind().dialect.name
        clauses = self._filter_clauses(object_type, filters, dialect_name)
        if clauses is None:
            return empty

        query_text = _query_text(search, filters)
        if query_text:
            pattern = _like_pattern(query_text)
            expressions = [
                InventoryObject.name.ilike(pattern, escape="\\"),
                InventoryObject.display_name.ilike(pattern, escape="\\"),
                InventoryObject.external_id.ilike(pattern, escape="\\"),
            ]
            # Include tenant-visible discovered fields as well as registered ones.
            # Undescribed types still match the identity columns above.
            from apps.api.tenancy import current_org_id

            from ...inventory.discovery import available_object_type

            org_id = context.org_id or current_org_id.get()
            spec = (
                await available_object_type(context.db, org=org_id, object_type=object_type)
                if isinstance(org_id, UUID)
                else get_object_type(object_type)
            )
            for field in spec.ui.search_fields if spec is not None else ():
                if field in ("name", "display_name", "external_id"):
                    continue
                expressions.append(
                    cast(
                        _json_text_value(InventoryObject.attributes, field, dialect_name), String
                    ).ilike(pattern, escape="\\")
                )
            clauses.append(or_(*expressions))

        value_field = _object_value_field(config)
        if value_field == "id":
            return await self._fetch_by_id(context.db, clauses, limit)
        return await self._fetch_by_value(context.db, clauses, value_field, dialect_name, limit)

    @staticmethod
    async def _fetch_by_id(db: Any, clauses: list[Any], limit: int) -> OptionSourceFetchResult:
        """Options whose value is the object id: one row is one option."""
        from ....models import InventoryObject

        total = (
            await db.execute(select(func.count()).select_from(InventoryObject).where(*clauses))
        ).scalar_one()
        rows = (
            (
                await db.execute(
                    select(InventoryObject)
                    .where(*clauses)
                    .order_by(InventoryObject.name.asc(), InventoryObject.id.asc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        options = [
            InterfaceOptionItem(
                value=str(row.id),
                label=row.display_name or row.name,
                description=(
                    row.external_id if row.external_id != (row.display_name or row.name) else None
                ),
                metadata={
                    "object_type": row.object_type,
                    "provider_id": row.provider_id,
                    "external_id": row.external_id,
                    "sync_status": row.sync_status,
                },
            )
            for row in rows
        ]
        return OptionSourceFetchResult(options=options, total=total, truncated=total > len(options))

    @staticmethod
    async def _fetch_by_value(
        db: Any, clauses: list[Any], value_field: str, dialect_name: str, limit: int
    ) -> OptionSourceFetchResult:
        """Options grouped by a non-id value field, so duplicates collapse in SQL.

        The rows behind one value can disagree on everything but that value, so
        each displayed field is the alphabetically first of the group — a
        deterministic choice rather than whichever row the database returned
        first. Ordering stays on the name, as the id path orders, so collapsing
        duplicates does not also reshuffle the list.
        """
        from ....models import InventoryObject

        value = func.nullif(
            func.trim(_object_value_expression(InventoryObject, value_field, dialect_name)), ""
        )
        label = func.min(func.coalesce(InventoryObject.display_name, InventoryObject.name))
        name = func.min(InventoryObject.name)
        external_id = func.min(InventoryObject.external_id)
        total = (await db.execute(select(func.count(distinct(value))).where(*clauses))).scalar_one()
        rows = (
            await db.execute(
                select(
                    value.label("value"),
                    label.label("label"),
                    external_id.label("external_id"),
                    func.min(InventoryObject.object_type).label("object_type"),
                    func.min(InventoryObject.provider_id).label("provider_id"),
                    func.min(InventoryObject.sync_status).label("sync_status"),
                )
                .where(*clauses, value.is_not(None))
                .group_by(value)
                .order_by(name.asc(), value.asc())
                .limit(limit)
            )
        ).all()
        options = [
            InterfaceOptionItem(
                value=str(row.value),
                label=row.label,
                description=row.external_id if row.external_id != row.label else None,
                metadata={
                    "object_type": row.object_type,
                    "provider_id": row.provider_id,
                    "external_id": row.external_id,
                    "sync_status": row.sync_status,
                },
            )
            for row in rows
        ]
        return OptionSourceFetchResult(options=options, total=total, truncated=total > len(options))

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Whether ``value`` is a matching object; delegates to :meth:`contains_many`."""
        return (await self.contains_many([value], filters, context))[value]

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Batch membership check answered with one IN query on the value field.

        Verdicts are ``None`` when the source is unconfigured or no DB session
        is available; malformed values or filters fail closed to ``False``.
        """
        config = filters.get("__source_config")
        object_type = _object_type_from_config(config)
        if context.db is None or object_type is None:
            return {value: None for value in values}

        from ....models import InventoryObject

        dialect_name = context.db.get_bind().dialect.name
        clauses = self._filter_clauses(object_type, filters, dialect_name)
        value_field = _object_value_field(config)
        if value_field == "id":
            found = await _matching_ids_by_uuid(context.db, InventoryObject, clauses, values)
            return {value: found.get(value, False) for value in values}
        if clauses is None:
            return {value: False for value in values}

        expression = _object_value_expression(InventoryObject, value_field, dialect_name)
        candidates = sorted({str(value).strip() for value in values if str(value).strip()})
        present: set[str] = set()
        if candidates:
            result = await context.db.execute(
                select(expression).where(*clauses, expression.in_(candidates))
            )
            present = {str(found) for found in result.scalars().all() if found is not None}
        return {value: str(value).strip() in present for value in values}

    async def describe_many(
        self,
        values: list[str],
        context: RequestContext,
    ) -> dict[str, str]:
        """Map object ids to names for validation error messages.

        Only ``id`` values can be looked up here; the other value fields are
        already readable, so the raw value serves as its own label.
        """
        from ....models import InventoryObject

        return await _names_by_uuid(context.db, InventoryObject, values)

    @staticmethod
    def _filter_clauses(
        object_type: str, filters: dict[str, Any], dialect_name: str
    ) -> list[Any] | None:
        """WHERE clauses for the given filters; ``None`` = malformed (fail closed)."""
        from ....models import InventoryObject

        clauses: list[Any] = [
            InventoryObject.object_type == object_type,
            InventoryObject.deleted_at.is_(None),
        ]

        provider_ids = _coerce_str_list(filters.get("provider_id"))
        if provider_ids is None:
            return None
        if provider_ids:
            clauses.append(InventoryObject.provider_id.in_(provider_ids))

        # A form should not offer what the provider stopped reporting unless the
        # author asks for it (a fixed ``sync_status: stale`` filter, say).
        statuses = _coerce_str_list(filters.get("sync_status"))
        if statuses is None:
            return None
        clauses.append(InventoryObject.sync_status.in_(statuses or ["active"]))

        for key, raw in filters.items():
            if not key.startswith(_ATTRIBUTE_PREFIX):
                continue
            attribute = key[len(_ATTRIBUTE_PREFIX) :]
            if not attribute:
                return None
            expression = cast(
                _json_text_value(InventoryObject.attributes, attribute, dialect_name), String
            )
            if raw == NULL_FILTER_VALUE:
                clauses.append(expression.is_(None))
                continue
            wanted = _coerce_attribute_list(raw)
            if wanted is None:
                return None
            if wanted:
                clauses.append(expression.in_(wanted))
        return clauses


class InventoryProvidersOptionSource(OptionSource):
    """Serves configured inventory providers as selectable options.

    Value is the provider config id (``{provider_type}:{name}``), which matches
    ``Device.provider_id`` / ``Site.provider_id`` so a provider select can
    cascade into device or site selects via the ``provider_id`` filter key.
    Honours an optional ``provider_type`` filter.
    """

    kind_id = "inventory.providers"

    def manifest(self) -> OptionSourceManifest:
        """Return the ``inventory.providers`` manifest, advertising cascading and search."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="Inventory providers",
            category="Inventory",
            supports_cascading=True,
            supports_search=True,
        )

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Fetch matching provider configs ordered by name.

        Free text (``search`` or a ``q`` filter) matches config name and id.
        The synthetic built-in "local" provider is prepended unless the
        ``provider_type`` filter or the search text excludes it. Returns an
        empty result when no DB session is available or a filter is malformed
        (fail closed).
        """
        if context.db is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        from ....models import InventoryProviderConfig

        clauses = self._filter_clauses(filters)
        if clauses is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)
        provider_types = _coerce_str_list(filters.get("provider_type")) or []

        query_text = _query_text(search, filters)
        if query_text:
            pattern = _like_pattern(query_text)
            clauses.append(
                or_(
                    InventoryProviderConfig.name.ilike(pattern, escape="\\"),
                    InventoryProviderConfig.id.ilike(pattern, escape="\\"),
                )
            )

        total = (
            await context.db.execute(
                select(func.count()).select_from(InventoryProviderConfig).where(*clauses)
            )
        ).scalar_one()

        result = await context.db.execute(
            select(InventoryProviderConfig)
            .where(*clauses)
            .order_by(InventoryProviderConfig.name.asc())
            .limit(limit)
        )
        providers = result.scalars().all()

        options = [
            InterfaceOptionItem(
                value=str(provider.id),
                label=provider.name,
                description=provider.provider_type,
                metadata={
                    "provider_type": provider.provider_type,
                    "enabled": provider.enabled,
                },
            )
            for provider in providers
        ]

        # The built-in local provider has no config row but owns locally
        # created sites/devices (provider_id="local"), so a provider select
        # must be able to emit it for Provider→Device cascades.
        include_local = not provider_types or "local" in provider_types
        if include_local and query_text and query_text.lower() not in "local":
            include_local = False
        if include_local:
            options.insert(
                0,
                InterfaceOptionItem(
                    value="local",
                    label="Local",
                    description="built-in",
                    metadata={"provider_type": "local", "enabled": True},
                ),
            )
            total += 1

        options = options[:limit]
        return OptionSourceFetchResult(
            options=options,
            total=total,
            truncated=total > len(options),
        )

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Whether ``value`` is a matching provider; delegates to :meth:`contains_many`."""
        return (await self.contains_many([value], filters, context))[value]

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Batch membership check over provider config ids.

        The synthetic "local" id is answered without a query — a member
        unless the ``provider_type`` filter excludes it (mirroring
        :meth:`fetch`); the rest are answered with a single IN query.
        Verdicts are ``None`` when no DB session is available; malformed
        filters fail closed to ``False``.
        """
        if context.db is None:
            return {value: None for value in values}

        from ....models import InventoryProviderConfig

        clauses = self._filter_clauses(filters)
        if clauses is None:
            return {value: False for value in values}

        verdicts: dict[str, bool | None] = {}
        provider_types = _coerce_str_list(filters.get("provider_type")) or []
        db_candidates: list[str] = []
        for value in values:
            if value == "local":
                # The synthetic built-in local provider is a member whenever
                # the provider_type filter doesn't exclude it (mirrors fetch()).
                verdicts[value] = not provider_types or "local" in provider_types
            else:
                db_candidates.append(value)

        if db_candidates:
            result = await context.db.execute(
                select(InventoryProviderConfig.id).where(
                    *clauses, InventoryProviderConfig.id.in_(db_candidates)
                )
            )
            found = set(result.scalars().all())
            for value in db_candidates:
                verdicts[value] = value in found
        return verdicts

    async def describe_many(
        self,
        values: list[str],
        context: RequestContext,
    ) -> dict[str, str]:
        """Map provider ids to config names ("Local" for the synthetic id)."""
        from ....models import InventoryProviderConfig

        if context.db is None:
            return {}
        # Provider ids are opaque strings rather than UUIDs, so this is a plain
        # id lookup; "local" is synthetic and has no row (mirrors fetch()).
        labels = {value: "Local" for value in values if value == "local"}
        db_candidates = [value for value in values if value != "local"]
        if db_candidates:
            result = await context.db.execute(
                select(InventoryProviderConfig.id, InventoryProviderConfig.name).where(
                    InventoryProviderConfig.id.in_(db_candidates)
                )
            )
            labels.update({row[0]: row[1] for row in result.all() if row[1]})
        return labels

    @staticmethod
    def _filter_clauses(filters: dict[str, Any]) -> list[Any] | None:
        """WHERE clauses for the given filters; ``None`` = malformed (fail closed)."""
        from ....models import InventoryProviderConfig

        clauses: list[Any] = [InventoryProviderConfig.deleted_at.is_(None)]

        provider_types = _coerce_str_list(filters.get("provider_type"))
        if provider_types is None:
            return None
        if provider_types:
            clauses.append(InventoryProviderConfig.provider_type.in_(provider_types))

        # Enabled-only by default: a run form offering a disabled provider is
        # almost always a mistake. Authors opt in via an explicit
        # enabled_only=false static filter (any case-insensitive false form).
        if not _explicit_false(filters.get("enabled_only")):
            clauses.append(InventoryProviderConfig.enabled.is_(True))

        return clauses
