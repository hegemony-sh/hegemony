# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for secret backend configurations."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily
from packages.core.templates import find_secret_ref_schemes

from .....models import SecretBackend
from ....secret_backend_validation import (
    INTERNAL_VAULT_TAG,
    SecretBackendConflictError,
    SecretBackendValidationError,
    redact_sensitive_config,
    scheme_referenced_by_other_backend_configs,
    validate_placeholder_refs,
    validate_scheme_not_reserved,
    validate_scheme_unique,
    validate_tier0_secret_refs,
)
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_optional_str, _coerce_string_dict, _slug

logger = logging.getLogger(__name__)


class SecretBackendPayload(BaseModel):
    """Internal payload shape for a secret backend, accepting both current and legacy
    field names.
    """

    model_config = ConfigDict(extra="forbid")

    tag: str = Field(..., min_length=1, max_length=255)
    scheme: str | None = None
    name: str | None = None
    type: str | None = None
    schema_type: str | None = None
    is_default: bool = False
    enabled: bool = True
    read_only: bool = False
    description: str | None = None
    config: dict[str, object] | None = None


class SecretBackendAdapter(PlatformSyncAdapter):
    """Exports and applies secret backends, narrowing exports to the portable bundle
    shape.
    """

    family = PlatformSyncResourceFamily.SECRET_BACKEND

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`SecretBackendPayload`, the import-side payload contract."""
        return SecretBackendPayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the narrower :class:`SecretBackendBundle` as the export contract."""
        from .....schemas_config_exchange import SecretBackendBundle

        return SecretBackendBundle

    def check_payload(self, payload: dict[str, Any]) -> None:
        """Refuse what :meth:`apply_upsert` would refuse without the DB.

        That is a reserved scheme and bad placeholder refs. The scheme checked is
        the one given, else the tag, which is what a new backend's scheme
        defaults to; the settings API refuses a reserved tag as well.
        """
        tag = str(payload.get("tag") or "<unknown>")
        backend_type = payload.get("type")
        try:
            validate_scheme_not_reserved(str(payload.get("scheme") or tag))
            validate_placeholder_refs(
                _coerce_string_dict(payload.get("config")),
                backend_type=str(backend_type) if backend_type else None,
                allow_secret_refs=tag != INTERNAL_VAULT_TAG,
            )
        except SecretBackendValidationError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"Secret backend '{tag}': {exc}"
            ) from exc

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every secret backend as a bundle item, ordered by tag.

        Literal values in credential fields (saved before those fields accepted
        placeholders only) are exported redacted, never as stored.
        """
        rows = (
            (await db.execute(select(SecretBackend).order_by(SecretBackend.tag.asc())))
            .scalars()
            .all()
        )
        items: list[AdapterExportItem] = []
        for row in rows:
            config, redacted = redact_sensitive_config(row.config, backend_type=row.type)
            if redacted:
                logger.warning(  # nosemgrep: python-logger-credential-disclosure
                    "Secret backend '%s' exported with credential fields %s redacted; "
                    "replace the stored literal values with references",
                    row.tag,
                    ", ".join(redacted),
                )
            items.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=row.tag,
                    relative_path=f"secret_backends/{_slug(row.tag)}.yaml",
                    payload={
                        "tag": row.tag,
                        "scheme": row.scheme,
                        "name": row.name,
                        "type": row.type,
                        "schema_type": row.schema_type,
                        "is_default": row.is_default,
                        "enabled": row.enabled,
                        "read_only": row.read_only,
                        "description": row.description,
                        "config": config,
                    },
                )
            )
        return items

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the :meth:`export_items` payloads keyed by backend tag, for diffing."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the secret backend whose tag is in ``payload``.

        Enforces the same invariants as the settings API before touching the
        row: the scheme must be neither reserved nor taken, the config's
        placeholder and tier-0 ``secret()`` refs must be valid, and a backend
        other configs resolve through must keep an env()/file()-only config.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` for a reserved scheme or bad
                placeholder refs; ``OPERATOR_ACTION_REQUIRED`` for a scheme
                conflict, a tier-0 violation, or a dependency that pins this
                backend at tier 0.
        """
        tag = str(payload.get("tag") or natural_key)
        existing = (
            await db.execute(select(SecretBackend).where(SecretBackend.tag == tag))
        ).scalar_one_or_none()

        config = _coerce_string_dict(payload.get("config"))
        scheme = str(payload.get("scheme") or (existing.scheme if existing else tag))
        backend_type = str(payload.get("type") or (existing.type if existing else "vault_kv2"))

        # Same invariants the settings API enforces — a bundle must not smuggle in
        # plaintext credentials, reserved/duplicate schemes, or tier-0 violations.
        try:
            validate_scheme_not_reserved(scheme)
            validate_placeholder_refs(
                config,
                backend_type=backend_type,
                # The internal backend is the bootstrap (tier-0) one: its config must
                # stay resolvable with env/file alone.
                allow_secret_refs=tag != INTERNAL_VAULT_TAG,
            )
        except SecretBackendValidationError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"Secret backend '{tag}': {exc}"
            ) from exc
        try:
            await validate_scheme_unique(db, scheme, exclude_id=existing.id if existing else None)
        except SecretBackendConflictError as exc:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED", detail=f"Secret backend '{tag}': {exc}"
            ) from exc
        try:
            # missing_ok: a tier-1 config may reference a tier-0 backend that arrives
            # later in the same bundle; targets that exist are still fully checked.
            await validate_tier0_secret_refs(db, config, own_scheme=scheme, missing_ok=True)
        except SecretBackendValidationError as exc:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED", detail=f"Secret backend '{tag}': {exc}"
            ) from exc
        if find_secret_ref_schemes(config):
            # Adding secret() refs would demote this backend from tier 0 and break any
            # enabled backend whose config resolves through it.
            dependent_tag = await scheme_referenced_by_other_backend_configs(
                db, scheme, exclude_id=existing.id if existing else None
            )
            if dependent_tag is not None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=(
                        f"Secret backend '{tag}' is referenced by backend "
                        f"'{dependent_tag}' and must keep an env()/file()-only config"
                    ),
                )

        if existing is None:
            db.add(
                SecretBackend(
                    id=uuid4(),
                    tag=tag,
                    scheme=scheme,
                    name=str(payload.get("name") or tag),
                    type=backend_type,
                    schema_type=_coerce_optional_str(payload.get("schema_type")),
                    is_default=bool(payload.get("is_default", False)),
                    enabled=bool(payload.get("enabled", True)),
                    read_only=bool(payload.get("read_only", False)),
                    description=_coerce_optional_str(payload.get("description")),
                    config=config,
                )
            )
            return

        existing.scheme = scheme
        existing.name = str(payload.get("name") or existing.name)
        existing.type = backend_type
        existing.schema_type = _coerce_optional_str(payload.get("schema_type"))
        existing.is_default = bool(payload.get("is_default", existing.is_default))
        existing.enabled = bool(payload.get("enabled", existing.enabled))
        existing.read_only = bool(payload.get("read_only", existing.read_only))
        existing.description = _coerce_optional_str(payload.get("description"))
        existing.config = config
        existing.updated_at = datetime.now(UTC)
