# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Notification provider registry (worker-side dispatch).

Every destination type is supplied by a plugin registered under the
``hegemony.notification_providers`` entry-point group — including the core transports
(``email``/``shoutrrr``/``outgoing_webhook``), which ship as the auto-installed
``hegemony-notification-core-transports`` wheel. The host carries no transport code.

A plugin's ``register(registry)`` receives a :class:`NotificationPluginRegistry` facade and
registers either a native transport (its own ``send``) or a preset (a pure ``build_config``
that rewrites onto a base transport). Dispatch builds a
:class:`~hegemony_notification_sdk.NotificationSendContext` — the message plus injected
:class:`WorkerNotificationServices` — and calls the resolved provider's ``send``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from hegemony_notification_sdk import (
    NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP,
    SDK_ABI_VERSION,
    BuildConfigFn,
    NotificationSendContext,
    SendFn,
)
from packages.core.plugin_loader import load_entry_point_plugins

logger = logging.getLogger(__name__)

# Plugin registration ABI, owned by the SDK so core and plugins agree on one value.
NOTIFICATION_PLUGIN_API_VERSION = SDK_ABI_VERSION


@dataclass(frozen=True, slots=True)
class NotificationProviderInfo:
    """A registered notification destination type."""

    destination_type: str
    display_name: str
    description: str
    send: SendFn
    config_schema: dict[str, Any] = field(default_factory=dict)
    # For preset types: the base transport they rewrite their config into (else ``None``).
    base_transport: str | None = None


_PROVIDERS: dict[str, NotificationProviderInfo] = {}
_loaded = False
_lock = Lock()


def _register(
    *,
    destination_type: str,
    display_name: str,
    description: str,
    send: SendFn,
    config_schema: dict[str, Any] | None = None,
    base_transport: str | None = None,
    replace: bool = False,
) -> None:
    """Add a destination type to the registry."""
    if destination_type in _PROVIDERS and not replace:
        raise ValueError(f"Notification destination type already registered: {destination_type}")
    _PROVIDERS[destination_type] = NotificationProviderInfo(
        destination_type=destination_type,
        display_name=display_name,
        description=description,
        config_schema=config_schema or {},
        send=send,
        base_transport=base_transport,
    )


def _make_preset_send(base_transport: str, build_config: BuildConfigFn) -> SendFn:
    """Synthesize a ``send`` that rewrites the preset config and delegates to a base type.

    The base transport is resolved at send time, so a preset may register before its base.
    Secret references in the built config stay unresolved here; the base transport resolves
    them when it sends.
    """

    async def _send(ctx: NotificationSendContext) -> None:
        base = _PROVIDERS.get(base_transport)
        if base is None:
            raise ValueError(
                f"Preset base transport '{base_transport}' is not a registered destination type"
            )
        rewritten = NotificationSendContext(
            config=build_config(ctx.config),
            title=ctx.title,
            body=ctx.body,
            services=ctx.services,
        )
        await base.send(rewritten)

    return _send


def _prune_invalid_presets() -> None:
    """Remove presets whose base chains are missing or cyclic."""
    invalid: set[str] = set()

    for info in _PROVIDERS.values():
        if info.base_transport is None:
            continue

        seen = {info.destination_type}
        base = info.base_transport
        while base is not None:
            base_info = _PROVIDERS.get(base)
            if base_info is None or base in seen:
                invalid.add(info.destination_type)
                break
            seen.add(base)
            base = base_info.base_transport

    for destination_type in sorted(invalid):
        logger.error("Dropping invalid preset notification provider: %s", destination_type)
        _PROVIDERS.pop(destination_type, None)


class NotificationPluginRegistry:
    """Facade passed to out-of-tree plugin ``register(registry)`` callables.

    Implements ``hegemony_notification_sdk.NotificationPluginRegistry``: native transports
    register via :meth:`register_destination_type`, friendly presets via
    :meth:`register_preset`.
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
        """Register a native destination type with its own ``send`` implementation."""
        _register(
            destination_type=destination_type,
            display_name=display_name,
            description=description,
            send=send,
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
        """Register a friendly preset that rewrites its config onto a base transport."""
        _register(
            destination_type=destination_type,
            display_name=display_name,
            description=description,
            send=_make_preset_send(base_transport, build_config),
            config_schema=config_schema,
            base_transport=base_transport,
        )


def ensure_providers_loaded() -> None:
    """Load out-of-tree notification plugins (built-in transports included) exactly once."""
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
        )
        _prune_invalid_presets()
        _loaded = True


def get_notification_provider(destination_type: str) -> NotificationProviderInfo | None:
    """Return the registered provider for ``destination_type`` (or ``None``)."""
    ensure_providers_loaded()
    return _PROVIDERS.get(destination_type)


def list_notification_provider_types() -> list[NotificationProviderInfo]:
    """Return all registered destination types (built-in + plugin-supplied)."""
    ensure_providers_loaded()
    return sorted(_PROVIDERS.values(), key=lambda info: info.destination_type)


def is_known_destination_type(destination_type: str) -> bool:
    """Whether ``destination_type`` is registered (built-in or plugin-supplied)."""
    return get_notification_provider(destination_type) is not None
