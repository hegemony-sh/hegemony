# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Approval management endpoints."""

import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from packages.core import ApprovalStatus
from packages.core.approval_providers import list_approval_providers

from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import ApprovalRequest as ApprovalRequestModel, Run as RunModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ApprovalDecisionRequest,
    ApprovalListItem,
    ApprovalListResponse,
    ApprovalNodeDefaultsResponse,
    ApprovalNotificationTemplates,
    ApprovalProviderResponse,
    ApprovalRequest,
)
from ..services.approval_decisions import (
    approval_not_found,
    approval_not_pending,
    decide_as_person,
    is_external,
)
from ..services.approval_node_templates import approval_node_notification_templates
from ..tenancy_orm import org_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])


def _list_item(approval: ApprovalRequestModel) -> ApprovalListItem:
    """An approval with its run's name and flow for display."""
    item = ApprovalListItem.model_validate(approval)
    if approval.run is not None:
        item = item.model_copy(
            update={"run_name": approval.run.name, "flow_name": approval.run.flow_name}
        )
    return item


@router.get(
    "/node-defaults",
    response_model=ApprovalNodeDefaultsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_approval_node_defaults() -> ApprovalNodeDefaultsResponse:
    """Return editor defaults for the approval flow node.

    The approval node owns its default notification templates; the UI fetches them
    from here to prefill/reset the template fields instead of duplicating the
    constants client-side.
    """
    return ApprovalNodeDefaultsResponse(
        notification_templates=ApprovalNotificationTemplates(
            **approval_node_notification_templates()
        )
    )


@router.get(
    "/providers",
    response_model=list[ApprovalProviderResponse],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_approval_provider_descriptions() -> list[ApprovalProviderResponse]:
    """List the approval providers an approval node can be decided by (Jira, ServiceNow).

    Each comes with the JSON Schema of its settings for the flow editor, the
    settings that hold secret references, whether it can answer a decision
    node, and its poll intervals.
    """
    return [
        ApprovalProviderResponse(
            id=info.provider_id,
            title=info.title,
            description=info.description,
            config_schema=info.config_schema,
            secret_fields=list(info.secret_fields),
            supports_options=info.supports_options,
            default_poll_interval_seconds=info.default_poll_interval_seconds,
            min_poll_interval_seconds=info.min_poll_interval_seconds,
        )
        for info in list_approval_providers()
    ]


@router.get(
    "",
    response_model=ApprovalListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_approvals(
    status: ApprovalStatus | None = Query(None, description="Filter by status"),
    pending_only: bool = Query(False, description="Shorthand for status=pending"),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    per_page: int = Query(50, ge=1, le=500, description="Items per page"),
    sort_by: Literal[
        "requested_at",
        "decided_at",
        "status",
        "title",
        "run_name",
        "flow_name",
    ] = Query(
        "requested_at",
        description="Sort column: requested_at, decided_at, status, title, run_name, flow_name",
    ),
    sort_dir: Literal["asc", "desc"] = Query("desc", description="Sort direction: asc or desc"),
    status_text: str | None = Query(
        None,
        description="Filter by status text (contains match)",
    ),
    statuses: list[ApprovalStatus] | None = Query(
        None, description="Filter by exact status (repeatable; matches any of the given values)"
    ),
    title: str | None = Query(None, description="Filter by approval title (contains match)"),
    run_name: str | None = Query(None, description="Filter by run name (contains match)"),
    flow_name: str | None = Query(None, description="Filter by flow name (contains match)"),
    db: AsyncSession = Depends(get_db),
) -> ApprovalListResponse:
    """List all approval requests, optionally filtered by status.

    Returns approvals with run context (run_name, flow_name) for display.
    Ordered by requested_at descending (newest first).
    """
    filters = []
    if pending_only:
        filters.append(ApprovalRequestModel.status == ApprovalStatus.PENDING)
    elif status:
        filters.append(ApprovalRequestModel.status == status)

    title_value = title.strip() if isinstance(title, str) and title.strip() else None
    run_name_value = run_name.strip() if isinstance(run_name, str) and run_name.strip() else None
    flow_name_value = (
        flow_name.strip() if isinstance(flow_name, str) and flow_name.strip() else None
    )
    status_text_value = (
        status_text.strip() if isinstance(status_text, str) and status_text.strip() else None
    )
    statuses_values = (
        [s for s in statuses if isinstance(s, ApprovalStatus)] if isinstance(statuses, list) else []
    )

    if status_text_value:
        filters.append(cast(ApprovalRequestModel.status, String).ilike(f"%{status_text_value}%"))
    if statuses_values:
        filters.append(ApprovalRequestModel.status.in_(statuses_values))
    if title_value:
        filters.append(ApprovalRequestModel.title.ilike(f"%{title_value}%"))
    if run_name_value:
        filters.append(RunModel.name.ilike(f"%{run_name_value}%"))
    if flow_name_value:
        filters.append(RunModel.flow_name.ilike(f"%{flow_name_value}%"))

    sortable_columns = {
        "requested_at": ApprovalRequestModel.requested_at,
        "decided_at": ApprovalRequestModel.decided_at,
        "status": ApprovalRequestModel.status,
        "title": ApprovalRequestModel.title,
        "run_name": RunModel.name,
        "flow_name": RunModel.flow_name,
    }
    sort_by_value = sort_by if isinstance(sort_by, str) else "requested_at"
    sort_dir_value = sort_dir if isinstance(sort_dir, str) else "desc"
    sort_column = sortable_columns.get(sort_by_value, ApprovalRequestModel.requested_at)
    sort_expression = sort_column.desc() if sort_dir_value.lower() == "desc" else sort_column.asc()

    total_query = (
        select(func.count())
        .select_from(ApprovalRequestModel)
        .outerjoin(RunModel, ApprovalRequestModel.run_id == RunModel.id)
        .where(*filters)
    )
    total = (await db.execute(total_query)).scalar_one()
    total_pages = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    query = (
        select(ApprovalRequestModel)
        .outerjoin(RunModel, ApprovalRequestModel.run_id == RunModel.id)
        .options(joinedload(ApprovalRequestModel.run))
        .where(*filters)
        .order_by(sort_expression, ApprovalRequestModel.id.desc())
        .offset(offset)
        .limit(per_page)
    )

    result = await db.execute(query)
    approvals = result.scalars().unique().all()

    # Build response with run context
    items = [_list_item(approval) for approval in approvals]

    return ApprovalListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get(
    "/pending",
    response_model=ApprovalListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_pending_approvals(
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    per_page: int = Query(50, ge=1, le=500, description="Items per page"),
    sort_by: Literal[
        "requested_at",
        "decided_at",
        "status",
        "title",
        "run_name",
        "flow_name",
    ] = Query(
        "requested_at",
        description="Sort column: requested_at, decided_at, status, title, run_name, flow_name",
    ),
    sort_dir: Literal["asc", "desc"] = Query("asc", description="Sort direction: asc or desc"),
    title: str | None = Query(None, description="Filter by approval title (contains match)"),
    run_name: str | None = Query(None, description="Filter by run name (contains match)"),
    flow_name: str | None = Query(None, description="Filter by flow name (contains match)"),
    status_text: str | None = Query(
        None,
        description="Filter by status text (contains match, optional for consistency)",
    ),
    db: AsyncSession = Depends(get_db),
) -> ApprovalListResponse:
    """List only pending approval requests.

    Convenience endpoint for the Approvals page.
    Defaults to requested_at ascending (oldest first - FIFO).
    Clients may override sort_by/sort_dir when needed.
    """
    filters = [ApprovalRequestModel.status == ApprovalStatus.PENDING]
    title_value = title.strip() if isinstance(title, str) and title.strip() else None
    run_name_value = run_name.strip() if isinstance(run_name, str) and run_name.strip() else None
    flow_name_value = (
        flow_name.strip() if isinstance(flow_name, str) and flow_name.strip() else None
    )
    status_text_value = (
        status_text.strip() if isinstance(status_text, str) and status_text.strip() else None
    )

    if title_value:
        filters.append(ApprovalRequestModel.title.ilike(f"%{title_value}%"))
    if run_name_value:
        filters.append(RunModel.name.ilike(f"%{run_name_value}%"))
    if flow_name_value:
        filters.append(RunModel.flow_name.ilike(f"%{flow_name_value}%"))
    if status_text_value:
        filters.append(cast(ApprovalRequestModel.status, String).ilike(f"%{status_text_value}%"))

    sortable_columns = {
        "requested_at": ApprovalRequestModel.requested_at,
        "decided_at": ApprovalRequestModel.decided_at,
        "status": ApprovalRequestModel.status,
        "title": ApprovalRequestModel.title,
        "run_name": RunModel.name,
        "flow_name": RunModel.flow_name,
    }
    sort_by_value = sort_by if isinstance(sort_by, str) else "requested_at"
    sort_dir_value = sort_dir if isinstance(sort_dir, str) else "asc"
    sort_column = sortable_columns.get(sort_by_value, ApprovalRequestModel.requested_at)
    sort_expression = sort_column.desc() if sort_dir_value.lower() == "desc" else sort_column.asc()

    total_query = (
        select(func.count())
        .select_from(ApprovalRequestModel)
        .outerjoin(RunModel, ApprovalRequestModel.run_id == RunModel.id)
        .where(*filters)
    )
    total = (await db.execute(total_query)).scalar_one()
    total_pages = max(1, (total + per_page - 1) // per_page)
    offset = (page - 1) * per_page

    query = (
        select(ApprovalRequestModel)
        .outerjoin(RunModel, ApprovalRequestModel.run_id == RunModel.id)
        .options(joinedload(ApprovalRequestModel.run))
        .where(*filters)
        .order_by(sort_expression, ApprovalRequestModel.id.desc())
        .offset(offset)
        .limit(per_page)
    )

    result = await db.execute(query)
    approvals = result.scalars().unique().all()

    # Build response with run context
    items = [_list_item(approval) for approval in approvals]

    return ApprovalListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get(
    "/{approval_id}",
    response_model=ApprovalListItem,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_approval(
    approval_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> ApprovalListItem:
    """Get a single approval request by ID."""
    query = (
        select(ApprovalRequestModel)
        .options(joinedload(ApprovalRequestModel.run))
        .where(ApprovalRequestModel.id == approval_id)
    )

    result = await db.execute(query)
    approval = result.scalar_one_or_none()

    if not approval:
        raise HTTPException(status_code=404, detail="Approval request not found")

    return _list_item(approval)


async def _pending_approval_for_decision(
    db: AsyncSession, approval_id: UUID, org: CurrentOrg
) -> ApprovalRequestModel:
    """The approval to decide, with its run: 404 outside the caller's org, 409 if not pending."""
    # Strict org filter: the shared-org read fallback widens SELECTs to the
    # shared org, and a decision is a write that must stay in the caller's
    # own organization.
    query = (
        select(ApprovalRequestModel)
        .options(joinedload(ApprovalRequestModel.run))
        .where(ApprovalRequestModel.id == approval_id, org_filter(ApprovalRequestModel, org))
    )
    approval = (await db.execute(query)).scalar_one_or_none()
    if not approval:
        raise approval_not_found()
    if approval.status != ApprovalStatus.PENDING:
        raise approval_not_pending(approval)
    return approval


@router.post(
    "/{approval_id}/decision",
    response_model=ApprovalRequest,
    responses=AUTH_ERROR_RESPONSES,
)
async def submit_approval_decision(
    approval_id: UUID,
    request: ApprovalDecisionRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApprovalRequest:
    """Submit a decision (approve/reject) for an approval request.

    This endpoint:
    1. Validates the approval exists in the caller's organization
    2. Validates the approval is still PENDING
    3. Records the decision against the authenticated principal
    4. Signals the Temporal workflow with the decision, once it is committed
    5. Dispatches approval notification

    Returns the updated approval request.
    Returns 409 if approval is not pending (already decided/expired).
    """
    approval = await _pending_approval_for_decision(db, approval_id, org)
    await decide_as_person(
        db,
        approval,
        request,
        principal=principal,
        org=org,
        workflow_id=approval.run.workflow_id if approval.run else None,
        background_tasks=background_tasks,
    )
    return ApprovalRequest.model_validate(approval)


@router.post(
    "/{approval_id}/override",
    response_model=ApprovalRequest,
    responses=AUTH_ERROR_RESPONSES,
)
async def override_external_approval(
    approval_id: UUID,
    request: ApprovalDecisionRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ApprovalRequest:
    """Decide an approval an external system decides (Jira, ServiceNow) in Hegemony instead.

    The route of ``approval:override`` (admins by default; the RBAC
    middleware checks the action and its step-up setting). It is the only way
    a person decides an external approval: the decision routes refuse one with
    403. This route refuses, with 409, an approval a person in Hegemony decides.
    The decision is recorded as an override: in its comment and in the audit
    entry (``override: true`` with the provider).
    """
    approval = await _pending_approval_for_decision(db, approval_id, org)
    if not is_external(approval):
        raise HTTPException(
            status_code=409,
            detail="This approval is decided in Hegemony; there is nothing to override",
        )
    await decide_as_person(
        db,
        approval,
        request,
        principal=principal,
        org=org,
        workflow_id=approval.run.workflow_id if approval.run else None,
        background_tasks=background_tasks,
        via_override=True,
    )
    return ApprovalRequest.model_validate(approval)
