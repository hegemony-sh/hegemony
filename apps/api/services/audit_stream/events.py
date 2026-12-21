# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit entries as the events a sink sends, in the format its configuration picks.

The platform serialises; a sink only carries the bytes. Every format starts
from ``hegemony.v1``, the export's own object (``apps/api/services/audit_export``),
so the stream and the export never disagree about an entry.

Formats this version can write: ``hegemony.v1``, ``cloudevents.v1`` (the
``hegemony.v1`` object in a CloudEvents 1.0 structured-mode envelope) and
``cef`` (an ArcSight Common Event Format line for syslog receivers). OCSF and
ECS are names the SDK knows but the platform does not write yet.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from hegemony_audit_sink_sdk import AuditEvent, EventFormat, Severity

from packages.core.enums import AuditOutcome
from packages.core.version import HEGEMONY_VERSION

from ...models import AuditLog
from ...schemas import AuditLogEntry
from ..audit_export import to_hegemony_v1

#: The formats this platform version writes; a sink may only pick one of these.
SUPPORTED_FORMATS: frozenset[str] = frozenset(
    {EventFormat.HEGEMONY_JSON, EventFormat.CLOUDEVENTS_JSON, EventFormat.CEF}
)

CONTENT_TYPES: dict[str, str] = {
    EventFormat.HEGEMONY_JSON: "application/json",
    EventFormat.CLOUDEVENTS_JSON: "application/cloudevents+json",
    EventFormat.CEF: "text/plain; charset=utf-8",
}

_SEVERITY: dict[str, Severity] = {
    AuditOutcome.SUCCESS.value: Severity.INFORMATIONAL,
    AuditOutcome.ATTEMPT.value: Severity.NOTICE,
    AuditOutcome.DENIED.value: Severity.WARNING,
    AuditOutcome.FAILURE.value: Severity.ERROR,
}

# CEF severity runs 0 (low) to 10 (very high).
_CEF_SEVERITY: dict[Severity, int] = {
    Severity.INFORMATIONAL: 3,
    Severity.NOTICE: 4,
    Severity.WARNING: 6,
    Severity.ERROR: 8,
}


def severity_of(outcome: str) -> Severity:
    """RFC 5424 severity for an entry's outcome; unknown outcomes count as notices."""
    return _SEVERITY.get(outcome, Severity.NOTICE)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode()


def _aware(value: datetime) -> datetime:
    # SQLite hands back naive datetimes; they are UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _cef_header(value: object) -> str:
    return (
        str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    )


def _cef_value(value: object) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _cef(obj: dict[str, Any], severity: Severity, when: datetime) -> bytes:
    resource = obj["resource"]
    actor = obj["actor"]
    client = obj["client"]
    name = " ".join(part for part in (obj["action"], resource["type"]) if part) or obj["event_type"]
    extension: list[tuple[str, object]] = [
        ("rt", int(when.timestamp() * 1000)),
        ("externalId", obj["id"]),
        ("cn1Label", "seq"),
        ("cn1", obj["seq"]),
        ("act", obj["action"]),
        ("outcome", obj["outcome"]),
        ("suser", actor["username"] or actor["sub"]),
        ("suid", actor["sub"]),
        ("src", client["ip"]),
        ("requestClientApplication", client["user_agent"]),
    ]
    # A custom field's label goes only with a value: a label alone tells a receiver nothing.
    for key, label, value in (
        ("cs1", "org_id", obj["org_id"]),
        ("cs2", "resource_type", resource["type"]),
        ("cs3", "resource_id", resource["id"]),
    ):
        if value is not None:
            extension += [(f"{key}Label", label), (key, value)]
    extension.append(("msg", resource["name"]))
    header = "|".join(
        _cef_header(part)
        for part in (
            "CEF:0",
            "Hegemony",
            "Hegemony",
            HEGEMONY_VERSION,
            obj["event_type"],
            name,
            _CEF_SEVERITY.get(severity, 4),
        )
    )
    ext = " ".join(f"{key}={_cef_value(value)}" for key, value in extension if value is not None)
    return f"{header}|{ext}".encode()


def build_event(entry: AuditLog, event_format: str, *, instance_id: str) -> AuditEvent:
    """One numbered audit entry as an event in ``event_format``."""
    if event_format not in SUPPORTED_FORMATS:
        raise ValueError(f"Event format '{event_format}' is not supported by this version")
    if entry.seq is None:
        raise ValueError("Only numbered audit entries are streamed")
    obj = to_hegemony_v1(AuditLogEntry.model_validate(entry))
    when = _aware(entry.ts)
    severity = severity_of(entry.outcome)
    if event_format == EventFormat.HEGEMONY_JSON:
        body = _json_bytes(obj)
    elif event_format == EventFormat.CLOUDEVENTS_JSON:
        body = _json_bytes(
            {
                "specversion": "1.0",
                "id": obj["id"],
                "source": f"urn:hegemony:{instance_id}",
                "type": f"sh.hegemony.audit.{entry.event_type}",
                "time": obj["time"],
                "subject": "/".join(
                    part for part in (entry.resource_type, entry.resource_id) if part
                )
                or None,
                "datacontenttype": "application/json",
                "dataschema": "urn:hegemony:schema:hegemony.v1",
                "hegemonyseq": entry.seq,
                "data": obj,
            }
        )
    else:
        body = _cef(obj, severity, when)
    return AuditEvent(
        id=obj["id"],
        seq=entry.seq,
        time=when,
        event_type=entry.event_type,
        severity=severity,
        body=body,
    )
