# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit log export formats: Hegemony's own JSON (``hegemony.v1``) and CSV.

``hegemony.v1`` is the canonical form of an audit entry outside the platform.
The export writes it one object per line (NDJSON), and the push stream will
send the same object. Fields are only ever added to it; a change that removes
or renames one is a new schema name.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from ..schemas import AuditLogEntry
from ..utils.csv_cells import csv_cell

#: The schema name each exported object carries in ``schema``.
HEGEMONY_V1 = "hegemony.v1"

NDJSON_MEDIA_TYPE = "application/x-ndjson"
CSV_MEDIA_TYPE = "text/csv; charset=utf-8"

#: CSV columns, in order. ``details`` holds the entry's details as one JSON object.
CSV_COLUMNS = (
    "seq",
    "id",
    "time",
    "org_id",
    "event_type",
    "action",
    "outcome",
    "actor_sub",
    "actor_username",
    "actor_auth_method",
    "client_ip",
    "user_agent",
    "resource_type",
    "resource_id",
    "resource_name",
    "details",
)


def _rfc3339(value: datetime) -> str:
    # SQLite hands back naive datetimes; they are UTC.
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def to_hegemony_v1(entry: AuditLogEntry) -> dict[str, Any]:
    """One audit entry as a ``hegemony.v1`` object.

    ``id`` is stable across exports, so a receiver drops duplicates by it;
    ``seq`` rises by one from entry to entry in the journal, so a receiver
    that reads the whole log can tell when one is missing.
    """
    return {
        "schema": HEGEMONY_V1,
        "id": str(entry.id),
        "seq": entry.seq,
        "time": _rfc3339(entry.ts),
        "org_id": str(entry.org_id) if entry.org_id else None,
        "event_type": entry.event_type,
        "action": entry.action,
        "outcome": entry.outcome,
        "actor": {
            "sub": entry.actor_sub,
            "username": entry.actor_username,
            "auth_method": entry.actor_auth_method,
        },
        "client": {"ip": entry.client_ip, "user_agent": entry.user_agent},
        "resource": {
            "type": entry.resource_type,
            "id": entry.resource_id,
            "name": entry.resource_name,
        },
        "details": entry.details_json or {},
    }


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def to_ndjson(entries: Iterable[AuditLogEntry]) -> str:
    """One ``hegemony.v1`` object per line, each line ending in ``\\n``."""
    return "".join(_json(to_hegemony_v1(entry)) + "\n" for entry in entries)


def to_csv(entries: Iterable[AuditLogEntry]) -> str:
    """A header row, then one row per entry, in ``CSV_COLUMNS`` order."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for entry in entries:
        event = to_hegemony_v1(entry)
        row = {
            "seq": event["seq"],
            "id": event["id"],
            "time": event["time"],
            "org_id": event["org_id"],
            "event_type": event["event_type"],
            "action": event["action"],
            "outcome": event["outcome"],
            "actor_sub": entry.actor_sub,
            "actor_username": entry.actor_username,
            "actor_auth_method": entry.actor_auth_method,
            "client_ip": entry.client_ip,
            "user_agent": entry.user_agent,
            "resource_type": entry.resource_type,
            "resource_id": entry.resource_id,
            "resource_name": entry.resource_name,
            "details": _json(event["details"]),
        }
        writer.writerow([csv_cell(row[column]) for column in CSV_COLUMNS])
    return buffer.getvalue()
