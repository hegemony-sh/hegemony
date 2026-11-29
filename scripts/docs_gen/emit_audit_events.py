# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the audit-events reference from the audit coverage registry.

Reads the loaded registry via :func:`apps.api.audit_coverage.get_all_route_policies`
so the page reflects exactly what ``tests/api/audit/test_audit_coverage.py``
enforces: which mutating routes record an audit entry and with what, which
are exempt and why, and which gaps are still open.
"""

from __future__ import annotations

from scripts.docs_gen.common import code_span, finalize, page_header, table

OUTPUT = "docs/reference/audit-events.md"
SOURCES = [
    "apps/api/audit_coverage.yaml",
    "apps/api/audit_coverage.py",
    # Extensions shipped with the platform classify their own routes.
    "extensions/registry/src/hegemony_registry/permissions.py",
]


def render() -> str:
    """Render the audit-events reference page."""
    from apps.api.audit_coverage import get_all_route_policies

    policies = get_all_route_policies()
    audited = [p for p in policies if p.status == "audited"]
    exempt = [p for p in policies if p.status == "exempt"]
    gaps = [p for p in policies if p.status == "known_gaps"]

    body = (
        "# Audit Events\n"
        "\n"
        "Which API routes write an entry to the [audit log](../features/audit-log.md), "
        "and with what. Every route that can change state (POST, PUT, PATCH, DELETE) "
        f"is classified in {code_span('apps/api/audit_coverage.yaml')}; the test suite "
        "fails when a route is missing from it or an entry names a route that no longer "
        "exists, and the *known gaps* list may only shrink. Values come from the "
        "[vocabulary reference](vocabulary.md).\n"
        "\n"
        "## Audited routes\n"
        "\n"
        "*Snapshot* says which states the entry records: the object before the change, "
        "after it, both (an update, so the entry carries a field-level diff), or none "
        "(the entry's details describe the event instead). Mixed means the route emits "
        "entries with different snapshot shapes. Resource types and actions "
        "list all entries a route may emit, including secondary objects such as a "
        "webhook's started run or the objects changed by configuration import/apply. "
        "For a route emitting several kinds of entry, snapshots vary by event: "
        "operation summaries have none, creates have after-state, deletes have "
        "before-state, and updates can have both.\n"
        "\n"
    )
    body += table(
        ("Method", "Path", "Resource type", "Actions", "Snapshot"),
        [
            (
                code_span(p.method),
                code_span(p.path),
                ", ".join(
                    code_span(value) for value in (p.resource_type or "", *p.also_records) if value
                ),
                ", ".join(code_span(a) for a in p.actions),
                p.snapshot or "",
            )
            for p in audited
        ],
    )
    body += (
        "\n## Exempt routes\n"
        "\n"
        "Routes that change nothing durable, or whose effects another record "
        "already captures (run events, monitor samples). Each carries its reason.\n"
        "\n"
    )
    body += table(
        ("Method", "Path", "Reason"),
        [(code_span(p.method), code_span(p.path), p.reason or "") for p in exempt],
    )
    body += (
        "\n## Known gaps\n"
        "\n"
        "Routes that change state and do not record an entry yet. Each names the "
        "change that closes it; this list only shrinks.\n"
        "\n"
    )
    body += table(
        ("Method", "Path", "Closing change"),
        [(code_span(p.method), code_span(p.path), p.reason or "") for p in gaps],
    )
    return finalize(page_header(SOURCES) + "\n" + body)
