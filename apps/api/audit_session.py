# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Session-level guards that keep the audit journal reliable.

Audit rows are written in the caller's transaction, so they commit exactly
when the change they describe commits. These class-level ``Session`` events
(the same mechanism as :func:`apps.api.tenancy_orm.install_tenancy_guards`)
cover what that alone does not:

- A transaction that rolls back, or a session that closes with entries still
  pending, writes each entry's full payload to the ``hegemony.audit`` logger
  as ``audit_entry_rolled_back`` / ``audit_entry_orphaned``, so an attempt is
  never silently lost even though it never reached the table. A savepoint
  that rolls back loses only the entries added since it began; one that is
  released leaves its entries pending until the transaction around it ends.
- Committed entries are mirrored to the same logger when
  ``HEGEMONY_AUDIT_LOG_MIRROR`` is on (a second copy for log shipping). Only
  this copy is cut to :data:`MIRROR_LINE_BUDGET`: the table has the full
  entry, while a lost entry's log line is the only record of it.
- The ORM refuses to update or delete an ``audit_logs`` row at flush time:
  the journal is append-only from application code; retention deletes go
  through :func:`apps.api.audit.cleanup_old_audit_logs`.

This module imports no models, so ``apps.api.db`` can install the guards at
import time without a cycle; audit rows are recognised by their table name.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from packages.core.audit import details_size, shrink_details
from packages.core.logging_setup import ContextInjectingJsonFormatter
from packages.core.settings import get_settings

logger = logging.getLogger("hegemony.audit")

#: Key in ``Session.info`` holding the audit rows added but not yet committed.
AUDIT_PENDING_KEY = "audit_pending"
#: Key in ``Session.info`` holding, for each open savepoint, how many rows were
#: pending when it began.
AUDIT_SAVEPOINT_MARKS_KEY = "audit_savepoint_marks"
AUDIT_TABLE_NAME = "audit_logs"

#: Most bytes a mirrored entry's log line may take. Docker splits a line over
#: 16 KiB, and the log shipper cannot join the parts again.
MIRROR_LINE_BUDGET = 14 * 1024
#: Characters of the user agent kept in a mirrored line over the budget. It is
#: the one column besides the details with no length limit of its own.
MIRROR_USER_AGENT_MAX = 256
MIRROR_MESSAGE = "audit_entry_committed"

_mirror_formatter = ContextInjectingJsonFormatter()

_guards_installed = False


class AuditImmutableError(RuntimeError):
    """Raised when application code tries to modify or delete an audit row."""


def is_audit_row(obj: Any) -> bool:
    """True for ORM instances mapped to the audit_logs table."""
    return getattr(type(obj), "__tablename__", None) == AUDIT_TABLE_NAME


def track_pending(session_info: dict[str, Any], entry: Any) -> None:
    """Remember an audit row until its transaction commits or rolls back."""
    session_info.setdefault(AUDIT_PENDING_KEY, []).append(entry)


def entry_payload(entry: Any) -> dict[str, Any]:
    """Serialise an audit row for the structured log sink."""
    return {
        "id": str(entry.id) if entry.id is not None else None,
        "ts": entry.ts.isoformat() if getattr(entry, "ts", None) is not None else None,
        "org_id": str(entry.org_id) if entry.org_id is not None else None,
        "event_type": entry.event_type,
        "actor_sub": entry.actor_sub,
        "actor_username": entry.actor_username,
        "actor_auth_method": entry.actor_auth_method,
        "resource_type": entry.resource_type,
        "resource_id": entry.resource_id,
        "resource_name": entry.resource_name,
        "action": entry.action,
        "outcome": entry.outcome,
        "details_json": entry.details_json,
        "client_ip": entry.client_ip,
        "user_agent": entry.user_agent,
    }


def _mirror_line_size(payload: dict[str, Any]) -> int:
    """Bytes of the log line that mirrors ``payload``, as the API's handlers write it."""
    record = logger.makeRecord(
        logger.name, logging.INFO, "", 0, MIRROR_MESSAGE, (), None, extra={"audit": payload}
    )
    return len(_mirror_formatter.format(record).encode("utf-8", "backslashreplace"))


def _fits_mirror_line(payload: dict[str, Any]) -> bool:
    try:
        return _mirror_line_size(payload) <= MIRROR_LINE_BUDGET
    except Exception:  # noqa: BLE001 - e.g. nested too deeply to format: shorten it
        return False


def mirror_payload(entry: Any) -> dict[str, Any]:
    """:func:`entry_payload`, shortened if its log line would exceed the budget.

    The user agent is cut first, then the details give way to digests
    (:func:`packages.core.audit.shrink_details`), and if that is not enough
    they are dropped. Shortened details are marked beside them with
    ``details_truncated`` and ``details_original_bytes``. The other columns
    are bounded by their width and always kept.
    """
    payload = entry_payload(entry)
    if _fits_mirror_line(payload):
        return payload

    if payload["user_agent"] and len(payload["user_agent"]) > MIRROR_USER_AGENT_MAX:
        payload["user_agent"] = payload["user_agent"][:MIRROR_USER_AGENT_MAX] + "…"
        if _fits_mirror_line(payload):
            return payload

    details = payload["details_json"]
    payload["details_json"] = {}
    payload["details_truncated"] = True
    try:
        original = json.dumps(details, default=str, ensure_ascii=False)
        payload["details_original_bytes"] = len(original.encode("utf-8", "backslashreplace"))
        room = MIRROR_LINE_BUDGET - _mirror_line_size(payload) + details_size({})
        shortened = {**payload, "details_json": shrink_details(details, room)}
    except Exception:  # noqa: BLE001 - details that cannot be shortened are dropped
        return payload
    return shortened if _fits_mirror_line(shortened) else payload


def _mirror(entry: Any) -> None:
    """Log one committed entry. Never raises: its transaction has committed."""
    try:
        logger.info(MIRROR_MESSAGE, extra={"audit": mirror_payload(entry)})
    except Exception:  # noqa: BLE001 - the table has the entry; only the copy is lost
        logger.warning(
            "audit_entry_mirror_failed",
            extra={"audit_id": str(entry.__dict__.get("id"))},
            exc_info=True,
        )


def _drain_pending(session: Session, reason: str, since: int = 0) -> None:
    """Log every entry still pending from position ``since`` and forget them.

    Anything still on the list was not committed: ``after_commit`` of the root
    transaction clears it, and nothing else adds to it. Asking the entry
    whether it is ``persistent`` would be worse than useless here — a row
    autoflushed before a SELECT (the common case, not an edge one) is
    persistent right up until the rollback reverts it, and the events do not
    agree on when that happens. Draining on the flag rather than on object
    state is what makes the guarantee hold.
    """
    pending = session.info.get(AUDIT_PENDING_KEY)
    if not pending or len(pending) <= since:
        return
    for entry in pending[since:]:
        logger.warning(reason, extra={"audit": entry_payload(entry)})
    del pending[since:]


def _savepoint_start(session: Session, transaction: Any) -> int:
    """Where the pending entries of ``transaction``'s savepoint start; 0 outside one.

    A flush's internal subtransaction belongs to the savepoint or root
    transaction above it.
    """
    while transaction is not None and not transaction.nested:
        transaction = transaction.parent
    if transaction is None:
        return 0
    return session.info.get(AUDIT_SAVEPOINT_MARKS_KEY, {}).get(transaction, 0)


def install_audit_session_guards() -> None:
    """Register the audit session guards (idempotent, class-level).

    Called once from ``apps.api.db`` at import time so every Session in the
    process — request sessions, background jobs, independent writers — is
    covered.
    """
    global _guards_installed
    if _guards_installed:
        return
    _guards_installed = True

    @event.listens_for(Session, "after_transaction_create")
    def _audit_savepoint_begins(session: Session, transaction: Any) -> None:
        if transaction.nested:
            pending = session.info.get(AUDIT_PENDING_KEY) or []
            session.info.setdefault(AUDIT_SAVEPOINT_MARKS_KEY, {})[transaction] = len(pending)

    @event.listens_for(Session, "after_commit")
    def _audit_after_commit(session: Session) -> None:
        savepoint = session.get_nested_transaction()
        if savepoint is not None:
            # A released savepoint commits nothing yet: its entries wait for the
            # transaction around it.
            session.info.get(AUDIT_SAVEPOINT_MARKS_KEY, {}).pop(savepoint, None)
            return
        pending = session.info.get(AUDIT_PENDING_KEY)
        if not pending:
            return
        if get_settings().audit_log_mirror:
            for entry in pending:
                _mirror(entry)
        pending.clear()

    @event.listens_for(Session, "after_rollback")
    def _audit_after_rollback(session: Session) -> None:
        # The innermost savepoint is the one rolled back, if any.
        since = _savepoint_start(session, session.get_nested_transaction())
        _drain_pending(session, "audit_entry_rolled_back", since)

    @event.listens_for(Session, "after_soft_rollback")
    def _audit_after_soft_rollback(session: Session, previous_transaction: Any) -> None:
        # Fires for every rollback, including one with no DBAPI transaction of
        # its own, and before the root transaction ends — so the entry is
        # reported as rolled back rather than as an orphan.
        since = _savepoint_start(session, previous_transaction)
        _drain_pending(session, "audit_entry_rolled_back", since)
        if previous_transaction.nested:
            session.info.get(AUDIT_SAVEPOINT_MARKS_KEY, {}).pop(previous_transaction, None)

    @event.listens_for(Session, "after_transaction_end")
    def _audit_after_transaction_end(session: Session, transaction: Any) -> None:
        # A session closed without commit or rollback ends its root
        # transaction here; anything still pending was never written.
        if transaction.parent is None:
            _drain_pending(session, "audit_entry_orphaned")
            session.info.pop(AUDIT_SAVEPOINT_MARKS_KEY, None)

    @event.listens_for(Session, "before_flush")
    def _audit_rows_are_append_only(session: Session, flush_context: Any, instances: Any) -> None:
        for obj in session.deleted:
            if is_audit_row(obj):
                raise AuditImmutableError(
                    f"audit_logs is append-only: refusing to delete entry {obj.id}"
                )
        for obj in session.dirty:
            if is_audit_row(obj) and session.is_modified(obj, include_collections=False):
                raise AuditImmutableError(
                    f"audit_logs is append-only: refusing to modify entry {obj.id}"
                )
