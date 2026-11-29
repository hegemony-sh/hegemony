# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the CX operations projection module.

The unified view ``v_config_exchange_operations`` lives in Postgres and uses
PG-only SQL (``EXTRACT(EPOCH FROM ...)``, ``::text``, ``JSONB``). The test
suite runs on SQLite, so we exercise the projection helpers via a fake
:class:`~sqlalchemy.ext.asyncio.AsyncSession` that records the SQL string and
parameters and returns canned rows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.api.services.sync.operations import projection

# ---------------------------------------------------------------------------
# Cursor encode/decode
# ---------------------------------------------------------------------------


def test_cursor_round_trip_with_correlation() -> None:
    ts = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
    correlation_id = "corr-123"
    cursor = projection.encode_cursor(ts, correlation_id)
    decoded_ts, decoded_corr = projection.decode_cursor(cursor)
    assert decoded_ts == ts
    assert decoded_corr == correlation_id


def test_decode_cursor_invalid_raises() -> None:
    with pytest.raises(ValueError, match="Invalid cursor"):
        projection.decode_cursor("not-base64!!")


# ---------------------------------------------------------------------------
# WHERE clause assembly
# ---------------------------------------------------------------------------


def test_build_where_empty_filters() -> None:
    clauses, params = projection._build_where(projection.OperationFilters())
    assert clauses == []
    assert params == {}


def test_build_where_simple_columns() -> None:
    f = projection.OperationFilters(
        operation="export",
        layout="single_yaml",
        transport="download",
        scope="platform",
        status="success",
        actor="alice",
        correlation_id="corr-1",
        native_record_kind="config_exchange_run",
    )
    clauses, params = projection._build_where(f)
    clause_sql = {str(clause) for clause in clauses}
    assert "v_config_exchange_operations.operation = :operation" in clause_sql
    assert "v_config_exchange_operations.layout = :layout" in clause_sql
    assert "v_config_exchange_operations.transport = :transport" in clause_sql
    assert "v_config_exchange_operations.scope = :scope" in clause_sql
    assert "v_config_exchange_operations.status = :status" in clause_sql
    assert "v_config_exchange_operations.actor = :actor" in clause_sql
    assert "v_config_exchange_operations.correlation_id = :correlation_id" in clause_sql
    assert "v_config_exchange_operations.native_record_kind = :native_record_kind" in clause_sql
    assert params["operation"] == "export"
    assert params["layout"] == "single_yaml"
    assert params["correlation_id"] == "corr-1"


def test_build_where_uuid_and_dates() -> None:
    pid = uuid4()
    fid = uuid4()
    rid = uuid4()
    ts_from = datetime(2026, 5, 1, tzinfo=UTC)
    ts_to = datetime(2026, 5, 2, tzinfo=UTC)
    f = projection.OperationFilters(
        profile_id=pid,
        flow_id=fid,
        git_repo_id=rid,
        started_at_from=ts_from,
        started_at_to=ts_to,
    )
    clauses, params = projection._build_where(f)
    clause_sql = {str(clause) for clause in clauses}
    assert "v_config_exchange_operations.profile_id = :profile_id" in clause_sql
    assert "v_config_exchange_operations.flow_id = :flow_id" in clause_sql
    assert "v_config_exchange_operations.git_repo_id = :git_repo_id" in clause_sql
    assert "v_config_exchange_operations.started_at >= :started_at_from" in clause_sql
    assert "v_config_exchange_operations.started_at <= :started_at_to" in clause_sql
    assert params["profile_id"] == pid
    assert params["flow_id"] == fid
    assert params["git_repo_id"] == rid
    assert params["started_at_from"] == ts_from
    assert params["started_at_to"] == ts_to


# ---------------------------------------------------------------------------
# list_operations / get_operation with a fake session
# ---------------------------------------------------------------------------


def _row(**overrides: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "correlation_id": "corr-1",
        "operation": "export",
        "scope": "platform",
        "layout": "single_yaml",
        "transport": "download",
        "trigger_source": "manual",
        "actor": "alice",
        "status": "success",
        "started_at": datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        "finished_at": datetime(2026, 5, 1, 12, 0, 1, tzinfo=UTC),
        "duration_ms": 1000,
        "counts_json": {"created": 0, "updated": 0},
        "git_repo_id": None,
        "git_branch": None,
        "git_path": None,
        "source_sha": None,
        "result_sha": None,
        "profile_id": None,
        "flow_id": None,
        "native_record_kind": "config_exchange_run",
        "native_record_id": uuid4(),
    }
    base.update(overrides)
    ns = SimpleNamespace(**base)
    ns._mapping = base
    return ns


def test_row_to_record_uses_enums_and_preserves_nullable_fields() -> None:
    record = projection._row_to_record(
        _row(operation=None, status=None, layout=None, transport=None)
    )

    assert record.operation is None
    assert record.status is None
    assert record.layout is None
    assert record.transport is None


def test_row_to_record_maps_flow_git_operations_to_cx_operations() -> None:
    record = projection._row_to_record(_row(operation="push"))

    assert record.operation == "export"


class _FakeResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def fetchall(self) -> list[SimpleNamespace]:
        return self._rows

    def first(self) -> SimpleNamespace | None:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.last_sql: str | None = None
        self.last_params: dict[str, object] | None = None

    async def execute(self, stmt: object, params: dict[str, object] | None = None) -> _FakeResult:
        self.last_sql = str(stmt)
        self.last_params = params or {}
        return _FakeResult(self._rows)


@pytest.mark.asyncio
async def test_list_operations_returns_records_and_no_next_cursor() -> None:
    session = _FakeSession([_row(), _row(correlation_id="corr-2")])
    page = await projection.list_operations(session, limit=50)  # type: ignore[arg-type]
    assert len(page.items) == 2
    assert page.next_cursor is None
    assert "FROM v_config_exchange_operations" in (session.last_sql or "")
    assert session.last_params is not None
    assert session.last_params["limit"] == 51  # limit + 1


@pytest.mark.asyncio
async def test_list_operations_emits_next_cursor_when_overflow() -> None:
    rows = [_row(correlation_id=f"c-{i}") for i in range(3)]
    session = _FakeSession(rows)
    page = await projection.list_operations(session, limit=2)  # type: ignore[arg-type]
    assert len(page.items) == 2
    assert page.next_cursor is not None
    decoded_ts, decoded_corr = projection.decode_cursor(page.next_cursor)
    assert decoded_ts == page.items[-1].started_at
    assert decoded_corr == page.items[-1].correlation_id


@pytest.mark.asyncio
async def test_list_operations_applies_cursor_clause() -> None:
    ts = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
    corr = "corr-99"
    cursor = projection.encode_cursor(ts, corr)
    session = _FakeSession([])
    await projection.list_operations(session, after_cursor=cursor)  # type: ignore[arg-type]
    sql = session.last_sql or ""
    assert "coalesce" in sql.lower()
    assert session.last_params is not None
    assert session.last_params["cursor_ts"] == ts
    assert session.last_params["cursor_correlation"] == corr


@pytest.mark.asyncio
async def test_list_operations_passes_filters_into_params() -> None:
    pid = uuid4()
    session = _FakeSession([])
    filters = projection.OperationFilters(operation="apply", profile_id=pid, status="failed")
    await projection.list_operations(session, filters=filters)  # type: ignore[arg-type]
    assert session.last_params is not None
    assert session.last_params["operation"] == "apply"
    assert session.last_params["profile_id"] == pid
    assert session.last_params["status"] == "failed"


@pytest.mark.asyncio
async def test_get_operation_returns_record() -> None:
    session = _FakeSession([_row(correlation_id="corr-x")])
    record = await projection.get_operation(session, "corr-x")  # type: ignore[arg-type]
    assert record is not None
    assert record.correlation_id == "corr-x"
    assert "order by coalesce" in (session.last_sql or "").lower()
    assert session.last_params == {"correlation_id": "corr-x"}


@pytest.mark.asyncio
async def test_get_operation_returns_none_when_missing() -> None:
    session = _FakeSession([])
    record = await projection.get_operation(session, "missing")  # type: ignore[arg-type]
    assert record is None


@pytest.mark.asyncio
async def test_list_operations_clamps_limit() -> None:
    session = _FakeSession([])
    await projection.list_operations(session, limit=10_000)  # type: ignore[arg-type]
    assert session.last_params is not None
    # 200 cap + 1 fetch-extra = 201
    assert session.last_params["limit"] == 201


def test_uuid_round_trip_in_filters() -> None:
    """Sanity check the OperationFilters dataclass accepts UUID directly."""
    pid = UUID("12345678-1234-5678-1234-567812345678")
    f = projection.OperationFilters(profile_id=pid)
    assert f.profile_id == pid
