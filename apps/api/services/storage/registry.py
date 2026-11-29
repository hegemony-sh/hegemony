# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Storage-kind registry for file repositories.

File repositories carry a ``kind`` (today only ``"s3"``) plus a per-kind
``config`` document holding connection settings (credential template refs,
region, external URL, …). Each kind registers its config model, connection
resolver, and connection test here, so adding a non-S3 kind is a registration
rather than a schema change — the same extension shape as inventory providers
(``apps/api/services/inventory/registry.py``) and notification destinations
(``apps/api/services/notification_registry.py``).

Built-in kinds register at import time via :func:`register_storage_kind`.
Out-of-tree kind plugins (separately pip-installed wheels) register through the
``hegemony.storage_kinds`` entry-point group: each plugin exposes a
``register(registry)`` callable that receives a
:class:`StorageKindPluginRegistry` facade.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from threading import Lock
from typing import Any

from pydantic import BaseModel, ValidationError

from ..secret_backend_validation import is_secret_ref_template

logger = logging.getLogger(__name__)

# The plugin registration ABI version. Out-of-tree plugins can read
# ``StorageKindPluginRegistry.api_version`` to self-gate.
STORAGE_KIND_PLUGIN_API_VERSION = 1

# Entry-point group that out-of-tree storage-kind plugins register under.
STORAGE_KIND_ENTRY_POINT_GROUP = "hegemony.storage_kinds"


class StorageKindValidationError(ValueError):
    """A file repository's kind or kind-specific config violates an invariant."""


@dataclass(frozen=True, slots=True)
class StorageConnectionTestOutcome:
    """Result of a kind's connection test, mapped to the API response by the router."""

    ok: bool
    message: str | None = None
    error_kind: str | None = None


# resolve_connection(db, repo) -> kind-typed connection object (e.g. S3Connection).
ResolveConnectionFn = Callable[..., Awaitable[Any]]
# test_connection(repo, conn) -> StorageConnectionTestOutcome; must not raise for
# connectivity/auth failures — those are encoded in the outcome.
TestConnectionFn = Callable[..., Awaitable[StorageConnectionTestOutcome]]


@dataclass(frozen=True, slots=True)
class StorageKindInfo:
    """One registered storage kind: its config model, schema, and callables."""

    kind: str
    display_name: str
    description: str
    config_model: type[BaseModel]
    config_schema: dict[str, Any]
    sensitive_fields: frozenset[str]
    resolve_connection: ResolveConnectionFn
    test_connection: TestConnectionFn
    hidden: bool = False


_STORAGE_KINDS: dict[str, StorageKindInfo] = {}
_plugins_loaded = False
_plugins_lock = Lock()


def _derive_sensitive_fields(config_schema: Mapping[str, Any]) -> frozenset[str]:
    """Schema properties marked ``x_secret_ref`` — the marker secret backends and
    the UI secret picker already use to flag credential fields."""
    fields: set[str] = set()
    properties = config_schema.get("properties")
    if isinstance(properties, Mapping):
        for name, field_schema in properties.items():
            if isinstance(field_schema, Mapping) and field_schema.get("x_secret_ref"):
                fields.add(str(name))
    return frozenset(fields)


def _make_storage_kind_info(
    *,
    kind: str,
    display_name: str,
    description: str,
    config_model: type[BaseModel],
    resolve_connection: ResolveConnectionFn,
    test_connection: TestConnectionFn,
    hidden: bool = False,
) -> StorageKindInfo:
    """Build a StorageKindInfo, deriving the schema and sensitive fields."""
    config_schema = config_model.model_json_schema()
    return StorageKindInfo(
        kind=kind,
        display_name=display_name,
        description=description,
        config_model=config_model,
        config_schema=config_schema,
        sensitive_fields=_derive_sensitive_fields(config_schema),
        resolve_connection=resolve_connection,
        test_connection=test_connection,
        hidden=hidden,
    )


def _register(
    *,
    kind: str,
    display_name: str,
    description: str,
    config_model: type[BaseModel],
    resolve_connection: ResolveConnectionFn,
    test_connection: TestConnectionFn,
    hidden: bool = False,
) -> None:
    """Add a storage kind to the registry. Shared by built-ins and the plugin facade."""
    if kind in _STORAGE_KINDS:
        raise ValueError(f"Storage kind already registered: {kind}")
    _STORAGE_KINDS[kind] = _make_storage_kind_info(
        kind=kind,
        display_name=display_name,
        description=description,
        config_model=config_model,
        resolve_connection=resolve_connection,
        test_connection=test_connection,
        hidden=hidden,
    )


def register_storage_kind(
    *,
    kind: str,
    display_name: str,
    description: str,
    config_model: type[BaseModel],
    resolve_connection: ResolveConnectionFn,
    test_connection: TestConnectionFn,
    hidden: bool = False,
) -> None:
    """Register a storage kind (used by built-in kinds at import time)."""
    _register(
        kind=kind,
        display_name=display_name,
        description=description,
        config_model=config_model,
        resolve_connection=resolve_connection,
        test_connection=test_connection,
        hidden=hidden,
    )


class StorageKindPluginRegistry:
    """Facade passed to out-of-tree plugin ``register(registry)`` callables.

    A plugin may register several kinds in one ``register()`` call. To keep
    that atomic — so a failure on the Nth registration doesn't leave the
    first N-1 live in the shared registry — each plugin gets its own facade
    during entry-point loading (``commit_immediately=False``) and
    registrations are staged on the instance; :meth:`_commit` merges them
    into the shared dict once the plugin's ``register()`` has returned
    without raising. Mirrors the inventory registry's ``PluginRegistry``.
    """

    api_version = STORAGE_KIND_PLUGIN_API_VERSION

    def __init__(self, *, commit_immediately: bool = True) -> None:
        self._pending: dict[str, StorageKindInfo] = {}
        self._commit_immediately = commit_immediately

    def register_storage_kind(
        self,
        *,
        kind: str,
        display_name: str,
        description: str,
        config_model: type[BaseModel],
        resolve_connection: ResolveConnectionFn,
        test_connection: TestConnectionFn,
        hidden: bool = False,
    ) -> None:
        """Register one kind on behalf of the calling plugin."""
        if not self._commit_immediately:
            if kind in _STORAGE_KINDS or kind in self._pending:
                raise ValueError(f"Storage kind already registered: {kind}")
            self._pending[kind] = _make_storage_kind_info(
                kind=kind,
                display_name=display_name,
                description=description,
                config_model=config_model,
                resolve_connection=resolve_connection,
                test_connection=test_connection,
                hidden=hidden,
            )
            return

        _register(
            kind=kind,
            display_name=display_name,
            description=description,
            config_model=config_model,
            resolve_connection=resolve_connection,
            test_connection=test_connection,
            hidden=hidden,
        )

    def _commit(self) -> None:
        """Merge staged registrations into the shared registry, all or nothing.

        Re-checks for duplicates first (another plugin may have committed the
        same kind in the meantime) so nothing is silently overwritten.
        """
        for kind in self._pending:
            if kind in _STORAGE_KINDS:
                raise ValueError(f"Storage kind already registered: {kind}")
        _STORAGE_KINDS.update(self._pending)
        self._pending = {}


def ensure_loaded() -> None:
    """Import built-in kinds and load out-of-tree plugins exactly once."""
    global _plugins_loaded
    from . import s3 as _s3  # noqa: F401  (registers the built-in kind)

    if _plugins_loaded:
        return
    with _plugins_lock:
        if _plugins_loaded:
            return
        from packages.core.plugin_loader import load_entry_point_plugins

        # Flag first: a plugin's register() may call back into
        # get_storage_kind()/list_storage_kinds(), which re-enter this
        # function — with the flag already set they short-circuit at the
        # fast path instead of deadlocking on this non-reentrant lock.
        # (Concurrent threads may transiently observe only the built-in
        # kinds while plugins load; the s3 import above guarantees those.)
        # Reverted on failure so a later call retries the load.
        _plugins_loaded = True
        try:
            # Per-plugin staging facades keep multi-kind registrations atomic
            # when the loader catches a plugin failure and continues.
            load_entry_point_plugins(
                STORAGE_KIND_ENTRY_POINT_GROUP,
                StorageKindPluginRegistry(),
                kind="storage",
                registry_factory=lambda: StorageKindPluginRegistry(commit_immediately=False),
                on_plugin_loaded=lambda plugin_registry: plugin_registry._commit(),
            )
        except BaseException:
            _plugins_loaded = False
            raise


def get_storage_kind(kind: str) -> StorageKindInfo | None:
    """Return the registered :class:`StorageKindInfo` for ``kind`` or ``None``."""
    ensure_loaded()
    return _STORAGE_KINDS.get(kind)


def list_storage_kinds(*, include_hidden: bool = False) -> list[StorageKindInfo]:
    """Registered kinds sorted by name; hidden kinds excluded unless requested."""
    ensure_loaded()
    return sorted(
        (info for info in _STORAGE_KINDS.values() if include_hidden or not info.hidden),
        key=lambda info: info.kind,
    )


def is_known_storage_kind(kind: str) -> bool:
    """Whether ``kind`` is registered (built-in or plugin-supplied)."""
    return get_storage_kind(kind) is not None


def known_storage_kind_names() -> list[str]:
    """Sorted names of non-hidden registered kinds (for error messages)."""
    return [info.kind for info in list_storage_kinds()]


def validate_storage_config(kind: str, config: Mapping[str, Any]) -> BaseModel:
    """Validate ``config`` against ``kind``'s registered model and secret policy.

    Shared by every write path into ``file_repositories.config`` — the REST
    router and the platform-sync adapter — so both enforce identical rules
    (unknown keys rejected, credential fields ``secret()`` refs only: file
    repositories are organization content, so the platform-only
    ``env()``/``file()`` helpers are refused). Returns the validated config
    model for callers that need parsed values.

    Raises:
        StorageKindValidationError: If the kind is unknown, the config does not
            match the kind's model, or a sensitive field holds anything but a
            ``secret()`` reference.
    """
    info = get_storage_kind(kind)
    if info is None:
        known = ", ".join(known_storage_kind_names()) or "none"
        raise StorageKindValidationError(
            f"Unknown file repository kind '{kind}'. Known kinds: {known}"
        )
    try:
        model = info.config_model.model_validate(dict(config))
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"]) or "config"
        raise StorageKindValidationError(
            f"Invalid '{kind}' repository config: {location}: {first['msg']}"
        ) from exc
    for field_name in sorted(info.sensitive_fields):
        value = getattr(model, field_name, None)
        if isinstance(value, str) and value and not is_secret_ref_template(value):
            raise StorageKindValidationError(
                f"Sensitive field '{field_name}' must be a secret reference "
                "({{ secret('scheme://path/key') }}); plaintext values and the "
                "platform-only env() and file() helpers are not allowed"
            )
    return model


def normalize_storage_config(kind: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate ``config`` and return its canonical persisted form.

    Every write path must persist THIS, not the raw input: pydantic coerces
    values during validation (``"false"`` becomes ``False``, URLs are
    trimmed), and policy checks such as the SSRF opt-in read the persisted
    dict — a raw truthy string would silently pass as an opt-in. The
    canonical form drops defaults and ``None``s, so an all-defaults config
    collapses back to ``{}`` (platform-credential mode) and the managed-row
    reconcile stays a no-op.

    Raises:
        StorageKindValidationError: As :func:`validate_storage_config`.
    """
    model = validate_storage_config(kind, config)
    return model.model_dump(exclude_none=True, exclude_defaults=True)
