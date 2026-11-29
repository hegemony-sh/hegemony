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

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ..audit import cleanup_old_audit_logs
from ..auth.dependencies import CurrentOrg
from ..db import get_db
from ..models import AuditLog as AuditLogModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    AuditLogEntry,
    AuditLogFilterOptions,
    AuditLogListResponse,
    AuditLogStats,
    CleanupResult,
)
from ..tenancy import OrgContext

router = APIRouter(prefix="/audit-logs", tags=["audit"])

# Bound facet payloads: the audit table grows without limit, so each DISTINCT
# scan for dropdown options is capped rather than returned wholesale.
MAX_AUDIT_FILTER_OPTIONS = 500


def _org_scope_filters(org: OrgContext) -> list[ColumnElement[bool]]:
    """The filters that confine a caller's view of the log to what they may read.

    A platform admin reads every organization's entries and the platform's own,
    so nothing is added. Everyone else reads the active organization's entries
    only; an org-bound token is confined to its organization the same way.
    Entries written before migration 081 are left out of that view: one written
    on a platform route took the organization the web app had open, so its
    organization cannot be trusted (see ``AuditLog.org_visible``).
    """
    if org.is_platform_admin:
        return []
    return [AuditLogModel.org_id == org.org_id, AuditLogModel.org_visible.is_(True)]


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
        None, description="Filter by exact action (repeatable; matches any of the given values)"
    ),
    outcomes: list[str] | None = Query(
        None, description="Filter by exact outcome (repeatable; matches any of the given values)"
    ),
    resource_types: list[str] | None = Query(
        None,
        description="Filter by exact resource type (repeatable; matches any of the given values)",
    ),
    event_types: list[str] | None = Query(
        None,
        description="Filter by exact event type (repeatable; matches any of the given values)",
    ),
    org_ids: list[UUID | Literal["platform"]] | None = Query(
        None,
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
    filters = _org_scope_filters(org)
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
            .where(AuditLogModel.ts < cutoff_date, *scope)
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
