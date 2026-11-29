# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for notification destinations."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import NotificationDestinationType, PlatformSyncResourceFamily

from .....models import NotificationDestination
from .....schemas_config_exchange import NotificationDestinationBundle
from ....notification_credentials import (
    credential_field_error_message,
    credential_field_errors,
    redact_destination_config,
)
from ....notification_registry import preset_destination_type_error
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_string_dict, _slug

logger = logging.getLogger(__name__)

_BASE_DESTINATION_TYPES = {t.value for t in NotificationDestinationType}


def _validate_destination_type(name: str, type_str: str, config_json: dict[str, Any]) -> None:
    """Validate a destination type + config against the notification registry.

    Base transports (email/shoutrrr/outgoing_webhook) are always accepted —
    their configs carry secret references the import cannot resolve. Preset
    types go through the same shared check as the public API
    (:func:`preset_destination_type_error`), so imports and the REST surface
    apply identical rules and wording. Credential fields must hold references
    for every type.
    """
    plaintext_fields = credential_field_errors(type_str, config_json)
    if plaintext_fields:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=(
                f"Notification destination '{name}': "
                f"{credential_field_error_message(plaintext_fields)}"
            ),
        )
    if type_str in _BASE_DESTINATION_TYPES:
        return
    error = preset_destination_type_error(type_str, config_json)
    if error is not None:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Notification destination '{name}': {error}",
        )


class NotificationDestinationAdapter(PlatformSyncAdapter):
    """Exports and applies notification destinations.

    The destination type is checked against the live notification registry rather
    than a closed enum, so plugin-supplied preset types round-trip.
    """

    family = PlatformSyncResourceFamily.NOTIFICATION_DESTINATION

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`NotificationDestinationBundle`."""
        return NotificationDestinationBundle

    def check_payload(self, payload: dict[str, Any]) -> None:
        """Refuse a type or credential field :meth:`apply_upsert` would refuse."""
        name = str(payload.get("name") or "<unknown>")
        config = payload.get("config_json")
        _validate_destination_type(
            name,
            str(payload.get("type") or "email"),
            _coerce_string_dict(config) if isinstance(config, dict) else {},
        )

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted destination, keyed by name and ordered by name."""
        rows = (
            (
                await db.execute(
                    select(NotificationDestination)
                    .where(NotificationDestination.deleted_at.is_(None))
                    .order_by(NotificationDestination.name.asc())
                )
            )
            .scalars()
            .all()
        )
        items: list[AdapterExportItem] = []
        for row in rows:
            # Plaintext credential values saved before those fields accepted
            # references only are exported redacted, never as stored.
            config_json, redacted = redact_destination_config(row.type, row.config_json)
            if redacted:
                logger.warning(  # nosemgrep: python-logger-credential-disclosure
                    "Notification destination '%s' exported with credential fields %s "
                    "redacted; replace the stored plaintext values with secret references",
                    row.name,
                    ", ".join(redacted),
                )
            items.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=row.name,
                    relative_path=f"notification_destinations/{_slug(row.name)}.yaml",
                    payload={
                        "name": row.name,
                        "type": row.type,
                        "enabled": row.enabled,
                        "config_json": config_json,
                    },
                )
            )
        return items

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live destination payloads keyed by name, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the destination named ``natural_key``.

        The type is checked via :func:`_validate_destination_type`; when the payload
        omits it, an update keeps the destination's current type while a create falls
        back to ``email``. An absent ``config_json`` leaves the stored config
        untouched on update.
        """
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(
                select(NotificationDestination).where(
                    NotificationDestination.name == name,
                    NotificationDestination.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

        raw_config_json = payload.get("config_json")
        config_json = (
            _coerce_string_dict(raw_config_json) if isinstance(raw_config_json, dict) else None
        )

        # On update, an absent type keeps the destination's current type instead
        # of silently resetting it to the "email" create-default. Unreachable via
        # validated bundles (type is required there) but apply_upsert takes a
        # raw dict, so direct callers get the safe behavior.
        raw_type = payload.get("type")
        if raw_type:
            type_str = str(raw_type)
        elif existing is not None:
            type_str = existing.type
        else:
            type_str = "email"
        _validate_destination_type(name, type_str, config_json or {})

        if existing is None:
            db.add(
                NotificationDestination(
                    id=uuid4(),
                    name=name,
                    type=type_str,
                    enabled=bool(payload.get("enabled", True)),
                    config_json=config_json or {},
                )
            )
            return

        existing.type = type_str
        existing.enabled = bool(payload.get("enabled", existing.enabled))
        if config_json is not None:
            existing.config_json = config_json
        existing.updated_at = datetime.now(UTC)
