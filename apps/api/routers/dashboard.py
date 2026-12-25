# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Dashboard endpoints backing the Home page.

Three snapshots, deliberately split by audience and tenancy scope:

``GET /dashboard/stats`` answers "what is the state of my organization right
now" — in-flight and recent run outcomes, pending approvals, active resource
counts — folding figures the individual list endpoints already expose into
one viewer-visible read.

``GET /dashboard/org-health`` answers "what is stuck that only I can
unblock" for administrators of that same organization — role coverage, the
approval queue, whether schedules are firing, provider syncs. Same tenant as
``/stats``, narrower audience, and scoped strictly to the caller's own
organization rather than the usual read scope; see ``get_org_health``.

``GET /platform/health`` answers "is the deployment itself healthy" for
platform admins, and spans every tenant. It lives outside the /dashboard
prefix on purpose; see the comment above ``platform_router``.
"""

import asyncio
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import Integer, case, cast, extract, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    ApprovalStatus,
    MaintenanceJobHealth,
    RunStatus,
    ScheduleStatus,
)
from packages.core.settings import get_settings

from ..auth import ORG_ROLE_EXPANSION, CurrentOrg, CurrentPrincipal
from ..auth.org_resolution import effective_org_roles
from ..db import get_db
from ..models import (
    ApprovalRequest as ApprovalRequestModel,
    Device,
    FlowDefinition,
    GitRepository,
    InventoryProviderConfig,
    Organization,
    OrgMembership,
    Run as RunModel,
    Schedule as ScheduleModel,
    Secret,
    SecretBackend,
    Site,
    User,
    Variable,
    WebhookEndpoint,
    WorkerHeartbeat,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    DashboardActiveRuns,
    DashboardApproval,
    DashboardMyWork,
    DashboardRecentRun,
    DashboardResourceCounts,
    DashboardRunDay,
    DashboardRunWindow,
    DashboardStats,
    DashboardUpcomingRun,
    InventorySyncHealth,
    OrgHealth,
    OrgHealthActivity,
    OrgHealthActor,
    OrgHealthApprovals,
    OrgHealthFlowFailures,
    OrgHealthMembers,
    OrgHealthSchedules,
    PlatformHealth,
    PlatformMaintenance,
    PlatformOrganizations,
    PlatformOrgUsage,
    PlatformRunLoad,
    PlatformSubsystem,
    PlatformSubsystems,
    PlatformTaskQueue,
    PlatformWorkers,
)
from ..services.maintenance import list_job_states
from ..services.run_limits import IN_FLIGHT_RUN_STATUSES
from ..services.startup_bootstrap import BOOTSTRAP_ACTOR
from ..services.statuses import TERMINAL_RUN_STATUSES
from ..services.worker_build import api_handler_ids, worker_build_status
from ..tenancy import UNSCOPED, OrgContext, current_org_id
from ..tenancy_orm import org_filter, org_read_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

#: Rows in the Home page's recent-runs list.
RECENT_RUNS_LIMIT = 10

#: Default length of the selectable trailing window, in UTC calendar days.
DEFAULT_WINDOW_DAYS = 7

#: Upper bound on the trailing window; keeps the grouped day scan bounded.
MAX_WINDOW_DAYS = 30

#: How far ahead the Home page looks for approvals about to time out.
EXPIRING_APPROVAL_HORIZON = timedelta(hours=24)

#: How far ahead the Home page looks for schedules about to fire.
UPCOMING_RUN_HORIZON = timedelta(hours=24)

#: Rows in each of the "needs attention" lists.
ATTENTION_LIMIT = 5


def _day_bucket_expression(db: AsyncSession):
    """UTC calendar day of ``finished_at`` as a groupable expression.

    Day truncation has no portable spelling: PostgreSQL converts the
    timestamptz through the connection's time zone, so pin it to UTC first;
    SQLite (tests) stores UTC wall-clock strings that ``date()`` truncates
    directly.
    """
    if db.get_bind().dialect.name == "postgresql":
        return func.date(func.timezone("UTC", RunModel.finished_at))
    return func.date(RunModel.finished_at)


def _coerce_day(value: object) -> date | None:
    """Normalize a day-bucket value (per-dialect: date, datetime, or str)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _approval_deadline(requested_at: datetime, timeout_seconds: int | None) -> datetime | None:
    """When a pending approval times out, or None when it declares no timeout."""
    if timeout_seconds is None:
        return None
    moment = requested_at if requested_at.tzinfo else requested_at.replace(tzinfo=UTC)
    return moment + timedelta(seconds=timeout_seconds)


async def _count(db: AsyncSession, model, *criteria) -> int:
    """Count active rows of an org-scoped model (shared-org rows included)."""
    return await db.scalar(select(func.count()).select_from(model).where(*criteria)) or 0


def _duration_seconds_expression(dialect_name: str):
    """Elapsed seconds of a finished run, in the same unit on every dialect.

    ``runs._duration_sort_expression`` exists but yields epoch seconds on
    PostgreSQL and Julian *days* on SQLite — indistinguishable when all you do
    is order by it, and silently wrong the moment you report the number.

    Takes the dialect name rather than the session so the PostgreSQL form can
    be compiled and asserted without a PostgreSQL server; no test database
    here speaks it.
    """
    if dialect_name == "postgresql":
        return func.extract("epoch", RunModel.finished_at - RunModel.started_at)
    return (func.julianday(RunModel.finished_at) - func.julianday(RunModel.started_at)) * 86400.0


def _postgres_percentile_statement(day_expr, duration, criteria: tuple):
    """The PostgreSQL-only percentile query, built apart from its execution.

    ``percentile_cont`` has no SQLite equivalent, so this branch never runs in
    the test suite. Keeping it a pure builder lets a test compile it and
    assert the SQL, which is how this repository already covers
    PostgreSQL-only constructs elsewhere.
    """
    return (
        select(
            day_expr,
            func.percentile_cont(0.5).within_group(duration.asc()),
            func.percentile_cont(0.95).within_group(duration.asc()),
        )
        .where(*criteria)
        .group_by(day_expr)
    )


def _interpolated_percentile(sorted_values: list[float], fraction: float) -> float:
    """``percentile_cont`` semantics in Python, for the dialects that lack it.

    PostgreSQL interpolates linearly between the two values bracketing the
    fractional rank ``p * (n - 1)``. Reproducing that exactly matters: the
    fallback and the SQL path have to agree, or the same fixtures would assert
    different numbers depending on which database ran the test.
    """
    if not sorted_values:
        raise ValueError("percentile of an empty sequence")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = fraction * (len(sorted_values) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = rank - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


async def _duration_percentiles(
    db: AsyncSession, day_expr, criteria: tuple
) -> dict[date, tuple[float, float]]:
    """Median and 95th-percentile duration per UTC day, over successful runs.

    Counts say how much finished; duration says whether it is getting slower,
    which a stacked bar chart structurally cannot show. Successes only — see
    the field docs on ``DashboardRunDay``.

    ``percentile_cont`` is PostgreSQL-only, so SQLite (tests) reads the raw
    durations back and folds them in Python. The window is already bounded by
    the caller's cutoff, and the test dialect holds fixture-sized data.
    """
    dialect_name = db.get_bind().dialect.name
    duration = _duration_seconds_expression(dialect_name)
    if dialect_name == "postgresql":
        rows = await db.execute(_postgres_percentile_statement(day_expr, duration, criteria))
        result: dict[date, tuple[float, float]] = {}
        for raw_day, p50, p95 in rows.all():
            day = _coerce_day(raw_day)
            if day is not None and p50 is not None and p95 is not None:
                result[day] = (float(p50), float(p95))
        return result

    rows = await db.execute(select(day_expr, duration).where(*criteria))
    by_day: dict[date, list[float]] = {}
    # Not named ``duration``: that is the SQL expression built above, and
    # rebinding it here would silently break any query added below this loop.
    for raw_day, elapsed in rows.all():
        day = _coerce_day(raw_day)
        if day is not None and elapsed is not None:
            by_day.setdefault(day, []).append(elapsed)
    result = {}
    for day, values in by_day.items():
        ordered = sorted(values)
        result[day] = (
            _interpolated_percentile(ordered, 0.5),
            _interpolated_percentile(ordered, 0.95),
        )
    return result


#: How long an organization's aggregate snapshot is reused. The Home page
#: polls every 15s per open tab, and each miss costs ~16 queries, so without
#: this every extra tab and every extra operator multiplied the load.
#:
#: Deliberately shorter than that poll interval: a lone user still recomputes
#: on every poll and sees nothing staler than before, while concurrent viewers
#: of the same organization collapse onto one result. Raising it above 15s
#: would start trading freshness for load, which is a different decision.
ORG_STATS_TTL_SECONDS = 10


@dataclass(frozen=True)
class _OrgStatsSnapshot:
    """Cached organization-wide half of the dashboard, with a monotonic expiry.

    Only figures that depend on the organization alone live here. ``my_work``
    is deliberately absent: it is scoped to the calling principal, and caching
    it per organization would serve one user's runs and approvals to another.
    """

    expires_at_monotonic: float
    generated_at: datetime
    active_runs: DashboardActiveRuns
    runs_24h: DashboardRunWindow
    runs_window: DashboardRunWindow
    run_activity: list[DashboardRunDay]
    pending_approvals: int
    expiring_approvals: list[DashboardApproval]
    upcoming_runs: list[DashboardUpcomingRun]
    resources: DashboardResourceCounts
    recent_runs: list[DashboardRecentRun]


_org_stats_cache: dict[tuple[str, int], _OrgStatsSnapshot] = {}
_org_stats_lock = asyncio.Lock()


def reset_org_stats_cache() -> None:
    """Drop every cached organization snapshot (tests, and after data changes)."""
    _org_stats_cache.clear()


async def _org_stats(db: AsyncSession, org, window_days: int, now: datetime) -> _OrgStatsSnapshot:
    """Compute the organization-wide aggregates behind the Home page."""
    run_filters = (RunModel.deleted_at.is_(None), org_read_filter(RunModel, org))

    # In-flight runs by status.
    active_rows = await db.execute(
        select(RunModel.status, func.count())
        .where(*run_filters, RunModel.status.in_(IN_FLIGHT_RUN_STATUSES))
        .group_by(RunModel.status)
    )
    active_by_status = {status: count for status, count in active_rows.all()}
    active_runs = DashboardActiveRuns(
        pending=active_by_status.get(RunStatus.PENDING, 0),
        running=active_by_status.get(RunStatus.RUNNING, 0),
        paused=active_by_status.get(RunStatus.PAUSED, 0),
        waiting_approval=active_by_status.get(RunStatus.WAITING_APPROVAL, 0),
        waiting_window=active_by_status.get(RunStatus.WAITING_WINDOW, 0),
        total=sum(active_by_status.values()),
    )

    # Terminal outcomes in rolling windows.
    async def window_outcomes(cutoff: datetime) -> DashboardRunWindow:
        rows = await db.execute(
            select(RunModel.status, func.count())
            .where(
                *run_filters,
                RunModel.status.in_(TERMINAL_RUN_STATUSES),
                RunModel.finished_at.isnot(None),
                RunModel.finished_at >= cutoff,
            )
            .group_by(RunModel.status)
        )
        by_status = {status: count for status, count in rows.all()}
        return DashboardRunWindow(
            succeeded=by_status.get(RunStatus.SUCCESS, 0),
            failed=by_status.get(RunStatus.FAILED, 0),
            cancelled=by_status.get(RunStatus.CANCELLED, 0),
            total=sum(by_status.values()),
        )

    runs_24h = await window_outcomes(now - timedelta(hours=24))
    runs_window = await window_outcomes(now - timedelta(days=window_days))

    # Per-day outcomes for the activity chart, spanning the selected window.
    first_day = now.date() - timedelta(days=window_days - 1)
    day_expr = _day_bucket_expression(db)
    day_rows = await db.execute(
        select(day_expr, RunModel.status, func.count())
        .where(
            *run_filters,
            RunModel.status.in_(TERMINAL_RUN_STATUSES),
            RunModel.finished_at.isnot(None),
            RunModel.finished_at
            >= datetime(first_day.year, first_day.month, first_day.day, tzinfo=UTC),
        )
        .group_by(day_expr, RunModel.status)
    )
    buckets: dict[date, DashboardRunDay] = {
        first_day + timedelta(days=offset): DashboardRunDay(day=first_day + timedelta(days=offset))
        for offset in range(window_days)
    }
    field_by_status = {
        RunStatus.SUCCESS: "succeeded",
        RunStatus.FAILED: "failed",
        RunStatus.CANCELLED: "cancelled",
    }
    for raw_day, status, count in day_rows.all():
        day = _coerce_day(raw_day)
        bucket = buckets.get(day) if day else None
        field = field_by_status.get(status)
        if bucket is not None and field is not None:
            setattr(bucket, field, count)

    window_start = datetime(first_day.year, first_day.month, first_day.day, tzinfo=UTC)
    percentiles = await _duration_percentiles(
        db,
        day_expr,
        (
            *run_filters,
            RunModel.status == RunStatus.SUCCESS,
            RunModel.finished_at.isnot(None),
            RunModel.finished_at >= window_start,
            RunModel.started_at.isnot(None),
        ),
    )
    for day, (p50, p95) in percentiles.items():
        bucket = buckets.get(day)
        if bucket is not None:
            # Clamped, like the approval age below. ``started_at`` is stamped
            # by the worker and ``finished_at`` by the API process, so a little
            # clock skew can make a sub-second run finish "before" it started.
            # These are assigned onto an already-built model, which does not
            # re-run the ``ge=0`` validator, so a negative would ship as-is and
            # the chart would draw a median below the axis.
            bucket.duration_p50_seconds = max(p50, 0.0)
            bucket.duration_p95_seconds = max(p95, 0.0)

    run_activity = [buckets[day] for day in sorted(buckets)]

    # Approvals awaiting a decision.
    approval_filters = (
        ApprovalRequestModel.status == ApprovalStatus.PENDING,
        org_read_filter(ApprovalRequestModel, org),
    )
    pending_approvals = await _count(db, ApprovalRequestModel, *approval_filters)

    # Approvals whose authored timeout elapses soon. The approval_timeouts
    # maintenance job decides them for the approver once the deadline passes.
    # It does record that — an ERROR run event, and an APPROVAL_EXPIRED
    # notification where one is configured — but both land after the fact, so
    # this list is the warning that arrives while a decision is still possible.
    # Deadline arithmetic mirrors that job's portable epoch expression.
    deadline_epoch = cast(extract("epoch", ApprovalRequestModel.requested_at), Integer) + cast(
        ApprovalRequestModel.timeout_seconds, Integer
    )
    expiring_result = await db.execute(
        select(ApprovalRequestModel, RunModel.name, RunModel.flow_name)
        .join(RunModel, ApprovalRequestModel.run_id == RunModel.id)
        .where(
            *approval_filters,
            # The run has to still exist: a pending approval on a soft-deleted
            # run would render a row linking to a page that 404s.
            RunModel.deleted_at.is_(None),
            ApprovalRequestModel.timeout_seconds.isnot(None),
            # Bounded at both ends. Without the lower bound, an approval whose
            # deadline has already passed still satisfies "within 24 hours" and
            # is listed under "Expiring soon" reading "expires 6 hours ago" —
            # which happens exactly when the approval_timeouts job is failing,
            # the moment the list most needs to be trustworthy.
            deadline_epoch >= int(now.timestamp()),
            deadline_epoch <= int((now + EXPIRING_APPROVAL_HORIZON).timestamp()),
        )
        .order_by(deadline_epoch.asc())
        .limit(ATTENTION_LIMIT)
    )
    expiring_approvals = [
        DashboardApproval(
            id=approval.id,
            run_id=approval.run_id,
            run_name=run_name,
            flow_name=flow_name,
            title=approval.title,
            requested_at=approval.requested_at,
            expires_at=_approval_deadline(approval.requested_at, approval.timeout_seconds),
        )
        for approval, run_name, flow_name in expiring_result.all()
    ]

    # Schedules about to fire: what is going to happen next, not what already did.
    upcoming_result = await db.execute(
        select(ScheduleModel)
        .where(
            ScheduleModel.deleted_at.is_(None),
            org_read_filter(ScheduleModel, org),
            ScheduleModel.status == ScheduleStatus.ACTIVE,
            ScheduleModel.next_run_at.isnot(None),
            ScheduleModel.next_run_at >= now,
            ScheduleModel.next_run_at <= now + UPCOMING_RUN_HORIZON,
        )
        .order_by(ScheduleModel.next_run_at.asc())
        .limit(ATTENTION_LIMIT)
    )
    upcoming_runs = [
        DashboardUpcomingRun(
            id=schedule.id,
            name=schedule.name,
            flow_id=schedule.flow_id,
            flow_name=schedule.flow_name,
            next_run_at=schedule.next_run_at,
            schedule_type=schedule.schedule_type,
        )
        for schedule in upcoming_result.scalars().all()
        if schedule.next_run_at is not None
    ]

    # Active resource counts. Schedules and webhooks also split out the
    # "actually able to fire" subset.
    schedule_rows = await db.execute(
        select(ScheduleModel.status, func.count())
        .where(ScheduleModel.deleted_at.is_(None), org_read_filter(ScheduleModel, org))
        .group_by(ScheduleModel.status)
    )
    schedules_by_status = {status: count for status, count in schedule_rows.all()}
    webhook_rows = await db.execute(
        select(WebhookEndpoint.enabled, func.count())
        .where(WebhookEndpoint.deleted_at.is_(None), org_read_filter(WebhookEndpoint, org))
        .group_by(WebhookEndpoint.enabled)
    )
    webhooks_by_enabled = {enabled: count for enabled, count in webhook_rows.all()}
    resources = DashboardResourceCounts(
        flows=await _count(
            db,
            FlowDefinition,
            FlowDefinition.deleted_at.is_(None),
            org_read_filter(FlowDefinition, org),
        ),
        devices=await _count(db, Device, Device.deleted_at.is_(None), org_read_filter(Device, org)),
        sites=await _count(db, Site, Site.deleted_at.is_(None), org_read_filter(Site, org)),
        schedules=sum(schedules_by_status.values()),
        schedules_active=schedules_by_status.get(ScheduleStatus.ACTIVE, 0),
        webhooks=sum(webhooks_by_enabled.values()),
        webhooks_enabled=webhooks_by_enabled.get(True, 0),
        secrets=await _count(db, Secret, org_read_filter(Secret, org)),
        variables=await _count(
            db, Variable, Variable.deleted_at.is_(None), org_read_filter(Variable, org)
        ),
        git_repositories=await _count(
            db,
            GitRepository,
            GitRepository.deleted_at.is_(None),
            org_read_filter(GitRepository, org),
        ),
    )

    # Most recently created runs.
    recent_result = await db.execute(
        select(RunModel)
        .where(*run_filters)
        .order_by(RunModel.created_at.desc())
        .limit(RECENT_RUNS_LIMIT)
    )
    recent_runs = [DashboardRecentRun.model_validate(run) for run in recent_result.scalars().all()]

    return _OrgStatsSnapshot(
        expires_at_monotonic=time.monotonic() + ORG_STATS_TTL_SECONDS,
        generated_at=now,
        active_runs=active_runs,
        runs_24h=runs_24h,
        runs_window=runs_window,
        run_activity=run_activity,
        pending_approvals=pending_approvals,
        expiring_approvals=expiring_approvals,
        upcoming_runs=upcoming_runs,
        resources=resources,
        recent_runs=recent_runs,
    )


async def _cached_org_stats(
    db: AsyncSession, org: OrgContext, window_days: int, now: datetime
) -> _OrgStatsSnapshot:
    """Return a fresh-enough snapshot for this organization and window.

    Concurrent misses are allowed to race and recompute: the lock guards the
    dictionary, not the queries. Holding it across the aggregate would turn a
    shared cache into a global bottleneck the moment two organizations polled
    at once, and a duplicated read is cheaper than that.
    """
    # org_id alone pins the whole read scope: org_read_filter derives the
    # shared-org fallback from it, so two callers in the same org always see
    # the same set of rows.
    key = (str(org.org_id), window_days)
    async with _org_stats_lock:
        cached = _org_stats_cache.get(key)
        if cached is not None and cached.expires_at_monotonic > time.monotonic():
            return cached

    snapshot = await _org_stats(db, org, window_days, now)

    async with _org_stats_lock:
        _org_stats_cache[key] = snapshot
        # Expired entries would otherwise accumulate one per (org, window)
        # pair forever; the window is caller-supplied, so that is unbounded.
        if len(_org_stats_cache) > 1:
            monotonic_now = time.monotonic()
            for stale_key in [
                k
                for k, v in _org_stats_cache.items()
                if v.expires_at_monotonic <= monotonic_now and k != key
            ]:
                del _org_stats_cache[stale_key]
    return snapshot


@router.get(
    "/stats",
    response_model=DashboardStats,
    responses=AUTH_ERROR_RESPONSES,
    summary="Platform overview for the Home page",
)
async def get_dashboard_stats(
    org: CurrentOrg,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    # Annotated (not `= Query(...)`) so the Python default is a real int:
    # these handlers are also called directly by the test suite.
    window_days: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_WINDOW_DAYS,
            description="Length of the trailing window driving runs_window and run_activity",
        ),
    ] = DEFAULT_WINDOW_DAYS,
) -> DashboardStats:
    """Return the aggregated platform snapshot for the caller's organization.

    Everything here is viewer-visible through the individual list endpoints;
    this endpoint only folds those figures into one response so the Home page
    loads with a single request. Every figure follows the list endpoints'
    scoping — active org plus the designated shared org — so nothing on this
    response reaches past the caller's own tenant.

    ``my_work`` narrows to the calling principal: their own runs (matched on
    the actor recorded at run creation) and, when their role permits it, the
    approvals they may decide.
    """
    now = datetime.now(UTC)
    run_filters = (RunModel.deleted_at.is_(None), org_read_filter(RunModel, org))
    org_stats = await _cached_org_stats(db, org, window_days, now)
    pending_approvals = org_stats.pending_approvals

    # The caller's own work. Runs record the actor as username (falling back
    # to the subject), so match either; runs started by a schedule or webhook
    # carry their own sentinel actor and are nobody's personal work.
    actor_values = [value for value in (principal.username, principal.sub) if value]
    my_run_filters = (*run_filters, RunModel.created_by.in_(actor_values))
    my_active_runs = await _count(
        db, RunModel, *my_run_filters, RunModel.status.in_(IN_FLIGHT_RUN_STATUSES)
    )
    my_failed_runs = await _count(
        db,
        RunModel,
        *my_run_filters,
        RunModel.status == RunStatus.FAILED,
        RunModel.finished_at.isnot(None),
        RunModel.finished_at >= now - timedelta(days=window_days),
    )
    my_recent_result = await db.execute(
        select(RunModel)
        .where(*my_run_filters)
        .order_by(RunModel.created_at.desc())
        .limit(ATTENTION_LIMIT)
    )
    can_approve = "approver" in effective_org_roles(principal, org)
    my_work = DashboardMyWork(
        can_approve=can_approve,
        pending_approvals=pending_approvals if can_approve else 0,
        active_runs=my_active_runs,
        failed_runs=my_failed_runs,
        recent_runs=[
            DashboardRecentRun.model_validate(run) for run in my_recent_result.scalars().all()
        ],
    )

    return DashboardStats(
        window_days=window_days,
        active_runs=org_stats.active_runs,
        runs_24h=org_stats.runs_24h,
        runs_window=org_stats.runs_window,
        run_activity=org_stats.run_activity,
        my_work=my_work,
        expiring_approvals=org_stats.expiring_approvals,
        upcoming_runs=org_stats.upcoming_runs,
        pending_approvals=org_stats.pending_approvals,
        resources=org_stats.resources,
        recent_runs=org_stats.recent_runs,
        # The snapshot's own generation time, not this request's: the page
        # renders this as "last refreshed", and it must not claim data is
        # fresher than the cache that produced it.
        generated_at=org_stats.generated_at,
    )


# =============================================================================
# Organization health (the caller's own organization; org admins only)
# =============================================================================

#: How many scheduler polls an active schedule may sit past its due time before
#: the Home page calls it overdue. The scheduler claims at most 25 due
#: schedules per poll, so being briefly late is ordinary; this is the point at
#: which "the poll has not reached it yet" stops being a plausible explanation.
#: Expressed as a multiple rather than a fixed duration so a deployment that
#: slows its poll interval down does not start reporting false alarms.
SCHEDULE_OVERDUE_POLL_MULTIPLE = 20

#: Membership roles that can decide an approval, derived from the same role
#: expansion the authorization path uses. Hard-coding {"admin", "approver"}
#: here would drift the moment a role gains the capability.
APPROVER_ORG_ROLES = frozenset(
    role for role, expansion in ORG_ROLE_EXPANSION.items() if "approver" in expansion
)

#: Membership roles that can administer the organization.
ADMIN_ORG_ROLES = frozenset(
    role for role, expansion in ORG_ROLE_EXPANSION.items() if "admin" in expansion
)

#: Actors recorded on runs that no person started by hand: ``webhook`` from
#: ``services/webhooks.py``, ``flow`` from a parent flow's ``flow.run`` step,
#: and the bootstrap actor. A schedule-triggered run records no actor at all,
#: so NULL counts as automation too and is handled separately in SQL.
AUTOMATION_RUN_ACTORS = frozenset({"webhook", "flow", BOOTSTRAP_ACTOR})

#: People listed in the busiest-actors table.
BUSIEST_ACTOR_LIMIT = 5


async def _org_members(db: AsyncSession, org: OrgContext, cutoff: datetime) -> OrgHealthMembers:
    """Count members by what their role lets them do, and by whether they show up.

    Joined to ``users`` and restricted to active accounts: a deactivated
    approver cannot sign in, so counting them would report coverage the
    organization does not have.

    Grouped rather than fetched: an organization's membership can be large, and
    nothing here needs the rows themselves. Roles are a short, closed set, so
    folding the group counts in Python costs nothing.
    """
    rows = await db.execute(
        select(
            OrgMembership.role,
            func.count(),
            func.sum(case((User.last_login_at.is_(None), 1), else_=0)),
            func.sum(case((User.last_login_at >= cutoff, 1), else_=0)),
        )
        .join(User, User.id == OrgMembership.user_id)
        .where(OrgMembership.org_id == org.org_id, User.is_active.is_(True))
        .group_by(OrgMembership.role)
    )
    total = admins = approvers = never_signed_in = signed_in_recently = 0
    for role, count, never, recent in rows.all():
        total += count
        never_signed_in += int(never or 0)
        signed_in_recently += int(recent or 0)
        if role in ADMIN_ORG_ROLES:
            admins += count
        if role in APPROVER_ORG_ROLES:
            approvers += count
    return OrgHealthMembers(
        total=total,
        admins=admins,
        approvers=approvers,
        signed_in_recently=signed_in_recently,
        # Everyone who is neither brand new nor recently seen. Derived rather
        # than queried so the three buckets always sum to the total.
        dormant=total - never_signed_in - signed_in_recently,
        never_signed_in=never_signed_in,
    )


async def _org_activity(db: AsyncSession, org: OrgContext, cutoff: datetime) -> OrgHealthActivity:
    """Who ran what in this organization, and how much of it nobody had to start.

    Runs record their actor as a username (falling back to the subject), and
    automation records a sentinel instead — or, for a schedule, nothing at all.
    Splitting on that is what separates "the platform is doing the work" from
    "people are still doing it by hand", which is the question an admin asks
    when they want to know whether automating anything paid off.

    Counted from run creation, not completion: a run that is still going is
    activity, and waiting for it to finish would make the window lie.
    """
    window = (
        RunModel.deleted_at.is_(None),
        org_filter(RunModel, org),
        RunModel.created_at >= cutoff,
    )
    is_automation = or_(
        RunModel.created_by.is_(None),
        RunModel.created_by.in_(AUTOMATION_RUN_ACTORS),
    )

    totals = (
        await db.execute(
            select(
                func.sum(case((is_automation, 1), else_=0)),
                func.sum(case((is_automation, 0), else_=1)),
                func.count(func.distinct(case((is_automation, None), else_=RunModel.created_by))),
            ).where(*window)
        )
    ).one()

    busiest = await db.execute(
        select(
            RunModel.created_by,
            func.count(),
            func.sum(case((RunModel.status == RunStatus.FAILED, 1), else_=0)),
        )
        .where(*window, ~is_automation)
        .group_by(RunModel.created_by)
        .order_by(func.count().desc())
        .limit(BUSIEST_ACTOR_LIMIT)
    )
    return OrgHealthActivity(
        runs_by_automation=int(totals[0] or 0),
        runs_by_people=int(totals[1] or 0),
        contributors=int(totals[2] or 0),
        busiest_actors=[
            OrgHealthActor(actor=actor, runs=int(runs or 0), failed=int(failed or 0))
            for actor, runs, failed in busiest.all()
            if actor is not None
        ],
    )


async def _org_approvals(
    db: AsyncSession, org: OrgContext, now: datetime, approvers: int
) -> OrgHealthApprovals:
    """Approval queue depth, its age, and whether anyone here can drain it."""
    row = (
        await db.execute(
            select(func.count(), func.min(ApprovalRequestModel.requested_at)).where(
                ApprovalRequestModel.status == ApprovalStatus.PENDING,
                org_filter(ApprovalRequestModel, org),
            )
        )
    ).one()
    pending, oldest = int(row[0] or 0), row[1]
    oldest_seconds: float | None = None
    if pending and oldest is not None:
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        # Clamp: a clock skew between writer and reader must not surface as a
        # negative age on the card.
        oldest_seconds = max((now - oldest).total_seconds(), 0.0)
    return OrgHealthApprovals(
        pending=pending,
        oldest_pending_seconds=oldest_seconds,
        unattended=pending > 0 and approvers == 0,
    )


async def _org_schedules(db: AsyncSession, org: OrgContext, now: datetime) -> OrgHealthSchedules:
    """Active schedules, and how many of them the scheduler has not fired."""
    grace = get_settings().schedule_poll_interval_seconds * SCHEDULE_OVERDUE_POLL_MULTIPLE
    active_filters = (
        ScheduleModel.deleted_at.is_(None),
        org_filter(ScheduleModel, org),
        ScheduleModel.status == ScheduleStatus.ACTIVE,
    )
    active = await _count(db, ScheduleModel, *active_filters)
    overdue = await _count(
        db,
        ScheduleModel,
        *active_filters,
        ScheduleModel.next_run_at.isnot(None),
        ScheduleModel.next_run_at <= now - timedelta(seconds=grace),
    )
    return OrgHealthSchedules(active=active, overdue=overdue, overdue_after_seconds=float(grace))


async def _inventory_sync_rollup(db: AsyncSession, now: datetime, *scope) -> InventorySyncHealth:
    """Roll up provider sync state over whatever set of providers ``scope`` picks.

    The only difference between the organization card and the platform card is
    that scope, so the rules live here once. Two copies of the "overdue"
    predicate would let the two cards drift into disagreeing about the same
    providers.
    """
    base = (
        InventoryProviderConfig.deleted_at.is_(None),
        InventoryProviderConfig.enabled.is_(True),
        *scope,
    )
    rows = await db.execute(
        select(InventoryProviderConfig.last_sync_status, func.count())
        .where(*base)
        .group_by(InventoryProviderConfig.last_sync_status)
    )
    by_status = {status: count for status, count in rows.all()}
    overdue = await _count(
        db,
        InventoryProviderConfig,
        *base,
        InventoryProviderConfig.sync_interval_seconds > 0,
        or_(
            InventoryProviderConfig.last_sync_status.is_(None),
            InventoryProviderConfig.last_sync_status != "running",
        ),
        InventoryProviderConfig.next_sync_at.isnot(None),
        InventoryProviderConfig.next_sync_at <= now,
    )
    return InventorySyncHealth(
        total=sum(by_status.values()),
        ok=by_status.get("ok", 0),
        failing=by_status.get("error", 0),
        partial=by_status.get("partial", 0),
        running=by_status.get("running", 0),
        never_synced=by_status.get(None, 0),
        overdue=overdue,
    )


async def _org_failing_flows(
    db: AsyncSession, org: OrgContext, now: datetime
) -> list[OrgHealthFlowFailures]:
    """Flows with the most failed runs in the last 24 hours, worst first.

    Grouped by ``(flow_id, flow_name)`` rather than name alone: the id is what
    the row links to, and it goes NULL when a flow is deleted while its runs
    keep the denormalized name. The failure count comes back beside the
    finished count so "3 of 3" and "3 of 400" do not read the same.
    """
    rows = await db.execute(
        select(
            RunModel.flow_id,
            RunModel.flow_name,
            func.count(),
            func.sum(case((RunModel.status == RunStatus.FAILED, 1), else_=0)),
        )
        .where(
            RunModel.deleted_at.is_(None),
            org_filter(RunModel, org),
            RunModel.status.in_(TERMINAL_RUN_STATUSES),
            RunModel.finished_at.isnot(None),
            RunModel.finished_at >= now - timedelta(hours=24),
        )
        .group_by(RunModel.flow_id, RunModel.flow_name)
    )
    failing = [
        OrgHealthFlowFailures(
            flow_id=flow_id,
            flow_name=flow_name,
            failed_24h=int(failed or 0),
            finished_24h=int(finished or 0),
        )
        for flow_id, flow_name, finished, failed in rows.all()
        if (failed or 0) > 0
    ]
    failing.sort(key=lambda entry: (entry.failed_24h, entry.finished_24h), reverse=True)
    return failing[:ATTENTION_LIMIT]


@router.get(
    "/org-health",
    response_model=OrgHealth,
    responses=AUTH_ERROR_RESPONSES,
    summary="Organization health for its administrators",
)
async def get_org_health(
    org: CurrentOrg,
    _principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    # Annotated, not `= Query(...)`, for the same reason as /stats: the test
    # suite calls this handler directly and needs a real int default.
    window_days: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_WINDOW_DAYS,
            description="Trailing window for the sign-in and contributor figures",
        ),
    ] = DEFAULT_WINDOW_DAYS,
) -> OrgHealth:
    """Return how this organization is doing, for the admins who run it.

    Two halves. The alarms — an approval queue nobody can decide, schedules
    that stopped firing, a provider that will not sync — are things only an
    admin can unblock, and they drive ``status``. The rest is usage: who signs
    in, who runs what, how much of the work is automated, which flows are
    failing. Neither answers the admin's question alone.

    Org-classified path on purpose, and the mirror image of the reasoning
    above ``platform_router``: on a ``/dashboard`` route the ``admin`` policy
    is satisfied by an ORGANIZATION admin, which is exactly the audience here.
    A platform admin passes too — they hold every org role — and reads the
    organization they are currently acting as, not the deployment.

    Scoped with the strict org filter rather than the read filter the rest of
    the dashboard uses: every figure here is a call to act, and shared-org rows
    are read-only from a consumer organization, so surfacing one would raise an
    alarm the reader cannot clear.

    Uncached, unlike ``/stats``: this is admin-only and polled far less often,
    so a handful of indexed counts per poll is cheaper than a cache to reason
    about.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=window_days)
    members = await _org_members(db, org, cutoff)
    activity = await _org_activity(db, org, cutoff)
    approvals = await _org_approvals(db, org, now, members.approvers)
    schedules = await _org_schedules(db, org, now)
    inventory_sync = await _inventory_sync_rollup(db, now, org_filter(InventoryProviderConfig, org))
    failing_flows = await _org_failing_flows(db, org, now)

    # Only conditions that mean work has stopped moving flip the verdict.
    # Failing flows deliberately do not: a failed run is an ordinary event, and
    # counting it here would leave every busy organization permanently flagged.
    attention = approvals.unattended or schedules.overdue > 0 or inventory_sync.failing > 0

    return OrgHealth(
        status="attention" if attention else "healthy",
        org_id=org.org_id,
        org_slug=org.org_slug,
        org_name=org.org_name,
        window_days=window_days,
        members=members,
        activity=activity,
        approvals=approvals,
        schedules=schedules,
        inventory_sync=inventory_sync,
        failing_flows=failing_flows,
        generated_at=now,
    )


# =============================================================================
# Platform health (deployment-wide; platform admins only)
# =============================================================================

# Lives outside the /dashboard prefix on purpose. /dashboard is registered in
# auth.org_scope.ORG_PREFIXES, and on an org-classified route the "admin"
# policy is satisfied by an ORGANIZATION admin — which must never be enough to
# read cross-tenant figures. A platform-classified path makes the middleware
# evaluate realm roles instead, so only a platform admin passes.
platform_router = APIRouter(prefix="/platform", tags=["dashboard"])

#: Timeouts for the out-of-process probes. Tighter than the admin-triggered
#: test endpoints: a dashboard poll must not hang on an unreachable dependency.
SECRET_PROBE_TIMEOUT_SECONDS = 5.0
TASK_QUEUE_PROBE_TIMEOUT_SECONDS = 5.0

#: Most threads the secret-backend health checks may occupy, in their own pool.
#:
#: ``asyncio.wait_for`` cancels the await, not the thread: a synchronous check
#: that has hung on a dead backend keeps running after the timeout fires, and
#: its worker is gone until the call returns. On the default executor — which
#: ``asyncio.to_thread`` uses, and which the rest of the process shares — a
#: backend that hangs on every 30s refresh would leak a worker each time until
#: unrelated ``to_thread`` calls started queueing behind it. Two bounds contain
#: that: a backend whose check still runs gets no second one (see
#: ``_secret_probes_running``), so it holds one thread however often the page
#: refreshes, and this pool caps the total. The cap is far above the number of
#: backends a deployment has, because a check that waits for a thread spends its
#: timeout waiting and reports a working backend as unhealthy. Threads are only
#: started when needed.
SECRET_PROBE_MAX_THREADS = 32

#: The check now running per backend id, with the client it runs on. A check
#: that has outlived its timeout is waited for again instead of being doubled.
#: An entry leaves when its check ends: keeping the client of a deleted backend
#: would keep what it holds, such as Bitwarden's unlocked command-line process.
#: Checks end on their own threads, hence the lock.
_secret_probes_running: dict[UUID, tuple[Any, Future[None]]] = {}
_secret_probes_lock = threading.Lock()

_secret_probe_executor: ThreadPoolExecutor | None = None


def _get_secret_probe_executor() -> ThreadPoolExecutor:
    """The probe's own thread pool, created once and never shut down.

    Shutting it down would mean waiting on exactly the hung calls it exists to
    contain, so it lives for the life of the process. Threads are daemons, so
    they do not hold up interpreter exit.
    """
    global _secret_probe_executor
    if _secret_probe_executor is None:
        _secret_probe_executor = ThreadPoolExecutor(
            max_workers=SECRET_PROBE_MAX_THREADS, thread_name_prefix="secret-probe"
        )
    return _secret_probe_executor


#: Organizations listed in the per-tenant usage table.
ORG_USAGE_LIMIT = 10

#: How long the oldest queued task may wait before the deployment is called
#: degraded. Comfortably above a normal scheduling delay, well below the point
#: an operator would notice runs are not starting.
TASK_QUEUE_STALLED_SECONDS = 120.0

#: Maintenance-job health states that mean an operator should look.
MAINTENANCE_ATTENTION_HEALTH = frozenset(
    {
        MaintenanceJobHealth.FAILED,
        MaintenanceJobHealth.OVERDUE,
        MaintenanceJobHealth.STALE_RUNNING,
    }
)


async def _probe_database(db: AsyncSession) -> PlatformSubsystem:
    """Report PostgreSQL reachability with the same SELECT 1 the /ready probe uses."""
    try:
        await db.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - exercised via a failing session in tests
        logger.warning("Platform health: database probe failed: %s", exc)
        return PlatformSubsystem(status="unhealthy", detail=str(exc))
    return PlatformSubsystem(status="healthy")


#: How long an external probe result is reused. Every open admin tab polls
#: this endpoint; without a cache each one would authenticate against the store
#: and round-trip Temporal on its own schedule. Matches the house TTL used by
#: the permission-override and org caches.
EXTERNAL_PROBE_TTL_SECONDS = 30


@dataclass(frozen=True)
class _ProbeSnapshot:
    """Cached result of the out-of-process probes, with a monotonic expiry."""

    expires_at_monotonic: float
    temporal: PlatformSubsystem
    secrets: PlatformSubsystem
    object_storage: PlatformSubsystem
    task_queue: PlatformTaskQueue


_probe_snapshot: _ProbeSnapshot | None = None
_probe_refresh_lock = asyncio.Lock()


def reset_probe_cache() -> None:
    """Drop the cached probe snapshot (tests, and after config changes)."""
    global _probe_snapshot
    _probe_snapshot = None


async def _probe_temporal(request: Request) -> PlatformSubsystem:
    """Report Temporal reachability using the client pre-warmed at startup.

    Deliberately does not reconnect the way ``/ready`` does: this is a
    dashboard poll, not a liveness gate, so a missing client is reported as
    unhealthy rather than triggering connection attempts on every refresh.
    """
    client = getattr(request.app.state, "temporal_client", None)
    if client is None:
        return PlatformSubsystem(status="unhealthy", detail="Temporal client not initialized")
    try:
        await client.service_client.check_health()
    except Exception as exc:
        logger.warning("Platform health: Temporal probe failed: %s", exc)
        return PlatformSubsystem(status="unhealthy", detail=str(exc))
    return PlatformSubsystem(status="healthy")


def _start_secret_probe(backend_id: UUID, client: Any) -> Future[None]:
    """The running health check of ``client``, started unless one still runs.

    A plugin's optional ``check_health()`` answers whether secrets can be read
    now. ``test()`` is the fallback: it proves the configured credentials, which
    can mean signing in afresh (Bitwarden restarts its command-line process) on
    the very client that real reads use, too slow and too disruptive to repeat
    every 30 seconds.
    """
    with _secret_probes_lock:
        running = _secret_probes_running.get(backend_id)
        if running is not None and running[0] is client and not running[1].done():
            return running[1]
        check = getattr(client, "check_health", None) or client.test
        future = _get_secret_probe_executor().submit(check)
        _secret_probes_running[backend_id] = (client, future)

    def forget(ended: Future[None]) -> None:
        with _secret_probes_lock:
            # A newer check, on a client built since, may have taken the place.
            current = _secret_probes_running.get(backend_id)
            if current is not None and current[1] is ended:
                del _secret_probes_running[backend_id]

    # Outside the lock: a check that has already ended calls back right here.
    future.add_done_callback(forget)
    return future


async def _probe_secret_backends(db: AsyncSession) -> PlatformSubsystem:
    """Check that the enabled secret backends answer their own self-test.

    Read-only, and light where the plugin offers it (see
    :func:`_start_secret_probe`). Blocking network I/O, so it runs in a thread
    with a tighter timeout than the admin-triggered test endpoint uses — a
    dashboard poll must not hang on an unreachable backend.
    """
    from ..services.secret_clients import get_backend_client_for

    result = await db.execute(select(SecretBackend).where(SecretBackend.enabled.is_(True)))
    backends = list(result.scalars().all())
    if not backends:
        return PlatformSubsystem(status="unhealthy", detail="No secret backend is enabled")

    # Client construction reads the database, so it stays sequential — an
    # AsyncSession is not safe to share across concurrent tasks.
    failures: list[str] = []
    clients: list[tuple[SecretBackend, Any]] = []
    for backend in backends:
        try:
            client = await get_backend_client_for(db, backend)
        except Exception as exc:
            failures.append(f"{backend.tag}: {exc}")
            continue
        if client is None:
            failures.append(f"{backend.tag}: client could not be initialized")
            continue
        clients.append((backend, client))

    # The self-tests are independent network calls, and this whole probe runs
    # while the refresh lock is held. Sequentially, N unreachable backends cost
    # N timeouts and every concurrent platform-health request waits behind all
    # of them; gathered, the wait is one timeout regardless of N.
    async def probe(backend: SecretBackend, client: Any) -> None:
        await asyncio.wait_for(
            asyncio.wrap_future(_start_secret_probe(backend.id, client)),
            timeout=SECRET_PROBE_TIMEOUT_SECONDS,
        )

    outcomes = await asyncio.gather(
        *(probe(backend, client) for backend, client in clients), return_exceptions=True
    )
    for (backend, _), outcome in zip(clients, outcomes, strict=True):
        if isinstance(outcome, TimeoutError):
            failures.append(f"{backend.tag}: timed out")
        elif isinstance(outcome, BaseException):
            failures.append(f"{backend.tag}: {outcome}")

    if failures:
        # Semgrep FP: logs backend tags and probe error text — never secret values.
        logger.warning(  # nosemgrep
            "Platform health: secret backend probe failed: %s", "; ".join(failures)
        )
        return PlatformSubsystem(status="unhealthy", detail="; ".join(failures)[:300])
    return PlatformSubsystem(status="healthy")


async def _probe_object_storage() -> PlatformSubsystem:
    """Check the object-storage endpoint answers at all.

    Deliberately a bare endpoint probe rather than a per-repository bucket
    test: repository tests are org-scoped, may resolve secrets, and the
    admin-facing one stamps ``last_connected_at`` — none of which belongs on
    a polled read.
    """
    settings = get_settings()
    endpoint = settings.s3_endpoint_url
    if not endpoint:
        return PlatformSubsystem(status="unhealthy", detail="No object storage endpoint configured")
    from .repositories import _probe_s3_endpoint

    try:
        reachable = await _probe_s3_endpoint(endpoint)
    except Exception as exc:  # pragma: no cover - the probe swallows its own errors
        logger.warning("Platform health: object storage probe failed: %s", exc)
        return PlatformSubsystem(status="unhealthy", detail=str(exc)[:300])
    if not reachable:
        return PlatformSubsystem(status="unhealthy", detail=f"No response from {endpoint}")
    return PlatformSubsystem(status="healthy")


async def _probe_task_queue(request: Request) -> PlatformTaskQueue:
    """Describe the shared Temporal task queue's backlog.

    Worker count says who is listening; backlog says whether they are keeping
    up, which is the number that actually predicts an incident. Workflow and
    activity tasks are separate queues server-side and need a call each.
    """
    settings = get_settings()
    queue_name = settings.temporal_task_queue
    client = getattr(request.app.state, "temporal_client", None)
    if client is None:
        return PlatformTaskQueue(name=queue_name, reachable=False)

    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest

    async def describe(queue_type: TaskQueueType.ValueType):
        return await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(
                namespace=settings.temporal_namespace,
                task_queue=TaskQueue(name=queue_name),
                task_queue_type=queue_type,
                report_stats=True,
            ),
            timeout=timedelta(seconds=TASK_QUEUE_PROBE_TIMEOUT_SECONDS),
        )

    try:
        workflow_response = await describe(TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW)
        activity_response = await describe(TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY)
    except Exception as exc:
        logger.warning("Platform health: task queue probe failed: %s", exc)
        return PlatformTaskQueue(name=queue_name, reachable=False)

    def backlog(response) -> tuple[int, float]:
        if not response.HasField("stats"):
            return 0, 0.0
        stats = response.stats
        return (
            stats.approximate_backlog_count,
            stats.approximate_backlog_age.ToTimedelta().total_seconds(),
        )

    workflow_backlog, workflow_age = backlog(workflow_response)
    activity_backlog, activity_age = backlog(activity_response)
    return PlatformTaskQueue(
        name=queue_name,
        reachable=True,
        workflow_backlog=workflow_backlog,
        activity_backlog=activity_backlog,
        oldest_backlog_seconds=max(workflow_age, activity_age),
        workflow_pollers=len(workflow_response.pollers),
    )


async def _external_probes(request: Request, db: AsyncSession) -> _ProbeSnapshot:
    """Run the out-of-process probes, reusing a recent result when there is one.

    A failed refresh does not clobber a good snapshot outright — it replaces
    it with the failure it just observed, which is the point — but a refresh
    that raises leaves the previous snapshot in place rather than 500ing the
    whole dashboard.
    """
    global _probe_snapshot
    now = time.monotonic()
    snapshot = _probe_snapshot
    if snapshot is not None and snapshot.expires_at_monotonic > now:
        return snapshot

    async with _probe_refresh_lock:
        # Another request may have refreshed while this one waited.
        snapshot = _probe_snapshot
        if snapshot is not None and snapshot.expires_at_monotonic > time.monotonic():
            return snapshot
        try:
            temporal, secrets, object_storage, task_queue = await asyncio.gather(
                _probe_temporal(request),
                _probe_secret_backends(db),
                _probe_object_storage(),
                _probe_task_queue(request),
            )
        except Exception:
            logger.exception("Platform health: probe refresh failed")
            if snapshot is not None:
                return snapshot
            raise
        _probe_snapshot = _ProbeSnapshot(
            expires_at_monotonic=time.monotonic() + EXTERNAL_PROBE_TTL_SECONDS,
            temporal=temporal,
            secrets=secrets,
            object_storage=object_storage,
            task_queue=task_queue,
        )
        return _probe_snapshot


async def _inventory_sync_health(db: AsyncSession, now: datetime) -> InventorySyncHealth:
    """Roll up external inventory provider sync state across every tenant.

    UNSCOPED: the session guard constrains every ORM select to the active org,
    so spanning tenants has to leave that scope deliberately. No extra scope
    criteria, so the rollup covers every provider on the deployment.
    """
    token = current_org_id.set(UNSCOPED)
    try:
        return await _inventory_sync_rollup(db, now)
    finally:
        current_org_id.reset(token)


async def _org_usage(db: AsyncSession, now: datetime) -> list[PlatformOrgUsage]:
    """Per-organization run activity, busiest first.

    Organization names are disclosed here, unlike the counts-only figures
    elsewhere in this response: a platform admin can already enumerate every
    organization through GET /orgs, so naming them adds no reach. Individual
    run, flow, and resource names still never cross the boundary.
    """
    token = current_org_id.set(UNSCOPED)
    try:
        active_rows = await db.execute(
            select(RunModel.org_id, func.count())
            .where(
                RunModel.deleted_at.is_(None),
                RunModel.status.in_(IN_FLIGHT_RUN_STATUSES),
            )
            .group_by(RunModel.org_id)
        )
        active_by_org = {org_id: count for org_id, count in active_rows.all()}
        failed_rows = await db.execute(
            select(RunModel.org_id, func.count())
            .where(
                RunModel.deleted_at.is_(None),
                RunModel.status == RunStatus.FAILED,
                RunModel.finished_at.isnot(None),
                RunModel.finished_at >= now - timedelta(hours=24),
            )
            .group_by(RunModel.org_id)
        )
        failed_by_org = {org_id: count for org_id, count in failed_rows.all()}
        # Columns, not ORM instances: this runs on every platform-health
        # request (it is not behind the probe cache), and all that survives
        # the sort below is ten rows.
        orgs = (
            await db.execute(
                select(
                    Organization.id,
                    Organization.slug,
                    Organization.name,
                    Organization.is_active,
                )
            )
        ).all()
    finally:
        current_org_id.reset(token)

    usage = [
        PlatformOrgUsage(
            org_id=org.id,
            slug=org.slug,
            name=org.name,
            is_active=org.is_active,
            active_runs=active_by_org.get(org.id, 0),
            failed_24h=failed_by_org.get(org.id, 0),
        )
        for org in orgs
    ]
    usage.sort(key=lambda entry: (entry.active_runs, entry.failed_24h), reverse=True)
    return usage[:ORG_USAGE_LIMIT]


async def _cross_org_run_load(db: AsyncSession, now: datetime) -> PlatformRunLoad:
    """Count runs across every tenant.

    Runs UNSCOPED: the session guard in ``tenancy_orm`` constrains every ORM
    SELECT — aggregates included — to the active org, so a platform-wide
    count has to leave that scope deliberately. Only counts are produced; no
    tenant's run, flow, or organization names cross the boundary.
    """
    token = current_org_id.set(UNSCOPED)
    try:
        active = await db.scalar(
            select(func.count())
            .select_from(RunModel)
            .where(RunModel.deleted_at.is_(None), RunModel.status.in_(IN_FLIGHT_RUN_STATUSES))
        )
        cutoff = now - timedelta(hours=24)
        rows = await db.execute(
            select(RunModel.status, func.count())
            .where(
                RunModel.deleted_at.is_(None),
                RunModel.status.in_([RunStatus.SUCCESS, RunStatus.FAILED]),
                RunModel.finished_at.isnot(None),
                RunModel.finished_at >= cutoff,
            )
            .group_by(RunModel.status)
        )
        by_status = {status: count for status, count in rows.all()}
    finally:
        current_org_id.reset(token)

    return PlatformRunLoad(
        active_runs=active or 0,
        succeeded_24h=by_status.get(RunStatus.SUCCESS, 0),
        failed_24h=by_status.get(RunStatus.FAILED, 0),
    )


@platform_router.get(
    "/health",
    response_model=PlatformHealth,
    responses=AUTH_ERROR_RESPONSES,
    summary="Deployment-wide health snapshot",
)
async def get_platform_health(
    request: Request,
    _principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformHealth:
    """Return infrastructure and fleet health for the whole deployment.

    Platform admins only. Everything here spans organizations: subsystem
    reachability, the worker fleet, the maintenance-job registry, the tenant
    directory, and cross-tenant run load as bare counts.
    """
    now = datetime.now(UTC)

    # The out-of-process probes are cached and shared across polling admins;
    # the database probe is local and cheap enough to run every time.
    probes = await _external_probes(request, db)
    subsystems = PlatformSubsystems(
        database=await _probe_database(db),
        temporal=probes.temporal,
        secrets=probes.secrets,
        object_storage=probes.object_storage,
    )

    # Worker fleet (worker_heartbeats is platform-global: no org scoping).
    stale_cutoff = now - timedelta(seconds=get_settings().worker_heartbeat_stale_seconds)
    heartbeats = await db.execute(select(WorkerHeartbeat))
    offered_handlers = api_handler_ids()
    online = stale = assigned_runs = 0
    out_of_step: list[str] = []
    for heartbeat in heartbeats.scalars().all():
        last_seen = heartbeat.last_seen_at
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        if last_seen < stale_cutoff:
            stale += 1
            continue
        online += 1
        assigned_runs += heartbeat.assigned_runs or 0
        # Only workers that are there: a stale row says nothing about what
        # runs steps now, and it is already counted above.
        build = worker_build_status(
            heartbeat.version,
            heartbeat.build_commit,
            heartbeat.handlers_json,
            offered=offered_handlers,
        )
        if not build.in_step:
            out_of_step.append(heartbeat.worker_id)
    workers = PlatformWorkers(
        online=online,
        stale=stale,
        total=online + stale,
        assigned_runs=assigned_runs,
        out_of_step=sorted(out_of_step),
    )

    # Maintenance-job registry rollup.
    states = await list_job_states(db, now=now)
    by_health: dict[MaintenanceJobHealth, int] = {}
    attention: list[str] = []
    for state in states:
        by_health[state.health] = by_health.get(state.health, 0) + 1
        if state.health in MAINTENANCE_ATTENTION_HEALTH:
            attention.append(state.name)
    maintenance = PlatformMaintenance(
        total=len(states),
        healthy=by_health.get(MaintenanceJobHealth.HEALTHY, 0),
        running=by_health.get(MaintenanceJobHealth.RUNNING, 0),
        failed=by_health.get(MaintenanceJobHealth.FAILED, 0),
        overdue=by_health.get(MaintenanceJobHealth.OVERDUE, 0),
        stale_running=by_health.get(MaintenanceJobHealth.STALE_RUNNING, 0),
        disabled=by_health.get(MaintenanceJobHealth.DISABLED, 0),
        never_run=by_health.get(MaintenanceJobHealth.NEVER_RUN, 0),
        attention=sorted(attention),
    )

    # Tenant directory (organizations is platform-global).
    org_rows = await db.execute(
        select(Organization.is_active, func.count()).group_by(Organization.is_active)
    )
    orgs_by_active = {is_active: count for is_active, count in org_rows.all()}
    organizations = PlatformOrganizations(
        total=sum(orgs_by_active.values()), active=orgs_by_active.get(True, 0)
    )

    runs = await _cross_org_run_load(db, now)
    inventory_sync = await _inventory_sync_health(db, now)
    organizations_usage = await _org_usage(db, now)

    # A deployment nobody has deployed a worker to yet is not "degraded" — it
    # is unused. Workers that were there and went away are the real signal.
    workers_lost = workers.online == 0 and workers.total > 0
    # Depth alone does not distinguish busy from stuck: a backlog of 500 being
    # chewed through in seconds is healthy, a backlog of 3 that has sat for ten
    # minutes is not. Age is the discriminator, so it is what gates the verdict.
    queue_stalled = probes.task_queue.oldest_backlog_seconds >= TASK_QUEUE_STALLED_SECONDS
    degraded = (
        maintenance.attention
        or workers_lost
        or workers.out_of_step
        or inventory_sync.failing > 0
        or not probes.task_queue.reachable
        or queue_stalled
    )
    unhealthy_subsystem = any(
        part.status == "unhealthy"
        for part in (
            subsystems.database,
            subsystems.temporal,
            subsystems.secrets,
            subsystems.object_storage,
        )
    )
    if unhealthy_subsystem:
        status = "unhealthy"
    elif degraded:
        status = "degraded"
    else:
        status = "healthy"

    return PlatformHealth(
        status=status,
        subsystems=subsystems,
        workers=workers,
        maintenance=maintenance,
        organizations=organizations,
        runs=runs,
        task_queue=probes.task_queue,
        inventory_sync=inventory_sync,
        organizations_usage=organizations_usage,
        generated_at=now,
    )
