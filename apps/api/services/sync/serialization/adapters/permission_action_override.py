# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for action-level permission overrides."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....auth.permissions import get_action, is_action_override_compatible
from .....models import PermissionActionOverride
from .....schemas import PermissionPolicyName
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug

_ACTION_KEY_PATTERN = r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$"


class PermissionActionOverridePayload(BaseModel):
    """Internal payload shape for one action permission override."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., min_length=3, max_length=100, pattern=_ACTION_KEY_PATTERN)
    policy: PermissionPolicyName


class PermissionActionOverrideAdapter(PlatformSyncAdapter):
    """Exports and applies action-level permission overrides, keyed by action key."""

    family = PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`PermissionActionOverridePayload` as this family's payload model."""
        return PermissionActionOverridePayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the portable :class:`PermissionActionOverrideBundle` shape used to validate exports."""
        from .....schemas_config_exchange import PermissionActionOverrideBundle

        return PermissionActionOverrideBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every override, keyed by its ``resource:verb`` action and ordered by action."""
        rows = (
            (
                await db.execute(
                    select(PermissionActionOverride).order_by(PermissionActionOverride.action.asc())
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.action,
                relative_path=f"permission_action_overrides/{_slug(row.action)}.yaml",
                payload={
                    "action": row.action,
                    "policy": row.policy,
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
                detail=f"Invalid permission action override natural_key: {natural_key!r}",
            )
        return action

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the override for the action named by ``natural_key``.

        The action parsed from ``natural_key`` is authoritative: a payload whose
        ``action`` disagrees with it is rejected, as is an action that is not
        registered or a policy that is not compatible with the action (its
        default policy must be editable and a target-org policy needs an
        ``{org_ref}`` parameter on every route) - all ``BUNDLE_INVALID``.
        """
        action_key = self._parse_natural_key(natural_key)
        payload_action = payload.get("action")
        if payload_action is not None and str(payload_action).strip() != action_key:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    "Permission action override payload action does not match natural_key: "
                    f"{payload_action!r} != {action_key!r}"
                ),
            )
        policy = str(payload.get("policy") or "")
        action = get_action(action_key)
        if action is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Permission action override action is not registered: {action_key}",
            )
        if not is_action_override_compatible(action, policy):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Permission action override policy {policy!r} is not valid for "
                    f"{action_key} (default: {action.policy_name})"
                ),
            )

        existing = (
            await db.execute(
                select(PermissionActionOverride).where(
                    PermissionActionOverride.action == action_key
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                PermissionActionOverride(
                    id=uuid4(),
                    action=action_key,
                    policy=policy,
                )
            )
            return

        existing.policy = policy
        existing.updated_at = datetime.now(UTC)
