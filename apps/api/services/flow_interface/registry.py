# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow Interface Builder registry.

Holds all registered field types and option sources.  Built-ins are
registered at module load time; external packages may register via the
``hegemony.flow_interface`` entry-point group.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...schemas import FieldTypeManifest, OptionSourceManifest

from .base import FieldType, OptionSource

logger = logging.getLogger(__name__)


class FlowInterfaceRegistry:
    """Central registry for field types and option sources."""

    def __init__(self) -> None:
        self._field_types: dict[str, FieldType] = {}
        self._option_sources: dict[str, OptionSource] = {}

    # ── Registration ─────────────────────────────────────────────────────────

    def register_field_type(self, ft: FieldType) -> None:
        """Register a field type.  Overwrites any existing registration for the same id."""
        logger.debug("Registering field type: %s", ft.type_id)
        self._field_types[ft.type_id] = ft

    def register_option_source(self, os: OptionSource) -> None:
        """Register an option source.  Overwrites any existing registration for the same id."""
        logger.debug("Registering option source: %s", os.kind_id)
        self._option_sources[os.kind_id] = os

    # ── Lookup ────────────────────────────────────────────────────────────────

    def get_field_type(self, type_id: str) -> FieldType | None:
        """Return the field type registered under ``type_id``, or ``None`` if unknown."""
        return self._field_types.get(type_id)

    def get_option_source(self, kind_id: str) -> OptionSource | None:
        """Return the option source registered under ``kind_id``, or ``None`` if unknown."""
        return self._option_sources.get(kind_id)

    def has_field_type(self, type_id: str) -> bool:
        """Return whether a field type is registered under ``type_id``."""
        return type_id in self._field_types

    def has_option_source(self, kind_id: str) -> bool:
        """Return whether an option source is registered under ``kind_id``."""
        return kind_id in self._option_sources

    # ── Manifest listing (for API) ────────────────────────────────────────────

    def list_field_types(self) -> list[FieldTypeManifest]:
        """Return the manifest of every registered field type, in registration order."""
        return [ft.manifest() for ft in self._field_types.values()]

    def list_option_sources(self) -> list[OptionSourceManifest]:
        """Return the manifest of every registered option source, in registration order."""
        return [os.manifest() for os in self._option_sources.values()]


# ── Singleton + bootstrap ─────────────────────────────────────────────────────

_registry: FlowInterfaceRegistry | None = None


def get_registry() -> FlowInterfaceRegistry:
    """Return the singleton registry, bootstrapping it on first call."""
    global _registry
    if _registry is None:
        _registry = _bootstrap_registry()
    return _registry


def _bootstrap_registry() -> FlowInterfaceRegistry:
    """Build and return a registry pre-populated with all built-in implementations."""
    from .field_types.core import (
        BoolField,
        EnumField,
        InventoryDeviceField,
        MultiEnumField,
        NumberField,
        TextField,
        TimeWindowField,
    )
    from .field_types.files import RepositoryFileField
    from .option_sources.attachment import AttachmentCsvOptionSource
    from .option_sources.core import StaticOptionSource
    from .option_sources.inventory import (
        InventoryDevicesOptionSource,
        InventoryObjectsOptionSource,
        InventoryProvidersOptionSource,
        InventorySitesOptionSource,
    )

    reg = FlowInterfaceRegistry()

    # Built-in field types
    for ft in [
        TextField(),
        NumberField(),
        BoolField(),
        EnumField(),
        MultiEnumField(),
        InventoryDeviceField(),
        TimeWindowField(),
        RepositoryFileField(),
    ]:
        reg.register_field_type(ft)

    # Built-in option sources
    for os in [
        StaticOptionSource(),
        InventoryDevicesOptionSource(),
        InventorySitesOptionSource(),
        InventoryObjectsOptionSource(),
        InventoryProvidersOptionSource(),
        AttachmentCsvOptionSource(),
    ]:
        reg.register_option_source(os)

    # Load external plugins via entry points
    _load_entry_point_plugins(reg)

    return reg


def _load_entry_point_plugins(reg: FlowInterfaceRegistry) -> None:
    """Load plugins registered under the ``hegemony.flow_interface`` entry-point group.

    Plugin packages must expose a ``register(registry)`` callable:

    .. code-block:: python

        # In your plugin's setup.cfg / pyproject.toml:
        # [options.entry_points]
        # hegemony.flow_interface =
        #     my_plugin = my_plugin.flow_interface:register

        def register(registry: FlowInterfaceRegistry) -> None:
            registry.register_field_type(MyCustomField())
            registry.register_option_source(MyCustomSource())
    """
    try:
        from importlib.metadata import entry_points

        eps = entry_points(group="hegemony.flow_interface")
        for ep in eps:
            try:
                register_fn = ep.load()
                register_fn(reg)
                logger.info("Loaded flow interface plugin: %s", ep.name)
            except Exception:
                logger.exception("Failed to load flow interface plugin: %s", ep.name)
    except Exception:
        logger.debug("Entry-point plugin loading skipped (importlib.metadata unavailable)")
