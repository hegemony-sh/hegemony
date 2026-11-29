# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for route permission overrides."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....auth.permissions import (
    get_registered_permission,
    get_yaml_policy_name,
    is_permission_override_compatible,
)
from .....models import PermissionOverride
from .....schemas import PermissionPolicyName
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug


class PermissionOverridePayload(BaseModel):
    """Internal payload shape for one route permission override."""

    model_config = ConfigDict(extra="forbid")

    method: str = Field(..., min_length=1, max_length=16)
    path: str = Field(..., min_length=1, max_length=2048)
    policy: PermissionPolicyName


class PermissionOverrideAdapter(PlatformSyncAdapter):
    """Exports and applies per-route permission overrides, keyed by method and path."""

    family = PlatformSyncResourceFamily.PERMISSION_OVERRIDE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`PermissionOverridePayload` as this family's payload model."""
        return PermissionOverridePayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the portable :class:`PermissionOverrideBundle` shape used to validate exports."""
        from .....schemas_config_exchange import PermissionOverrideBundle

        return PermissionOverrideBundle

    @staticmethod
    def _natural_key(method: str, path: str) -> str:
        return f"{method.upper()} {path}"

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every override, keyed ``"METHOD path"`` and ordered by method then path."""
        rows = (
            (
                await db.execute(
                    select(PermissionOverride).order_by(
                        PermissionOverride.method.asc(), PermissionOverride.path.asc()
                    )
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=self._natural_key(row.method, row.path),
                relative_path=f"permission_overrides/{_slug(self._natural_key(row.method, row.path))}.yaml",
                payload={
                    "method": row.method,
                    "path": row.path,
                    "policy": row.policy,
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the live override payloads keyed by their ``"METHOD path"`` natural key."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    @staticmethod
    def _parse_natural_key(natural_key: str) -> tuple[str, str]:
        method, separator, path = natural_key.partition(" ")
        if not separator or not method.strip() or not path.strip():
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Invalid permission override natural_key: {natural_key!r}",
            )
        return method.strip().upper(), path.strip()

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the override for the route named by ``natural_key``.

        The method and path parsed from ``natural_key`` are authoritative: a
        payload whose ``method`` or ``path`` disagrees with them is rejected,
        as is a route that is not registered or a policy that is not compatible
        with the route's registered rule (all ``BUNDLE_INVALID``).
        """
        parsed_method, parsed_path = self._parse_natural_key(natural_key)
        payload_method = payload.get("method")
        if payload_method is not None and str(payload_method).strip().upper() != parsed_method:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    "Permission override payload method does not match natural_key: "
                    f"{payload_method!r} != {parsed_method!r}"
                ),
            )
        payload_path = payload.get("path")
        if payload_path is not None and str(payload_path).strip() != parsed_path:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    "Permission override payload path does not match natural_key: "
                    f"{payload_path!r} != {parsed_path!r}"
                ),
            )
        method = parsed_method
        path = parsed_path
        policy = str(payload.get("policy") or "")
        rule = get_registered_permission(method, path)
        if rule is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Permission override route is not registered: {method} {path}",
            )
        if not is_permission_override_compatible(rule, policy):
            default_policy = get_yaml_policy_name(rule)
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Permission override policy {policy!r} is not valid for "
                    f"{method} {path} (default: {default_policy})"
                ),
            )

        existing = (
            await db.execute(
                select(PermissionOverride).where(
                    PermissionOverride.method == method,
                    PermissionOverride.path == path,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                PermissionOverride(
                    id=uuid4(),
                    method=method,
                    path=path,
                    policy=policy,
                )
            )
            return

        existing.policy = policy
        existing.updated_at = datetime.now(UTC)
