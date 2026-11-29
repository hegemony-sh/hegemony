# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device-target fields whose value is a query, resolved when the run starts.

A device field normally carries device ids. A field whose definition sets
``allow_query: true`` may instead carry ``{"query": {<filter>: <value>, ...}}``,
in the run form, a schedule, a webhook's params or as the field's default. The
filters are those of the ``inventory.devices`` option source: ``site_id``,
``provider_id``, ``platform``, ``maintenance_state``, ``sync_status`` and
``tag.<name>`` (a list matches any of its values). They are evaluated against
the run organization's inventory, plus the shared organization's, when the run
is created, so a schedule targets the devices that match at each firing rather
than the ones that matched when it was saved.

A query never stretches past what the field allows: the field's own option
filters still check every device it finds. And a query is refused rather than
trimmed: one that matches no device, or more than the field's
``query_max_devices`` (default ``inventory_max_run_targets``), refuses the run
when its field is active, as does a run whose roles together pass
``inventory_max_run_targets``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, TypeGuard
from uuid import UUID

from sqlalchemy import func, select

from .base import NULL_FILTER_VALUE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ...schemas import CompiledField

QUERY_KEY = "query"
TAG_PREFIX = "tag."
#: Filters with a fixed name; ``tag.<name>`` filters come on top.
SCALAR_FILTERS = ("site_id", "provider_id", "platform", "maintenance_state", "sync_status")
#: A query names at most this many filters (each one is a WHERE clause).
MAX_FILTERS = 20
#: A list filter value holds at most this many entries.
MAX_FILTER_VALUES = 100
#: The values the ``sync_status`` filter accepts.
SYNC_STATUSES = ("active", "stale")


def is_query_value(raw: Any) -> TypeGuard[dict[str, Any]]:
    """Whether a device field's value is a query rather than device ids."""
    return isinstance(raw, dict) and QUERY_KEY in raw


def field_allows_query(field: CompiledField) -> bool:
    """Whether the field's definition opted in to device queries (``allow_query``)."""
    return (field.config or {}).get("allow_query") is True


def query_limit(field: CompiledField, default: int) -> int:
    """The most devices a query may match for ``field`` (``query_max_devices``)."""
    value = (field.config or {}).get("query_max_devices")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return min(value, default)
    return default


def parse_target_query(raw: Any) -> dict[str, Any]:
    """The validated filters of a ``{"query": {...}}`` value.

    Raises ``ValueError`` on anything but a non-empty mapping of known filters
    to non-empty text (or lists of text). An unknown or empty filter is an
    error rather than ignored: ignoring it would widen the query, possibly to
    the whole inventory.
    """
    if not isinstance(raw, dict) or set(raw) != {QUERY_KEY}:
        raise ValueError("a device query is {'query': {<filter>: <value>, ...}} and nothing else")
    filters = raw[QUERY_KEY]
    if not isinstance(filters, dict) or not filters:
        raise ValueError("a device query needs at least one filter")
    if len(filters) > MAX_FILTERS:
        raise ValueError(f"a device query has at most {MAX_FILTERS} filters")
    parsed: dict[str, Any] = {}
    for key, value in filters.items():
        name = key.strip() if isinstance(key, str) else ""
        if name not in SCALAR_FILTERS and not (
            name.startswith(TAG_PREFIX) and name[len(TAG_PREFIX) :].strip()
        ):
            allowed = ", ".join((*SCALAR_FILTERS, "tag.<name>"))
            raise ValueError(f"unknown device query filter {key!r} (allowed: {allowed})")
        values = _filter_values(name, value)
        parsed[name] = values if isinstance(value, list) else values[0]
    return parsed


def _filter_values(name: str, value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    if not items or len(items) > MAX_FILTER_VALUES:
        raise ValueError(f"device query filter {name!r} needs 1 to {MAX_FILTER_VALUES} values")
    values: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"device query filter {name!r} takes non-empty text values")
        text = item.strip()
        _check_filter_value(name, text, in_list=isinstance(value, list))
        values.append(text)
    return values


def _check_filter_value(name: str, text: str, *, in_list: bool) -> None:
    """Refuse a value the ``inventory.devices`` filters would reject at run time."""
    from packages.core.enums import MaintenanceState

    if text == NULL_FILTER_VALUE:
        # Only a lone site_id may be null ("devices without a site").
        if name != "site_id" or in_list:
            raise ValueError(f"device query filter {name!r} cannot be {NULL_FILTER_VALUE!r}")
        return
    if name == "site_id":
        try:
            UUID(text)
        except ValueError:
            raise ValueError(
                f"device query filter 'site_id' takes site ids, not {text!r}"
            ) from None
    elif name == "maintenance_state" and text not in {state.value for state in MaintenanceState}:
        allowed = ", ".join(state.value for state in MaintenanceState)
        raise ValueError(f"device query filter 'maintenance_state' is one of: {allowed}")
    elif name == "sync_status" and text not in SYNC_STATUSES:
        raise ValueError(f"device query filter 'sync_status' is one of: {', '.join(SYNC_STATUSES)}")


def check_total_targets(targets_by_role: Mapping[str, Iterable[UUID]], limit: int) -> None:
    """Raise ``ValueError`` when the roles together target more than ``limit`` devices."""
    total = len({device_id for device_ids in targets_by_role.values() for device_id in device_ids})
    if total > limit:
        raise ValueError(f"the run would target {total} devices, more than the {limit} allowed")


async def resolve_target_query(
    db: AsyncSession,
    filters: dict[str, Any],
    org_ids: Iterable[UUID],
    *,
    limit: int,
) -> list[UUID]:
    """The ids of the devices in ``org_ids`` that match ``filters``, by name.

    Raises ``ValueError`` when no device or more than ``limit`` devices match,
    or when a filter value is malformed (an unknown maintenance state, say).
    """
    from ...models import Device

    # Imported here, not at module level: the compiler imports this module, and the option
    # source pulls in the inventory services and their plugin SDK, which flow validation
    # outside the API (a tool that checks flow bundles) does not install.
    from .option_sources.inventory import InventoryDevicesOptionSource

    # The option source's own filter grammar, so a query and a picker agree.
    clauses = InventoryDevicesOptionSource._filter_clauses(filters, db.get_bind().dialect.name)
    if clauses is None:
        raise ValueError("the device query has a malformed filter value")
    clauses.append(Device.org_id.in_(list(org_ids)))
    # One statement, so the count and the ids agree even while a sync commits;
    # the window count is the full match, the rows stop just past the limit.
    rows = (
        await db.execute(
            select(Device.id, func.count().over())
            .where(*clauses)
            .order_by(Device.name.asc(), Device.id.asc())
            .limit(limit + 1)
        )
    ).all()
    if not rows:
        raise ValueError("the device query matched no devices")
    matched = rows[0][1]
    if matched > limit:
        raise ValueError(
            f"the device query matched {matched} devices, more than the {limit} it may target"
        )
    return [row[0] for row in rows]
