# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run management endpoints."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, array as pg_array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core import ApprovalStatus, RunStatus, StepStatus, get_settings
from packages.core.enums import (
    ArtifactKind,
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    EventKind,
    MonitorStatus,
    NotificationEvent,
    RunTriggerSource,
)
from packages.core.time_window import TimeWindowError, normalize_time_window

from ..audit import emit_audit_log, emit_audit_log_now, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal, lookup_permission
from ..auth.access_audit import record_access_denied
from ..auth.org_resolution import effective_org_roles
from ..auth.principal import Principal
from ..auth.step_up import step_up_challenge, step_up_refusal
from ..db import async_session_factory, get_db
from ..models import (
    ApprovalRequest as ApprovalRequestModel,
    FlowDefinition,
    Monitor as MonitorModel,
    Run as RunModel,
    RunArtifact as RunArtifactModel,
    RunEvent as RunEventModel,
    RunTarget as RunTargetModel,
    StepRun as StepRunModel,
    WebhookDelivery as WebhookDeliveryModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ApprovalDecisionRequest,
    ApprovalRequest,
    CreateRunResponse,
    ErrorDetail,
    NestedRunSummary,
    PaginatedEventsResponse,
    PauseRunRequest,
    Run,
    RunArtifact,
    RunCreate,
    RunDescendantSummary,
    RunDetail,
    RunEvent,
    RunFilterOptions,
    RunListItem,
    RunListResponse,
    RunTree,
    RunUpdate,
    RunWindowResponse,
    RunWindowStartNowRequest,
    RunWindowUpdateRequest,
    StepRun,
)
from ..services.approval_decisions import (
    approval_not_found,
    approval_not_pending,
    decide_pending_approval,
    decision_signal_payload,
    resolve_decision,
)
from ..services.notifications import build_approval_context, trigger_notification_workflow
from ..services.run_events import (
    append_run_event,
    append_run_finished_event,
    load_run_graph_states,
)
from ..services.run_input_templates import may_template_run_inputs
from ..services.run_status_sync import sync_run_status_from_temporal
from ..services.run_tokens import end_run_access
from ..services.run_tree import (
    DEFAULT_TREE_MAX_NODES,
    MAX_TREE_MAX_NODES,
    load_descendant_summaries,
    load_run_tree,
)
from ..services.run_windows import (
    describe_wait,
    load_waiting_windows,
    lock_run,
    pending_window_waits,
    request_start_now,
    set_wait_window,
    window_wait_of,
)
from ..services.runs import create_run_from_request
from ..soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter
from ..temporal_client import get_temporal_client
from ..tenancy import OrgContext
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter
from ..utils import attachment_content_disposition, sanitize_run_artifact_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/runs", tags=["runs"])

# Fields to include in audit log snapshots
RUN_AUDIT_FIELDS = [
    "id",
    "name",
    "flow_id",
    "flow_name",
    "flow_definition_version",
    "workflow_id",
    "status",
    "schedule_id",
    "schedule_name",
]

# A step-mode change's audit entry carries the switch with the run's fields.
RUN_STEP_MODE_AUDIT_FIELDS = [*RUN_AUDIT_FIELDS, "step_mode"]

# Statuses in which a run's workflow still takes the step_mode_off signal.
_STEP_MODE_LIVE_STATUSES = (
    RunStatus.PENDING,
    RunStatus.RUNNING,
    RunStatus.PAUSED,
    RunStatus.WAITING_APPROVAL,
    RunStatus.WAITING_WINDOW,
)

# A person's pause starts its event with this; the pause route writes it.
_PERSON_PAUSE_PREFIX = "Run paused by "
# The worker marks the pause it makes before each step in step mode with this.
_STEP_MODE_PAUSE_MILESTONE = "step_mode_pause"


async def _pause_came_from_step_mode(db: AsyncSession, run: "RunModel") -> bool:
    """Whether the run's current pause is one step mode made, not a person's.

    Step mode's pauses send no run.paused, so a resume that ends one sends no
    run.resumed either. Only the newest pause counts: a person can pause a
    run in step mode, and turn step mode off while it is paused.
    """
    newest = await db.scalar(
        select(RunEventModel.attrs["milestone"].as_string())
        .where(
            RunEventModel.run_id == run.id,
            or_(
                RunEventModel.attrs["milestone"].as_string() == _STEP_MODE_PAUSE_MILESTONE,
                RunEventModel.message.startswith(_PERSON_PAUSE_PREFIX, autoescape=True),
            ),
        )
        .order_by(RunEventModel.seq.desc())
        .limit(1)
    )
    return newest == _STEP_MODE_PAUSE_MILESTONE


# The route ``run:debug`` guards; its rule is the action's, overrides included.
_RUN_DEBUG_ROUTE = ("DELETE", "/runs/{run_id}/step-mode")


def may_debug_runs(principal: Principal, org: OrgContext) -> bool:
    """Whether the caller holds ``run:debug`` in the active organization.

    Resolved through the registry from the route that action guards, so a
    change to its policy moves this with it. Says nothing of step-up; see
    :func:`_require_run_debug`.
    """
    rule = lookup_permission(*_RUN_DEBUG_ROUTE)
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    return rule.policy == "roles" and bool(
        effective_org_roles(principal, org) & rule.required_roles
    )


async def _require_run_debug(http_request: Request, principal: Principal, org: OrgContext) -> None:
    """Refuse a run in step mode unless the caller may take ``run:debug`` now.

    ``POST /runs`` itself is ``run:trigger``, so the middleware applies that
    action's rule. Step mode must pass ``run:debug``'s rule as the middleware
    would: its policy and overrides, and its step-up requirement. A refusal
    is recorded like the middleware's own.
    """
    rule = lookup_permission(*_RUN_DEBUG_ROUTE)
    roles = effective_org_roles(principal, org)
    if not may_debug_runs(principal, org):
        detail = "Starting a run in step mode needs the run:debug permission"
        await _deny_run_debug(http_request, rule, org, roles, 403, "run_step_mode", detail)
        raise HTTPException(status_code=403, detail=detail)

    if rule is None or not rule.step_up:
        return
    refusal = step_up_refusal(principal, getattr(http_request.state, "auth_method", None))
    if refusal is None:
        return
    if refusal in ("no_principal", "token"):
        detail = (
            "This action needs a fresh sign-in, which an access token or a "
            "service account cannot give"
        )
        await _deny_run_debug(http_request, rule, org, roles, 403, "step_up_token", detail)
        raise HTTPException(status_code=403, detail=detail)
    max_age = get_settings().step_up_max_age_seconds
    # The web app signs the user in again on this challenge and repeats the
    # request, as for any route that needs a fresh sign-in.
    raise HTTPException(
        status_code=401,
        detail="This action needs a fresh sign-in",
        headers={"WWW-Authenticate": step_up_challenge(max_age)},
    )


async def _deny_run_debug(
    http_request: Request,
    rule: Any,
    org: OrgContext,
    roles: frozenset[str],
    status_code: int,
    reason: str,
    detail: str,
) -> None:
    """Record a refused step-mode start as the middleware records its refusals."""
    await record_access_denied(
        http_request,
        rule,
        status_code=status_code,
        reason=reason,
        detail=detail,
        org_id=org.org_id,
        required_roles=rule.required_roles if rule is not None else (),
        effective_roles=roles,
        session_factory=async_session_factory,
    )


# Sentinel ``created_by`` value set by the webhook trigger path
# (services/webhooks.py); subflow runs are recognized by their parent link.
WEBHOOK_CREATED_BY = "webhook"

# Trigger-kind predicates classifying how a run was started, mirroring how the
# UI renders the "Triggered By" column (parent run link > webhook > schedule >
# manual). Keys double as the public ``triggered_by`` filter tokens; insertion
# order is the display order for filter options.
TRIGGER_KIND_FILTERS = {
    "manual": and_(
        RunModel.parent_run_id.is_(None),
        RunModel.schedule_name.is_(None),
        or_(RunModel.created_by.is_(None), RunModel.created_by != WEBHOOK_CREATED_BY),
    ),
    "schedule": and_(
        RunModel.parent_run_id.is_(None),
        RunModel.schedule_name.isnot(None),
    ),
    "webhook": and_(
        RunModel.parent_run_id.is_(None),
        RunModel.created_by == WEBHOOK_CREATED_BY,
    ),
    "subflow": RunModel.parent_run_id.isnot(None),
}
MAX_FLOW_NAME_FILTER_OPTIONS = 500


def _run_target_filter(provider_id: Any, external_id: Any, device_id: Any) -> Any:
    """EXISTS criterion over ``run_targets`` for the run list's ``target_*`` filters.

    ``None`` when no target filter was given. EXISTS rather than a join, so a run
    with several matching target rows is listed (and counted) once. The run
    itself stays under the caller's org filter, which is what scopes the result:
    target rows have no org of their own and only ever belong to their run.
    """
    # isinstance guards: called directly (as the tests do), an unpassed Query
    # default is the Query object itself.
    provider_value = (
        provider_id.strip() if isinstance(provider_id, str) and provider_id.strip() else None
    )
    external_value = (
        external_id.strip() if isinstance(external_id, str) and external_id.strip() else None
    )
    device_value = device_id if isinstance(device_id, UUID) else None
    if external_value is not None and provider_value is None:
        raise HTTPException(
            status_code=422,
            detail="target_external_id requires target_provider_id",
        )
    criteria = []
    if provider_value is not None:
        criteria.append(RunTargetModel.provider_id == provider_value)
    if external_value is not None:
        criteria.append(RunTargetModel.external_id == external_value)
    if device_value is not None:
        criteria.append(RunTargetModel.device_id == device_value)
    if not criteria:
        return None
    return select(RunTargetModel.id).where(RunTargetModel.run_id == RunModel.id, *criteria).exists()


def _duration_sort_expression(db: AsyncSession):
    """Elapsed time per run as a sortable number.

    Unfinished runs measure against now, so they order by how long they have
    been going — the same duration the run list renders for them. Timestamp
    arithmetic has no portable spelling, hence the per-dialect branch.
    """
    end = func.coalesce(RunModel.finished_at, func.now())
    if db.get_bind().dialect.name == "postgresql":
        return func.extract("epoch", end - RunModel.started_at)
    return func.julianday(end) - func.julianday(RunModel.started_at)


async def _get_run_in_org(
    db: AsyncSession, run_id, org, options=(), *, readable: bool = False, lock: bool = False
) -> "RunModel | None":
    """Fetch a run by id within the active org (db.get would bypass scoping).

    ``readable`` additionally admits the designated shared org's runs (view
    endpoints only; mutations — cancel/pause/approve/delete — stay strict).
    ``lock`` takes the run's row lock until the transaction ends.
    """
    criterion = org_read_filter(RunModel, org) if readable else org_filter(RunModel, org)
    stmt = select(RunModel).where(RunModel.id == run_id, criterion)
    if lock:
        # populate_existing: a run already loaded in this session is read
        # again, so the checks after the lock see the locked row's values.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    for opt in options:
        stmt = stmt.options(opt)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def load_parent_run_summaries(
    db: AsyncSession,
    parent_run_ids: set[UUID],
) -> dict[UUID, dict[str, Any]]:
    """Load compact parent run metadata for nested-flow trigger display."""
    if not parent_run_ids:
        return {}

    result = await db.execute(
        select(
            RunModel.id,
            RunModel.name,
            RunModel.status,
            RunModel.flow_id,
            RunModel.flow_name,
            RunModel.flow_definition_version,
        ).where(RunModel.id.in_(parent_run_ids))
    )
    return {
        parent_run_id: {
            "parent_run_name": parent_run_name,
            "parent_run_status": parent_run_status,
            "parent_flow_id": parent_flow_id,
            "parent_flow_name": parent_flow_name,
            "parent_flow_definition_version": parent_flow_definition_version,
        }
        for (
            parent_run_id,
            parent_run_name,
            parent_run_status,
            parent_flow_id,
            parent_flow_name,
            parent_flow_definition_version,
        ) in result.all()
    }


@router.get(
    "",
    response_model=RunListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_runs(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    per_page: int = Query(50, ge=1, le=500, description="Items per page"),
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
    sort_by: Literal[
        "created_at",
        "name",
        "status",
        "flow_name",
        "started_at",
        "finished_at",
        "duration",
    ] = Query(
        "created_at",
        description=(
            "Sort column: created_at, name, status, flow_name, started_at, finished_at, "
            "duration. Sorting by finished_at descending lists still-running runs first."
        ),
    ),
    sort_dir: Literal["asc", "desc"] = Query("desc", description="Sort direction: asc or desc"),
    status: str | None = Query(None, description="Filter by status (contains match)"),
    name: str | None = Query(None, description="Filter by run name (contains match)"),
    flow_name: str | None = Query(None, description="Filter by flow name (contains match)"),
    statuses: list[str] | None = Query(
        None, description="Filter by exact status (repeatable; matches any of the given values)"
    ),
    flow_names: list[str] | None = Query(
        None, description="Filter by exact flow name (repeatable; matches any of the given values)"
    ),
    triggered_by: list[Literal["manual", "schedule", "webhook", "subflow"]] | None = Query(
        None, description="Filter by trigger kind (repeatable; matches any of the given values)"
    ),
    created_by: list[str] | None = Query(
        None,
        description=(
            "Filter by the actor recorded when the run was created (repeatable; "
            "matches any of the given values). Runs record the username, falling "
            "back to the subject, so pass either. Lets a caller reproduce a "
            "dashboard figure such as 'my failures'."
        ),
    ),
    finished_after: datetime | None = Query(
        None,
        description=(
            "Only runs that finished at or after this instant. Unfinished runs are "
            "excluded, since they have no outcome to have happened within the window. "
            "Lets a caller reproduce a dashboard figure such as 'failed in the last 24 hours'."
        ),
    ),
    top_level: bool = Query(
        False,
        description=(
            "Only runs no other run started (no parent run). The other filters, the "
            "total and the pages then count top-level runs only."
        ),
    ),
    include_descendants: bool = Query(
        False,
        description=(
            "Add a summary of the runs started below each listed run, however deeply "
            "nested: how many, per status, and where the first failure happened."
        ),
    ),
    target_provider_id: str | None = Query(
        None,
        max_length=255,
        description=(
            "Only runs that targeted a device from this inventory provider (exact match, "
            "for example `netbox:primary`). Matches the provenance the run recorded when "
            "it started, so a run still matches after the device is deleted."
        ),
    ),
    target_external_id: str | None = Query(
        None,
        max_length=1024,
        description=(
            "Only runs that targeted the device with this id in its provider (exact "
            "match, for example a NetBox device id). Requires `target_provider_id`, "
            "since an external id is only unique within its provider."
        ),
    ),
    target_device_id: UUID | None = Query(
        None,
        description="Only runs that targeted this Hegemony device (by its id).",
    ),
) -> RunListResponse:
    """List all runs.

    By default, soft-deleted runs are hidden. ``include_deleted=true`` adds
    them; ``deleted_only=true`` lists only them.

    A run started by another run's ``flow.run`` step is listed like any other
    unless ``top_level`` is set; ``GET /runs/{run_id}/tree`` lists the runs
    below one run.

    The ``target_*`` filters match runs by the targets they recorded when they
    started. A child run matches when it targeted the device itself; its parent
    does not match through it, and a matching run does not pull in its children.
    """
    filters = deleted_filter(
        RunModel.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
    )
    filters.append(org_read_filter(RunModel, org))
    # `is True` rather than truthiness: called directly (as the tests do), an
    # unpassed Query default is the Query object itself, which is truthy.
    if top_level is True:
        filters.append(RunModel.parent_run_id.is_(None))

    status_value = status.strip() if isinstance(status, str) and status.strip() else None
    name_value = name.strip() if isinstance(name, str) and name.strip() else None
    flow_name_value = (
        flow_name.strip() if isinstance(flow_name, str) and flow_name.strip() else None
    )
    statuses_values = (
        [s.strip().upper() for s in statuses if isinstance(s, str) and s.strip()]
        if isinstance(statuses, list)
        else []
    )
    flow_names_values = (
        [f for f in flow_names if isinstance(f, str) and f.strip()]
        if isinstance(flow_names, list)
        else []
    )
    triggered_by_values = (
        [t for t in dict.fromkeys(triggered_by) if t in TRIGGER_KIND_FILTERS]
        if isinstance(triggered_by, list)
        else []
    )
    created_by_values = (
        [c.strip() for c in created_by if isinstance(c, str) and c.strip()]
        if isinstance(created_by, list)
        else []
    )

    if status_value:
        filters.append(cast(RunModel.status, String).ilike(f"%{status_value}%"))
    if name_value:
        filters.append(RunModel.name.ilike(f"%{name_value}%"))
    if flow_name_value:
        filters.append(RunModel.flow_name.ilike(f"%{flow_name_value}%"))
    if statuses_values:
        filters.append(cast(RunModel.status, String).in_(statuses_values))
    if flow_names_values:
        filters.append(RunModel.flow_name.in_(flow_names_values))
    if triggered_by_values:
        filters.append(or_(*(TRIGGER_KIND_FILTERS[t] for t in triggered_by_values)))
    if created_by_values:
        filters.append(RunModel.created_by.in_(created_by_values))
    # isinstance rather than `is not None`: these handlers are also called
    # directly by the test suite, where an unpassed Query default is the
    # Query object itself (same guard style as the string filters above).
    if isinstance(finished_after, datetime):
        cutoff = finished_after if finished_after.tzinfo else finished_after.replace(tzinfo=UTC)
        filters.append(RunModel.finished_at.isnot(None))
        filters.append(RunModel.finished_at >= cutoff)

    target_filter = _run_target_filter(target_provider_id, target_external_id, target_device_id)
    if target_filter is not None:
        filters.append(target_filter)

    sort_by_value = sort_by if isinstance(sort_by, str) else "created_at"
    sort_dir_value = sort_dir if isinstance(sort_dir, str) else "desc"
    sortable_columns = {
        "created_at": RunModel.created_at,
        "name": RunModel.name,
        "status": RunModel.status,
        "flow_name": RunModel.flow_name,
        "started_at": RunModel.started_at,
        "finished_at": RunModel.finished_at,
    }
    sort_column = (
        _duration_sort_expression(db)
        if sort_by_value == "duration"
        else sortable_columns.get(sort_by_value, RunModel.created_at)
    )
    descending = sort_dir_value.lower() == "desc"
    sort_expression = sort_column.desc() if descending else sort_column.asc()
    # PostgreSQL and SQLite disagree on where NULLs land, so say it outright.
    # Descending finished_at is the run list's default: a run that has not
    # finished is the most current thing there is, so it sorts to the top.
    if sort_by_value == "finished_at":
        sort_expression = (
            sort_expression.nulls_first() if descending else sort_expression.nulls_last()
        )
    elif sort_by_value in {"started_at", "duration"}:
        sort_expression = sort_expression.nulls_last()

    total_query = select(func.count()).select_from(RunModel).where(*filters)
    total = (await db.execute(total_query)).scalar_one()
    total_pages = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    query = (
        select(RunModel)
        .where(*filters)
        .order_by(sort_expression, RunModel.created_at.desc(), RunModel.id.desc())
        .offset(offset)
        .limit(per_page)
    )

    result = await db.execute(query)
    runs = result.scalars().all()

    run_ids = [run.id for run in runs]
    parent_run_summaries = await load_parent_run_summaries(
        db,
        {run.parent_run_id for run in runs if run.parent_run_id is not None},
    )
    webhook_trigger_by_run: dict[UUID, tuple[UUID, str]] = {}
    if run_ids:
        is_postgres = db.bind is not None and db.bind.dialect.name == "postgresql"
        run_id_set = set(run_ids)
        run_id_strs = [str(rid) for rid in run_id_set]
        webhook_query = (
            select(
                WebhookDeliveryModel.webhook_endpoint_id,
                WebhookEndpointModel.name,
                WebhookDeliveryModel.run_ids,
            )
            .join(
                WebhookEndpointModel,
                WebhookEndpointModel.id == WebhookDeliveryModel.webhook_endpoint_id,
            )
            .order_by(
                WebhookDeliveryModel.created_at.desc(),
                WebhookDeliveryModel.id.desc(),
            )
        )
        if is_postgres:
            webhook_query = webhook_query.where(
                WebhookDeliveryModel.run_ids.op("?|")(pg_array(run_id_strs))
            )

        webhook_result = await db.execute(webhook_query)
        for endpoint_id, endpoint_name, delivery_run_ids in webhook_result.all():
            for run_id in delivery_run_ids:
                parsed_run_id = UUID(run_id)
                if parsed_run_id in run_id_set and parsed_run_id not in webhook_trigger_by_run:
                    webhook_trigger_by_run[parsed_run_id] = (endpoint_id, endpoint_name)

    # One query for the whole page, however many runs it lists and however
    # deep their trees go (see services/run_tree.py).
    descendant_summaries = (
        await load_descendant_summaries(db, run_ids, org) if include_descendants is True else {}
    )

    # The window each run on the page waits for (one query). A run can wait
    # for a window in one branch while another still works, so RUNNING runs
    # are asked too.
    waiting_windows = await load_waiting_windows(
        db,
        [
            run.id
            for run in runs
            if run.status in (RunStatus.WAITING_WINDOW, RunStatus.RUNNING, RunStatus.PAUSED)
        ],
    )

    # NOTE: Keep the list endpoint side-effect free: list reads must not fan out
    # to Temporal or mutate DB state. For real-time status, consumers should use
    # GET /runs/{id} and /runs/{id}/events.

    items = []
    for run in runs:
        duration = None
        if run.started_at and run.finished_at:
            duration = (run.finished_at - run.started_at).total_seconds()
        webhook_endpoint_id = None
        webhook_endpoint_name = None
        webhook_info = webhook_trigger_by_run.get(run.id)
        if webhook_info:
            webhook_endpoint_id, webhook_endpoint_name = webhook_info
        parent_summary = (
            parent_run_summaries.get(run.parent_run_id) if run.parent_run_id is not None else None
        )
        items.append(
            RunListItem(
                id=run.id,
                name=run.name,
                flow_id=run.flow_id,
                flow_name=run.flow_name,
                flow_definition_version=run.flow_definition_version,
                workflow_id=run.workflow_id,
                status=run.status,
                # include_deleted lists active and deleted runs together, so each
                # item says which it is.
                deleted_at=run.deleted_at,
                display_targets_json=run.display_targets_json,
                schedule_id=run.schedule_id,
                schedule_name=run.schedule_name,
                webhook_endpoint_id=webhook_endpoint_id,
                webhook_endpoint_name=webhook_endpoint_name,
                parent_run_id=run.parent_run_id,
                parent_step_run_id=run.parent_step_run_id,
                parent_run_name=parent_summary.get("parent_run_name") if parent_summary else None,
                parent_run_status=(
                    parent_summary.get("parent_run_status") if parent_summary else None
                ),
                parent_flow_id=parent_summary.get("parent_flow_id") if parent_summary else None,
                parent_flow_name=parent_summary.get("parent_flow_name") if parent_summary else None,
                parent_flow_definition_version=(
                    parent_summary.get("parent_flow_definition_version") if parent_summary else None
                ),
                created_at=run.created_at,
                started_at=run.started_at,
                finished_at=run.finished_at,
                duration=duration,
                created_by=run.created_by,
                shared=is_shared_org_row(run),
                descendants=(
                    descendant_summaries.get(run.id, RunDescendantSummary())
                    if include_descendants is True
                    else None
                ),
                maintenance_window=waiting_windows.get(run.id),
            )
        )
    return RunListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


# NOTE: must be declared before the ``/{run_id}`` routes below so the literal
# path segment is not captured as a run id.
@router.get(
    "/filter-options",
    response_model=RunFilterOptions,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_run_filter_options(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
    top_level: bool = Query(
        False,
        description=(
            "Facets of top-level runs only, for a list called with top_level=true. "
            "'subflow' is then never offered: no top-level run has a parent."
        ),
    ),
) -> RunFilterOptions:
    """Distinct values available for the run list's dropdown filters.

    Scoped exactly like the list itself (org visibility, the active/deleted
    split, and top-level runs only when asked), so dropdowns only offer
    values that exist.
    """
    filters = deleted_filter(
        RunModel.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
    )
    filters.append(org_read_filter(RunModel, org))
    if top_level is True:
        filters.append(RunModel.parent_run_id.is_(None))

    status_result = await db.execute(select(RunModel.status).where(*filters).distinct())
    present_statuses = {
        value.value if isinstance(value, RunStatus) else str(value)
        for value in status_result.scalars()
    }
    # Lifecycle (enum declaration) order reads better than alphabetical.
    statuses = [member.value for member in RunStatus if member.value in present_statuses]

    flow_name_result = await db.execute(
        select(RunModel.flow_name)
        .where(*filters)
        .distinct()
        .order_by(RunModel.flow_name)
        .limit(MAX_FLOW_NAME_FILTER_OPTIONS)
    )
    flow_names = [str(value) for value in flow_name_result.scalars() if value]

    triggered_by = []
    for kind, kind_filter in TRIGGER_KIND_FILTERS.items():
        kind_result = await db.execute(select(RunModel.id).where(*filters, kind_filter).limit(1))
        if kind_result.first() is not None:
            triggered_by.append(kind)

    return RunFilterOptions(statuses=statuses, flow_names=flow_names, triggered_by=triggered_by)


@router.get(
    "/{run_id}",
    response_model=RunDetail,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_run(
    run_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> RunDetail:
    """Get a run by ID with full details."""
    result = await db.execute(
        select(RunModel)
        .where(RunModel.id == run_id, org_read_filter(RunModel, org))
        .options(
            selectinload(RunModel.step_runs),
            selectinload(RunModel.run_artifacts),
            selectinload(RunModel.approval_requests),
        )
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Sync status with Temporal if run appears to be in progress
    run = await sync_run_status_from_temporal(run, db)

    webhook_endpoint_id: UUID | None = None
    webhook_endpoint_name: str | None = None
    is_postgres = db.bind is not None and db.bind.dialect.name == "postgresql"
    run_id_str = str(run.id)
    webhook_query = (
        select(
            WebhookDeliveryModel.webhook_endpoint_id,
            WebhookEndpointModel.name,
            WebhookDeliveryModel.run_ids,
        )
        .join(
            WebhookEndpointModel,
            WebhookEndpointModel.id == WebhookDeliveryModel.webhook_endpoint_id,
        )
        .order_by(
            WebhookDeliveryModel.created_at.desc(),
            WebhookDeliveryModel.id.desc(),
        )
    )
    if is_postgres:
        webhook_query = webhook_query.where(
            WebhookDeliveryModel.run_ids.op("@>")(cast([run_id_str], JSONB))
        ).limit(1)

    webhook_result = await db.execute(webhook_query)
    row = None
    if is_postgres:
        row = webhook_result.first()
    else:
        for candidate_row in webhook_result.all():
            if run_id_str in (candidate_row[2] or []):
                row = candidate_row
                break

    if row:
        webhook_endpoint_id = row[0]
        webhook_endpoint_name = row[1]

    parent_run_summaries = await load_parent_run_summaries(
        db,
        {run.parent_run_id} if run.parent_run_id is not None else set(),
    )
    parent_summary = (
        parent_run_summaries.get(run.parent_run_id) if run.parent_run_id is not None else None
    )

    run_response = Run.model_validate(run).model_copy(
        update={
            "shared": is_shared_org_row(run),
            "webhook_endpoint_id": webhook_endpoint_id,
            "webhook_endpoint_name": webhook_endpoint_name,
            "parent_run_name": parent_summary.get("parent_run_name") if parent_summary else None,
            "parent_run_status": parent_summary.get("parent_run_status")
            if parent_summary
            else None,
            "parent_flow_id": parent_summary.get("parent_flow_id") if parent_summary else None,
            "parent_flow_name": parent_summary.get("parent_flow_name") if parent_summary else None,
            "parent_flow_definition_version": (
                parent_summary.get("parent_flow_definition_version") if parent_summary else None
            ),
        }
    )

    # Sort step_runs: for v2 flows where steps are created dynamically,
    # we sort by started_at first (nulls last), then by sequence, then by id
    def step_run_sort_key(sr: StepRunModel) -> tuple[datetime, int, str]:
        """Sort key for step runs: started_at (None last), sequence, id."""
        # started_at: None goes last, actual dates sorted ascending
        # Put None at end by using max datetime as sort key
        started_at_sort = (
            sr.started_at if sr.started_at is not None else datetime.max.replace(tzinfo=UTC)
        )
        return (started_at_sort, sr.sequence, str(sr.id))

    sorted_step_runs = sorted(run.step_runs, key=step_run_sort_key)
    step_run_by_id = {sr.id: sr for sr in sorted_step_runs}

    child_runs_result = await db.execute(
        select(RunModel)
        .where(
            RunModel.parent_run_id == run.id,
            RunModel.deleted_at.is_(None),
        )
        .order_by(RunModel.created_at.asc(), RunModel.id.asc())
    )
    child_run_models = child_runs_result.scalars().all()
    child_runs = []
    for child_run in child_run_models:
        parent_step_run = (
            step_run_by_id.get(child_run.parent_step_run_id)
            if child_run.parent_step_run_id is not None
            else None
        )
        child_runs.append(
            NestedRunSummary(
                id=child_run.id,
                name=child_run.name,
                status=child_run.status,
                flow_id=child_run.flow_id,
                flow_name=child_run.flow_name,
                flow_definition_version=child_run.flow_definition_version,
                parent_step_run_id=child_run.parent_step_run_id,
                parent_step_id=parent_step_run.step_id if parent_step_run else None,
                parent_step_name=parent_step_run.name if parent_step_run else None,
                created_at=child_run.created_at,
                started_at=child_run.started_at,
                finished_at=child_run.finished_at,
            )
        )

    # Limit events to last 50 using a bounded query (avoids loading all events into memory)
    max_events = 50
    events_stmt = (
        select(RunEventModel)
        .where(RunEventModel.run_id == run.id)
        .order_by(RunEventModel.seq.desc())
        .limit(max_events + 1)
    )
    events_result = await db.scalars(events_stmt)
    events_desc = list(events_result)
    events_truncated = len(events_desc) > max_events
    limited_events_desc = events_desc[:max_events]
    # Reverse back to chronological order (oldest → newest)
    latest_events = list(reversed(limited_events_desc))
    latest_event_seq = (
        max((e.seq for e in limited_events_desc if e.seq is not None), default=None)
        if limited_events_desc
        else None
    )

    fork_states, join_states = await load_run_graph_states(db, run.id)

    return RunDetail(
        run=run_response,
        step_runs=[StepRun.model_validate(sr) for sr in sorted_step_runs],
        child_runs=child_runs,
        events=[RunEvent.model_validate(e) for e in latest_events],
        artifacts=[RunArtifact.model_validate(a) for a in run.run_artifacts],
        approvals=[
            ApprovalRequest.model_validate(a)
            for a in sorted(run.approval_requests, key=lambda x: x.requested_at)
        ],
        events_truncated=events_truncated,
        latest_event_seq=latest_event_seq,
        maintenance_windows=[
            window
            for window in (describe_wait(sr) for sr in sorted_step_runs)
            if window is not None
        ],
        fork_states=fork_states,
        join_states=join_states,
    )


@router.get(
    "/{run_id}/tree",
    response_model=RunTree,
    responses={
        404: {"description": "Run not found", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def get_run_tree(
    run_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
    max_nodes: int = Query(
        DEFAULT_TREE_MAX_NODES,
        ge=1,
        le=MAX_TREE_MAX_NODES,
        description="Most runs to return; the shallowest are kept and truncated is set.",
    ),
) -> RunTree:
    """Every run started below a run, however deeply nested, as one flat list.

    Each node names its parent run, the parent's step that started it, and its
    depth, and nodes come depth first (a run, then its children, oldest
    first), so the list renders as an indented tree as it stands. Deleted runs
    are left out, with everything below them.

    Readable exactly where ``GET /runs/{run_id}`` is: a run of another
    organization reads as 404, and a shared-organization run is readable from
    every organization.
    """
    run = await _get_run_in_org(db, run_id, org, readable=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    # isinstance: called directly (as the tests do), an unpassed Query default
    # is the Query object itself.
    limit = max_nodes if isinstance(max_nodes, int) else DEFAULT_TREE_MAX_NODES
    return await load_run_tree(db, run.id, org, max_nodes=limit)


@router.get(
    "/{run_id}/events",
    response_model=PaginatedEventsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_run_events(
    run_id: UUID,
    org: CurrentOrg,
    after_seq: int | None = None,
    before_seq: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    output: Literal["include", "exclude", "only"] = Query(
        "include",
        description=(
            "Container/SSH output lines (attrs.milestone == 'output') dominate "
            "the event count of a noisy run. 'exclude' returns only milestone "
            "events, 'only' returns just the output stream; 'include' (the "
            "default) preserves the unfiltered feed."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> PaginatedEventsResponse:
    """Paginated run events with cursor based on seq.

    Use ``after_seq`` to page forward (newer events) or ``before_seq`` to
    page backward (older events).  When paging backward the returned events
    are still sorted chronologically (oldest → newest).

    ``output`` splits the feed along the one axis that matters for volume, so
    a caller rendering milestones does not pay to download the output stream
    it discards, and vice versa.
    """
    if before_seq is not None and after_seq is not None:
        raise HTTPException(
            status_code=400,
            detail="Cannot specify both before_seq and after_seq",
        )

    # RunEvent rows carry no org_id (derived scope) — resolve the run in the
    # active org first so a foreign org's run UUID reads as 404, not as a
    # cross-tenant event feed.
    run = await _get_run_in_org(db, run_id, org, readable=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    query = select(RunEventModel).where(RunEventModel.run_id == run_id)

    if output != "include":
        # as_string() renders per dialect (``->>`` on PostgreSQL, json_extract
        # on SQLite), so this holds for the test backend too. Exclusion uses
        # IS DISTINCT FROM rather than !=: an event with no milestone key at
        # all reads as NULL, and `NULL != 'output'` would silently drop it.
        milestone = RunEventModel.attrs["milestone"].as_string()
        query = query.where(
            milestone == "output" if output == "only" else milestone.is_distinct_from("output")
        )

    if before_seq is not None:
        query = query.where(RunEventModel.seq < before_seq)
        # Fetch the newest N events before the cursor (we'll reverse later)
        query = query.order_by(RunEventModel.seq.desc())
    else:
        if after_seq is not None:
            query = query.where(RunEventModel.seq > after_seq)
        query = query.order_by(RunEventModel.seq.asc())

    # Fetch one extra to determine has_more
    result = await db.execute(query.limit(limit + 1))
    events = list(result.scalars().all())
    has_more = len(events) > limit
    if has_more:
        events = events[:limit]

    # When paging backward, reverse to chronological order
    if before_seq is not None:
        events = list(reversed(events))

    next_seq = events[-1].seq if events and has_more and before_seq is None else None

    return PaginatedEventsResponse(
        events=[RunEvent.model_validate(e) for e in events], next_seq=next_seq, has_more=has_more
    )


@router.get(
    "/{run_id}/artifacts/{artifact_id}/download",
    responses={
        200: {
            "description": "Binary artifact content",
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            },
        },
        404: {"description": "Artifact or artifact content not found", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def download_run_artifact(
    run_id: UUID,
    artifact_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream a downloadable binary run artifact from object storage.

    Only artifacts backed by an object-storage reference (``content_object_key``)
    can be downloaded. The content is proxied through the API so access is
    governed by the run's RBAC and no storage credentials are exposed.
    """
    from ..services.s3_client import get_object_info, stream_object

    run = await _get_run_in_org(db, run_id, org, readable=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    artifact = await db.get(RunArtifactModel, artifact_id)
    if not artifact or artifact.run_id != run_id:
        raise HTTPException(status_code=404, detail="Artifact not found")

    if not artifact.content_object_key or not artifact.content_bucket:
        raise HTTPException(status_code=404, detail="Artifact has no downloadable content")

    try:
        obj_info = get_object_info(
            bucket=artifact.content_bucket,
            key=artifact.content_object_key,
        )
    except ValueError as e:
        logger.error(f"Failed to get object info for artifact {artifact_id}: {e}")
        raise HTTPException(status_code=404, detail="Artifact content not found") from e

    media_type = artifact.content_type or obj_info.get("content_type") or "application/octet-stream"

    return StreamingResponse(
        stream_object(bucket=artifact.content_bucket, key=artifact.content_object_key),
        media_type=media_type,
        headers={
            "Content-Disposition": attachment_content_disposition(artifact.name),
            "Content-Length": str(obj_info["content_length"]),
        },
    )


@router.get(
    "/{run_id}/artifacts/download-all",
    responses={
        200: {
            "description": "ZIP archive containing run artifacts",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        },
        404: {"description": "Run or artifacts not found", "model": ErrorDetail},
        **AUTH_ERROR_RESPONSES,
    },
)
async def download_all_run_artifacts(
    run_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Bundle all artifacts of a run into a single downloadable ZIP archive.

    Text/JSON artifacts are written as files inline; binary artifacts backed by
    object storage are streamed into the archive. The archive is built into a
    spooled temporary file (spilling to disk for large runs) and streamed back,
    so storage credentials are never exposed and access stays RBAC-governed.
    """
    import json
    import tempfile
    import zipfile

    from ..services.s3_client import stream_object

    run = await _get_run_in_org(db, run_id, org, readable=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    result = await db.execute(
        select(RunArtifactModel)
        .where(RunArtifactModel.run_id == run_id)
        .order_by(RunArtifactModel.created_at)
    )
    artifacts = result.scalars().all()
    if not artifacts:
        raise HTTPException(status_code=404, detail="Run has no artifacts to download")

    used_names: set[str] = set()

    def _unique(name: str) -> str:
        candidate = name
        counter = 1
        while candidate in used_names:
            base, dot, ext = name.partition(".")
            candidate = f"{base}_{counter}{dot}{ext}" if dot else f"{name}_{counter}"
            counter += 1
        used_names.add(candidate)
        return candidate

    def _build_zip_archive() -> tempfile.SpooledTemporaryFile:
        spooled = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)  # noqa: SIM115
        try:
            with zipfile.ZipFile(spooled, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for artifact in artifacts:
                    base = sanitize_run_artifact_name(artifact.name or f"artifact-{artifact.id}")

                    if artifact.content_object_key and artifact.content_bucket:
                        entry = _unique(base)
                        try:
                            with zf.open(entry, "w") as dest:
                                for chunk in stream_object(
                                    bucket=artifact.content_bucket,
                                    key=artifact.content_object_key,
                                ):
                                    dest.write(chunk)
                        except ValueError as e:
                            logger.warning(
                                "Skipping unreadable artifact in zip",
                                extra={
                                    "run_id": str(run_id),
                                    "artifact_id": str(artifact.id),
                                    "error": str(e),
                                },
                            )
                        continue

                    if artifact.kind == ArtifactKind.CONTAINER_OUTPUT and artifact.content_json:
                        stem = base.rsplit(".", 1)[0] or base
                        stdout = artifact.content_json.get("stdout")
                        stderr = artifact.content_json.get("stderr")
                        wrote_stream = False
                        if isinstance(stdout, str) and stdout:
                            zf.writestr(_unique(f"{stem}.stdout.txt"), stdout)
                            wrote_stream = True
                        if isinstance(stderr, str) and stderr:
                            zf.writestr(_unique(f"{stem}.stderr.txt"), stderr)
                            wrote_stream = True
                        if not wrote_stream:
                            zf.writestr(
                                _unique(f"{stem}.json"),
                                json.dumps(artifact.content_json, indent=2, default=str),
                            )
                        continue

                    if artifact.content_text is not None:
                        entry = base if "." in base else f"{base}.txt"
                        zf.writestr(_unique(entry), artifact.content_text)
                        continue

                    if artifact.content_json is not None:
                        entry = base if base.endswith(".json") else f"{base}.json"
                        zf.writestr(
                            _unique(entry),
                            json.dumps(artifact.content_json, indent=2, default=str),
                        )
        except Exception:
            spooled.close()
            raise

        spooled.seek(0)
        return spooled

    spooled = await asyncio.to_thread(_build_zip_archive)

    def _iter_zip():
        try:
            while True:
                chunk = spooled.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            spooled.close()

    archive_name = f"run-{run_id}-artifacts.zip"
    return StreamingResponse(
        _iter_zip(),
        media_type="application/zip",
        headers={"Content-Disposition": attachment_content_disposition(archive_name)},
    )


@router.post(
    "",
    response_model=CreateRunResponse,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_run(
    request: RunCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    http_request: Request,
    force: bool = Query(
        False,
        description=(
            "Admins only: start the run even though the flow has manual runs turned off. "
            "The override is recorded on the run's audit entry."
        ),
    ),
    step_mode: bool = Query(
        False,
        description=(
            "Start the run in step mode: it pauses before each step, and each resume runs "
            "one step. Needs `run:debug`. Turn it off with `DELETE /runs/{run_id}/step-mode`."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> CreateRunResponse:
    """Create and start a new run.

    Runs require a committed flow version.
    By default, runs the current committed version. Use `version` to run a specific committed version.

    A flow may refuse runs started by hand, in which case this returns 409 and
    only a schedule, a webhook or a parent flow's Run Flow step can start it.
    An admin may pass `force` to start one anyway.

    An input value may hold a template only if the caller may edit the flow
    (403 otherwise), and the template may not use `secret()`, `env()` or
    `file()` (400). For a flow whose interface declares inputs, an input it
    does not declare is refused (400).
    """
    # A query parameter rather than a field on RunCreate: that payload is shared
    # with the schedule, webhook and nested-run paths, where an override means
    # nothing. The admin check lives here because this is where the principal
    # is - see apps/api/services/manual_run_policy.py - and it rejects the flag
    # outright rather than ignoring it, even on a flow where it would be a no-op.
    if force and not principal.has_role("admin"):
        raise HTTPException(
            status_code=403,
            detail="Overriding a flow's manual-run block is restricted to admins",
        )

    # Also a query parameter, for the same reason as `force`: only a person
    # starting a run by hand can step through it.
    if step_mode:
        await _require_run_debug(http_request, principal, org)

    actor_sub, actor_username = get_actor_info(principal)
    response = await create_run_from_request(
        db,
        request,
        created_by=actor_username or actor_sub,
        user_subject=actor_sub,
        user_roles=list(principal.all_roles),
        org=org,
        trigger_source=RunTriggerSource.MANUAL,
        force_manual=force,
        may_template_inputs=may_template_run_inputs(principal, org, request.flow_id),
        step_mode=step_mode,
    )

    # Get flow name for audit context
    flow_result = await db.execute(
        select(FlowDefinition.name).where(FlowDefinition.id == request.flow_id)
    )
    flow_name = flow_result.scalar_one_or_none() or "unknown"

    # Emit audit log for manual run start
    await emit_audit_log(
        db=db,
        event_type="run.started",
        action=AuditAction.START,
        outcome="success",
        resource_type="run",
        resource_id=str(response.run_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={
            "id": str(response.run_id),
            "workflow_id": response.workflow_id,
            "flow_id": str(request.flow_id),
            "flow_name": flow_name,
            "trigger_type": "manual",
        },
        extra_details={
            "trigger_source": RunTriggerSource.MANUAL.value,
            # Only present when it happened, so an ordinary run's entry is
            # unchanged and a forced one stands out in a query.
            **({"manual_run_override": True} if force else {}),
            **({"step_mode": True} if step_mode else {}),
        },
    )
    await db.commit()

    return response


@router.patch(
    "/{run_id}",
    response_model=Run,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_run(
    run_id: UUID,
    request: RunUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Run:
    """Update a run (currently only name is editable)."""
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Don't allow updating soft-deleted runs
    if run.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Run not found")

    # Capture before state for audit
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    if request.name is not None:
        run.name = request.name

    run.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="run",
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(run, RUN_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(run)
    return Run.model_validate(run)


@router.post("/{run_id}/cancel", responses=AUTH_ERROR_RESPONSES)
async def cancel_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Cancel a running workflow.

    This sends a cancellation request to Temporal and updates the run status.
    Also marks running/pending steps as CANCELLED and active monitors as STOPPED.
    """
    from sqlalchemy import update

    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.status not in (
        RunStatus.RUNNING,
        RunStatus.PENDING,
        RunStatus.PAUSED,
        RunStatus.WAITING_WINDOW,
    ):
        raise HTTPException(status_code=400, detail=f"Cannot cancel run with status {run.status}")

    # Capture before state for audit
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)

    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.cancel()

        # Update run status
        run.status = RunStatus.CANCELLED
        run.finished_at = datetime.now(UTC)
        run.is_paused = False

        # Mark RUNNING step_runs as CANCELLED (they were interrupted)
        await db.execute(
            update(StepRunModel)
            .where(StepRunModel.run_id == run_id)
            .where(StepRunModel.status == StepStatus.RUNNING)
            .values(status=StepStatus.CANCELLED, finished_at=datetime.now(UTC))
        )
        # Mark PENDING step_runs as SKIPPED (they never started)
        await db.execute(
            update(StepRunModel)
            .where(StepRunModel.run_id == run_id)
            .where(StepRunModel.status == StepStatus.PENDING)
            .values(status=StepStatus.SKIPPED, finished_at=datetime.now(UTC))
        )

        # Mark all RUNNING/PENDING/PAUSED monitors as STOPPED
        await db.execute(
            update(MonitorModel)
            .where(MonitorModel.run_id == run_id)
            .where(
                MonitorModel.status.in_(
                    [MonitorStatus.RUNNING, MonitorStatus.PENDING, MonitorStatus.PAUSED]
                )
            )
            .values(status=MonitorStatus.STOPPED, stopped_at=datetime.now(UTC))
        )

        # Cancel pending approval requests
        await db.execute(
            update(ApprovalRequestModel)
            .where(ApprovalRequestModel.run_id == run_id)
            .where(ApprovalRequestModel.status == ApprovalStatus.PENDING)
            .values(status=ApprovalStatus.CANCELLED, decided_at=datetime.now(UTC))
        )
        actor_sub, actor_username = get_actor_info(principal)
        await append_run_finished_event(db, run, actor=actor_username or actor_sub or "unknown")
        # The run's step tokens expire within the run-end grace period, and
        # managed state ends the run's holds.
        await end_run_access(db, run_id)

        # Emit the audit entry in the same transaction as the status change so
        # the two can never disagree.
        await emit_audit_log(
            db=db,
            event_type="run.cancelled",
            action="cancel",
            outcome="success",
            resource_type="run",
            resource_id=str(run.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state=before_state,
            after_state=entity_to_dict(run, RUN_AUDIT_FIELDS),
        )
        await db.commit()
        await db.refresh(run)

        # Trigger worker-based notification dispatch. The cancellation is
        # already durable, so a dispatch failure is recorded rather than
        # hidden inside the 500 below.
        try:
            await trigger_notification_workflow(
                run=run,
                event=NotificationEvent.RUN_CANCELLED.value,
                db=db,
            )
        except Exception as notify_exc:
            await emit_audit_log_now(
                event_type="run.notification_failed",
                action=AuditAction.CANCEL,
                outcome=AuditOutcome.FAILURE,
                resource_type=AuditResourceType.RUN,
                entity=run,
                extra_details={"stage": "notification", "error": str(notify_exc)[:500]},
                db=db,
            )
            raise

        logger.info(f"Cancelled run {run_id}, workflow {run.workflow_id}")
        return {"status": "cancelled", "run_id": str(run_id)}

    except Exception as e:
        logger.error(f"Failed to cancel workflow: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cancel: {e}") from e


@router.post("/{run_id}/pause", responses=AUTH_ERROR_RESPONSES)
async def pause_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    body: PauseRunRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Pause a running workflow.

    This sends a pause signal to the workflow and updates the DB state.
    The workflow will pause before executing the next step.

    If pause_monitors is True, all active monitors will also be paused.

    If the run is already paused, this endpoint can still be called with
    pause_monitors=True to pause monitors (idempotent for the run itself).
    """
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    pause_monitors = body.pause_monitors if body else False

    # If already paused, only allow if requesting to pause monitors
    if run.is_paused:
        if not pause_monitors:
            # Already paused and not asking to pause monitors - nothing to do
            return {"status": "already_paused", "run_id": str(run_id)}
        # Fall through to signal monitors pause
    elif run.status != RunStatus.RUNNING:
        raise HTTPException(status_code=400, detail=f"Cannot pause run with status {run.status}")

    # Capture before state for audit
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)
    actor = actor_username or actor_sub or "unknown"

    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.signal("pause", {"pause_monitors": pause_monitors})

        if not run.is_paused:
            run.is_paused = True
            run.paused_at = datetime.now(UTC)
            run.status = RunStatus.PAUSED

            # Emit audit log
            await emit_audit_log(
                db=db,
                event_type="run.paused",
                action="pause",
                outcome="success",
                resource_type="run",
                resource_id=str(run_id),
                actor_sub=actor_sub,
                actor_username=actor_username,
                before_state=before_state,
                after_state=entity_to_dict(run, RUN_AUDIT_FIELDS),
            )
            # The worker only writes events for pause steps, so a pause by a
            # person is recorded here, with who did it, in the same
            # transaction as the status change.
            await append_run_event(
                db,
                run.id,
                kind=EventKind.LOG,
                message=f"{_PERSON_PAUSE_PREFIX}{actor}"
                + (" (monitors paused too)" if pause_monitors else ""),
                attrs={"actor": actor, "pause_monitors": pause_monitors},
            )

            await db.commit()
            await db.refresh(run)

            # Trigger worker-based notification dispatch
            await trigger_notification_workflow(
                run=run,
                event=NotificationEvent.RUN_PAUSED.value,
                db=db,
            )
        else:
            # The run was already paused; this call only paused its monitors.
            await append_run_event(
                db,
                run.id,
                kind=EventKind.LOG,
                message=f"Monitors paused by {actor}",
                attrs={"actor": actor, "pause_monitors": True},
            )
            await db.commit()

        logger.info(f"Paused run {run_id}, workflow {run.workflow_id}, monitors={pause_monitors}")
        return {"status": "paused", "run_id": str(run_id), "monitors_paused": pause_monitors}

    except Exception as e:
        logger.error(f"Failed to pause workflow: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to pause: {e}") from e


@router.post("/{run_id}/resume", responses=AUTH_ERROR_RESPONSES)
async def resume_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Resume a paused workflow.

    This sends a resume signal to the workflow and updates the DB state.

    The run's row stays locked from the read to the commit. The signal goes
    out before the commit, and in step mode the worker may run its one step
    and record its next pause in that time; its status write waits for the
    lock, so it lands after this RUNNING instead of being overwritten by it.
    """
    run = await _get_run_in_org(db, run_id, org, lock=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.status != RunStatus.PAUSED:
        raise HTTPException(status_code=400, detail=f"Cannot resume run with status {run.status}")

    if not run.is_paused:
        raise HTTPException(status_code=400, detail="Run is not paused")

    # Capture before state for audit
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)
    step_mode_pause = await _pause_came_from_step_mode(db, run)

    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.signal("resume")

        run.is_paused = False
        run.paused_at = None
        run.status = RunStatus.RUNNING

        # Emit audit log
        actor_sub, actor_username = get_actor_info(principal)
        await emit_audit_log(
            db=db,
            event_type="run.resumed",
            action="resume",
            outcome="success",
            resource_type="run",
            resource_id=str(run_id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state=before_state,
            after_state=entity_to_dict(run, RUN_AUDIT_FIELDS),
        )
        actor = actor_username or actor_sub or "unknown"
        await append_run_event(
            db,
            run.id,
            kind=EventKind.LOG,
            message=f"Run resumed by {actor}",
            attrs={"actor": actor},
        )

        await db.commit()
        await db.refresh(run)

        # Trigger worker-based notification dispatch, unless step mode made
        # this pause: those send no run.paused, so no run.resumed either.
        if not step_mode_pause:
            await trigger_notification_workflow(
                run=run,
                event=NotificationEvent.RUN_RESUMED.value,
                db=db,
            )

        logger.info(f"Resumed run {run_id}, workflow {run.workflow_id}")
        return {"status": "running", "run_id": str(run_id)}

    except Exception as e:
        logger.error(f"Failed to resume workflow: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to resume: {e}") from e


@router.delete("/{run_id}/step-mode", responses=AUTH_ERROR_RESPONSES)
async def turn_off_step_mode(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Turn step mode off: the run's later steps run without pausing.

    A pause step mode already made stays: resume the run to carry on.
    Returns 409 when the run is not in step mode or has finished.

    Holds the run's row lock, as resume does: a run that finishes, or a
    resume that commits, meanwhile is seen before the checks below.
    """
    run = await _get_run_in_org(db, run_id, org, lock=True)
    if not run or run.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Run not found")
    if not run.step_mode:
        raise HTTPException(status_code=409, detail="The run is not in step mode")
    if run.status not in _STEP_MODE_LIVE_STATUSES:
        raise HTTPException(
            status_code=409, detail=f"Cannot change step mode of a run with status {run.status}"
        )

    before_state = entity_to_dict(run, RUN_STEP_MODE_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)
    actor = actor_username or actor_sub or "unknown"

    try:
        client = await get_temporal_client()
        await client.get_workflow_handle(run.workflow_id).signal("step_mode_off")
    except Exception as e:
        logger.error(f"Failed to signal step_mode_off for run {run_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to turn off step mode: {e}") from e

    run.step_mode = False
    run.updated_by = actor_sub
    await emit_audit_log(
        db=db,
        event_type="run.step_mode_off",
        action=AuditAction.UPDATE,
        outcome="success",
        resource_type="run",
        resource_id=str(run_id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(run, RUN_STEP_MODE_AUDIT_FIELDS),
    )
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message=f"Step mode turned off by {actor}",
        attrs={"actor": actor},
    )
    await db.commit()

    logger.info(f"Step mode turned off for run {run_id} by {actor}")
    return {"status": "step_mode_off", "run_id": str(run_id)}


# ============================================================
# Maintenance Window Endpoints
# ============================================================


async def _locked_window_waits(
    db: AsyncSession, run_id: UUID, org: Any, input_name: str | None
) -> tuple[RunModel, list[StepRunModel]]:
    """The run, row-locked, and its pending window waits (for ``input_name``).

    The lock is what makes a move or "start now" atomic against the worker
    settling the wait (see ``services/run_windows.py``): past this point the
    waits returned stay pending until this request commits.
    """
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    await lock_run(db, run.id)
    await db.refresh(run)
    waits = await pending_window_waits(db, run.id)
    for step_run in waits:
        await db.refresh(step_run)
    waits = [step_run for step_run in waits if window_wait_of(step_run) is not None]
    if input_name:
        waits = [w for w in waits if (window_wait_of(w) or {}).get("input") == input_name]
    if not waits:
        raise HTTPException(
            status_code=409,
            detail=f"Run is not waiting for a maintenance window (status {run.status})",
        )
    return run, waits


@router.post(
    "/{run_id}/window",
    response_model=RunWindowResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def move_run_window(
    run_id: UUID,
    body: RunWindowUpdateRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> RunWindowResponse:
    """Move the maintenance window of a run that is waiting for it.

    The run keeps waiting, now for the new window's start. A window whose
    start has passed (but not its end) lets the run continue at once. The
    window must not have ended. The new window replaces the old one in the
    run's inputs, so later steps and a re-run see it.

    Answers 409 when the run no longer waits (the window opened meanwhile):
    a move that is accepted is always the window the run then waits for.
    """
    try:
        window = normalize_time_window(body.model_dump(exclude={"input"}))
    except TimeWindowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if window.has_ended(datetime.now(UTC)):
        raise HTTPException(status_code=400, detail="The new maintenance window has already ended")
    value = window.as_value()

    run, waits = await _locked_window_waits(db, run_id, org, body.input)
    inputs = {(window_wait_of(w) or {}).get("input") for w in waits}
    if len(inputs) > 1:
        names = ", ".join(sorted(str(name) for name in inputs))
        raise HTTPException(
            status_code=400,
            detail=f"The run waits for several windows ({names}): name the input to move",
        )
    input_name = next(iter(inputs))
    previous = describe_wait(waits[0])
    previous_value = (
        {"start": previous.start, "end": previous.end, "timezone": previous.timezone}
        if previous
        else None
    )
    before_state = {**entity_to_dict(run, RUN_AUDIT_FIELDS), "maintenance_window": previous_value}
    for step_run in waits:
        set_wait_window(run, step_run, input_name if isinstance(input_name, str) else None, value)

    actor_sub, actor_username = get_actor_info(principal)
    actor = actor_username or actor_sub or "unknown"
    await emit_audit_log(
        db=db,
        event_type="run.window_moved",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.RUN,
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state={**entity_to_dict(run, RUN_AUDIT_FIELDS), "maintenance_window": value},
        extra_details={"input": input_name, "previous_window": previous_value, "window": value},
    )
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message=f"Maintenance window moved by {actor}",
        attrs={"actor": actor, "window": value, "previous_window": previous_value},
    )
    # Signalled before the commit: if the signal fails, nothing is recorded,
    # and if the commit fails, the worker's settle finds the old window still
    # recorded and waits for that one.
    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.signal("window_update", {"input": input_name, "window": value})
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to move the window of run {run_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to move window: {e}") from e
    await db.commit()
    logger.info(f"Moved the window of run {run_id} to {value['start']} - {value['end']}")
    return RunWindowResponse(
        status="window_moved", run_id=run.id, window=value, previous_window=previous_value
    )


@router.post(
    "/{run_id}/window/start-now",
    response_model=RunWindowResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def start_run_window_now(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    body: RunWindowStartNowRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> RunWindowResponse:
    """Stop waiting for the maintenance window and carry on with the run now.

    Recorded on the wait itself, so the run continues even if its window ends
    at this very moment. Answers 409 when the run no longer waits.
    """
    run, waits = await _locked_window_waits(db, run_id, org, body.input if body else None)
    waiting_for = [
        {"start": w.start, "end": w.end, "timezone": w.timezone, "input": w.input}
        for w in (describe_wait(step_run) for step_run in waits)
        if w is not None
    ]
    state = entity_to_dict(run, RUN_AUDIT_FIELDS)
    for step_run in waits:
        request_start_now(step_run)

    actor_sub, actor_username = get_actor_info(principal)
    actor = actor_username or actor_sub or "unknown"
    await emit_audit_log(
        db=db,
        event_type="run.window_started_early",
        action=AuditAction.START,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.RUN,
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={**state, "maintenance_windows": waiting_for},
        after_state={**state, "maintenance_windows": []},
        extra_details={"skipped_windows": waiting_for},
    )
    await append_run_event(
        db,
        run.id,
        kind=EventKind.LOG,
        message=f"Run started before its maintenance window by {actor}",
        attrs={"actor": actor, "skipped_windows": waiting_for},
    )
    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.signal("window_start_now")
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to start run {run_id} before its window: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to start now: {e}") from e
    await db.commit()
    logger.info(f"Started run {run_id} before its maintenance window")
    return RunWindowResponse(status="starting", run_id=run.id)


# ============================================================
# Approval Decision Endpoints
# ============================================================


@router.get(
    "/{run_id}/approvals",
    response_model=list[ApprovalRequest],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_run_approvals(
    run_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[ApprovalRequest]:
    """List approval requests for a run."""
    run = await _get_run_in_org(db, run_id, org, readable=True)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    result = await db.execute(
        select(ApprovalRequestModel)
        .where(ApprovalRequestModel.run_id == run_id)
        .order_by(ApprovalRequestModel.requested_at)
    )
    approvals = result.scalars().all()
    return [ApprovalRequest.model_validate(a) for a in approvals]


@router.post(
    "/{run_id}/approvals/{approval_id}/decision",
    response_model=ApprovalRequest,
    responses=AUTH_ERROR_RESPONSES,
)
async def submit_approval_decision(
    run_id: UUID,
    approval_id: UUID,
    request: ApprovalDecisionRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApprovalRequest:
    """Submit a decision (approve/reject) for an approval request.

    This endpoint:
    1. Validates the approval exists and belongs to the run
    2. Validates the approval is still PENDING
    3. Updates the approval record with the decision
    4. Signals the Temporal workflow with the decision
    5. Dispatches approval notification

    Returns the updated approval request.
    Returns 409 if approval is not pending (already decided/expired).
    """
    # Fetch approval (explicitly org-filtered — the 409 below names the
    # current status, so it must never disclose another org's approval state)
    result = await db.execute(
        select(ApprovalRequestModel).where(
            ApprovalRequestModel.id == approval_id,
            org_filter(ApprovalRequestModel, org),
        )
    )
    approval = result.scalar_one_or_none()
    if not approval:
        raise approval_not_found()

    if approval.run_id != run_id:
        raise HTTPException(status_code=400, detail="Approval does not belong to this run")

    # Already decided or expired: answer 409, like the inbox route. This path
    # sends nothing to the workflow, so a retry after a failed signal must
    # not look like a success.
    if approval.status != ApprovalStatus.PENDING:
        raise approval_not_pending(approval)

    # Fetch run for workflow signaling
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Decides only while the row is still pending, so of two approvers at the
    # same moment one gets 409 here and sends no signal.
    decision = request.decision
    resolved = resolve_decision(approval, request)
    await decide_pending_approval(
        db,
        approval,
        status=resolved.status,
        comment=request.comment,
        principal=principal,
        org=org,
        chosen_option=resolved.option,
    )

    # Signal the workflow before anything else touches the database, so a
    # later failure cannot keep it waiting on a decision already committed.
    try:
        client = await get_temporal_client()
        handle = client.get_workflow_handle(run.workflow_id)
        await handle.signal(
            "approval_decision",
            decision_signal_payload(approval, request, resolved, principal),
        )
        logger.info(
            f"Approval decision submitted: run={run_id}, approval={approval_id}, decision={decision}"
        )
    except Exception as e:
        logger.error("Failed to signal workflow for approval decision (%s)", type(e).__name__)
        # The decision is already durable (committed above); record that the
        # workflow never heard about it instead of pretending to roll back.
        await emit_audit_log_now(
            event_type="approval.signal_failed",
            action=resolved.audit_action,
            outcome=AuditOutcome.FAILURE,
            resource_type=AuditResourceType.APPROVAL,
            entity=approval,
            extra_details={
                "stage": "temporal_signal",
                "run_id": str(run_id),
                "code": "APPROVAL_SIGNAL_FAILED",
            },
            db=db,
        )
        raise HTTPException(
            status_code=500, detail="Approval decision saved, but workflow notification failed."
        ) from e

    await db.refresh(approval)

    # Trigger worker-based notification dispatch for approval decision
    notification_event = resolved.notification_event

    # Build approval context for notification
    approval_context = build_approval_context(approval)

    async def _dispatch_approval_notification() -> None:
        from ..db import async_session_factory

        try:
            async with async_session_factory() as bg_db:
                # Reload run in new session
                run_result = await bg_db.execute(select(RunModel).where(RunModel.id == run_id))
                bg_run = run_result.scalar_one_or_none()

                if bg_run:
                    await trigger_notification_workflow(
                        run=bg_run,
                        event=notification_event.value,
                        db=bg_db,
                        approval_context=approval_context,
                    )
                    logger.info(
                        f"Triggered approval notification workflow: event={notification_event.value}"
                    )
        except Exception as e:
            logger.error(f"Approval notification dispatch failed: {e}")

    background_tasks.add_task(_dispatch_approval_notification)

    return ApprovalRequest.model_validate(approval)


# ============================================================
# Soft Delete Endpoints
# ============================================================


@router.delete(
    "/{run_id}",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a run.

    This marks the run as deleted without removing it from the database.
    StepRuns are NOT cascade-deleted (they reference the run, but stay for auditing).
    Use the restore endpoint to recover, or permanent delete to remove completely.
    """
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Already soft-deleted
    if run.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Run not found")

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before deletion
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)

    # Soft delete
    run.deleted_at = datetime.now(UTC)
    run.deleted_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="run",
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()

    logger.info(f"Soft-deleted run {run_id}")


@router.post(
    "/{run_id}/restore",
    response_model=Run,
    responses=AUTH_ERROR_RESPONSES,
)
async def restore_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Run:
    """Restore a soft-deleted run."""
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    if run.deleted_at is None:
        raise HTTPException(status_code=400, detail="Run is not deleted")

    actor_sub, actor_username = get_actor_info(principal)

    run.deleted_at = None
    run.deleted_by = None
    run.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="run",
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(run, RUN_AUDIT_FIELDS),
        entity=run,
    )

    await db.commit()
    await db.refresh(run)

    logger.info(f"Restored run {run_id}")

    return Run.model_validate(run)


@router.delete(
    "/{run_id}/permanent",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
)
async def permanent_delete_run(
    run_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted run.

    This action is irreversible. Admin role required.
    Run must be soft-deleted first.
    StepRuns, Events, Artifacts, and Approvals will be cascade-deleted.
    """
    run = await _get_run_in_org(db, run_id, org)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    # Must be soft-deleted first
    if run.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Run must be soft-deleted first. Use DELETE /{id} to soft-delete.",
        )

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before permanent deletion
    before_state = entity_to_dict(run, RUN_AUDIT_FIELDS)

    # Best-effort cleanup of stored downloadable artifacts from object storage.
    # Failures are logged but never block the permanent delete.
    artifact_rows = await db.execute(
        select(
            RunArtifactModel.content_bucket,
            RunArtifactModel.content_object_key,
        ).where(
            RunArtifactModel.run_id == run_id,
            RunArtifactModel.content_object_key.isnot(None),
        )
    )
    objects_to_delete = artifact_rows.all()
    if objects_to_delete:
        from ..services.s3_client import delete_object

        for bucket, object_key in objects_to_delete:
            if not bucket or not object_key:
                continue
            try:
                delete_object(bucket=bucket, key=object_key)
            except Exception as exc:  # noqa: BLE001 - cleanup must not block delete
                logger.warning(
                    "Failed to delete run artifact object during permanent delete",
                    extra={
                        "run_id": str(run_id),
                        "object_key": object_key,
                        "error": str(exc),
                    },
                )

    # Emit audit log before deletion
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="run",
        resource_id=str(run.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(run)
    await db.commit()

    logger.info(f"Permanently deleted run {run_id}")
