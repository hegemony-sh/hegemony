# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read-side projection over ``v_config_exchange_operations`` (techspec §10).

The view unifies Platform Sync runs, Flow Git history, and SINGLE_YAML
Configuration Exchange runs into a single 21-column shape. This module
provides typed accessors with keyset pagination on a deterministic timestamp
(``COALESCE(started_at,
finished_at, epoch)``) with ``correlation_id`` as a tiebreaker.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, column, func, literal, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.schemas_config_exchange import (
    ConfigExchangeOperationListResponse,
    ConfigExchangeOperationRecord,
)
from packages.core.enums import (
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangeScope,
    ConfigExchangeTransport,
)

_EPOCH = datetime.fromtimestamp(0, tz=UTC)

_VIEW_COLUMNS = (
    "correlation_id",
    "operation",
    "scope",
    "layout",
    "transport",
    "trigger_source",
    "actor",
    "status",
    "started_at",
    "finished_at",
    "duration_ms",
    "counts_json",
    "git_repo_id",
    "git_branch",
    "git_path",
    "source_sha",
    "result_sha",
    "profile_id",
    "flow_id",
    "native_record_kind",
    "native_record_id",
)

_OPERATIONS_VIEW = table(
    "v_config_exchange_operations",
    *(column(name) for name in _VIEW_COLUMNS),
)


def _view_col(name: str) -> Any:
    return getattr(_OPERATIONS_VIEW.c, name)


def _sort_ts_expr() -> Any:
    return func.coalesce(
        _OPERATIONS_VIEW.c.started_at,
        _OPERATIONS_VIEW.c.finished_at,
        literal(_EPOCH),
    )


@dataclass(slots=True)
class OperationFilters:
    """Filter set accepted by :func:`list_operations`."""

    operation: str | None = None
    transport: str | None = None
    layout: str | None = None
    scope: str | None = None
    profile_id: UUID | None = None
    flow_id: UUID | None = None
    git_repo_id: UUID | None = None
    status: str | None = None
    trigger_source: str | None = None
    actor: str | None = None
    started_at_from: datetime | None = None
    started_at_to: datetime | None = None
    correlation_id: str | None = None
    native_record_kind: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)


def encode_cursor(sort_ts: datetime, correlation_id: str) -> str:
    """Encode a keyset cursor as urlsafe base64 of ``"<iso sort_ts>|<correlation_id>"``."""
    raw = f"{sort_ts.isoformat()}|{correlation_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Decode a cursor from :func:`encode_cursor` back to ``(sort_ts, correlation_id)``.

    Raises:
        ValueError: For any malformed cursor (every decode failure is wrapped).
    """
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_str, _, correlation_id = raw.partition("|")
        started_at = datetime.fromisoformat(ts_str)
        if not correlation_id:
            raise ValueError("missing correlation_id")
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"Invalid cursor: {cursor!r}") from exc
    return started_at, correlation_id


def _coerce_sort_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return datetime.fromtimestamp(0, tz=UTC)


_OPERATION_ALIASES = {
    "push": ConfigExchangeOperation.EXPORT,
    "pull": ConfigExchangeOperation.IMPORT,
}


def _str_or_none(value: Any) -> str | None:
    return str(value) if value is not None else None


def _enum_or_none(enum_type: type[Any], value: Any) -> Any | None:
    if value is None:
        return None
    raw = str(value)
    if enum_type is ConfigExchangeOperation and raw in _OPERATION_ALIASES:
        return _OPERATION_ALIASES[raw]
    try:
        return enum_type(raw)
    except ValueError:
        return None


def _row_to_record(row: Any) -> ConfigExchangeOperationRecord:
    mapping = row._mapping if hasattr(row, "_mapping") else dict(row)
    return ConfigExchangeOperationRecord(
        correlation_id=str(mapping["correlation_id"]),
        operation=_enum_or_none(ConfigExchangeOperation, mapping.get("operation")),
        scope=_enum_or_none(ConfigExchangeScope, mapping.get("scope")),
        layout=_enum_or_none(ConfigExchangeLayout, mapping.get("layout")),
        transport=_enum_or_none(ConfigExchangeTransport, mapping.get("transport")),
        trigger_source=mapping.get("trigger_source"),
        actor=mapping.get("actor"),
        status=_str_or_none(mapping.get("status")),
        started_at=mapping["started_at"],
        finished_at=mapping.get("finished_at"),
        duration_ms=mapping.get("duration_ms"),
        counts_json=mapping.get("counts_json") or {},
        git_repo_id=mapping.get("git_repo_id"),
        git_branch=mapping.get("git_branch"),
        git_path=mapping.get("git_path"),
        source_sha=mapping.get("source_sha"),
        result_sha=mapping.get("result_sha"),
        profile_id=mapping.get("profile_id"),
        flow_id=mapping.get("flow_id"),
        native_record_kind=str(mapping["native_record_kind"]),
        native_record_id=mapping.get("native_record_id"),
    )


def _build_where(filters: OperationFilters) -> tuple[list[Any], dict[str, Any]]:
    clauses: list[Any] = []
    params: dict[str, Any] = {}
    simple = (
        ("operation", filters.operation),
        ("transport", filters.transport),
        ("layout", filters.layout),
        ("scope", filters.scope),
        ("status", filters.status),
        ("trigger_source", filters.trigger_source),
        ("actor", filters.actor),
        ("correlation_id", filters.correlation_id),
        ("native_record_kind", filters.native_record_kind),
    )
    for col, val in simple:
        if val is not None:
            clauses.append(_view_col(col) == bindparam(col))
            params[col] = val
    if filters.profile_id is not None:
        clauses.append(_OPERATIONS_VIEW.c.profile_id == bindparam("profile_id"))
        params["profile_id"] = filters.profile_id
    if filters.flow_id is not None:
        clauses.append(_OPERATIONS_VIEW.c.flow_id == bindparam("flow_id"))
        params["flow_id"] = filters.flow_id
    if filters.git_repo_id is not None:
        clauses.append(_OPERATIONS_VIEW.c.git_repo_id == bindparam("git_repo_id"))
        params["git_repo_id"] = filters.git_repo_id
    if filters.started_at_from is not None:
        clauses.append(_OPERATIONS_VIEW.c.started_at >= bindparam("started_at_from"))
        params["started_at_from"] = filters.started_at_from
    if filters.started_at_to is not None:
        clauses.append(_OPERATIONS_VIEW.c.started_at <= bindparam("started_at_to"))
        params["started_at_to"] = filters.started_at_to
    return clauses, params


async def list_operations(
    db: AsyncSession,
    *,
    filters: OperationFilters | None = None,
    limit: int = 50,
    after_cursor: str | None = None,
) -> ConfigExchangeOperationListResponse:
    """Return a page of operations ordered by ``(sort_ts DESC, correlation_id)``.

    Uses keyset pagination so deep paging stays O(log N).
    """

    filters = filters or OperationFilters()
    limit = max(1, min(int(limit), 200))

    clauses, params = _build_where(filters)

    sort_ts_expr = _sort_ts_expr()

    if after_cursor:
        cursor_ts, cursor_correlation = decode_cursor(after_cursor)
        # Deterministic, non-null tuple ordering: (sort_ts DESC, correlation_id DESC)
        clauses.append(
            or_(
                sort_ts_expr < bindparam("cursor_ts"),
                (sort_ts_expr == bindparam("cursor_ts"))
                & (_OPERATIONS_VIEW.c.correlation_id < bindparam("cursor_correlation")),
            )
        )
        params["cursor_ts"] = cursor_ts
        params["cursor_correlation"] = cursor_correlation

    stmt = select(
        *(_view_col(col) for col in _VIEW_COLUMNS),
        sort_ts_expr.label("sort_ts"),
    ).select_from(_OPERATIONS_VIEW)
    if clauses:
        stmt = stmt.where(*clauses)
    stmt = stmt.order_by(
        sort_ts_expr.desc(),
        _OPERATIONS_VIEW.c.correlation_id.desc(),
    ).limit(bindparam("limit"))
    params["limit"] = limit + 1  # fetch one extra to detect next page

    result = await db.execute(stmt, params)
    rows = list(result.fetchall())

    has_next = len(rows) > limit
    if has_next:
        rows = rows[:limit]

    items = [_row_to_record(r) for r in rows]
    next_cursor: str | None = None
    if has_next and rows:
        last_row = rows[-1]
        mapping = last_row._mapping if hasattr(last_row, "_mapping") else dict(last_row)
        sort_ts = _coerce_sort_ts(
            mapping.get("sort_ts") or mapping.get("started_at") or mapping.get("finished_at")
        )
        correlation_id = str(mapping.get("correlation_id"))
        next_cursor = encode_cursor(sort_ts, correlation_id)

    return ConfigExchangeOperationListResponse(items=items, next_cursor=next_cursor)


async def get_operation(
    db: AsyncSession,
    correlation_id: str,
) -> ConfigExchangeOperationRecord | None:
    """Return a single record by ``correlation_id`` or ``None``."""

    # The projection can contain multiple native records for the same public
    # correlation id after retries/replays; return the newest visible record.
    sort_ts_expr = _sort_ts_expr()
    stmt = (
        select(*(_view_col(col) for col in _VIEW_COLUMNS))
        .select_from(_OPERATIONS_VIEW)
        .where(_OPERATIONS_VIEW.c.correlation_id == bindparam("correlation_id"))
        .order_by(sort_ts_expr.desc())
        .limit(1)
    )
    result = await db.execute(stmt, {"correlation_id": correlation_id})
    row = result.first()
    if row is None:
        return None
    return _row_to_record(row)
