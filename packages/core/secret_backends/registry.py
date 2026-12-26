# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secret-backend registry with entry-point plugin loading.

A secret backend resolves a ``{{ secret('scheme://path/key') }}`` reference by reading the
value from its store (HashiCorp Vault, AWS Secrets Manager, …). The set of backend *types*
is pluggable: out-of-tree wheels register under the ``hegemony.secret_backends`` entry-point
group, each exposing a ``register(registry)`` callable that calls
:meth:`SecretBackendRegistry.register_backend_type` with a ``factory(config) -> client``.

Both the API (git-auth + secrets CRUD) and the worker (just-in-time template resolution)
build their ``{scheme: client}`` dicts through :func:`build_backend`, so neither hardcodes a
specific backend. The host pre-resolves ``{{ env() }}``/``{{ file() }}`` references in the
stored config before calling the factory, so a backend is a leaf: it never resolves other
secrets and needs no injected services.

This module is intentionally SDK-free (it duck-types the plugin contract); the
``hegemony-secret-sdk`` wheel formalises the same surface for plugin authors, and a parity
test keeps the two in lock-step. Mirrors the inventory/notification registries.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Any

from packages.core.frozen import (
    deep_freeze as _deep_freeze,
    deep_thaw as deep_thaw,  # noqa: PLC0414 - re-export for importers
)
from packages.core.plugin_loader import load_entry_point_plugins

if TYPE_CHECKING:
    from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Must match ``hegemony_secret_sdk.SECRET_BACKEND_ENTRY_POINT_GROUP``.
SECRET_BACKEND_ENTRY_POINT_GROUP = "hegemony.secret_backends"
# Mirrors ``hegemony_secret_sdk.SDK_ABI_VERSION``.
SECRET_BACKEND_API_VERSION = 1

# A backend client reads secret data by path: ``read(path) -> Mapping | None``.
SecretBackendClient = Any
# A factory builds a client from an already-resolved config dict.
BackendFactory = Callable[[dict[str, Any]], SecretBackendClient]


@dataclass(frozen=True, slots=True)
class BackendTypeInfo:
    """Metadata + factory for a registered secret-backend type."""

    backend_type: str
    display_name: str
    description: str
    factory: BackendFactory
    config_schema: Mapping[str, Any] = field(default_factory=dict)
    default_config: Mapping[str, Any] = field(default_factory=dict)
    # Hidden types stay resolvable (existing backend rows keep working) but are omitted
    # from create-time type pickers — used for legacy type-string aliases.
    hidden: bool = False


_BACKEND_TYPES: dict[str, BackendTypeInfo] = {}
_loaded = False
_lock = RLock()


def _check_not_registered(backend_type: str) -> None:
    """Raise if ``backend_type`` is already committed to the shared registry."""
    if backend_type in _BACKEND_TYPES:
        raise ValueError(f"Secret backend type already registered: {backend_type}")


def _register(
    *,
    backend_type: str,
    display_name: str,
    description: str,
    factory: BackendFactory,
    config_schema: dict[str, Any] | None = None,
    default_config: dict[str, Any] | None = None,
    hidden: bool = False,
) -> None:
    """Add a backend type directly to the shared registry (no staging).

    Used by the plugin-facing facade when it is not participating in a staged, per-plugin
    commit (see :meth:`SecretBackendRegistry.register_backend_type`).
    """
    with _lock:
        _check_not_registered(backend_type)
        _BACKEND_TYPES[backend_type] = BackendTypeInfo(
            backend_type=backend_type,
            display_name=display_name,
            description=description,
            factory=factory,
            config_schema=_deep_freeze(config_schema or {}),
            default_config=_deep_freeze(default_config or {}),
            hidden=hidden,
        )


class SecretBackendRegistry:
    """Facade passed to out-of-tree plugin ``register(registry)`` callables.

    Satisfies ``hegemony_secret_sdk.SecretBackendRegistry``: a plugin calls
    :meth:`register_backend_type` with a ``factory`` and either a pydantic ``config_model``
    or a raw ``config_schema``.

    A plugin may register several types in one ``register()`` call (the vault plugin
    registers ``vault`` and ``vault_kv2``). To keep that atomic — so a
    failure on the Nth registration doesn't leave the first N-1 live in the shared
    registry — each plugin gets its own facade instance during entry-point loading
    (see :func:`ensure_backends_loaded`), and registrations are staged into that
    instance's :attr:`_pending` dict rather than written straight into
    ``_BACKEND_TYPES``. :meth:`_commit` merges the staged entries into the shared
    registry once the plugin's ``register()`` has returned without raising; if it
    raises, the facade (and its ``_pending`` dict) is simply discarded. Facades created
    directly by callers (e.g. tests) outside that loading loop are never committed, so
    :meth:`register_backend_type` also exposes an immediate, non-staged path via
    ``_register`` when used standalone — see ``commit_immediately``.
    """

    api_version = SECRET_BACKEND_API_VERSION

    def __init__(self, *, commit_immediately: bool = True) -> None:
        # Staged registrations from this facade instance, keyed by backend_type. Merged
        # into ``_BACKEND_TYPES`` by ``_commit``; discarded if the plugin's register()
        # raises before ``_commit`` runs.
        self._pending: dict[str, BackendTypeInfo] = {}
        self._commit_immediately = commit_immediately

    def register_backend_type(
        self,
        *,
        backend_type: str,
        display_name: str,
        description: str,
        factory: BackendFactory,
        config_model: type[BaseModel] | None = None,
        config_schema: dict[str, Any] | None = None,
        default_config: dict[str, Any] | None = None,
        hidden: bool = False,
    ) -> None:
        """Register a secret-backend type.

        ``hidden`` types stay registered and resolvable (existing backend rows keep
        working) but are omitted from create-time type pickers — used for legacy
        type-string aliases.
        """
        schema = config_schema
        if schema is None and config_model is not None:
            schema = config_model.model_json_schema()

        if not self._commit_immediately:
            with _lock:
                _check_not_registered(backend_type)
                if backend_type in self._pending:
                    raise ValueError(f"Secret backend type already registered: {backend_type}")
                self._pending[backend_type] = BackendTypeInfo(
                    backend_type=backend_type,
                    display_name=display_name,
                    description=description,
                    factory=factory,
                    config_schema=_deep_freeze(schema or {}),
                    default_config=_deep_freeze(default_config or {}),
                    hidden=hidden,
                )
            return

        _register(
            backend_type=backend_type,
            display_name=display_name,
            description=description,
            factory=factory,
            config_schema=schema,
            default_config=default_config,
            hidden=hidden,
        )

    def _commit(self) -> None:
        """Merge this facade's staged registrations into the shared registry atomically.

        Called by :func:`ensure_backends_loaded` after a plugin's ``register()`` returns
        successfully. Re-checks for duplicates under the lock (another plugin may have
        registered the same type in the meantime) so nothing is silently overwritten.
        """
        if not self._pending:
            return
        with _lock:
            for backend_type in self._pending:
                _check_not_registered(backend_type)
            _BACKEND_TYPES.update(self._pending)
        self._pending = {}


def ensure_backends_loaded() -> None:
    """Load out-of-tree secret-backend plugins from entry points exactly once.

    Backend types (including the auto-installed ``hegemony-secret-vault``) register under
    the ``hegemony.secret_backends`` entry-point group; the host ships no in-tree backend.
    Each plugin gets its own staging facade (via ``registry_factory``) so that a plugin
    which registers multiple types (e.g. ``vault`` and ``vault_kv2``) either
    registers all of them or none of them — a failure partway through never leaves the
    registry with a half-registered plugin. See :class:`SecretBackendRegistry`.
    """
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            SECRET_BACKEND_ENTRY_POINT_GROUP,
            SecretBackendRegistry(),
            kind="secret backend",
            registry_factory=lambda: SecretBackendRegistry(commit_immediately=False),
            on_plugin_loaded=lambda plugin_registry: plugin_registry._commit(),
            registered_types=_BACKEND_TYPES,
        )
        _loaded = True


def build_backend(backend_type: str, config: dict[str, Any]) -> SecretBackendClient:
    """Build a backend client for ``backend_type`` from a resolved ``config`` dict.

    Raises ``ValueError`` if the type is not registered; callers that should skip unknown
    types pre-check with :func:`is_known_backend_type`.
    """
    ensure_backends_loaded()
    info = _BACKEND_TYPES.get(backend_type)
    if info is None:
        raise ValueError(f"Unknown secret backend type: {backend_type}")
    return info.factory(config)


def get_backend_type(backend_type: str) -> BackendTypeInfo | None:
    """Return metadata for ``backend_type`` (or ``None``)."""
    ensure_backends_loaded()
    return _BACKEND_TYPES.get(backend_type)


def apply_component_overrides(
    backend_type: str, config: Mapping[str, Any], *, component: str
) -> dict[str, Any]:
    """Apply per-component config overrides declared in the type's ``config_schema``.

    A schema property carrying ``x_component`` (``"api"`` or ``"worker"``) plus
    ``x_fallback_of`` overrides its base field, but only in the named host process —
    e.g. the vault plugin's ``api_role_id``/``worker_role_id`` let the API and worker
    authenticate with different AppRoles. Every ``x_component``-marked field is stripped
    from the returned config (factories only ever see base fields); the ones matching
    ``component`` are copied onto their base field first, when set to a non-empty value.

    Types without such markers pass through untouched, so the generic build path stays
    backend-agnostic. Unknown types return the config as-is (callers pre-check with
    :func:`is_known_backend_type`).
    """
    result = dict(config)
    info = get_backend_type(backend_type)
    schema = info.config_schema if info is not None else None
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping):
        return result

    for field_name, field_schema in properties.items():
        if not isinstance(field_schema, Mapping):
            continue
        field_component = field_schema.get("x_component")
        if not field_component:
            continue
        value = result.pop(field_name, None)
        base_field = field_schema.get("x_fallback_of")
        if field_component == component and base_field and value:
            result[str(base_field)] = value
    return result


def list_backend_types() -> list[BackendTypeInfo]:
    """Return all registered backend types (built-in + plugin-supplied)."""
    ensure_backends_loaded()
    return sorted(_BACKEND_TYPES.values(), key=lambda info: info.backend_type)


def is_known_backend_type(backend_type: str) -> bool:
    """Whether ``backend_type`` is registered (built-in or plugin-supplied)."""
    return get_backend_type(backend_type) is not None
