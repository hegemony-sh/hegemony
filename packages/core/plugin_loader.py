# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generic entry-point plugin loader, shared by the API and worker.

The API already loads out-of-tree inventory providers from the ``hegemony.inventory_plugins``
entry-point group (see ``apps/api/services/inventory/registry.py``). Other pluggable
subsystems — notification providers (worker dispatch + API metadata), and, later, checks,
upgrade drivers, and leaf step handlers — reuse this shared machinery:

- :func:`load_entry_point_plugins` discovers installed wheels that advertise a
  ``register(registry)`` callable under a given entry-point group and calls it with a
  registry facade. A failure in one plugin (bad import, duplicate registration) is logged
    and skipped — but discovery failures themselves are surfaced because the host cannot
    trust an incomplete plugin set.
- :func:`list_entry_point_plugins` reports what is installed, for diagnostics / a future
  "installed plugins" API.

Each subsystem owns its registry facade and entry-point group name; this module is
deliberately agnostic about what gets registered.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Entry points successfully loaded into THIS process, per group (name -> dist version at
# load time). Comparing against what is currently installed on disk reveals plugins that
# were installed or upgraded after startup and need a process restart.
_LOADED_ENTRY_POINTS: dict[str, dict[str, str | None]] = {}


def load_entry_point_plugins(
    group: str,
    registry: object,
    *,
    kind: str = "plugin",
    registry_factory: Callable[[], object] | None = None,
    registry_factory_with_name: Callable[[str], object] | None = None,
    on_plugin_loaded: Callable[[object], None] | None = None,
) -> None:
    """Load plugins from an entry-point ``group`` into ``registry``.

    Each plugin exposes ``register(registry) -> None``. ``kind`` is a human label used in
    log messages (e.g. ``"notification provider"``). Discovery and each plugin's
    registration are isolated: any exception is logged and skipped so one bad plugin
    cannot prevent others from loading or stop the worker from starting.

    Most callers pass a single shared ``registry`` that every plugin registers into
    directly (``registry`` is used as-is). Callers that need per-plugin atomicity — a
    plugin registering N things where a failure on the Nth must not leave the first N-1
    partially registered — instead pass ``registry_factory``, called once per entry point
    to obtain a fresh, plugin-local registry object; ``registry`` is then only used as the
    fallback when ``registry_factory`` is not given. ``registry_factory_with_name`` is the
    same, but receives the entry point's name — for subsystems where the entry-point name
    carries meaning (step handlers use it as the plugin's claimed id-namespace prefix).
    ``on_plugin_loaded`` (if given) is called with the per-plugin registry immediately
    after its ``register()`` returns *without raising* — e.g. to commit that plugin's
    staged registrations into shared state. Neither hook is invoked if ``register()``
    raises, so a failed plugin's own registry (and anything staged on it) is simply
    discarded.
    """
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover - importlib.metadata always present on 3.11+
        logger.debug("%s plugin loading skipped (importlib.metadata unavailable)", kind)
        return

    try:
        eps = entry_points(group=group)
    except Exception:
        logger.exception("Failed to discover %s plugins from entry-point group %s", kind, group)
        raise

    for ep in eps:
        try:
            if registry_factory_with_name is not None:
                plugin_registry = registry_factory_with_name(ep.name)
            elif registry_factory is not None:
                plugin_registry = registry_factory()
            else:
                plugin_registry = registry
            register_fn = ep.load()
            register_fn(plugin_registry)
            if on_plugin_loaded is not None:
                on_plugin_loaded(plugin_registry)
            dist = getattr(ep, "dist", None)
            _LOADED_ENTRY_POINTS.setdefault(group, {})[ep.name] = getattr(dist, "version", None)
            logger.info("Loaded %s plugin: %s", kind, ep.name)
        except Exception:
            logger.exception("Failed to load %s plugin: %s", kind, ep.name)


def get_loaded_entry_points(group: str) -> dict[str, str | None]:
    """Entry points successfully loaded into this process for ``group`` (name -> version)."""
    return dict(_LOADED_ENTRY_POINTS.get(group, {}))


@dataclass(frozen=True, slots=True)
class LoadedPluginInfo:
    """Identity of an out-of-tree plugin discovered via an entry-point group."""

    name: str
    distribution: str | None
    version: str | None


def list_entry_point_plugins(group: str) -> list[LoadedPluginInfo]:
    """List installed plugins advertised under ``group`` (sorted by entry-point name)."""
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover
        return []

    try:
        eps = entry_points(group=group)
    except Exception:
        logger.exception("Failed to list plugins from entry-point group %s", group)
        raise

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
