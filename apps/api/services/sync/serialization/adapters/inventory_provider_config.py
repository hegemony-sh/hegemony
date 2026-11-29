# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for ``InventoryProviderConfig`` rows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hegemony_inventory_sdk import Capability, validate_object_type_id
from packages.core.enums import PlatformSyncResourceFamily

from .....models import GitRepository, InventoryProviderConfig
from .....schemas_config_exchange import InventoryProviderConfigBundle
from .....tenancy import Unscoped, current_org_id
from ....inventory.cache import get_preview_cache
from ....inventory.config_models import (
    ProviderConfigError,
    inspect_provider_config,
    validate_provider_config,
)
from ....inventory.discovery import discovered_object_types, object_types_for_provider
from ....inventory.object_type_selection import normalize_object_type_selection
from ....inventory.registry import (
    derive_provider_id,
    get_provider_type_info,
    is_known_provider_type,
    provider_name_taken_error,
    reserved_provider_name_error,
)
from ....inventory.watermarks import forget_watermarks
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _coerce_optional_str, _slug

# Portable cross-reference marker. A provider config field annotated with this
# ``x_reference`` value (via pydantic ``json_schema_extra``) stores a ``GitRepository``
# UUID, which is not portable across environments. Bundles carry the repository ``name``
# under this alias key instead; this adapter maps between the alias and the raw UUID on
# import/export so exports stay portable and NOOP detection compares name-form against
# name-form. Only the git provider marks a field today, but the mapping is driven off the
# schema so any provider that adopts the same marker works unchanged.
_GIT_REPOSITORY_REFERENCE = "git_repository"


def _git_repository_reference_key(provider_type: str) -> str | None:
    """Return the config key holding a git-repository UUID for ``provider_type``.

    Discovered generically from the provider's config schema: the field is the property
    whose ``x_reference == "git_repository"``. Returns ``None`` when the provider type is
    unknown or does not reference a git repository.
    """
    info = get_provider_type_info(provider_type)
    if info is None:
        return None
    properties = (info.config_schema or {}).get("properties", {})
    for key, prop in properties.items():
        if isinstance(prop, dict) and prop.get("x_reference") == _GIT_REPOSITORY_REFERENCE:
            return key
    return None


def _is_importable_provider_type(provider_type: str) -> bool:
    """Whether a provider type can be round-tripped through Configuration Exchange.

    Any registered provider type (built-in or plugin-supplied) qualifies, except the
    core-managed ``local`` provider, which reads core tables rather than an external
    system and is not configured via ``inventory_provider_configs``.
    """
    return provider_type != "local" and is_known_provider_type(provider_type)


def _provider_natural_key(provider_type: str, name: str) -> str:
    return f"{provider_type}:{name}"


def _parse_provider_natural_key(natural_key: str) -> tuple[str | None, str]:
    provider_type, sep, name = natural_key.partition(":")
    if sep and name and _is_importable_provider_type(provider_type):
        return provider_type, name
    return None, natural_key


def _coerce_interval(value: object) -> int | None:
    """Return a non-negative sync interval, or ``None`` when ``value`` is not an integer.

    A bool is an ``int`` to Python and a typo to a bundle author, so it is
    refused with everything else that is not an integer or a digit string.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return None
    return None


class InventoryProviderConfigAdapter(PlatformSyncAdapter):
    """Exports and applies inventory provider configurations, with secrets redacted."""

    family = PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`InventoryProviderConfigBundle`."""
        return InventoryProviderConfigBundle

    def check_payload(self, payload: dict[str, Any]) -> None:
        """Refuse the reserved name ``local``, which :meth:`apply_upsert` refuses too."""
        name = str(payload.get("name") or "")
        if (reserved := reserved_provider_name_error(name)) is not None:
            raise PlatformSyncError("BUNDLE_INVALID", detail=reserved)

    async def check_name_available(self, db: AsyncSession, payload: dict[str, Any]) -> None:
        """Refuse a name another provider of the org already has, whatever its type.

        Run by :meth:`apply_upsert`, and by a preview, which applies nothing.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the name is taken.
        """
        name = str(payload.get("name") or "").strip()
        provider_type = str(payload.get("provider_type") or "").strip()
        active_org = current_org_id.get()
        org_id = None if isinstance(active_org, Unscoped) else active_org
        taken = await provider_name_taken_error(
            db, name, org_id, exclude_id=derive_provider_id(provider_type, name, org_id)
        )
        if taken is not None:
            raise PlatformSyncError("OPERATOR_ACTION_REQUIRED", detail=taken)

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted provider config, keyed ``<provider_type>:<name>``.

        Each config is redacted via :func:`inspect_provider_config` and any
        git-repository UUID reference is rewritten to the portable name alias
        before serialization.
        """
        rows = (
            (
                await db.execute(
                    select(InventoryProviderConfig)
                    .where(InventoryProviderConfig.deleted_at.is_(None))
                    .order_by(
                        InventoryProviderConfig.provider_type.asc(),
                        InventoryProviderConfig.name.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        items: list[AdapterExportItem] = []
        for row in rows:
            view = inspect_provider_config(row.provider_type, row.config or {})
            if view.known_type and not view.valid:
                # Writing `config: {}` would produce a bundle that imports as an
                # empty provider, or fails on the other side with no pointer
                # back here. Refuse with the reason instead. A type with no
                # plugin installed here still exports as it always has (an
                # empty config): the bundle is meant to parse regardless of
                # which wheels this instance happens to have.
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=(
                        f"Inventory provider '{row.provider_type}:{row.name}' has a stored "
                        "config that does not validate against the installed provider "
                        "plugin and cannot be exported: " + "; ".join(view.errors)
                    ),
                )
            config = dict(view.redacted)
            await self._alias_git_repository_reference(db, row.provider_type, config)
            items.append(
                AdapterExportItem(
                    family=self.family,
                    natural_key=_provider_natural_key(row.provider_type, row.name),
                    relative_path=f"inventory_providers/{_slug(row.provider_type)}-{_slug(row.name)}.yaml",
                    payload={
                        "name": row.name,
                        "provider_type": row.provider_type,
                        "enabled": row.enabled,
                        "description": None,
                        "config": config,
                        "sync_interval_seconds": int(row.sync_interval_seconds or 0),
                        "delta_sync_enabled": bool(row.delta_sync_enabled),
                        "full_reconcile_interval_seconds": row.full_reconcile_interval_seconds,
                        "step_sync_enabled": bool(row.step_sync_enabled),
                        "object_types": (
                            list(row.object_types) if row.object_types is not None else None
                        ),
                    },
                )
            )
        return items

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live provider-config payloads keyed by natural key, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def _alias_git_repository_reference(
        self, db: AsyncSession, provider_type: str, config: dict[str, Any]
    ) -> None:
        """Rewrite ``<key>: <uuid>`` to the portable ``git_repository: "<name>"`` alias.

        Reverses :meth:`_resolve_git_repository_reference` so exports/live-diffs are
        portable and NOOP detection compares name-form against name-form. A UUID that no
        longer resolves (e.g. a deleted repository) is left untouched so the diff still
        surfaces it. Mutates ``config`` in place.
        """
        uuid_key = _git_repository_reference_key(provider_type)
        if uuid_key is None or uuid_key not in config:
            return
        raw_id = config.get(uuid_key)
        if raw_id is None:
            return
        try:
            repo_uuid = UUID(str(raw_id))
        except (ValueError, TypeError):
            return
        repo = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.id == repo_uuid,
                    # Match the import-side lookup: a soft-deleted repository is
                    # treated as dangling and the raw UUID stays visible in the diff.
                    GitRepository.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if repo is None:
            return
        config.pop(uuid_key, None)
        config[_GIT_REPOSITORY_REFERENCE] = repo.name

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the provider config identified by ``natural_key``.

        Resolves the portable ``git_repository`` alias back to a UUID, validates the
        config for the provider type, and derives the row id from the provider type,
        name, and active org — so upserting a soft-deleted row revives it in place.
        ``config_version`` changes when read semantics or scheduling changes.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` for a non-importable provider type,
                a non-mapping config, or a config that fails validation.
        """
        natural_provider_type, natural_name = _parse_provider_natural_key(natural_key)
        name = str(payload.get("name") or natural_name).strip()
        provider_type = str(payload.get("provider_type") or natural_provider_type or "").strip()
        if not _is_importable_provider_type(provider_type):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Inventory provider '{name}' has invalid provider_type",
            )
        if (reserved := reserved_provider_name_error(name)) is not None:
            raise PlatformSyncError("BUNDLE_INVALID", detail=reserved)
        await self.check_name_available(db, {"name": name, "provider_type": provider_type})
        raw_config = payload.get("config") or {}
        if not isinstance(raw_config, dict):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Inventory provider '{name}' config must be a mapping",
            )
        config_dict: dict[str, Any] = dict(cast(dict[str, Any], raw_config))
        await self._resolve_git_repository_reference(db, provider_type, name, config_dict)
        try:
            normalized_config, _redacted = validate_provider_config(provider_type, config_dict)
        except ProviderConfigError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Inventory provider '{name}': {exc}",
            ) from exc

        enabled = bool(payload.get("enabled", True))
        _description = _coerce_optional_str(payload.get("description"))  # noqa: F841 (reserved for future column)
        sync_interval_seconds = _coerce_interval(payload.get("sync_interval_seconds", 1800))
        if sync_interval_seconds is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Inventory provider '{name}': sync_interval_seconds must be an integer",
            )

        raw_object_types = payload.get("object_types")
        if raw_object_types is not None and (
            not isinstance(raw_object_types, list)
            or any(not isinstance(value, str) for value in raw_object_types)
        ):
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Inventory provider '{name}': object_types must be a list of object type ids",
            )
        selection: list[str] | None = (
            None if raw_object_types is None else [str(value) for value in raw_object_types]
        )
        # Imports always run under a bound org (CX request / platform-sync
        # profile scope), so the derived id lands in that org's namespace.
        active_org = current_org_id.get()
        provider_id = derive_provider_id(
            provider_type,
            name,
            None if isinstance(active_org, Unscoped) else active_org,
        )
        existing = (
            await db.execute(
                select(InventoryProviderConfig)
                .where(
                    InventoryProviderConfig.id == provider_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        discovered = await object_types_for_provider(db, provider_id=provider_id)
        info = get_provider_type_info(provider_type)
        try:
            for object_type in selection or ():
                validate_object_type_id(object_type)
            # A fresh import may retain selections pending its first discovery.
            # No reads of these families occur until discovery provides mappings.
            if (
                info is not None
                and Capability.DISCOVER in info.capabilities
                and not await discovered_object_types(db, provider_id=provider_id)
            ):
                discovered = set(discovered) | set(selection or ())
            object_types = normalize_object_type_selection(
                provider_type, selection, discovered=discovered
            )
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail=f"Inventory provider '{name}': {exc}"
            ) from exc
        delta_enabled = bool(payload.get("delta_sync_enabled", False))
        step_sync_enabled = payload.get("step_sync_enabled", False) is True
        reconcile_interval = _coerce_interval(payload.get("full_reconcile_interval_seconds", 86400))
        if reconcile_interval is None or not 0 <= reconcile_interval <= 86400 * 7:
            raise PlatformSyncError(
                "BUNDLE_INVALID", detail="Invalid full_reconcile_interval_seconds"
            )

        # Every router mutation of a provider invalidates its preview cache;
        # an import is a mutation too.
        get_preview_cache().invalidate_provider(provider_id)

        if existing is None:
            db.add(
                InventoryProviderConfig(
                    id=provider_id,
                    provider_type=provider_type,
                    name=name,
                    enabled=enabled,
                    config=normalized_config,
                    config_version=1,
                    sync_interval_seconds=sync_interval_seconds,
                    delta_sync_enabled=delta_enabled,
                    full_reconcile_interval_seconds=reconcile_interval,
                    step_sync_enabled=step_sync_enabled,
                    object_types=object_types,
                )
            )
            return

        semantic_change = (
            existing.config != normalized_config
            or existing.object_types != object_types
            or existing.delta_sync_enabled != delta_enabled
            or existing.deleted_at is not None
        )
        schedule_change = (
            existing.enabled != enabled
            or existing.sync_interval_seconds != sync_interval_seconds
            or existing.full_reconcile_interval_seconds != reconcile_interval
        )
        existing.enabled = enabled
        existing.provider_type = provider_type
        existing.name = name
        existing.deleted_at = None
        existing.deleted_by = None
        existing.config = normalized_config
        existing.object_types = object_types
        existing.sync_interval_seconds = sync_interval_seconds
        existing.delta_sync_enabled = delta_enabled
        existing.full_reconcile_interval_seconds = reconcile_interval
        existing.step_sync_enabled = step_sync_enabled
        if semantic_change or schedule_change:
            existing.config_version = (existing.config_version or 1) + 1
            existing.next_sync_at = None
        if semantic_change:
            await forget_watermarks(db, provider_id=provider_id)
        existing.updated_at = datetime.now(UTC)

    async def _resolve_git_repository_reference(
        self,
        db: AsyncSession,
        provider_type: str,
        provider_name: str,
        config: dict[str, Any],
    ) -> None:
        """Map the portable ``git_repository: "<name>"`` alias to ``<key>: <uuid>``.

        Git repositories import before inventory providers, so the referenced row already
        exists in this transaction. An unknown name is a hard bundle error. Mutates
        ``config`` in place.
        """
        if _GIT_REPOSITORY_REFERENCE not in config:
            return
        uuid_key = _git_repository_reference_key(provider_type)
        repo_name = config.pop(_GIT_REPOSITORY_REFERENCE)
        if uuid_key is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Inventory provider '{provider_name}': provider_type "
                    f"'{provider_type}' does not accept a '{_GIT_REPOSITORY_REFERENCE}' "
                    "reference"
                ),
            )
        if uuid_key in config:
            # Ambiguous input: the portable alias and the raw UUID disagree in
            # intent — refuse rather than silently letting one win.
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Inventory provider '{provider_name}': both "
                    f"'{_GIT_REPOSITORY_REFERENCE}' and '{uuid_key}' provided — "
                    "use the portable name reference only"
                ),
            )
        if not isinstance(repo_name, str) or not repo_name.strip():
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Inventory provider '{provider_name}': '{_GIT_REPOSITORY_REFERENCE}' "
                    "must be a non-empty git repository name"
                ),
            )
        repo_name = repo_name.strip()
        repo = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.name == repo_name,
                    GitRepository.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if repo is None:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=(
                    f"Inventory provider '{provider_name}' references unknown git "
                    f"repository '{repo_name}'"
                ),
            )
        config[uuid_key] = str(repo.id)
