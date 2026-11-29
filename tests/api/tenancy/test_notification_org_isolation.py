# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tenant isolation for subscriptions attached to shared notification resources."""

from uuid import uuid4

import pytest

from apps.api.models import (
    FlowDefinition,
    FlowNotificationSubscription,
    NotificationDestination,
)
from apps.api.services.notifications import get_notification_destinations_for_event


@pytest.mark.asyncio
async def test_shared_resource_subscriptions_are_unique_and_resolved_per_org(
    db_session,
    default_org,
    second_org,
):
    flow = FlowDefinition(
        id=uuid4(),
        org_id=default_org.id,
        name="Shared notification flow",
        version=1,
        definition_json={"graph": {"nodes": [], "edges": []}},
    )
    destination = NotificationDestination(
        id=uuid4(),
        org_id=default_org.id,
        name="Shared operations channel",
        type="email",
        enabled=True,
        config_json={"to": ["ops@example.test"]},
    )
    db_session.add_all([flow, destination])
    await db_session.flush()

    event = "run.completed"
    db_session.add_all(
        [
            FlowNotificationSubscription(
                id=uuid4(),
                org_id=default_org.id,
                flow_id=flow.id,
                destination_id=destination.id,
                event=event,
                enabled=True,
            ),
            FlowNotificationSubscription(
                id=uuid4(),
                org_id=second_org.id,
                flow_id=flow.id,
                destination_id=destination.id,
                event=event,
                enabled=True,
            ),
        ]
    )

    # The per-org constraint permits both tenants to subscribe the same shared
    # flow/destination/event tuple.
    await db_session.commit()

    default_destinations, _ = await get_notification_destinations_for_event(
        db_session,
        flow.id,
        event,
        org_id=default_org.id,
    )
    second_destinations, _ = await get_notification_destinations_for_event(
        db_session,
        flow.id,
        event,
        org_id=second_org.id,
    )

    # Each run resolves only its owning organization's local subscription.
    assert [d["name"] for d in default_destinations] == ["Shared operations channel"]
    assert [d["name"] for d in second_destinations] == ["Shared operations channel"]
