# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Probe registry (canonical, cross-process) with entry-point loading.

Probe *types* live in out-of-tree wheels registered under the
``hegemony.probes`` entry-point group; each wheel exposes a
``register(registry)`` callable that calls :meth:`ProbeRegistry.register_probe`
with a probe class. Unlike step-handler ids, probe ids are a small global
vocabulary (``tcp_connect``/``icmp_ping``/…) shared across the platform, so
there is no per-wheel namespace to enforce.

Probe classes are duck-typed: a ``probe_id`` string and an
``async execute(address, options)`` returning an object with ``ok`` /
``metrics`` / ``error_kind`` / ``error_detail`` / ``raw_text`` — this module
never imports ``hegemony_step_sdk``. Mirrors the step-handler registry.
"""

from __future__ import annotations

import logging
from threading import RLock
from typing import Any

from packages.core.plugin_loader import load_entry_point_plugins

logger = logging.getLogger(__name__)

# Mirrors ``hegemony_step_sdk.PROBE_ENTRY_POINT_GROUP``.
PROBE_ENTRY_POINT_GROUP = "hegemony.probes"

_PROBES: dict[str, Any] = {}
_loaded: bool = False
_lock = RLock()


def register_probe_class(probe_class: type) -> None:
    """Instantiate and register a probe class by its ``probe_id`` (duck-typed)."""
    probe_id = getattr(probe_class, "probe_id", "")
    if not probe_id:
        raise ValueError(f"Probe {probe_class.__name__} has no probe_id")
    with _lock:
        if probe_id in _PROBES:
            logger.warning("Overwriting existing probe: %s", probe_id)
        # Probes are stateless; instantiate once and reuse.
        _PROBES[probe_id] = probe_class()


class ProbeRegistry:
    """Facade passed to a probe plugin's ``register(registry)`` callable.

    Satisfies ``hegemony_step_sdk.ProbeRegistry``: a plugin calls
    :meth:`register_probe` once per probe class.
    """

    def register_probe(self, probe_class: type) -> None:
        """Register a probe type from its class."""
        register_probe_class(probe_class)


def ensure_probes_loaded() -> None:
    """Load out-of-tree probe plugins from entry points exactly once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        load_entry_point_plugins(
            PROBE_ENTRY_POINT_GROUP,
            ProbeRegistry(),
            kind="probe",
            registered_types=_PROBES,
        )
        _loaded = True


def has_probe(probe_id: str) -> bool:
    """Whether ``probe_id`` is registered."""
    ensure_probes_loaded()
    # Readers share the writers' lock: a concurrent registration must not
    # surprise an in-flight membership check or iteration.
    with _lock:
        return probe_id in _PROBES


def get_probe(probe_id: str) -> Any:
    """Return the probe instance for ``probe_id`` (raises ``KeyError`` if unknown)."""
    ensure_probes_loaded()
    with _lock:
        if probe_id not in _PROBES:
            raise KeyError(f"Probe not registered: {probe_id}")
        return _PROBES[probe_id]


async def run_probe(probe_id: str, address: str, options: dict[str, Any]) -> Any:
    """Run the registered probe against ``address`` and return its result."""
    probe = get_probe(probe_id)
    return await probe.execute(address, options)


def list_probe_ids() -> list[str]:
    """Return all registered probe ids (sorted)."""
    ensure_probes_loaded()
    with _lock:
        return sorted(_PROBES)
