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
from packages.core.enums import ApprovalKind, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log_now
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
    ApprovalRequest,
    DecisionOption,
)
from ..services.approval_decisions import (
    approval_not_found,
    approval_not_pending,
    decide_pending_approval,
    decision_signal_payload,
    resolve_decision,
)
from ..services.approval_node_templates import approval_node_notification_templates
from ..services.notifications import build_approval_context, trigger_notification_workflow
from ..temporal_client import get_temporal_client
from ..tenancy_orm import org_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])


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
    items = [
        ApprovalListItem(
            id=approval.id,
            run_id=approval.run_id,
            step_run_id=approval.step_run_id,
            step_id=approval.step_id,
            title=approval.title,
            message=approval.message,
            status=approval.status,
            requested_at=approval.requested_at,
            decided_at=approval.decided_at,
            decided_by=approval.decided_by,
            decision_comment=approval.decision_comment,
            timeout_seconds=approval.timeout_seconds,
            meta_json=approval.meta_json or {},
            kind=ApprovalKind(approval.kind),
            options=[DecisionOption(**o) for o in approval.options],
            chosen_option=approval.chosen_option,
            run_name=approval.run.name if approval.run else None,
            flow_name=approval.run.flow_name if approval.run else None,
        )
        for approval in approvals
    ]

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
    items = [
        ApprovalListItem(
            id=approval.id,
            run_id=approval.run_id,
            step_run_id=approval.step_run_id,
            step_id=approval.step_id,
            title=approval.title,
            message=approval.message,
            status=approval.status,
            requested_at=approval.requested_at,
            decided_at=approval.decided_at,
            decided_by=approval.decided_by,
            decision_comment=approval.decision_comment,
            timeout_seconds=approval.timeout_seconds,
            meta_json=approval.meta_json or {},
            kind=ApprovalKind(approval.kind),
            options=[DecisionOption(**o) for o in approval.options],
            chosen_option=approval.chosen_option,
            run_name=approval.run.name if approval.run else None,
            flow_name=approval.run.flow_name if approval.run else None,
        )
        for approval in approvals
    ]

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

    return ApprovalListItem(
        id=approval.id,
        run_id=approval.run_id,
        step_run_id=approval.step_run_id,
        step_id=approval.step_id,
        title=approval.title,
        message=approval.message,
        status=approval.status,
        requested_at=approval.requested_at,
        decided_at=approval.decided_at,
        decided_by=approval.decided_by,
        decision_comment=approval.decision_comment,
        timeout_seconds=approval.timeout_seconds,
        meta_json=approval.meta_json or {},
        kind=ApprovalKind(approval.kind),
        options=[DecisionOption(**o) for o in approval.options],
        chosen_option=approval.chosen_option,
        run_name=approval.run.name if approval.run else None,
        flow_name=approval.run.flow_name if approval.run else None,
    )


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
    # Strict org filter: the shared-org read fallback widens SELECTs to the
    # shared org, and a decision is a write that must stay in the caller's
    # own organization.
    query = (
        select(ApprovalRequestModel)
        .options(joinedload(ApprovalRequestModel.run))
        .where(ApprovalRequestModel.id == approval_id, org_filter(ApprovalRequestModel, org))
    )
    result = await db.execute(query)
    approval = result.scalar_one_or_none()

    if not approval:
        raise approval_not_found()

    if approval.status != ApprovalStatus.PENDING:
        raise approval_not_pending(approval)

    resolved = resolve_decision(approval, request)
    workflow_id = approval.run.workflow_id if approval.run else None
    # Decides only while the row is still pending, so of two approvers at the
    # same moment one gets 409 here and sends no signal.
    await decide_pending_approval(
        db,
        approval,
        status=resolved.status,
        comment=request.comment,
        principal=principal,
        org=org,
        chosen_option=resolved.option,
    )

    # Signal only once the decision is durable, so a write the database
    # refuses can never reach the workflow, and before anything else touches
    # the database, so a later failure cannot keep the workflow waiting.
    if workflow_id:
        try:
            client = await get_temporal_client()
            handle = client.get_workflow_handle(workflow_id)
            await handle.signal(
                "approval_decision",
                decision_signal_payload(approval, request, resolved, principal),
            )
            logger.info(
                f"Sent approval decision signal: workflow={workflow_id}, "
                f"decision={request.decision}"
            )
        except Exception as e:
            logger.error(
                "Failed to signal workflow for approval decision: approval=%s (%s)",
                approval.id,
                type(e).__name__,
            )
            # The decision is already durable (committed above); record that the
            # workflow never heard about it instead of pretending to roll back,
            # and answer 500 like the run-specific decision route does.
            await emit_audit_log_now(
                event_type="approval.signal_failed",
                action=resolved.audit_action,
                outcome=AuditOutcome.FAILURE,
                resource_type=AuditResourceType.APPROVAL,
                entity=approval,
                extra_details={
                    "stage": "temporal_signal",
                    "run_id": str(approval.run_id),
                    "code": "APPROVAL_SIGNAL_FAILED",
                },
                db=db,
            )
            raise HTTPException(
                status_code=500, detail="Approval decision saved, but workflow notification failed."
            ) from e

    await db.refresh(approval)

    notification_event = resolved.notification_event
    approval_context = build_approval_context(approval)
    approval_run_id = approval.run_id

    async def _dispatch_approval_notification() -> None:
        from ..db import async_session_factory

        if not approval_run_id:
            return

        try:
            async with async_session_factory() as bg_db:
                run_result = await bg_db.execute(
                    select(RunModel).where(RunModel.id == approval_run_id)
                )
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
        except Exception:
            logger.exception("Approval notification dispatch failed")

    background_tasks.add_task(_dispatch_approval_notification)

    return ApprovalRequest.model_validate(approval)
