# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Recursive freeze/thaw helpers for shared plugin-registry state.

Plugin registries (secret backends, step handlers) hold metadata — config schemas,
default configs — in module-global dicts shared across the whole process. Freezing
nested dicts/lists on registration guarantees no caller can mutate another caller's
view; thawing converts back to plain JSON-serializable types for Pydantic responses.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any


def deep_freeze(value: Any) -> Any:
    """Recursively freeze ``value`` so nested dicts/lists can't mutate shared state.

    Dicts become read-only ``MappingProxyType`` mappings and lists become tuples, both
    applied recursively; other value types (str, int, bool, None, ...) are returned as-is.
    """
    if isinstance(value, dict):
        return MappingProxyType({key: deep_freeze(val) for key, val in value.items()})
    if isinstance(value, list):
        return tuple(deep_freeze(item) for item in value)
    return value


def deep_thaw(value: Any) -> Any:
    """Recursively invert :func:`deep_freeze` back into plain JSON-serializable types.

    ``MappingProxyType`` mappings become dicts and tuples become lists, both applied
    recursively; other value types are returned as-is. Callers that hand a frozen
    ``config_schema``/``default_config`` to Pydantic (or ``json.dumps``) must thaw it
    first — a shallow ``dict(...)`` only converts the top level and leaves nested
    ``MappingProxyType``/``tuple`` values in place, which Pydantic cannot serialize.
    """
    if isinstance(value, Mapping):
        return {key: deep_thaw(val) for key, val in value.items()}
    if isinstance(value, tuple | list):
        return [deep_thaw(item) for item in value]
    return value
