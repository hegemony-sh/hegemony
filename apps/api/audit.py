# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit logging utilities for Hegemony API.

:func:`emit_audit_log` records who did what to which object, with redacted
before/after snapshots and a field-level diff, in the caller's transaction.
Actor and client facts default from the request-scoped
:mod:`apps.api.audit_context`, so call sites pass only what they know
better; the data rules (vocabulary, redaction, diff, digests) live in
:mod:`packages.core.audit`. See ``docs/development/audit-logging.md``.
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.audit import (
    AUDIT_RESOURCE_NAME_ATTRS,
    compute_changes,
    derive_resource_name,
    digest_value,
    is_valid_event_type,
    redact_changes,
    redact_for_audit,
)
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType
from packages.core.extensions import extension_audit_vocabulary
from packages.core.settings import get_settings

from .audit_context import AuditContext, current_audit_context
from .audit_session import track_pending
from .models import AuditLog
from .tenancy import UNSCOPED, Unscoped, current_org_id, platform_request_org_id

logger = logging.getLogger(__name__)
# Structured sink for entries that could not reach the table.
audit_logger = logging.getLogger("hegemony.audit")

_OUTCOME_VALUES = frozenset(member.value for member in AuditOutcome)
_ACTION_VALUES = frozenset(member.value for member in AuditAction)
_RESOURCE_TYPE_VALUES = frozenset(member.value for member in AuditResourceType)

_RESOURCE_NAME_MAX = 255
#: Width of ``AuditLog.resource_id``. Usually a UUID, but a denial on a route
#: the router did not match records the request path instead, and that is
#: whatever the caller sent.
_RESOURCE_ID_MAX = 255


def _enum_value(value: Any) -> Any:
    """Return the ``.value`` of an Enum member, or the value itself."""
    return value.value if isinstance(value, Enum) else value


def _validate_vocabulary(
    event_type: str, action: str, outcome: str, resource_type: str | None
) -> None:
    """Enforce the audit vocabulary (:mod:`packages.core.enums`).

    Resource types and event namespaces the installed extensions declare
    (``Extension.audit_resource_types``, ``audit_namespaces``) count too.

    ``outcome`` is a closed set backed by the ``ck_audit_logs_outcome`` CHECK
    constraint, so an unknown value always raises: storing it would fail at
    flush inside the caller's business transaction, which is strictly worse
    than failing here. ``action``, ``resource_type`` and ``event_type`` raise
    only under ``HEGEMONY_AUDIT_STRICT_VOCABULARY`` (on in the test suite);
    in production the drift is logged so a stray literal never blocks the
    change it describes.
    """
    if outcome not in _OUTCOME_VALUES:
        raise ValueError(f"Unknown audit outcome {outcome!r}; use packages.core.enums.AuditOutcome")
    problems: list[str] = []
    extension_types, extension_namespaces = extension_audit_vocabulary()
    if action not in _ACTION_VALUES:
        problems.append(f"action {action!r} is not an AuditAction")
    if (
        resource_type is not None
        and resource_type not in _RESOURCE_TYPE_VALUES
        and resource_type not in extension_types
    ):
        problems.append(
            f"resource_type {resource_type!r} is not an AuditResourceType or an installed extension's"
        )
    if not is_valid_event_type(event_type, extension_namespaces):
        problems.append(
            f"event_type {event_type!r} does not match <namespace>.<event> or "
            f"<namespace>.<group>.<event> with a known namespace"
        )
    if not problems:
        return
    message = "; ".join(problems)
    if get_settings().audit_strict_vocabulary:
        raise ValueError(f"Audit vocabulary violation: {message}")
    logger.warning("Audit vocabulary drift (entry stored as given): %s", message)


def _entity_display_name(entity: Any) -> str | None:
    for attr in AUDIT_RESOURCE_NAME_ATTRS:
        value = getattr(entity, attr, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


#: Keys :func:`_bound_details` gives up last, in the order it gives them up.
#: The snapshots go first because the ``changes`` map already says what moved
#: between them; the diff itself goes only when nothing else is left.
_DETAILS_SHED_ORDER = ("before", "after")

#: Never digested: without these an entry stops being readable at all.
_DETAILS_KEPT = frozenset({"request", "truncated", "reason", "status_code", "operation"})


def _details_size(value: Any) -> int:
    return len(json.dumps(value, default=str).encode("utf-8"))


def _bound_details(details: dict[str, Any]) -> dict[str, Any]:
    """Keep one entry's details under ``audit_details_max_bytes``.

    Over the limit, values give way to their digests until the entry fits,
    and it is marked ``truncated``. The snapshots go first, because the
    field-level ``changes`` already say what moved between them; then the
    event-specific keys, largest first; then the values inside ``changes``,
    keeping the field names, because which fields changed is the last thing
    worth having; and only then ``changes`` itself. A caller that hands over
    one enormous ``extra_details`` value is bounded like any other.
    """
    limit = get_settings().audit_details_max_bytes
    if _details_size(details) <= limit:
        return details

    bounded = dict(details)
    bounded["truncated"] = True
    for key in _DETAILS_SHED_ORDER:
        if key in bounded:
            bounded[key] = {"truncated": True, **digest_value(bounded[key])}
    if _details_size(bounded) <= limit:
        return bounded

    heaviest = sorted(
        (
            (key, value)
            for key, value in bounded.items()
            if key not in _DETAILS_KEPT and key not in _DETAILS_SHED_ORDER and key != "changes"
        ),
        key=lambda item: _details_size(item[1]),
        reverse=True,
    )
    for key, value in heaviest:
        bounded[key] = {"truncated": True, **digest_value(value)}
        if _details_size(bounded) <= limit:
            return bounded

    changes = bounded.get("changes")
    if isinstance(changes, dict) and changes:
        # Which fields changed is the last thing worth keeping, so the values
        # go before the field names do.
        bounded["changes"] = {
            field: {"truncated": True, **digest_value(change)} for field, change in changes.items()
        }
        if _details_size(bounded) <= limit:
            return bounded
        bounded["changes"] = {"truncated": True, **digest_value(changes)}
    return bounded


def _audit_context_org() -> UUID | Unscoped:
    """The execution context's organization as audit entries see it.

    ``current_org_id``, except that the organization a platform-scoped
    request named counts as unscoped: platform routes act platform-wide, so
    an entry takes an organization from the context only where an
    org-scoped route or the handler's own code bound it.
    """
    org = current_org_id.get()
    if isinstance(org, Unscoped) or org == platform_request_org_id.get():
        return UNSCOPED
    return org


async def emit_audit_log(
    db: AsyncSession,
    event_type: str,
    action: str | AuditAction,
    outcome: str | AuditOutcome,
    resource_type: str | AuditResourceType | None = None,
    resource_id: str | None = None,
    actor_sub: str | None = None,
    actor_username: str | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
    extra_details: dict[str, Any] | None = None,
    org_id: UUID | None | Unscoped = UNSCOPED,
    *,
    entity: Any | None = None,
    resource_name: str | None = None,
    actor: Any | None = None,
    changes: dict[str, dict[str, Any]] | None = None,
    redact: bool = True,
    context: AuditContext | None = None,
) -> AuditLog:
    """Emit an audit log entry for a state change.

    The entry joins the caller's transaction, so it is committed exactly when
    the change it describes is committed. Vocabulary values may be passed as
    the :mod:`packages.core.enums` members or as their string values; see
    :func:`_validate_vocabulary` for what is enforced.

    Everything about *who* defaults from the request-scoped audit context
    (:mod:`apps.api.audit_context`): actor, authentication method, client
    address, user agent, and the originating request. Explicit arguments
    always win.

    Args:
        db: Database session
        event_type: ``<namespace>.<event>``, e.g. ``"entity.created"``,
            ``"run.started"`` (:data:`packages.core.audit.AUDIT_EVENT_NAMESPACES`)
        action: :class:`~packages.core.enums.AuditAction` (or its value)
        outcome: :class:`~packages.core.enums.AuditOutcome` (or its value)
        resource_type: :class:`~packages.core.enums.AuditResourceType` (or its value)
        resource_id: ID of the resource (derived from ``entity`` when omitted)
        actor_sub: User subject ID (principal.sub); defaults from the context
        actor_username: Human-readable username; defaults from the context
        before_state: Entity state before the change (for updates/deletes)
        after_state: Entity state after the change (for creates/updates)
        client_ip: Client IP address; defaults from the context
        user_agent: Client user agent string; defaults from the context
        extra_details: Additional context to include in details_json
        org_id: Organization the event belongs to. Left as ``UNSCOPED`` (the
            default), it is derived from the request-scoped ``current_org_id``
            ContextVar, then from ``entity.org_id`` when that is unscoped
            (scheduler and worker paths), and is NULL otherwise. On a
            platform-scoped request the organization the request named
            (``platform_request_org_id``) counts as unscoped: a platform
            route acts platform-wide, so its entries carry an organization
            only when it is passed here, carried by ``entity``, or bound
            by the handler to a different organization. Pass an explicit
            UUID or ``None`` to override (e.g. org-lifecycle events on a
            platform request that still concern a specific org, or forcing
            a platform-level NULL).
        entity: The ORM row the entry is about; supplies ``resource_id``,
            ``resource_name`` and the fallback ``org_id``.
        resource_name: Display name of the object at the time of the event;
            derived from ``entity`` or the snapshots when omitted.
        actor: A principal to take ``actor_sub``/``actor_username`` from.
        changes: Field-level diff ``{field: {"from": a, "to": b}}``; computed
            from ``before_state``/``after_state`` when both are given.
        redact: Apply the audit redaction rules to the snapshots and details.
        context: Audit context to use instead of the request-scoped one.

    Returns:
        The pending :class:`AuditLog` row (not yet flushed).
    """
    event_type = _enum_value(event_type)
    action = _enum_value(action)
    outcome = _enum_value(outcome)
    resource_type = _enum_value(resource_type)
    _validate_vocabulary(event_type, action, outcome, resource_type)

    ctx = context if context is not None else current_audit_context.get()
    if actor is not None:
        principal_sub, principal_username = get_actor_info(actor)
        actor_sub = actor_sub or principal_sub
        actor_username = actor_username or principal_username
    if ctx is not None:
        actor_sub = actor_sub or ctx.actor_sub
        actor_username = actor_username or ctx.actor_username
        client_ip = client_ip or ctx.client_ip
        user_agent = user_agent or ctx.user_agent
    actor_auth_method = ctx.auth_method.value if ctx is not None and ctx.auth_method else None

    context_org = _audit_context_org()
    if entity is not None:
        entity_id = getattr(entity, "id", None)
        if resource_id is None and entity_id is not None:
            resource_id = str(entity_id)
        if resource_name is None:
            resource_name = _entity_display_name(entity)
        if isinstance(org_id, Unscoped) and isinstance(context_org, Unscoped):
            entity_org = getattr(entity, "org_id", None)
            if entity_org is not None:
                org_id = entity_org

    # The diff is computed from the states as given and redacted afterwards.
    # Redacting first would compare two identical markers, so a rotated
    # credential would show as no change at all.
    computed_changes = (
        compute_changes(before_state, after_state)
        if changes is None and before_state is not None and after_state is not None
        else None
    )

    if redact:
        before_state = redact_for_audit(before_state) if before_state is not None else None
        after_state = redact_for_audit(after_state) if after_state is not None else None
        extra_details = redact_for_audit(extra_details) if extra_details else None
        if computed_changes is not None:
            computed_changes = redact_changes(computed_changes)
        if changes is not None:
            changes = redact_changes(changes)

    details: dict[str, Any] = dict(extra_details) if extra_details else {}
    if before_state is not None:
        details["before"] = before_state
    if after_state is not None:
        details["after"] = after_state
    if changes is not None:
        details["changes"] = changes
    elif computed_changes is not None:
        details["changes"] = computed_changes
    if resource_name is None:
        resource_name = derive_resource_name(details)
    if ctx is not None and ctx.request_method:
        details["request"] = {"method": ctx.request_method, "path": ctx.request_path}
    details = _bound_details(details)

    # Resolve the org: an explicit argument always wins; the UNSCOPED sentinel
    # means "take it from the active request context" (NULL when unscoped).
    resolved_org_id: UUID | None
    if isinstance(org_id, Unscoped):
        resolved_org_id = None if isinstance(context_org, Unscoped) else context_org
    else:
        resolved_org_id = org_id

    audit_entry = AuditLog(
        id=uuid4(),
        ts=datetime.now(UTC),
        org_id=resolved_org_id,
        event_type=event_type,
        actor_sub=actor_sub,
        actor_username=actor_username,
        actor_auth_method=actor_auth_method,
        resource_type=resource_type,
        resource_id=resource_id[:_RESOURCE_ID_MAX] if resource_id else None,
        resource_name=resource_name[:_RESOURCE_NAME_MAX] if resource_name else None,
        action=action,
        outcome=outcome,
        details_json=details,
        client_ip=client_ip,
        user_agent=user_agent,
    )

    db.add(audit_entry)
    # Not committed here: the caller's transaction includes it. Tracked so the
    # session guards can log it if that transaction never commits.
    track_pending(db.info, audit_entry)

    logger.debug(
        f"Audit log: {event_type} {action} on {resource_type}/{resource_id} "
        f"by {actor_username or actor_sub} -> {outcome}"
    )
    return audit_entry


def _session_factory_for(db: AsyncSession | None) -> Any:
    """Independent sessions on the caller's engine, or the application default."""
    if db is not None and db.bind is not None:
        return async_sessionmaker(db.bind, expire_on_commit=False, class_=AsyncSession)
    from . import db as db_module

    return db_module.async_session_factory


async def emit_audit_log_now(
    event_type: str,
    action: str | AuditAction,
    outcome: str | AuditOutcome,
    resource_type: str | AuditResourceType | None = None,
    resource_id: str | None = None,
    actor_sub: str | None = None,
    actor_username: str | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
    extra_details: dict[str, Any] | None = None,
    org_id: UUID | None | Unscoped = UNSCOPED,
    *,
    entity: Any | None = None,
    resource_name: str | None = None,
    actor: Any | None = None,
    changes: dict[str, dict[str, Any]] | None = None,
    redact: bool = True,
    context: AuditContext | None = None,
    db: AsyncSession | None = None,
    session_factory: Any | None = None,
) -> AuditLog | None:
    """Write an entry through an independent session, committed at once; never raises.

    For facts that must survive whatever the caller's transaction does: a
    post-commit side effect that failed (a Temporal signal, a notification),
    an attempt rejected as stale, an access denial. Same arguments as
    :func:`emit_audit_log`; ``db`` only lends its engine, so the caller's
    session and pending work are untouched. On any failure the full payload
    goes to the ``hegemony.audit`` logger as ``audit_write_failed``.
    """
    factory = session_factory or _session_factory_for(db)
    try:
        async with factory() as session:
            entry = await emit_audit_log(
                session,
                event_type=event_type,
                action=action,
                outcome=outcome,
                resource_type=resource_type,
                resource_id=resource_id,
                actor_sub=actor_sub,
                actor_username=actor_username,
                before_state=before_state,
                after_state=after_state,
                client_ip=client_ip,
                user_agent=user_agent,
                extra_details=extra_details,
                org_id=org_id,
                entity=entity,
                resource_name=resource_name,
                actor=actor,
                changes=changes,
                redact=redact,
                context=context,
            )
            await session.commit()
            return entry
    except Exception as exc:
        payload = {
            "event_type": event_type,
            "action": _enum_value(action),
            "outcome": _enum_value(outcome),
            "resource_type": _enum_value(resource_type),
            "resource_id": resource_id
            or (str(getattr(entity, "id", "")) if entity is not None else None),
            "actor_sub": actor_sub,
            "actor_username": actor_username,
            "before": redact_for_audit(before_state) if before_state else None,
            "after": redact_for_audit(after_state) if after_state else None,
            "details": redact_for_audit(extra_details) if extra_details else None,
        }
        audit_logger.error(
            "audit_write_failed", extra={"audit": payload, "error": str(exc)}, exc_info=True
        )
        return None


def get_actor_info(principal: Any) -> tuple[str | None, str | None]:
    """Extract actor info from a principal.

    Args:
        principal: The authenticated principal (from CurrentPrincipal)

    Returns:
        Tuple of (actor_sub, actor_username)
    """
    if principal is None:
        return None, None
    return getattr(principal, "sub", None), getattr(principal, "username", None)


def entity_to_dict(
    entity: Any, fields: list[str], *, digest_fields: tuple[str, ...] | list[str] = ()
) -> dict[str, Any]:
    """Convert an entity to a dictionary for audit logging.

    Args:
        entity: SQLAlchemy model instance
        fields: List of field names to include
        digest_fields: Fields too large to snapshot (a flow graph); stored as
            ``{"sha256", "bytes"}`` so a change is still visible in the diff

    Returns:
        Dictionary with field values (JSON-serializable)
    """
    result = {}
    for field in fields:
        value = getattr(entity, field, None)
        # Handle special types
        if value is None:
            result[field] = None
        elif field in digest_fields:
            result[field] = digest_value(value)
        elif hasattr(value, "isoformat"):
            result[field] = value.isoformat()
        elif hasattr(value, "__str__") and not isinstance(
            value, (str, int, float, bool, list, dict)
        ):
            result[field] = str(value)
        else:
            result[field] = value
    return result


@dataclass(frozen=True)
class AuditCleanupResult:
    """Outcome of one retention pass."""

    deleted: int
    batches: int
    retention_days: int | None
    cutoff: datetime | None


async def retention_deletable_clause(db: AsyncSession, cutoff: datetime) -> Any:
    """Which entries retention may delete: older than ``cutoff``, unless a sink still needs them.

    An enabled audit stream sink (``AuditSink``) that has not received an entry
    yet holds it: retention keeps every entry numbered after the lowest
    checkpoint among enabled sinks, and every entry not numbered yet, for up to
    ``HEGEMONY_AUDIT_STREAM_MAX_HOLD_DAYS`` past ``cutoff``. After that they go
    too, and the sink's next delivery records an ``audit_stream.gap`` entry.
    A disabled sink holds nothing.
    """
    from .models import AuditSink

    lowest = (
        await db.execute(
            select(func.min(AuditSink.delivered_seq)).where(AuditSink.enabled.is_(True))
        )
    ).scalar_one_or_none()
    if lowest is None:
        return AuditLog.ts < cutoff
    hold_cutoff = cutoff - timedelta(days=get_settings().audit_stream_max_hold_days)
    return and_(
        AuditLog.ts < cutoff,
        or_(
            AuditLog.ts < hold_cutoff,
            and_(AuditLog.seq.is_not(None), AuditLog.seq <= lowest),
        ),
    )


async def cleanup_old_audit_logs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
) -> AuditCleanupResult:
    """Delete audit log entries older than the configured retention period.

    Uses ``audit_retention_days``; unset means keep forever and nothing is
    deleted. Entries an enabled audit stream sink has not received yet are
    kept, for a bounded time (:func:`retention_deletable_clause`); with a sink
    enabled, every entry is numbered first so a deleted one shows as a gap,
    and the sequencer lock is held so a sink enabled meanwhile waits. Rows go in
    bounded batches (ids selected via ``ix_audit_logs_ts_id``,
    then deleted by id) so a large backlog never holds one long lock, and the
    pass records itself as an ``audit_log.pruned`` entry. On PostgreSQL the
    append-only trigger is lifted for this transaction only
    (``SET LOCAL hegemony.audit_maintenance``). Nothing is committed here:
    the caller's transaction (the maintenance runner, or the admin route)
    commits the deletes together with the entry that describes them.
    """
    settings = get_settings()
    retention_days = settings.audit_retention_days
    if retention_days is None:
        logger.debug("Audit log retention not configured, skipping cleanup")
        return AuditCleanupResult(deleted=0, batches=0, retention_days=None, cutoff=None)

    # Default on None only: `or` would quietly turn an explicit 0 — "delete
    # nothing this pass" — into the configured batch size.
    if batch_size is None:
        batch_size = settings.maintenance_audit_log_retention_batch_size
    if max_batches is None:
        max_batches = settings.maintenance_audit_log_retention_max_batches
    if batch_size < 0 or max_batches < 0:
        raise ValueError("batch_size and max_batches must not be negative")
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    from .models import AuditSink
    from .services.audit_sequence import lock_audit_sequence, sequence_all_audit_entries

    # Serialise with adding or enabling a sink (they take the same lock), so the
    # checkpoints read below cannot miss a sink enabled while this pass deletes.
    await lock_audit_sequence(db)
    if await db.scalar(select(AuditSink.id).where(AuditSink.enabled.is_(True)).limit(1)):
        # Number every entry first. An entry deleted unnumbered leaves no hole
        # in seq, so the sink would never record the audit_stream.gap for it.
        await sequence_all_audit_entries(db)
    deletable = await retention_deletable_clause(db, cutoff)

    bind = db.bind
    if bind is not None and bind.dialect.name == "postgresql":
        await db.execute(text("SET LOCAL hegemony.audit_maintenance = 'on'"))

    deleted = 0
    batches = 0
    for _ in range(max_batches):
        ids = (
            (
                await db.execute(
                    select(AuditLog.id)
                    .where(deletable)
                    # (ts, id) is both the index this walks and a total order,
                    # so rows sharing a timestamp are batched deterministically
                    # instead of arbitrarily.
                    .order_by(AuditLog.ts.asc(), AuditLog.id.asc())
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        result: CursorResult = await db.execute(  # type: ignore[assignment]
            delete(AuditLog).where(AuditLog.id.in_(ids))
        )
        rowcount = result.rowcount
        deleted += rowcount if rowcount is not None and rowcount >= 0 else len(ids)
        batches += 1

    if deleted > 0:
        await emit_audit_log(
            db,
            event_type="audit_log.pruned",
            action=AuditAction.PRUNE,
            outcome=AuditOutcome.SUCCESS,
            resource_type=AuditResourceType.AUDIT_LOG,
            resource_id="audit_logs",
            resource_name="audit log",
            extra_details={
                "retention_days": retention_days,
                "cutoff": cutoff.isoformat(),
                "deleted_count": deleted,
                "batches": batches,
            },
        )
        logger.info(
            f"Cleaned up {deleted} audit log entries older than {retention_days} days "
            f"in {batches} batch(es)"
        )

    return AuditCleanupResult(
        deleted=deleted, batches=batches, retention_days=retention_days, cutoff=cutoff
    )
