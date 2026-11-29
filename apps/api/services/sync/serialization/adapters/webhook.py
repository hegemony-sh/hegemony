# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for webhook endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily, WebhookAuthMode

from .....models import FlowDefinition, Secret, WebhookEndpoint
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import (
    _coerce_int,
    _coerce_optional_str,
    _coerce_string_dict,
    _coerce_string_list,
    _slug,
)


class WebhookEndpointPayload(BaseModel):
    """Internal payload shape for a webhook endpoint.

    Canonical field names match the ORM columns; the shorter ones are accepted as
    aliases so older single-YAML bundles still import.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    name: str
    description: str | None = None
    # Canonical platform-sync fields use the *_json/target_flow_name names that
    # match ORM columns and export payloads. The legacy list-shaped fields are
    # accepted as backward-compatible aliases for pre-single-flow payloads, but
    # may carry at most one entry.
    target_flow_name: str | None = None
    flows: list[str] | None = None
    target_flow_names: list[str] | None = None
    auth_mode: WebhookAuthMode | str = WebhookAuthMode.HMAC_SHA256
    secret_ref: str | None = None
    path_token: str | None = None
    replay_window_seconds: int = 300
    rate_limit_per_minute: int = 60
    flow_version: int | None = None
    allowed_source_ips: list[str] | None = None
    allowed_source_ips_json: list[str] | None = None
    payload_mapping: dict[str, Any] | None = None
    payload_mapping_json: dict[str, Any] | None = None
    enabled: bool = True


class WebhookEndpointAdapter(PlatformSyncAdapter):
    """Exports and applies webhook endpoints.

    Exports use the narrower bundle model: the path token and signing secret are DB-
    derived and must never reach a portable document.
    """

    family = PlatformSyncResourceFamily.WEBHOOK_ENDPOINT

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`WebhookEndpointPayload`, the import-side payload contract."""
        return WebhookEndpointPayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the narrower :class:`WebhookEndpointBundle` as the export contract."""
        # WebhookEndpointPayload exposes DB-derived fields (path_token,
        # secret_ref, secret_id) that must never be serialized into a
        # portable bundle. The strict envelope contract is the bundle.
        from .....schemas_config_exchange import WebhookEndpointBundle

        return WebhookEndpointBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted webhook endpoint, ordered by name.

        Endpoint-to-flow targets are resolved to flow names and ``secret_id``
        to the secret's name, so the payload references resources the way an
        importing instance can look them up.
        """
        endpoints = (
            (
                await db.execute(
                    select(WebhookEndpoint)
                    .where(WebhookEndpoint.deleted_at.is_(None))
                    .order_by(WebhookEndpoint.name.asc())
                )
            )
            .scalars()
            .all()
        )

        flow_ids = sorted(
            {endpoint.flow_id for endpoint in endpoints if endpoint.flow_id is not None}
        )
        flows = (
            (await db.execute(select(FlowDefinition).where(FlowDefinition.id.in_(flow_ids))))
            .scalars()
            .all()
            if flow_ids
            else []
        )
        flow_name_by_id = {flow.id: flow.name for flow in flows}

        secret_ids = [
            endpoint.secret_id for endpoint in endpoints if endpoint.secret_id is not None
        ]
        secrets = (
            (await db.execute(select(Secret).where(Secret.id.in_(secret_ids)))).scalars().all()
            if secret_ids
            else []
        )
        secret_name_by_id = {secret.id: secret.name for secret in secrets}

        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"webhook_endpoints/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "description": row.description,
                    "enabled": row.enabled,
                    "path_token": row.path_token,
                    "auth_mode": row.auth_mode.value
                    if isinstance(row.auth_mode, WebhookAuthMode)
                    else str(row.auth_mode),
                    "replay_window_seconds": row.replay_window_seconds,
                    "rate_limit_per_minute": row.rate_limit_per_minute,
                    "flow_version": row.flow_version,
                    "allowed_source_ips_json": row.allowed_source_ips_json,
                    "payload_mapping_json": row.payload_mapping_json,
                    "secret_ref": secret_name_by_id.get(row.secret_id),
                    "target_flow_name": flow_name_by_id.get(row.flow_id)
                    if row.flow_id is not None
                    else None,
                },
            )
            for row in endpoints
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the :meth:`export_items` payloads keyed by endpoint name, for diffing."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the webhook endpoint named by ``payload``/``natural_key``.

        Resolves ``secret_ref`` and the target flow names against live rows and
        rebuilds the endpoint's target rows from scratch. The path token — the
        endpoint's URL — is the one thing an update must not touch: a payload
        that names a token keeps it while it is free, an update without one
        keeps the endpoint's current token, and only a brand-new endpoint (or a
        token another live endpoint already owns) is assigned a fresh one.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when a referenced
                secret or flow does not exist; ``BUNDLE_INVALID`` for an
                unknown ``auth_mode``.
        """
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(
                select(WebhookEndpoint).where(
                    WebhookEndpoint.name == name, WebhookEndpoint.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()

        secret_ref = payload.get("secret_ref")
        secret_id = None
        if isinstance(secret_ref, str) and secret_ref.strip():
            secret = (
                await db.execute(select(Secret).where(Secret.name == secret_ref.strip()))
            ).scalar_one_or_none()
            if secret is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=f"Webhook '{name}' references secret '{secret_ref.strip()}' not found",
                )
            secret_id = secret.id

        target_flow_name = _coerce_optional_str(payload.get("target_flow_name"))
        if target_flow_name is None:
            # Legacy list-shaped payloads: accept exactly one entry. The raw
            # length decides, before any dedupe -- a repeated name is still a
            # multi-flow payload, and silently collapsing it would let the
            # platform-sync alias accept what config-exchange import rejects.
            legacy_names = _coerce_string_list(
                payload.get("target_flow_names")
                if payload.get("target_flow_names") is not None
                else payload.get("flows")
            )
            if len(legacy_names) > 1:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=(
                        f"Webhook '{name}' links multiple flows "
                        f"({', '.join(legacy_names)}); webhook endpoints target exactly "
                        "one flow. Split it into one endpoint per flow, or point it at a "
                        "parent flow with flow.run child steps."
                    ),
                )
            target_flow_name = legacy_names[0] if legacy_names else None

        flow_id = None
        if target_flow_name is not None:
            flow = (
                await db.execute(
                    select(FlowDefinition)
                    .where(
                        FlowDefinition.name == target_flow_name,
                        FlowDefinition.deleted_at.is_(None),
                    )
                    .order_by(FlowDefinition.version.desc(), FlowDefinition.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if flow is None:
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=f"Webhook '{name}' references flow not found: {target_flow_name}",
                )
            flow_id = flow.id

        requested_token = _coerce_optional_str(payload.get("path_token"))
        if requested_token:
            path_token = requested_token
        elif existing is not None:
            # Configuration Exchange bundles never carry a token. Re-importing
            # one used to mint a new token here and overwrite the endpoint's,
            # silently changing the URL every caller had been given.
            path_token = existing.path_token
        else:
            path_token = f"{_slug(name)}-{uuid4().hex[:12]}"
        token_conflict = (
            await db.execute(
                select(WebhookEndpoint).where(
                    WebhookEndpoint.path_token == path_token,
                    WebhookEndpoint.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if token_conflict is not None and (existing is None or token_conflict.id != existing.id):
            path_token = f"{_slug(name)}-{uuid4().hex[:12]}"

        try:
            auth_mode = WebhookAuthMode(
                str(payload.get("auth_mode") or WebhookAuthMode.HMAC_SHA256.value)
            )
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Webhook '{name}' has invalid auth_mode {payload.get('auth_mode')!r}",
            ) from exc

        allowed_source_ips_json = _coerce_string_list(
            payload.get("allowed_source_ips_json")
            if payload.get("allowed_source_ips_json") is not None
            else payload.get("allowed_source_ips")
        )
        payload_mapping_json = _coerce_string_dict(
            payload.get("payload_mapping_json")
            if payload.get("payload_mapping_json") is not None
            else payload.get("payload_mapping")
        )

        if existing is None:
            existing = WebhookEndpoint(
                id=uuid4(),
                name=name,
                description=_coerce_optional_str(payload.get("description")),
                enabled=bool(payload.get("enabled", True)),
                path_token=path_token,
                secret_id=secret_id,
                auth_mode=auth_mode,
                flow_id=flow_id,
                replay_window_seconds=_coerce_int(payload.get("replay_window_seconds"), 300),
                rate_limit_per_minute=_coerce_int(payload.get("rate_limit_per_minute"), 60),
                flow_version=_coerce_int(payload.get("flow_version"), 0) or None,
                allowed_source_ips_json=allowed_source_ips_json,
                payload_mapping_json=payload_mapping_json
                if isinstance(payload_mapping_json, dict)
                else {},
            )
            db.add(existing)
            await db.flush()
        else:
            existing.description = _coerce_optional_str(payload.get("description"))
            existing.enabled = bool(payload.get("enabled", existing.enabled))
            existing.path_token = path_token
            existing.secret_id = secret_id
            existing.auth_mode = auth_mode
            existing.flow_id = flow_id
            existing.replay_window_seconds = _coerce_int(
                payload.get("replay_window_seconds"),
                existing.replay_window_seconds or 300,
            )
            existing.rate_limit_per_minute = _coerce_int(
                payload.get("rate_limit_per_minute"),
                existing.rate_limit_per_minute or 60,
            )
            existing.flow_version = _coerce_int(payload.get("flow_version"), 0) or None
            existing.allowed_source_ips_json = allowed_source_ips_json
            existing.payload_mapping_json = (
                payload_mapping_json if isinstance(payload_mapping_json, dict) else {}
            )
            existing.updated_at = datetime.now(UTC)
