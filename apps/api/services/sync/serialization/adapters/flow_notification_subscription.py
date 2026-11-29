# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for flow notification subscriptions."""

from __future__ import annotations

from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import FlowDefinition, FlowNotificationSubscription, NotificationDestination
from .....schemas_config_exchange import FlowNotificationSubscriptionBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_string_dict, _slug


def _parse_natural_key(natural_key: str) -> tuple[str, str, str]:
    parts = natural_key.rsplit(":", 2)
    if len(parts) != 3 or any(not part.strip() for part in parts):
        raise PlatformSyncError(
            "OPERATOR_ACTION_REQUIRED",
            detail=(
                "Flow notification subscription natural_key must have shape "
                f"'flow:destination:event'; got {natural_key!r}"
            ),
        )
    return parts[0], parts[1], parts[2]


class FlowNotificationSubscriptionAdapter(PlatformSyncAdapter):
    """Exports and applies subscriptions binding a flow's events to a destination.

    The natural key is the flow, destination, and event together, since a flow may
    notify several destinations about several events.
    """

    family = PlatformSyncResourceFamily.FLOW_NOTIFICATION_SUBSCRIPTION

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`FlowNotificationSubscriptionBundle`."""
        return FlowNotificationSubscriptionBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export subscriptions whose flow and destination both still exist.

        Rows referencing a deleted flow or destination are skipped rather than
        exported dangling; keys take the ``flow:destination:event`` shape.
        """
        subscriptions = (
            (
                await db.execute(
                    select(FlowNotificationSubscription).order_by(
                        FlowNotificationSubscription.created_at.asc()
                    )
                )
            )
            .scalars()
            .all()
        )

        flow_ids = sorted({sub.flow_id for sub in subscriptions})
        destination_ids = sorted({sub.destination_id for sub in subscriptions})
        flows = (
            (await db.execute(select(FlowDefinition).where(FlowDefinition.id.in_(flow_ids))))
            .scalars()
            .all()
            if flow_ids
            else []
        )
        destinations = (
            (
                await db.execute(
                    select(NotificationDestination).where(
                        NotificationDestination.id.in_(destination_ids)
                    )
                )
            )
            .scalars()
            .all()
            if destination_ids
            else []
        )

        flow_name_by_id = {flow.id: flow.name for flow in flows if flow.deleted_at is None}
        destination_name_by_id = {
            destination.id: destination.name
            for destination in destinations
            if destination.deleted_at is None
        }

        exports: list[AdapterExportItem] = []
        for row in subscriptions:
            flow_name = flow_name_by_id.get(row.flow_id)
            destination_name = destination_name_by_id.get(row.destination_id)
            if not flow_name or not destination_name:
                continue
            natural_key = f"{flow_name}:{destination_name}:{row.event}"
            exports.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=natural_key,
                    relative_path=f"flow_notification_subscriptions/{_slug(natural_key)}.yaml",
                    payload={
                        "flow": flow_name,
                        "destination": destination_name,
                        "event": row.event,
                        "enabled": row.enabled,
                        "filters_json": row.filters_json,
                    },
                )
            )
        return exports

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live payloads keyed by ``flow:destination:event``, via :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the subscription identified by ``natural_key``.

        The flow and destination are resolved by name, from the payload when given
        and otherwise from the natural-key parts, and must already exist.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the natural key is
                malformed or the referenced flow or destination is missing.
        """
        parts = _parse_natural_key(natural_key)
        flow_name = str(payload.get("flow") or parts[0]).strip()
        destination_name = str(payload.get("destination") or parts[1]).strip()
        event = str(payload.get("event") or parts[2]).strip()

        flow = (
            await db.execute(
                select(FlowDefinition).where(
                    FlowDefinition.name == flow_name, FlowDefinition.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        if flow is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=f"Flow notification subscription dependency is missing flow '{flow_name}'",
            )

        destination = (
            await db.execute(
                select(NotificationDestination).where(
                    NotificationDestination.name == destination_name,
                    NotificationDestination.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if destination is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    "Flow notification subscription dependency is missing destination "
                    f"'{destination_name}'"
                ),
            )

        existing = (
            await db.execute(
                select(FlowNotificationSubscription).where(
                    FlowNotificationSubscription.flow_id == flow.id,
                    FlowNotificationSubscription.destination_id == destination.id,
                    FlowNotificationSubscription.event == event,
                )
            )
        ).scalar_one_or_none()

        filters_json = _coerce_string_dict(payload.get("filters_json"))

        if existing is None:
            db.add(
                FlowNotificationSubscription(
                    id=uuid4(),
                    flow_id=flow.id,
                    destination_id=destination.id,
                    event=event,
                    enabled=bool(payload.get("enabled", True)),
                    filters_json=filters_json if isinstance(filters_json, dict) else {},
                )
            )
            return

        existing.enabled = bool(payload.get("enabled", existing.enabled))
        existing.filters_json = filters_json if isinstance(filters_json, dict) else {}
