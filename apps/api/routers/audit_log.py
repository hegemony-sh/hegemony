# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit log endpoints.

Read-only access to the audit log for tracking changes to entities. The read
routes are organization-scoped (``audit_log:view``, auditor policy): a caller
who is not a platform admin sees only the active organization's entries, never
another organization's or the platform's own. A platform admin sees them all.
Retention cleanup (``audit_log:cleanup``) is platform-scoped and admin-only.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import ColumnElement, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ..audit import cleanup_old_audit_logs, retention_deletable_clause
from ..auth.dependencies import CurrentOrg
from ..db import get_db
from ..list_filters import MAX_LIST_FILTER_VALUES
from ..models import AuditLog as AuditLogModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    AuditLogEntry,
    AuditLogFilterOptions,
    AuditLogListResponse,
    AuditLogStats,
    CleanupResult,
)
from ..services import audit_export
from ..services.audit_sequence import (
    SEQUENCE_BATCH_SIZE,
    highest_audit_seq,
    sequence_audit_entries,
)
from ..tenancy import OrgContext
from ..utils.http_content import attachment_content_disposition

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/audit-logs", tags=["audit"])

# Bound facet payloads: the audit table grows without limit, so each DISTINCT
# scan for dropdown options is capped rather than returned wholesale.
MAX_AUDIT_FILTER_OPTIONS = 500


def _org_scope_filters(org: OrgContext) -> list[ColumnElement[bool]]:
    """The filters that confine a caller's view of the log to what they may read.

    A platform admin, and a platform auditor token, read every organization's
    entries and the platform's own, so nothing is added. Everyone else reads the active organization's entries
    only; an org-bound token is confined to its organization the same way.
    Entries written before migration 081 are left out of that view: one written
    on a platform route took the organization the web app had open, so its
    organization cannot be trusted (see ``AuditLog.org_visible``).
    """
    if org.is_platform_admin or org.is_platform_auditor:
        return []
    return [AuditLogModel.org_id == org.org_id, AuditLogModel.org_visible.is_(True)]


def _entry_filters(
    *,
    resource_type: str | None = None,
    resource_id: str | None = None,
    action: str | None = None,
    actor_sub: str | None = None,
    org_id: UUID | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    actions: list[str] | None = None,
    outcomes: list[str] | None = None,
    resource_types: list[str] | None = None,
    event_types: list[str] | None = None,
    org_ids: list[UUID | Literal["platform"]] | None = None,
    actor: str | None = None,
    resource: str | None = None,
) -> list[ColumnElement[bool]]:
    """The filters a caller asked for, shared by the list and the export.

    They only narrow: the caller's scope comes from ``_org_scope_filters``.
    """
    filters: list[ColumnElement[bool]] = []
    if resource_type:
        filters.append(AuditLogModel.resource_type == resource_type)
    if org_id:
        filters.append(AuditLogModel.org_id == org_id)
    if resource_id:
        filters.append(AuditLogModel.resource_id == resource_id)
    if action:
        filters.append(AuditLogModel.action == action)
    if actor_sub:
        filters.append(AuditLogModel.actor_sub == actor_sub)
    if start_date:
        filters.append(AuditLogModel.ts >= start_date)
    if end_date:
        filters.append(AuditLogModel.ts <= end_date)

    actions_values = (
        [a for a in actions if isinstance(a, str) and a.strip()]
        if isinstance(actions, list)
        else []
    )
    outcomes_values = (
        [o for o in outcomes if isinstance(o, str) and o.strip()]
        if isinstance(outcomes, list)
        else []
    )
    resource_types_values = (
        [r for r in resource_types if isinstance(r, str) and r.strip()]
        if isinstance(resource_types, list)
        else []
    )
    event_types_values = (
        [e for e in event_types if isinstance(e, str) and e.strip()]
        if isinstance(event_types, list)
        else []
    )
    org_ids_values = list(org_ids) if isinstance(org_ids, list) else []
    actor_value = actor.strip() if isinstance(actor, str) and actor.strip() else None
    resource_value = resource.strip() if isinstance(resource, str) and resource.strip() else None

    if actions_values:
        filters.append(AuditLogModel.action.in_(actions_values))
    if outcomes_values:
        filters.append(AuditLogModel.outcome.in_(outcomes_values))
    if resource_types_values:
        filters.append(AuditLogModel.resource_type.in_(resource_types_values))
    if event_types_values:
        filters.append(AuditLogModel.event_type.in_(event_types_values))
    if org_ids_values:
        org_clauses = []
        org_uuid_values = [value for value in org_ids_values if isinstance(value, UUID)]
        if org_uuid_values:
            org_clauses.append(AuditLogModel.org_id.in_(org_uuid_values))
        if "platform" in org_ids_values:
            org_clauses.append(AuditLogModel.org_id.is_(None))
        if org_clauses:
            filters.append(or_(*org_clauses))
    if actor_value:
        actor_pattern = f"%{actor_value}%"
        filters.append(
            or_(
                AuditLogModel.actor_username.ilike(actor_pattern),
                AuditLogModel.actor_sub.ilike(actor_pattern),
            )
        )
    if resource_value:
        resource_pattern = f"%{resource_value}%"
        filters.append(
            or_(
                AuditLogModel.resource_type.ilike(resource_pattern),
                AuditLogModel.resource_id.ilike(resource_pattern),
                AuditLogModel.resource_name.ilike(resource_pattern),
            )
        )
    return filters


@router.get(
    "",
    response_model=AuditLogListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_audit_logs(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=100),
    resource_type: str | None = None,
    resource_id: str | None = None,
    action: str | None = None,
    actor_sub: str | None = None,
    org_id: UUID | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    actions: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact action (repeatable; matches any of the given values)",
    ),
    outcomes: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact outcome (repeatable; matches any of the given values)",
    ),
    resource_types: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact resource type (repeatable; matches any of the given values)",
    ),
    event_types: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact event type (repeatable; matches any of the given values)",
    ),
    org_ids: list[UUID | Literal["platform"]] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by organization (repeatable; matches any of the given values; "
        "'platform' matches platform-level entries without an organization)",
    ),
    actor: str | None = Query(
        None, description="Filter by actor username or subject (contains match)"
    ),
    resource: str | None = Query(
        None, description="Filter by resource type, id, or name (contains match)"
    ),
    sort_by: Literal["ts", "action", "resource_type", "actor", "outcome"] = Query(
        "ts", description="Sort column: ts, action, resource_type, actor, outcome"
    ),
    sort_dir: Literal["asc", "desc"] = Query("desc", description="Sort direction: asc or desc"),
) -> AuditLogListResponse:
    """List audit log entries with optional filtering.

    Auditor role required. Only a platform admin sees every organization's
    entries; anyone else sees the active organization's entries only, and the
    filters below narrow within that.

    Filters:
    - resource_type: Filter by entity type (site, device, flow, run, schedule)
    - resource_id: Filter by specific entity ID
    - action: Filter by action (create, update, soft_delete, restore, permanent_delete, etc.)
    - actor_sub: Filter by user subject ID
    - org_id: Filter by organization (platform admins auditing a single tenant)
    - start_date: Filter entries after this date
    - end_date: Filter entries before this date
    - actions / outcomes / resource_types / event_types / org_ids: repeatable
      exact-match variants used by the UI dropdown filters ('platform' in
      org_ids matches entries without an organization)
    - actor: contains match on actor username or subject
    - resource: contains match on resource type, id, or display name
    """
    filters = _org_scope_filters(org) + _entry_filters(
        resource_type=resource_type,
        resource_id=resource_id,
        action=action,
        actor_sub=actor_sub,
        org_id=org_id,
        start_date=start_date,
        end_date=end_date,
        actions=actions,
        outcomes=outcomes,
        resource_types=resource_types,
        event_types=event_types,
        org_ids=org_ids,
        actor=actor,
        resource=resource,
    )

    sortable_columns = {
        "ts": AuditLogModel.ts,
        "action": AuditLogModel.action,
        "resource_type": AuditLogModel.resource_type,
        "actor": AuditLogModel.actor_username,
        "outcome": AuditLogModel.outcome,
    }
    sort_by_value = sort_by if isinstance(sort_by, str) else "ts"
    sort_dir_value = sort_dir if isinstance(sort_dir, str) else "desc"
    sort_column = sortable_columns.get(sort_by_value, AuditLogModel.ts)
    sort_expression = sort_column.desc() if sort_dir_value.lower() == "desc" else sort_column.asc()

    count_query = select(func.count()).select_from(AuditLogModel).where(*filters)

    # Get total count
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply pagination
    offset = (page - 1) * per_page
    query = (
        select(AuditLogModel)
        .where(*filters)
        .order_by(sort_expression, AuditLogModel.id.desc())
        .offset(offset)
        .limit(per_page)
    )

    result = await db.execute(query)
    items = [AuditLogEntry.model_validate(entry) for entry in result.scalars().all()]

    total_pages = (total + per_page - 1) // per_page

    return AuditLogListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


#: Most entries one export call returns. An entry's details are capped at
#: HEGEMONY_AUDIT_DETAILS_MAX_BYTES (64 KiB by default), so this bounds a response.
MAX_EXPORT_LIMIT = 1000

#: Response headers of the export. A client resumes with ``after_seq`` set to
#: the next-cursor value; ``complete`` says whether it has caught up.
EXPORT_NEXT_HEADER = "X-Hegemony-Next-After-Seq"
EXPORT_COMPLETE_HEADER = "X-Hegemony-Export-Complete"
EXPORT_OLDEST_HEADER = "X-Hegemony-Oldest-Seq"


@router.get(
    "/export",
    response_class=Response,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {
            "description": (
                "Audit entries in journal order: one hegemony.v1 JSON object per line, or CSV. "
                f"{EXPORT_NEXT_HEADER} is the after_seq to ask with next; "
                f"{EXPORT_COMPLETE_HEADER} is true when nothing newer was there yet; "
                f"{EXPORT_OLDEST_HEADER} is the lowest seq retention has kept"
            ),
            "content": {audit_export.NDJSON_MEDIA_TYPE: {}, "text/csv": {}},
        },
    },
    summary="Export the audit log in journal order, resuming from a cursor",
)
async def export_audit_logs(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    after_seq: int = Query(
        0, ge=0, description="Return entries numbered after this; 0 starts at the beginning"
    ),
    limit: int = Query(500, ge=1, le=MAX_EXPORT_LIMIT, description="Most entries to return"),
    format: Literal["ndjson", "csv"] = Query(  # noqa: A002 - the query parameter's name
        "ndjson", description="ndjson: one hegemony.v1 object per line; csv: one row per entry"
    ),
    start_date: datetime | None = Query(None, description="Only entries at or after this time"),
    end_date: datetime | None = Query(None, description="Only entries at or before this time"),
    actions: list[str] | None = Query(
        None, max_length=MAX_LIST_FILTER_VALUES, description="Filter by exact action (repeatable)"
    ),
    outcomes: list[str] | None = Query(
        None, max_length=MAX_LIST_FILTER_VALUES, description="Filter by exact outcome (repeatable)"
    ),
    resource_types: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact resource type (repeatable)",
    ),
    event_types: list[str] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by exact event type (repeatable)",
    ),
    org_ids: list[UUID | Literal["platform"]] | None = Query(
        None,
        max_length=MAX_LIST_FILTER_VALUES,
        description="Filter by organization (repeatable; 'platform' matches platform-level "
        "entries without an organization)",
    ),
) -> Response:
    """Export audit entries in journal order, for a SIEM or an archive to pull.

    Auditor role required. The caller reads the same entries as in
    ``list_audit_logs``: a platform admin every organization's and the
    platform's own, anyone else the active organization's only. A token is a
    platform admin only when it is bound to no organization and has the
    ``admin`` scope. A platform auditor token (bound to no organization, with
    ``auditor`` as its only scope) also reads every organization's entries
    and the platform's own, and may call no other organization-scoped route.
    A token bound to an organization exports that
    organization's entries, whatever its scopes.

    Entries come in ``seq`` order, after ``after_seq``. ``seq`` is given only
    after an entry commits, so resuming from the last one read never skips an
    entry that committed late. Numbers follow the entries' time, not their
    commit order: each call first numbers up to 10,000 entries committed since
    the last call, oldest ``ts`` first. Entries nobody exports stay unnumbered. Keep the ``X-Hegemony-Next-After-Seq`` value and ask
    with it next time. With filters, that value moves past entries that did
    not match, so a filtered export does not read them again.

    When ``X-Hegemony-Oldest-Seq`` is above ``after_seq + 1``, retention has
    removed entries this client never read. ``X-Hegemony-Export-Complete`` is
    false while a page is full or entries are still waiting for a number.
    """
    # Number what has committed since the last pass, and make the numbers
    # visible, before reading by them. A full batch may leave more waiting.
    batch = SEQUENCE_BATCH_SIZE
    backlog = await sequence_audit_entries(db, batch_size=batch) == batch
    await db.commit()

    # Read the highest number, the oldest kept and the page from one snapshot.
    # Otherwise a retention delete committing between them could leave
    # X-Hegemony-Oldest-Seq too low for the page, hiding the gap it made.
    # It has to be the first statement of the transaction the commit ended.
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))

    # Every entry numbered up to here is already committed: the sequencer
    # hands out numbers only under its lock, continuing from the highest.
    highest = await highest_audit_seq(db)
    # With every numbered entry deleted by retention, the next one kept is
    # the one after the highest.
    oldest = (await db.execute(select(func.min(AuditLogModel.seq)))).scalar_one()
    if oldest is None:
        oldest = highest + 1

    filters = _org_scope_filters(org) + _entry_filters(
        start_date=start_date,
        end_date=end_date,
        actions=actions,
        outcomes=outcomes,
        resource_types=resource_types,
        event_types=event_types,
        org_ids=org_ids,
    )
    rows = (
        (
            await db.execute(
                select(AuditLogModel)
                .where(
                    AuditLogModel.seq > after_seq,
                    AuditLogModel.seq <= highest,
                    *filters,
                )
                .order_by(AuditLogModel.seq.asc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    entries = [AuditLogEntry.model_validate(row) for row in rows]

    # A full page may have more behind it; a short one read everything up to
    # `highest`, matching or not, so the next call starts after that. It is
    # complete only if nothing committed is still waiting for a number.
    short = len(entries) < limit
    next_after = max(after_seq, highest) if short else (entries[-1].seq or after_seq)
    complete = short and not backlog

    logger.info(
        "Audit log exported",
        extra={
            "format": format,
            "after_seq": after_seq,
            "next_after_seq": next_after,
            "entries": len(entries),
            "complete": complete,
        },
    )

    if format == "csv":
        content, media_type, suffix = (
            audit_export.to_csv(entries),
            audit_export.CSV_MEDIA_TYPE,
            "csv",
        )
    else:
        content = audit_export.to_ndjson(entries)
        media_type, suffix = audit_export.NDJSON_MEDIA_TYPE, "ndjson"
    return Response(
        content=content,
        media_type=media_type,
        headers={
            EXPORT_NEXT_HEADER: str(next_after),
            EXPORT_COMPLETE_HEADER: "true" if complete else "false",
            EXPORT_OLDEST_HEADER: str(oldest),
            "Cache-Control": "no-store",
            "Content-Disposition": attachment_content_disposition(
                f"hegemony-audit-log-{after_seq + 1}-{next_after}.{suffix}"
            ),
        },
    )


# NOTE: /filter-options, /stats and /cleanup MUST be defined BEFORE /{audit_id}
# to avoid FastAPI matching their path segments as a UUID path parameter.


@router.get(
    "/filter-options",
    response_model=AuditLogFilterOptions,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_audit_log_filter_options(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> AuditLogFilterOptions:
    """Distinct values available for the audit log's dropdown filters.

    Auditor role required. The values come from the entries the caller may
    read (see ``list_audit_logs``).

    Each facet is capped at ``MAX_AUDIT_FILTER_OPTIONS`` values. ``org_ids``
    contains organization ids as strings. For a platform admin it also holds
    the literal ``platform`` when platform-level entries (no organization)
    exist; other callers never see those entries, so never get that option.
    """
    scope = _org_scope_filters(org)

    async def distinct_values(column) -> list[str]:
        result = await db.execute(
            select(column)
            .where(column.isnot(None), *scope)
            .distinct()
            .order_by(column)
            .limit(MAX_AUDIT_FILTER_OPTIONS)
        )
        return [str(value) for value in result.scalars() if value]

    actions = await distinct_values(AuditLogModel.action)
    outcomes = await distinct_values(AuditLogModel.outcome)
    resource_types = await distinct_values(AuditLogModel.resource_type)
    event_types = await distinct_values(AuditLogModel.event_type)

    org_ids = await distinct_values(AuditLogModel.org_id)
    platform_result = await db.execute(
        select(AuditLogModel.id).where(AuditLogModel.org_id.is_(None), *scope).limit(1)
    )
    if platform_result.first() is not None:
        org_ids.insert(0, "platform")

    return AuditLogFilterOptions(
        actions=actions,
        outcomes=outcomes,
        resource_types=resource_types,
        event_types=event_types,
        org_ids=org_ids,
    )


@router.get(
    "/stats",
    response_model=AuditLogStats,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_audit_log_stats(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> AuditLogStats:
    """Get audit log statistics.

    Auditor role required. The figures count the entries the caller may read
    (see ``list_audit_logs``).

    Returns total count, oldest/newest entries, configured retention period,
    and count of entries that would be deleted on cleanup.
    """
    settings = get_settings()
    retention_days = settings.audit_retention_days
    scope = _org_scope_filters(org)

    # Get total count
    total_result = await db.execute(select(func.count()).select_from(AuditLogModel).where(*scope))
    total_entries = total_result.scalar() or 0

    # Get oldest and newest entries
    oldest_result = await db.execute(
        select(func.min(AuditLogModel.ts)).select_from(AuditLogModel).where(*scope)
    )
    oldest_entry = oldest_result.scalar()

    newest_result = await db.execute(
        select(func.max(AuditLogModel.ts)).select_from(AuditLogModel).where(*scope)
    )
    newest_entry = newest_result.scalar()

    # Count entries eligible for cleanup
    entries_eligible = 0
    if retention_days is not None:
        cutoff_date = datetime.now(UTC) - timedelta(days=retention_days)
        eligible_result = await db.execute(
            select(func.count())
            .select_from(AuditLogModel)
            .where(await retention_deletable_clause(db, cutoff_date), *scope)
        )
        entries_eligible = eligible_result.scalar() or 0

    return AuditLogStats(
        total_entries=total_entries,
        oldest_entry=oldest_entry,
        newest_entry=newest_entry,
        retention_days=retention_days,
        entries_eligible_for_cleanup=entries_eligible,
    )


@router.post(
    "/cleanup",
    response_model=CleanupResult,
    responses=AUTH_ERROR_RESPONSES,
)
async def run_audit_log_cleanup(
    db: AsyncSession = Depends(get_db),
) -> CleanupResult:
    """Run audit log cleanup based on configured retention period.

    Platform admin role required: the pass spans every organization.

    Deletes audit log entries older than the configured `audit_retention_days`.
    If retention is not configured (None), no entries are deleted.
    """
    settings = get_settings()
    retention_days = settings.audit_retention_days

    if retention_days is None:
        return CleanupResult(
            deleted_count=0,
            retention_days=None,
            message="Audit log retention not configured. Set HEGEMONY_AUDIT_RETENTION_DAYS to enable cleanup.",
        )

    result = await cleanup_old_audit_logs(db)
    # Commit before answering: the count must be true when it is returned,
    # and the pass records itself as an audit_log.pruned entry.
    await db.commit()

    return CleanupResult(
        deleted_count=result.deleted,
        retention_days=retention_days,
        message=f"Deleted {result.deleted} audit log entries older than {retention_days} days.",
    )


@router.get(
    "/{audit_id}",
    response_model=AuditLogEntry,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_audit_log(
    audit_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> AuditLogEntry:
    """Get a specific audit log entry by ID.

    Auditor role required. An entry the caller may not read (see
    ``list_audit_logs``) answers 404, the same as one that does not exist.
    """
    result = await db.execute(
        select(AuditLogModel).where(AuditLogModel.id == audit_id, *_org_scope_filters(org))
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Audit log entry not found")
    return AuditLogEntry.model_validate(entry)


@router.get(
    "/resource/{resource_type}/{resource_id}",
    response_model=list[AuditLogEntry],
    responses=AUTH_ERROR_RESPONSES,
)
async def get_resource_audit_history(
    resource_type: str,
    resource_id: str,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[AuditLogEntry]:
    """Get audit history for a specific resource.

    Auditor role required. Lists only the entries the caller may read (see
    ``list_audit_logs``).

    Returns all audit log entries for the specified entity,
    ordered by timestamp descending (most recent first).
    """
    result = await db.execute(
        select(AuditLogModel)
        .where(
            AuditLogModel.resource_type == resource_type,
            AuditLogModel.resource_id == resource_id,
            *_org_scope_filters(org),
        )
        .order_by(AuditLogModel.ts.desc(), AuditLogModel.id.desc())
        .limit(limit)
    )
    return [AuditLogEntry.model_validate(entry) for entry in result.scalars().all()]
