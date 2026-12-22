# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Save-time checks of an audit sink's type, event format and config.

The checks a plugin's ``config_schema`` makes possible without running the
plugin: the type is installed, the format is one it carries and this platform
writes, every ``required`` property is set, and every property marked
``x_secret_ref`` holds a reference rather than a value. A preset's
``build_config`` also runs, so a config it would refuse is refused on save,
and the config it builds passes the transport's ``x_secret_ref`` rule too: a
preset that leaves a credential field unmarked cannot slip a value through.
Whether the receiver accepts the config is what the connection test is for.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import registry
from .events import SUPPORTED_FORMATS
from .services import REFERENCE_HINT, is_sink_secret_ref


def secret_fields(info: registry.SinkTypeInfo) -> list[str]:
    """The top-level config properties the type marks ``x_secret_ref``."""
    properties = info.config_schema.get("properties")
    if not isinstance(properties, Mapping):
        return []
    return [
        str(name)
        for name, schema in properties.items()
        if isinstance(schema, Mapping) and schema.get("x_secret_ref")
    ]


def writable_formats(info: registry.SinkTypeInfo) -> list[str]:
    """Formats the type carries that this platform writes, in the type's order."""
    return [name for name in registry.formats_of(info) if name in SUPPORTED_FORMATS]


def sink_config_errors(sink_type: str, event_format: str, config: Mapping[str, Any]) -> list[str]:
    """Everything wrong with a sink's type, format and config; empty when it may be saved."""
    info = registry.get_sink_type(sink_type)
    if info is None:
        return [f"Unknown audit sink type '{sink_type}'. Install the plugin that provides it."]
    if registry.transport_of(info) is None:
        return [
            f"Audit sink type '{sink_type}' needs '{info.base_sink_type}', which is not installed"
        ]
    errors: list[str] = []
    formats = writable_formats(info)
    if event_format not in formats:
        errors.append(
            f"Format '{event_format}' is not available for '{sink_type}'; choose one of: "
            + ", ".join(formats)
        )
    required = info.config_schema.get("required", [])
    if isinstance(required, list):
        missing = [
            name for name in required if isinstance(name, str) and config.get(name) in (None, "")
        ]
        if missing:
            errors.append("Missing required config fields: " + ", ".join(missing))
    plain = _plain_values(info, config)
    if plain:
        errors.append(
            "Credential fields "
            + ", ".join(f"'{name}'" for name in plain)
            + f" must be secret references ({REFERENCE_HINT}), not values"
        )
    if not errors and info.build_config is not None:
        try:
            built = info.build_config(dict(config))
        except ValueError as exc:
            errors.append(f"The '{sink_type}' preset refused the config: {exc}")
        except Exception as exc:
            errors.append(f"The '{sink_type}' preset failed: {type(exc).__name__}")
        else:
            transport = registry.transport_of(info)
            leaked = _plain_values(transport, built) if transport is not None else []
            if leaked:
                errors.append(
                    f"The '{sink_type}' preset puts a value into "
                    + ", ".join(f"'{name}'" for name in leaked)
                    + f"; give its credentials as secret references ({REFERENCE_HINT})"
                )
    return errors


def _plain_values(info: registry.SinkTypeInfo, config: Mapping[str, Any]) -> list[str]:
    """The ``x_secret_ref`` fields of ``info`` that hold a value instead of a reference."""
    return [
        name
        for name in secret_fields(info)
        if config.get(name) not in (None, "") and not is_sink_secret_ref(config.get(name))
    ]
