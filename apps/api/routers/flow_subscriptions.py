# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow notification subscription endpoints.

Binds notification destinations to flow events.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core.enums import (
    AuditAction,
    AuditOutcome,
    AuditResourceType,
    NotificationDestinationType,
)

from ..audit import emit_audit_log, entity_to_dict
from ..auth import CurrentOrg
from ..db import get_db
from ..models import (
    FlowDefinition as FlowDefinitionModel,
    FlowNotificationSubscription as SubscriptionModel,
    NotificationDestination as DestinationModel,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    DeleteResponse,
    FlowNotificationSubscription,
    FlowNotificationSubscriptionCreate,
    FlowNotificationSubscriptionUpdate,
)
from ..tenancy import OrgContext
from ..tenancy_orm import org_filter, org_read_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/flows/{flow_id}/notifications", tags=["flow-notifications"])


SUBSCRIPTION_AUDIT_FIELDS = ["id", "flow_id", "destination_id", "event", "enabled", "filters_json"]


async def _audit_subscription(
    db: AsyncSession,
    subscription: SubscriptionModel,
    *,
    event_type: str,
    action: AuditAction,
    before: dict | None = None,
    after: dict | None = None,
    destination_name: str | None = None,
) -> None:
    """Record a subscription change under its flow's org; the actor comes from the request."""
    await emit_audit_log(
        db,
        event_type,
        action,
        AuditOutcome.SUCCESS,
        AuditResourceType.FLOW_NOTIFICATION_SUBSCRIPTION,
        before_state=before,
        after_state=after,
        extra_details={
            "flow_id": str(subscription.flow_id),
            "destination_name": destination_name,
        },
        entity=subscription,
        resource_name=str(getattr(subscription.event, "value", subscription.event)),
    )


async def _get_flow_or_404(flow_id: UUID, db: AsyncSession, org: OrgContext) -> FlowDefinitionModel:
    """Get flow by ID within the active org (or the shared org) or raise 404.

    Consumers may wire their own destinations to a shared org's flow — the
    subscription row itself always belongs to the caller's org.
    """
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id, org_read_filter(FlowDefinitionModel, org)
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    return flow


async def _get_destination_or_404(
    destination_id: UUID, db: AsyncSession, org: OrgContext
) -> DestinationModel:
    """Get destination by ID within the active org (or the shared org) or raise 404.

    A shared org's destination is usable read-only; any other cross-org
    reference reads as 404.
    """
    result = await db.execute(
        select(DestinationModel).where(
            DestinationModel.id == destination_id, org_read_filter(DestinationModel, org)
        )
    )
    destination = result.scalar_one_or_none()
    if not destination:
        raise HTTPException(status_code=404, detail="Destination not found")
    return destination


@router.get(
    "/subscriptions",
    response_model=list[FlowNotificationSubscription],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_subscriptions(
    flow_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[FlowNotificationSubscription]:
    """List all notification subscriptions for a flow."""
    # Verify flow exists in the active org
    await _get_flow_or_404(flow_id, db, org)

    # Use eager loading to avoid N+1 query
    result = await db.execute(
        select(SubscriptionModel)
        .options(selectinload(SubscriptionModel.destination))
        .where(SubscriptionModel.flow_id == flow_id)
        .order_by(SubscriptionModel.event)
    )
    subscriptions = result.scalars().all()

    # Enrich with destination info from eager-loaded relationship
    responses = []
    for sub in subscriptions:
        sub_schema = FlowNotificationSubscription.model_validate(sub)
        if sub.destination:
            sub_schema.destination_name = sub.destination.name
            sub_schema.destination_type = NotificationDestinationType(sub.destination.type)
        responses.append(sub_schema)

    return responses


@router.post(
    "/subscriptions",
    response_model=FlowNotificationSubscription,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_subscription(
    flow_id: UUID,
    request: FlowNotificationSubscriptionCreate,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowNotificationSubscription:
    """Create a notification subscription for a flow."""
    # Verify flow exists in the active org
    await _get_flow_or_404(flow_id, db, org)

    # Event validation is now handled by Pydantic schema (NotificationEvent enum)

    # Verify destination exists and is enabled
    destination = await _get_destination_or_404(request.destination_id, db, org)
    if not destination.enabled:
        raise HTTPException(
            status_code=400,
            detail=f"Destination '{destination.name}' is disabled. Enable it first.",
        )

    # Check for a duplicate local subscription.
    existing = await db.execute(
        select(SubscriptionModel).where(
            SubscriptionModel.org_id == org.org_id,
            SubscriptionModel.flow_id == flow_id,
            SubscriptionModel.destination_id == request.destination_id,
            SubscriptionModel.event == request.event,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail=f"Subscription for event '{request.event}' to this destination already exists",
        )

    subscription = SubscriptionModel(
        id=uuid4(),
        org_id=org.org_id,
        flow_id=flow_id,
        destination_id=request.destination_id,
        event=request.event,
        enabled=request.enabled,
        filters_json=request.filters_json,
        created_at=datetime.now(UTC),
    )
    db.add(subscription)
    await _audit_subscription(
        db,
        subscription,
        event_type="entity.created",
        action=AuditAction.CREATE,
        after=entity_to_dict(subscription, SUBSCRIPTION_AUDIT_FIELDS),
        destination_name=destination.name,
    )
    await db.commit()
    await db.refresh(subscription)

    logger.info(
        "create_flow_notification_subscription: subscription_id=%s, flow_id=%s, destination_id=%s, event=%s",
        subscription.id,
        flow_id,
        request.destination_id,
        request.event,
    )

    response = FlowNotificationSubscription.model_validate(subscription)
    response.destination_name = destination.name
    response.destination_type = NotificationDestinationType(destination.type)
    return response


@router.patch(
    "/subscriptions/{subscription_id}",
    response_model=FlowNotificationSubscription,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_subscription(
    flow_id: UUID,
    subscription_id: UUID,
    request: FlowNotificationSubscriptionUpdate,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FlowNotificationSubscription:
    """Update a notification subscription."""
    # Verify subscription exists in the active org and belongs to this flow
    result = await db.execute(
        select(SubscriptionModel)
        .options(selectinload(SubscriptionModel.destination))
        .where(
            SubscriptionModel.id == subscription_id,
            SubscriptionModel.flow_id == flow_id,
            org_filter(SubscriptionModel, org),
        )
    )
    subscription = result.scalar_one_or_none()
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")

    before_state = entity_to_dict(subscription, SUBSCRIPTION_AUDIT_FIELDS)

    # Update fields that were provided
    update_data = request.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(subscription, field, value)

    await _audit_subscription(
        db,
        subscription,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before=before_state,
        after=entity_to_dict(subscription, SUBSCRIPTION_AUDIT_FIELDS),
        destination_name=subscription.destination.name if subscription.destination else None,
    )
    await db.commit()
    await db.refresh(subscription)

    logger.info(
        "update_flow_notification_subscription: subscription_id=%s, flow_id=%s",
        subscription.id,
        flow_id,
    )

    # Enrich with destination info from eager-loaded relationship
    response = FlowNotificationSubscription.model_validate(subscription)
    if subscription.destination:
        response.destination_name = subscription.destination.name
        response.destination_type = NotificationDestinationType(subscription.destination.type)
    return response


@router.delete(
    "/subscriptions/{subscription_id}",
    response_model=DeleteResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_subscription(
    flow_id: UUID,
    subscription_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> DeleteResponse:
    """Delete a notification subscription."""
    # Verify subscription exists in the active org and belongs to this flow
    result = await db.execute(
        select(SubscriptionModel).where(
            SubscriptionModel.id == subscription_id,
            SubscriptionModel.flow_id == flow_id,
            org_filter(SubscriptionModel, org),
        )
    )
    subscription = result.scalar_one_or_none()
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")

    logger.info(
        "delete_flow_notification_subscription: subscription_id=%s, flow_id=%s, event=%s",
        subscription.id,
        flow_id,
        subscription.event,
    )

    await _audit_subscription(
        db,
        subscription,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        before=entity_to_dict(subscription, SUBSCRIPTION_AUDIT_FIELDS),
    )
    await db.delete(subscription)
    await db.commit()

    return DeleteResponse(status="deleted", id=subscription_id)
