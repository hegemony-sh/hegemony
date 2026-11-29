# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for step-up authentication overrides."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....auth.permissions import get_action, is_step_up_editable
from .....models import PermissionStepUpOverride
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug

_ACTION_KEY_PATTERN = r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$"


class PermissionStepUpOverridePayload(BaseModel):
    """Internal payload shape for one step-up authentication override."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., min_length=3, max_length=100, pattern=_ACTION_KEY_PATTERN)
    required: StrictBool


class PermissionStepUpOverrideAdapter(PlatformSyncAdapter):
    """Exports and applies step-up authentication overrides, keyed by action key."""

    family = PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`PermissionStepUpOverridePayload` as this family's payload model."""
        return PermissionStepUpOverridePayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the portable :class:`PermissionStepUpOverrideBundle` shape used to validate exports."""
        from .....schemas_config_exchange import PermissionStepUpOverrideBundle

        return PermissionStepUpOverrideBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every override, keyed by its ``resource:verb`` action and ordered by action."""
        rows = (
            (
                await db.execute(
                    select(PermissionStepUpOverride).order_by(PermissionStepUpOverride.action.asc())
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.action,
                relative_path=f"permission_step_up_overrides/{_slug(row.action)}.yaml",
                payload={
                    "action": row.action,
                    "required": bool(row.required),
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the live override payloads keyed by their action natural key."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    @staticmethod
    def _parse_natural_key(natural_key: str) -> str:
        action = natural_key.strip()
        if not action:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Invalid permission step-up override natural_key: {natural_key!r}",
            )
        return action

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the override for the action named by ``natural_key``.

        The action parsed from ``natural_key`` is authoritative: a payload whose
        ``action`` disagrees with it is rejected, as is an action that is not
        registered or one whose step-up authentication may not be switched (a
        policy that signs nobody in, or the pinned ``permission:manage``), and
        a ``required`` that is not a boolean - all ``BUNDLE_INVALID``.
        """
        action_key = self._parse_natural_key(natural_key)
        payload_action = payload.get("action")
        if payload_action is not None and str(payload_action).strip() != action_key:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    "Permission step-up override payload action does not match natural_key: "
                    f"{payload_action!r} != {action_key!r}"
                ),
            )
        required = payload.get("required")
        if not isinstance(required, bool):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Permission step-up override for {action_key} needs required: true or false",
            )
        action = get_action(action_key)
        if action is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Permission step-up override action is not registered: {action_key}",
            )
        if not is_step_up_editable(action):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Step-up authentication cannot be switched for {action_key}: its policy "
                    "signs nobody in, or the action is pinned"
                ),
            )

        existing = (
            await db.execute(
                select(PermissionStepUpOverride).where(
                    PermissionStepUpOverride.action == action_key
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(PermissionStepUpOverride(id=uuid4(), action=action_key, required=required))
            return

        existing.required = required
        existing.updated_at = datetime.now(UTC)
