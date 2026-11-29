# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Portable, bounded JSON attributes for locally managed inventory and stored files."""

import json
from typing import Annotated, Any

from pydantic import AfterValidator, JsonValue


def validate_attributes(value: dict[str, Any]) -> dict[str, Any]:
    """Validate JSON size, nesting and field names before persisting local data."""
    if len(json.dumps(value, allow_nan=False).encode()) > 262144:
        raise ValueError("Attributes must fit within 256 KiB")
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 12:
            raise ValueError("Attributes must not exceed 12 nested levels")
        if isinstance(item, dict):
            if any(not key.strip() for key in item):
                raise ValueError("Attribute names must not be empty")
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return value


Attributes = Annotated[dict[str, JsonValue], AfterValidator(validate_attributes)]

DeviceAttributes = Attributes
