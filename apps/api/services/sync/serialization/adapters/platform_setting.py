# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for platform settings changed in the UI.

Each item is one value a platform admin stored under Settings -> Platform
Configuration, keyed by the setting's name. An import is held to the same
rules as the UI: only an editable setting, never a secret, and the value is
validated together with every other setting before it is stored. The running
processes pick an imported value up on their next refresh.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily
from packages.core.settings import Settings
from packages.core.settings_overrides import (
    SettingsOverrideError,
    applied_overrides,
    build_settings,
)

from .....models import PlatformSettingOverride
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug


class PlatformSettingPayload(BaseModel):
    """Internal payload shape for one stored platform setting."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]*$")
    value: StrictBool | StrictInt | StrictFloat | StrictStr | None


class PlatformSettingAdapter(PlatformSyncAdapter):
    """Exports and applies stored platform settings, keyed by setting name."""

    family = PlatformSyncResourceFamily.PLATFORM_SETTING

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`PlatformSettingPayload` as this family's payload model."""
        return PlatformSettingPayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the portable :class:`PlatformSettingBundle` shape used to validate exports."""
        from .....schemas_config_exchange import PlatformSettingBundle

        return PlatformSettingBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every stored value, ordered by setting name."""
        rows = (
            (
                await db.execute(
                    select(PlatformSettingOverride).order_by(PlatformSettingOverride.key.asc())
                )
            )
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.key,
                relative_path=f"platform_settings/{_slug(row.key)}.yaml",
                payload={"key": row.key, "value": row.value},
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the live payloads keyed by setting name."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    @staticmethod
    def _check_key(key: str) -> None:
        from ....platform_configuration import (
            NotEditableError,
            UnknownSettingError,
            _check_editable,
        )

        try:
            _check_editable(key)
        except UnknownSettingError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"No platform setting is named {key}"
            ) from exc
        except NotEditableError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Platform setting {key} can only be set in the environment: {exc}",
            ) from exc

    @staticmethod
    def _validated(key: str, values: dict[str, Any]) -> Settings:
        try:
            return build_settings(values)
        except SettingsOverrideError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"Platform setting {key} was refused: {exc}"
            ) from exc

    def check_payload(self, payload: dict[str, Any]) -> None:
        """Refuse in a preview what :meth:`apply_upsert` refuses.

        Without the database, the value is checked together with the stored
        values this API process has in force.
        """
        key = str(payload.get("key") or "").strip()
        self._check_key(key)
        values = applied_overrides()
        values[key] = payload.get("value")
        self._validated(key, values)

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Store the value for the setting named by ``natural_key``.

        Rejected with ``BUNDLE_INVALID``: a payload whose ``key`` disagrees
        with ``natural_key``, a setting that does not exist or can only come
        from the environment (a secret among them), and a value that does not
        validate together with the other stored values.
        """
        from ....platform_configuration import _json_value

        key = natural_key.strip()
        payload_key = payload.get("key")
        if not key or (payload_key is not None and str(payload_key).strip() != key):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Platform setting payload key does not match natural_key: {payload_key!r} != {key!r}",
            )
        self._check_key(key)

        rows = {
            row.key: row
            for row in (await db.execute(select(PlatformSettingOverride))).scalars().all()
        }
        values: dict[str, Any] = {name: row.value for name, row in rows.items()}
        values[key] = payload.get("value")
        candidate = self._validated(key, values)
        value = _json_value(getattr(candidate, key))
        existing = rows.get(key)
        if existing is None:
            db.add(PlatformSettingOverride(key=key, value=value))
        else:
            existing.value = value
