# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""API-side notification destination-type registry.

The worker owns notification *dispatch* (see ``apps/worker/notifications/registry.py``).
The API owns destination-type *metadata*: it lists the available types for the UI and
validates that a destination's ``type`` is known. Both sides implement the same plugin
facade (the ``hegemony.notification_providers`` entry-point contract from
``hegemony-notification-sdk``); this side captures display/schema metadata and ignores the
``send``/``build_config`` callables, which only matter at dispatch time.

Every destination type is plugin-supplied: the core transports (``email``, ``shoutrrr``,
``outgoing_webhook``) come from the auto-installed ``hegemony-notification-core-transports``
wheel, and third-party types from their own wheels. This mirrors the inventory provider
registry in ``apps/api/services/inventory/registry.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from hegemony_notification_sdk import (
    NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP,
    SDK_ABI_VERSION,
    BuildConfigFn,
    SendFn,
)
from packages.core.plugin_loader import load_entry_point_plugins

NOTIFICATION_PLUGIN_API_VERSION = SDK_ABI_VERSION


@dataclass(frozen=True, slots=True)
class DestinationTypeInfo:
    """Metadata describing a notification destination type for listing and validation."""

    destination_type: str
    display_name: str
    description: str
    config_schema: dict[str, Any] = field(default_factory=dict)
    # For preset types: the base transport they rewrite their config into (else ``None``).
    base_transport: str | None = None


_TYPES: dict[str, DestinationTypeInfo] = {}
_loaded = False
_lock = Lock()


def _register(
    *,
    destination_type: str,
    display_name: str,
    description: str,
    config_schema: dict[str, Any] | None = None,
    base_transport: str | None = None,
    replace: bool = False,
) -> None:
    if config_schema is None:
        normalized_schema: dict[str, Any] = {}
    elif not isinstance(config_schema, dict):
        raise ValueError(
            f"Notification destination type '{destination_type}' must register config_schema as a dict"
        )
    else:
        normalized_schema = dict(config_schema)

    if destination_type in _TYPES and not replace:
        raise ValueError(f"Notification destination type already registered: {destination_type}")
    _TYPES[destination_type] = DestinationTypeInfo(
        destination_type=destination_type,
        display_name=display_name,
        description=description,
        config_schema=normalized_schema,
        base_transport=base_transport,
    )


class NotificationPluginRegistry:
    """API-side facade satisfying the ``hegemony.notification_providers`` plugin contract.

    Captures destination-type metadata. The ``send`` / ``build_config`` callables are part
    of the contract (the worker uses them) but are not needed for API-side metadata, so
    they are accepted and discarded here.
    """

    api_version = NOTIFICATION_PLUGIN_API_VERSION

    def register_destination_type(
        self,
        *,
        destination_type: str,
        display_name: str,
        description: str,
        send: SendFn,
        config_schema: dict[str, Any] | None = None,
    ) -> None:
        """Register a base destination type's metadata, discarding the ``send`` callable."""
        del send  # dispatch-only; not needed for API metadata
        _register(
            destination_type=destination_type,
            display_name=display_name,
            description=description,
            config_schema=config_schema,
        )

    def register_preset(
        self,
        *,
        destination_type: str,
        display_name: str,
        description: str,
        base_transport: str,
        build_config: BuildConfigFn,
        config_schema: dict[str, Any] | None = None,
    ) -> None:
        """Register a preset type's metadata (with its ``base_transport``), discarding ``build_config``."""
        del build_config  # dispatch-only; not needed for API metadata
        _register(
            destination_type=destination_type,
            display_name=display_name,
            description=description,
            config_schema=config_schema,
            base_transport=base_transport,
        )


def ensure_loaded() -> None:
    """Load notification plugins (core transports + third-party) exactly once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP,
            NotificationPluginRegistry(),
            kind="notification provider",
            registered_types=_TYPES,
        )
        _loaded = True


def list_destination_types() -> list[DestinationTypeInfo]:
    """Return all registered destination types (built-in + plugin-supplied)."""
    ensure_loaded()
    return sorted(_TYPES.values(), key=lambda info: info.destination_type)


def get_destination_type(destination_type: str) -> DestinationTypeInfo | None:
    """Return metadata for ``destination_type`` (or ``None``)."""
    ensure_loaded()
    return _TYPES.get(destination_type)


def is_known_destination_type(destination_type: str) -> bool:
    """Whether ``destination_type`` is registered (built-in or plugin-supplied)."""
    return get_destination_type(destination_type) is not None


def preset_destination_type_error(destination_type: str, config: dict[str, Any]) -> str | None:
    """Validate a preset (plugin-supplied) destination type and its config.

    The single source of truth for the preset-type check shared by the public
    API (``routers/notifications``) and the Configuration Exchange import
    (sync ``notification_destination`` adapter), so both surfaces apply the
    same required-field rules and error wording. Base transports
    (email/shoutrrr/outgoing_webhook) have their own richer checks and never
    come through here.

    Returns an error message, or ``None`` when the type is registered and all
    of its declared required config fields are present.
    """
    info = get_destination_type(destination_type)
    if info is None:
        return f"Unknown destination type: {destination_type}"
    required_raw = info.config_schema.get("required", [])
    required = (
        [field for field in required_raw if isinstance(field, str)]
        if isinstance(required_raw, list)
        else []
    )
    missing = [field for field in required if field not in config]
    if missing:
        return f"Destination type '{destination_type}' requires config fields: " + ", ".join(
            missing
        )
    return None
