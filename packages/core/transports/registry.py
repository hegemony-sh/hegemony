# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device-transport registry (canonical) with entry-point loading.

Transport *types* live in out-of-tree wheels registered under the
``hegemony.device_transports`` entry-point group; each wheel exposes a
``register(registry)`` callable that calls :meth:`TransportRegistry.register_transport`
with a transport class. Transport classes are duck-typed: a ``transport_id``
string plus the ``Transport`` I/O methods — this module never imports
``hegemony_step_sdk``. Mirrors the probe/step-handler registries; the host
``connect()`` builds instances via :func:`get_transport_class`.
"""

from __future__ import annotations

import logging
from threading import RLock

from packages.core.plugin_loader import load_entry_point_plugins

logger = logging.getLogger(__name__)

# Mirrors ``hegemony_step_sdk.TRANSPORT_ENTRY_POINT_GROUP``.
TRANSPORT_ENTRY_POINT_GROUP = "hegemony.device_transports"

_TRANSPORTS: dict[str, type] = {}
_loaded: bool = False
_lock = RLock()


def register_transport_class(transport_class: type) -> None:
    """Register a transport class by its ``transport_id`` (duck-typed)."""
    transport_id = getattr(transport_class, "transport_id", "")
    if not transport_id:
        raise ValueError(f"Transport {transport_class.__name__} has no transport_id")
    with _lock:
        if transport_id in _TRANSPORTS:
            logger.warning("Overwriting existing transport: %s", transport_id)
        _TRANSPORTS[transport_id] = transport_class


class TransportRegistry:
    """Facade passed to a transport plugin's ``register(registry)`` callable.

    Satisfies ``hegemony_step_sdk.TransportRegistry``.
    """

    def register_transport(self, transport_class: type) -> None:
        """Register a transport type from its class."""
        register_transport_class(transport_class)


def ensure_transports_loaded() -> None:
    """Load out-of-tree transport plugins from entry points exactly once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            TRANSPORT_ENTRY_POINT_GROUP,
            TransportRegistry(),
            kind="device transport",
            registered_types=_TRANSPORTS,
        )
        _loaded = True


def has_transport(transport_id: str) -> bool:
    """Whether ``transport_id`` is registered."""
    ensure_transports_loaded()
    # Readers share the writers' lock: a concurrent registration must not
    # surprise an in-flight membership check or iteration.
    with _lock:
        return transport_id in _TRANSPORTS


def get_transport_class(transport_id: str) -> type:
    """Return the transport class for ``transport_id`` (raises ``KeyError`` if unknown)."""
    ensure_transports_loaded()
    with _lock:
        if transport_id not in _TRANSPORTS:
            raise KeyError(f"Transport not registered: {transport_id}")
        return _TRANSPORTS[transport_id]


def list_transport_ids() -> list[str]:
    """Return all registered transport ids (sorted)."""
    ensure_transports_loaded()
    with _lock:
        return sorted(_TRANSPORTS)
