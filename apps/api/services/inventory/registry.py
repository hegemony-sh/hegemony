# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory provider registry with entry-point plugin loading.

Built-in provider types register at import time via the ``register_provider_type``
decorator. Out-of-tree provider plugins (separately pip-installed wheels) register
through the ``hegemony.inventory_plugins`` entry-point group: each plugin exposes a
``register(registry)`` callable that receives a :class:`PluginRegistry` facade and
calls :meth:`PluginRegistry.register_provider_type`. This mirrors the Flow Interface
Builder plugin model in ``apps/api/services/flow_interface/registry.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from pydantic_core import PydanticUndefined
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import InventoryProviderConfig
from apps.api.tenancy import DEFAULT_ORG_ID
from hegemony_inventory_sdk import SDK_ABI_VERSION, ProviderErrorCode
from hegemony_inventory_sdk.objecttype import ObjectTypeSpec

from .errors import InventoryProviderError, ProviderErrorEnvelope
from .provider import InventoryProvider

logger = logging.getLogger(__name__)

ProviderFactory = Callable[..., InventoryProvider]

# The plugin registration ABI version, owned by the SDK so core and plugins agree on a
# single value. Out-of-tree plugins can read ``PluginRegistry.api_version`` to self-gate.
INVENTORY_PLUGIN_API_VERSION = SDK_ABI_VERSION

# Entry-point group that out-of-tree inventory plugins register under.
INVENTORY_PLUGIN_ENTRY_POINT_GROUP = "hegemony.inventory_plugins"


@dataclass(frozen=True, slots=True)
class ProviderTypeInfo:
    """One registered inventory provider type and how to build it.

    Carries what the UI needs to offer the type - display name, capabilities, which
    resources it can sync, and the JSON Schema its config must match - alongside the
    factory that constructs a configured instance.
    """

    provider_type: str
    display_name: str
    description: str
    capabilities: list[str]
    supported_resources: list[str]
    config_schema: dict[str, Any]
    default_config: dict[str, Any]
    factory: ProviderFactory
    config_model: type[BaseModel] | None = None


_PROVIDER_TYPES: dict[str, ProviderTypeInfo] = {}
_OBJECT_TYPES: dict[str, ObjectTypeSpec] = {}
_plugins_loaded = False
_plugins_lock = Lock()


def _derive_default_config(config_model: type[BaseModel] | None) -> dict[str, Any]:
    """Extract non-required config defaults, including default_factory values."""
    if config_model is None:
        return {}

    defaults: dict[str, Any] = {}
    for field_name, field in config_model.model_fields.items():
        if field.is_required():
            continue

        default = field.get_default(call_default_factory=True)
        if default is PydanticUndefined or default is None:
            continue
        defaults[field_name] = default

    return defaults


def _make_provider_type_info(
    *,
    provider_type: str,
    display_name: str,
    description: str,
    capabilities: list[str],
    supported_resources: list[str],
    factory: ProviderFactory,
    config_model: type[BaseModel] | None = None,
    config_schema: dict[str, Any] | None = None,
    default_config: dict[str, Any] | None = None,
) -> ProviderTypeInfo:
    """Build a ProviderTypeInfo, deriving the schema/defaults from the config model."""
    if config_schema is None:
        config_schema = config_model.model_json_schema() if config_model is not None else {}
    derived_default_config = _derive_default_config(config_model)
    return ProviderTypeInfo(
        provider_type=provider_type,
        display_name=display_name,
        description=description,
        capabilities=list(capabilities),
        supported_resources=list(supported_resources),
        config_schema=config_schema,
        default_config={**derived_default_config, **(default_config or {})},
        factory=factory,
        config_model=config_model,
    )


def _register(
    *,
    provider_type: str,
    display_name: str,
    description: str,
    capabilities: list[str],
    supported_resources: list[str],
    factory: ProviderFactory,
    config_model: type[BaseModel] | None = None,
    config_schema: dict[str, Any] | None = None,
    default_config: dict[str, Any] | None = None,
    replace: bool = False,
) -> ProviderFactory:
    """Add a provider type to the registry. Shared by the decorator and the facade."""
    if provider_type in _PROVIDER_TYPES and not replace:
        raise ValueError(f"Inventory provider type already registered: {provider_type}")
    _PROVIDER_TYPES[provider_type] = _make_provider_type_info(
        provider_type=provider_type,
        display_name=display_name,
        description=description,
        capabilities=capabilities,
        supported_resources=supported_resources,
        factory=factory,
        config_model=config_model,
        config_schema=config_schema,
        default_config=default_config,
    )
    return factory


def register_provider_type(
    *,
    provider_type: str,
    display_name: str,
    description: str,
    capabilities: list[str],
    supported_resources: list[str],
    config_schema: dict[str, Any] | None = None,
    config_model: type[BaseModel] | None = None,
    default_config: dict[str, Any] | None = None,
) -> Callable[[ProviderFactory], ProviderFactory]:
    """Decorator used by built-in providers to register a provider type.

    ``config_schema`` is derived from ``config_model`` when omitted.
    """

    def decorator(factory: ProviderFactory) -> ProviderFactory:
        return _register(
            provider_type=provider_type,
            display_name=display_name,
            description=description,
            capabilities=capabilities,
            supported_resources=supported_resources,
            factory=factory,
            config_model=config_model,
            config_schema=config_schema,
            default_config=default_config,
        )

    return decorator


class PluginRegistry:
    """Facade passed to out-of-tree plugin ``register(registry)`` callables.

    Plugins call :meth:`register_provider_type` directly (the factory is an argument,
    not a decorator). ``register_object_type`` is reserved for the generic object-store
    phase and added there.

    A plugin may register several provider/object types in one ``register()`` call. To
    keep that atomic — so a failure on the Nth registration doesn't leave the first N-1
    live in the shared registry — each plugin gets its own facade during entry-point
    loading (``commit_immediately=False``, see :func:`_load_entry_point_plugins`) and
    registrations are staged on the instance; :meth:`_commit` merges them into the
    shared dicts once the plugin's ``register()`` has returned without raising. Mirrors
    ``SecretBackendRegistry`` in ``packages/core/secret_backends/registry.py``.
    """

    api_version = INVENTORY_PLUGIN_API_VERSION

    def __init__(self, *, commit_immediately: bool = True) -> None:
        self._pending_providers: dict[str, ProviderTypeInfo] = {}
        self._pending_object_types: dict[str, ObjectTypeSpec] = {}
        self._commit_immediately = commit_immediately

    def register_provider_type(
        self,
        *,
        provider_type: str,
        display_name: str,
        description: str,
        capabilities: list[str],
        supported_resources: list[str],
        factory: ProviderFactory,
        config_model: type[BaseModel] | None = None,
        config_schema: dict[str, Any] | None = None,
        default_config: dict[str, Any] | None = None,
    ) -> None:
        """Register a provider type, staging it when this facade defers commits.

        With ``commit_immediately=False`` (entry-point loading) the registration is
        held on this instance until :meth:`_commit`; otherwise it lands in the
        shared registry immediately.

        Raises:
            ValueError: When ``provider_type`` is already registered or staged.
        """
        if not self._commit_immediately:
            if provider_type in _PROVIDER_TYPES or provider_type in self._pending_providers:
                raise ValueError(f"Inventory provider type already registered: {provider_type}")
            self._pending_providers[provider_type] = _make_provider_type_info(
                provider_type=provider_type,
                display_name=display_name,
                description=description,
                capabilities=capabilities,
                supported_resources=supported_resources,
                factory=factory,
                config_model=config_model,
                config_schema=config_schema,
                default_config=default_config,
            )
            return

        _register(
            provider_type=provider_type,
            display_name=display_name,
            description=description,
            capabilities=capabilities,
            supported_resources=supported_resources,
            factory=factory,
            config_model=config_model,
            config_schema=config_schema,
            default_config=default_config,
        )

    def register_object_type(self, spec: ObjectTypeSpec) -> None:
        """Register an object-type spec, staging it when this facade defers commits.

        Raises:
            ValueError: When ``spec.id`` is already registered or staged.
        """
        if spec.id in _OBJECT_TYPES or spec.id in self._pending_object_types:
            raise ValueError(f"Inventory object type already registered: {spec.id}")
        if not self._commit_immediately:
            self._pending_object_types[spec.id] = spec
            return
        _OBJECT_TYPES[spec.id] = spec

    def _commit(self) -> None:
        """Merge staged registrations into the shared registry, all or nothing.

        Called by :func:`_load_entry_point_plugins` after a plugin's ``register()``
        returns successfully. Re-checks for duplicates first (another plugin may have
        committed the same type in the meantime) so nothing is silently overwritten.
        """
        for provider_type in self._pending_providers:
            if provider_type in _PROVIDER_TYPES:
                raise ValueError(f"Inventory provider type already registered: {provider_type}")
        for object_type_id in self._pending_object_types:
            if object_type_id in _OBJECT_TYPES:
                raise ValueError(f"Inventory object type already registered: {object_type_id}")
        _PROVIDER_TYPES.update(self._pending_providers)
        _OBJECT_TYPES.update(self._pending_object_types)
        self._pending_providers = {}
        self._pending_object_types = {}


def _load_entry_point_plugins() -> None:
    """Load inventory plugins from the ``hegemony.inventory_plugins`` entry-point group.

    Each plugin exposes ``register(registry: PluginRegistry) -> None``. Uses the shared
    entry-point loader so per-plugin failures are logged and skipped AND successful
    loads are recorded — the installed-plugins page diffs that record against the
    on-disk state to show "Restart required". Each plugin registers into its own staging
    facade that is committed only after its ``register()`` returns, so a plugin failing
    partway through multi-type registration leaves nothing behind.
    """
    from packages.core.plugin_loader import load_entry_point_plugins

    load_entry_point_plugins(
        INVENTORY_PLUGIN_ENTRY_POINT_GROUP,
        PluginRegistry(),
        kind="inventory",
        registry_factory=lambda: PluginRegistry(commit_immediately=False),
        on_plugin_loaded=lambda plugin_registry: plugin_registry._commit(),
        registered_types=_PROVIDER_TYPES,
    )


def ensure_provider_modules_loaded() -> None:
    """Import built-in providers and load out-of-tree plugins exactly once."""
    global _plugins_loaded
    from . import providers as _providers  # noqa: F401

    if _plugins_loaded:
        return
    with _plugins_lock:
        if not _plugins_loaded:
            _load_entry_point_plugins()
            _plugins_loaded = True


def list_provider_types(*, include_local: bool = False) -> list[ProviderTypeInfo]:
    """List registered provider types, loading built-ins and plugins first.

    The built-in ``local`` provider is excluded unless ``include_local`` is true.
    """
    ensure_provider_modules_loaded()
    return [
        item for item in _PROVIDER_TYPES.values() if include_local or item.provider_type != "local"
    ]


def get_provider_type_info(provider_type: str) -> ProviderTypeInfo | None:
    """Return the registered :class:`ProviderTypeInfo` for ``provider_type`` or ``None``."""
    ensure_provider_modules_loaded()
    return _PROVIDER_TYPES.get(provider_type)


def list_object_types() -> list[ObjectTypeSpec]:
    """Return all registered object-type specs (built-in + plugin-supplied)."""
    ensure_provider_modules_loaded()
    return list(_OBJECT_TYPES.values())


def get_object_type(object_type: str) -> ObjectTypeSpec | None:
    """Return the registered :class:`ObjectTypeSpec` for ``object_type`` or ``None``."""
    ensure_provider_modules_loaded()
    return _OBJECT_TYPES.get(object_type)


@dataclass(frozen=True, slots=True)
class LoadedPluginInfo:
    """An inventory plugin distribution that was found and imported."""

    name: str
    distribution: str | None
    version: str | None


def list_loaded_plugins() -> list[LoadedPluginInfo]:
    """List out-of-tree inventory plugins discovered via the entry-point group."""
    ensure_provider_modules_loaded()
    try:
        from importlib.metadata import entry_points

        eps = entry_points(group=INVENTORY_PLUGIN_ENTRY_POINT_GROUP)
    except Exception:
        return []
    plugins: list[LoadedPluginInfo] = []
    for ep in eps:
        dist = getattr(ep, "dist", None)
        plugins.append(
            LoadedPluginInfo(
                name=ep.name,
                distribution=getattr(dist, "name", None),
                version=getattr(dist, "version", None),
            )
        )
    return sorted(plugins, key=lambda plugin: plugin.name)


def is_known_provider_type(provider_type: str) -> bool:
    """Whether ``provider_type`` is registered (built-in or plugin-supplied)."""
    return get_provider_type_info(provider_type) is not None


#: Provider names nobody may take: ``local`` names the built-in inventory of
#: devices added by hand, which portable device references rely on.
RESERVED_PROVIDER_NAMES = frozenset({"local"})


def reserved_provider_name_error(name: str) -> str | None:
    """Why ``name`` cannot name an inventory provider, or None when it can."""
    if name.strip().lower() in RESERVED_PROVIDER_NAMES:
        return (
            f"Inventory provider name '{name}' is reserved for the built-in local "
            "inventory; choose another name."
        )
    return None


async def provider_name_taken_error(
    db: AsyncSession, name: str, org_id: UUID | None, *, exclude_id: str | None = None
) -> str | None:
    """Why ``name`` is taken in the org by another provider, of any type, or None.

    A provider name is unique within an organization whatever the provider
    type, so the name alone tells one inventory from another (portable device
    references name a device by its inventory's name). ``exclude_id`` is the
    provider being created or imported again, which may keep its own name.
    """
    query = select(InventoryProviderConfig.id, InventoryProviderConfig.provider_type).where(
        InventoryProviderConfig.name == name.strip(),
        InventoryProviderConfig.deleted_at.is_(None),
    )
    if org_id is not None:
        query = query.where(InventoryProviderConfig.org_id == org_id)
    if exclude_id is not None:
        query = query.where(InventoryProviderConfig.id != exclude_id)
    row = (await db.execute(query.limit(1))).first()
    if row is None:
        return None
    return (
        f"Inventory provider name '{name}' is already used by the {row.provider_type} "
        "provider in this organization; provider names must be unique whatever their type."
    )


def derive_provider_id(provider_type: str, name: str, org_id: UUID | None = None) -> str:
    """Derive the immutable provider id for ``(provider_type, name)`` in an org.

    ``(provider_type, name)`` is unique per organization, but the id is a
    global primary key (and is copied into provenance columns like
    ``devices.provider_id``), so non-default orgs embed their org UUID in it.
    The default org keeps the pre-tenancy ``{provider_type}:{name}`` form —
    every row that existed before multi-tenancy was backfilled to the default
    org, so their ids (and all provenance references to them) stay stable.
    """
    if provider_type == "local":
        return "local"
    if org_id is None or org_id == DEFAULT_ORG_ID:
        return f"{provider_type}:{name}"
    return f"{provider_type}:{name}:{org_id}"


async def get_provider_config(db: AsyncSession, provider_id: str) -> InventoryProviderConfig | None:
    """Fetch the stored :class:`InventoryProviderConfig` row for ``provider_id``.

    Returns ``None`` for the built-in ``local`` provider (it has no config row) and
    for unknown ids. Soft-deleted rows are returned; callers check ``deleted_at``.
    """
    if provider_id == "local":
        return None
    result = await db.execute(
        select(InventoryProviderConfig).where(InventoryProviderConfig.id == provider_id)
    )
    return result.scalar_one_or_none()


async def get_provider(
    db: AsyncSession,
    provider_id: str,
    *,
    require_enabled: bool = True,
) -> InventoryProvider:
    """Build a ready-to-use :class:`InventoryProvider` instance for ``provider_id``.

    The ``local`` provider is constructed directly over the DB session. External
    providers get their provider id, stored raw config, and an injected
    platform-services bundle bound to this session.

    Raises:
        InventoryProviderError: ``NOT_FOUND`` when the config row is missing or
            soft-deleted, or its provider type is not registered; ``UNAVAILABLE``
            when ``require_enabled`` is true and the provider is disabled.
    """
    ensure_provider_modules_loaded()
    if provider_id == "local":
        factory = _PROVIDER_TYPES["local"].factory
        return factory(db=db)

    row = await get_provider_config(db, provider_id)
    if row is None or row.deleted_at is not None:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type="unknown",
                operation="load_provider",
                code=ProviderErrorCode.NOT_FOUND,
                message="Inventory provider not found",
            )
        )
    if require_enabled and not row.enabled:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=row.provider_type,
                operation="load_provider",
                code=ProviderErrorCode.UNAVAILABLE,
                message="Inventory provider is disabled",
            )
        )
    info = _PROVIDER_TYPES.get(row.provider_type)
    if info is None:
        raise InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=provider_id,
                provider_type=row.provider_type,
                operation="load_provider",
                code=ProviderErrorCode.NOT_FOUND,
                message="Inventory provider type is not registered",
            )
        )
    # External providers are decoupled from app internals: they receive their
    # provider id, raw config dict, and an injected PlatformServices bundle (secret
    # resolution, SSRF validation, access-config policy, Git transport, limits) bound
    # to this DB session. Lazy import avoids pulling git transport into module load.
    from .platform_services import build_platform_services

    services = build_platform_services(
        db=db, provider_id=provider_id, provider_type=row.provider_type
    )
    return info.factory(provider_id=provider_id, config=dict(row.config or {}), services=services)
