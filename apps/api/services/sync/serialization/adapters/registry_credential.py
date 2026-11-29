# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for registry credentials (external container registry logins)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import RegistryCredential
from .....schemas import normalize_registry_host, validate_registry_password_ref
from .....schemas_config_exchange import RegistryCredentialBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug


def _normalized_host(host: object) -> str:
    """The canonical host of a bundle entry, or ``BUNDLE_INVALID`` when it is unusable."""
    try:
        return normalize_registry_host(str(host or ""))
    except ValueError as exc:
        raise PlatformSyncError(
            "BUNDLE_INVALID", detail=f"Registry credential has an invalid host: {exc}"
        ) from exc


def _validated_ref(host: str, ref: object) -> str:
    """The password reference of a bundle entry, held to the API's own rule.

    A bundle is an untrusted document: without this, an import could store a
    plaintext password or an ``env()`` reference the REST schema refuses.
    """
    try:
        return validate_registry_password_ref(str(ref or ""))
    except ValueError as exc:
        raise PlatformSyncError(
            "BUNDLE_INVALID", detail=f"Registry credential '{host}': {exc}"
        ) from exc


class RegistryCredentialAdapter(PlatformSyncAdapter):
    """Exports and applies registry credentials.

    The natural key is the registry host (one credential per host per
    organization). Passwords travel as secret references, never as values,
    and imports re-validate both the host and the reference.
    """

    family = PlatformSyncResourceFamily.REGISTRY_CREDENTIAL

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`RegistryCredentialBundle`."""
        return RegistryCredentialBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every credential as a ``registry_credentials/<host>.yaml`` item."""
        rows = (
            (await db.execute(select(RegistryCredential).order_by(RegistryCredential.host.asc())))
            .scalars()
            .all()
        )
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.host,
                relative_path=f"registry_credentials/{_slug(row.host)}.yaml",
                payload={
                    "host": row.host,
                    "username": row.username,
                    "password_ref": row.password_ref,
                    "description": row.description,
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live credential payloads keyed by host, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the credential for the host named by ``natural_key``.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` when the host or the password
                reference fails the API's validation, or the username is empty.
        """
        host = _normalized_host(payload.get("host") or natural_key)
        username = str(payload.get("username") or "").strip()
        if not username:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Registry credential '{host}' must include a non-empty 'username'",
            )
        password_ref = _validated_ref(host, payload.get("password_ref"))
        description = payload.get("description")
        existing = (
            await db.execute(select(RegistryCredential).where(RegistryCredential.host == host))
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                RegistryCredential(
                    id=uuid4(),
                    host=host,
                    username=username,
                    password_ref=password_ref,
                    description=str(description) if description is not None else None,
                    created_at=datetime.now(UTC),
                )
            )
            return
        login_changed = existing.username != username or existing.password_ref != password_ref
        existing.username = username
        existing.password_ref = password_ref
        existing.description = str(description) if description is not None else None
        if login_changed:
            # A different login is untested until proven otherwise; a changed
            # note is not, as on the REST update path.
            existing.last_connected_at = None
        existing.updated_at = datetime.now(UTC)
