# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the audit log sequencer and the export that reads by it."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.org_scope import classify_route
from apps.api.auth.permissions import lookup_permission
from apps.api.models import AuditLog, AuditLogSequence
from apps.api.services import audit_export
from apps.api.services.audit_sequence import sequence_audit_entries
from tests.tenancy_helpers import DEFAULT_ORG_ID, org_ctx

URL = "/audit-logs/export"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _entry(
    minute: int,
    *,
    action: str = "create",
    org_id: UUID | None = DEFAULT_ORG_ID,
    resource_name: str | None = "edge-1",
) -> AuditLog:
    return AuditLog(
        id=uuid4(),
        org_id=org_id,
        ts=T0 + timedelta(minutes=minute),
        event_type="entity.created",
        actor_sub="sub-alice",
        actor_username="alice",
        actor_auth_method="jwt",
        resource_type="device",
        resource_id=str(uuid4()),
        resource_name=resource_name,
        action=action,
        outcome="success",
        details_json={"after": {"name": resource_name}},
        client_ip="192.0.2.7",
    )


async def _seqs(db: AsyncSession) -> list[tuple[int, int | None]]:
    rows = await db.execute(select(AuditLog.ts, AuditLog.seq).order_by(AuditLog.ts))
    return [(int((ts.replace(tzinfo=UTC) - T0).total_seconds() // 60), seq) for ts, seq in rows]


def _lines(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines()]


def test_the_route_is_org_scoped_and_needs_the_auditor_role() -> None:
    assert classify_route(URL) == "org"
    rule = lookup_permission("GET", URL)
    assert rule is not None
    assert rule.action == "audit_log:export"
    assert "auditor" in rule.required_roles


@pytest.mark.asyncio
async def test_the_sequencer_numbers_committed_entries_oldest_first(
    db_session: AsyncSession,
) -> None:
    db_session.add_all([_entry(2), _entry(0), _entry(1)])
    await db_session.commit()

    assert await sequence_audit_entries(db_session) == 3
    await db_session.commit()
    assert await _seqs(db_session) == [(0, 1), (1, 2), (2, 3)]

    # Nothing new: a second pass numbers nothing and changes nothing.
    assert await sequence_audit_entries(db_session) == 0
    assert await _seqs(db_session) == [(0, 1), (1, 2), (2, 3)]


@pytest.mark.asyncio
async def test_an_entry_that_commits_late_gets_the_next_number(db_session: AsyncSession) -> None:
    """Its ts is older than numbered entries; it still comes after them, with no gap."""
    db_session.add_all([_entry(5), _entry(6)])
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()

    db_session.add(_entry(1))
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()

    assert await _seqs(db_session) == [(1, 3), (5, 1), (6, 2)]


@pytest.mark.asyncio
async def test_a_pass_numbers_at_most_one_batch(db_session: AsyncSession) -> None:
    db_session.add_all([_entry(minute) for minute in range(5)])
    await db_session.commit()

    assert await sequence_audit_entries(db_session, batch_size=2) == 2
    assert await sequence_audit_entries(db_session, batch_size=2) == 2
    assert await sequence_audit_entries(db_session, batch_size=2) == 1
    assert [seq for _, seq in await _seqs(db_session)] == [1, 2, 3, 4, 5]

    with pytest.raises(ValueError, match="at least 1"):
        await sequence_audit_entries(db_session, batch_size=0)


@pytest.mark.asyncio
async def test_numbers_are_never_given_twice_after_retention_deletes_the_highest(
    db_session: AsyncSession,
) -> None:
    """Retention can delete the highest-numbered entries; the next keeps counting up."""
    db_session.add_all([_entry(0), _entry(1)])
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()

    # What retention does (SQLite has no append-only trigger).
    await db_session.execute(delete(AuditLog))
    await db_session.commit()
    db_session.add(_entry(2))
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()

    assert await _seqs(db_session) == [(2, 3)]
    highest = await db_session.execute(select(AuditLogSequence.last_seq))
    assert highest.scalar_one() == 3


@pytest.mark.asyncio
async def test_the_export_writes_hegemony_v1_lines_in_journal_order(
    api_client, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(1), _entry(0)])
    await db_session.commit()

    response = await api_client.get(URL)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(audit_export.NDJSON_MEDIA_TYPE)
    assert response.headers["x-hegemony-next-after-seq"] == "2"
    assert response.headers["x-hegemony-export-complete"] == "true"
    assert response.headers["x-hegemony-oldest-seq"] == "1"
    assert response.headers["cache-control"] == "no-store"
    first, second = _lines(response)
    assert [first["seq"], second["seq"]] == [1, 2]
    assert first["schema"] == "hegemony.v1"
    assert first["time"] == "2026-12-01T12:00:00Z"
    assert first["org_id"] == str(DEFAULT_ORG_ID)
    assert first["actor"] == {"sub": "sub-alice", "username": "alice", "auth_method": "jwt"}
    assert first["client"] == {"ip": "192.0.2.7", "user_agent": None}
    assert first["resource"]["name"] == "edge-1"
    assert first["details"] == {"after": {"name": "edge-1"}}


@pytest.mark.asyncio
async def test_a_client_pages_through_and_resumes_after_late_entries(
    api_client, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(minute) for minute in range(5)])
    await db_session.commit()

    page = await api_client.get(URL, params={"limit": 2})
    assert [line["seq"] for line in _lines(page)] == [1, 2]
    assert page.headers["x-hegemony-export-complete"] == "false"
    cursor = page.headers["x-hegemony-next-after-seq"]
    assert cursor == "2"

    page = await api_client.get(URL, params={"limit": 2, "after_seq": cursor})
    page = await api_client.get(
        URL, params={"limit": 2, "after_seq": page.headers["x-hegemony-next-after-seq"]}
    )
    assert [line["seq"] for line in _lines(page)] == [5]
    assert page.headers["x-hegemony-export-complete"] == "true"
    cursor = page.headers["x-hegemony-next-after-seq"]

    # An entry whose ts is older than everything read commits now: the next
    # call returns it, where a cursor on ts would have skipped it.
    db_session.add(_entry(-30))
    await db_session.commit()
    page = await api_client.get(URL, params={"after_seq": cursor})
    [late] = _lines(page)
    assert late["seq"] == 6
    assert late["time"] == "2026-12-01T11:30:00Z"

    # Caught up: nothing, and the cursor stays.
    page = await api_client.get(URL, params={"after_seq": "6"})
    assert page.text == ""
    assert page.headers["x-hegemony-next-after-seq"] == "6"
    assert page.headers["x-hegemony-export-complete"] == "true"


@pytest.mark.asyncio
async def test_the_export_is_not_complete_while_entries_wait_for_a_number(
    api_client, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call numbers one batch; a short page is not the end while more wait."""
    from apps.api.routers import audit_log as audit_log_router

    monkeypatch.setattr(audit_log_router, "SEQUENCE_BATCH_SIZE", 2)
    db_session.add_all([_entry(0, action="create"), _entry(1, action="create")])
    db_session.add(_entry(2, action="update"))
    await db_session.commit()

    page = await api_client.get(URL, params={"actions": "update"})
    assert page.text == ""
    assert page.headers["x-hegemony-next-after-seq"] == "2"
    assert page.headers["x-hegemony-export-complete"] == "false"

    page = await api_client.get(URL, params={"actions": "update", "after_seq": "2"})
    assert [line["seq"] for line in _lines(page)] == [3]
    assert page.headers["x-hegemony-export-complete"] == "true"


@pytest.mark.asyncio
async def test_a_filtered_export_moves_its_cursor_past_what_did_not_match(
    api_client, db_session: AsyncSession
) -> None:
    db_session.add_all(
        [
            _entry(0, action="create"),
            _entry(1, action="update"),
            _entry(2, action="update"),
            _entry(3, action="create"),
        ]
    )
    await db_session.commit()

    page = await api_client.get(URL, params={"actions": "update"})

    assert [line["seq"] for line in _lines(page)] == [2, 3]
    assert page.headers["x-hegemony-next-after-seq"] == "4"


@pytest.mark.asyncio
async def test_an_org_member_exports_only_the_active_organization(
    db_session: AsyncSession, second_org
) -> None:
    from apps.api.routers.audit_log import export_audit_logs

    db_session.add_all([_entry(0), _entry(1, org_id=second_org.id), _entry(2, org_id=None)])
    await db_session.commit()

    response = await export_audit_logs(
        org=org_ctx(second_org),
        db=db_session,
        after_seq=0,
        limit=500,
        format="ndjson",
        start_date=None,
        end_date=None,
        actions=None,
        outcomes=None,
        resource_types=None,
        event_types=None,
        org_ids=None,
    )

    [line] = [json.loads(text) for text in bytes(response.body).decode().splitlines()]
    assert line["org_id"] == str(second_org.id)
    assert line["seq"] == 2
    # The cursor still moves to the end, past the entries this member may not read.
    assert response.headers["x-hegemony-next-after-seq"] == "3"


@pytest.mark.asyncio
async def test_the_csv_export_writes_one_row_per_entry_and_disarms_formulas(
    api_client, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0, resource_name='=HYPERLINK("http://x")'))
    await db_session.commit()

    response = await api_client.get(URL, params={"format": "csv"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "hegemony-audit-log-1-1.csv" in response.headers["content-disposition"]
    reader = csv.DictReader(io.StringIO(response.text))
    assert tuple(reader.fieldnames or ()) == audit_export.CSV_COLUMNS
    [row] = list(reader)
    assert row["seq"] == "1"
    assert row["resource_name"] == '\'=HYPERLINK("http://x")'
    assert json.loads(row["details"]) == {"after": {"name": '=HYPERLINK("http://x")'}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 1001}, {"after_seq": -1}, {"format": "xml"}],
)
async def test_the_export_refuses_parameters_out_of_range(api_client, params) -> None:
    response = await api_client.get(URL, params=params)

    assert response.status_code == 422
