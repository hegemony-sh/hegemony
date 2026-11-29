# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The one rule for a device's tags: the provider's map, overlaid by the local one, per key.

``Device.tags`` is what the inventory provider reports (or what an operator set
on a local device); ``Device.tags_local`` is the operator-owned overlay beside
it, which a sync never writes. Every reader (device search, the run form's
device picker, the local provider, the UI) resolves a key the same way: the
overlay's value if it has one, the provider's otherwise. Matching either map
would let a device show ``role=edge`` on its page and still be picked by a run
form asking for ``role=core``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func


def json_text_value(column: Any, key: str, dialect_name: str) -> Any:
    """A JSON object key as text for the active SQL dialect; NULL when absent."""
    if dialect_name == "sqlite":
        return func.json_extract(column, f"$.{json.dumps(key)}")
    return column[key].astext


def effective_tag_value(tags_column: Any, overlay_column: Any, key: str, dialect_name: str) -> Any:
    """``COALESCE(tags_local->>key, tags->>key)``: the overlay wins for the keys it names."""
    return func.coalesce(
        json_text_value(overlay_column, key, dialect_name),
        json_text_value(tags_column, key, dialect_name),
    )


def effective_tags(
    tags: Mapping[str, Any] | None, overlay: Mapping[str, Any] | None
) -> dict[str, str]:
    """The merged map a device presents, with every value as text."""
    merged: dict[str, str] = {str(k): str(v) for k, v in (tags or {}).items() if v is not None}
    merged.update({str(k): str(v) for k, v in (overlay or {}).items() if v is not None})
    return merged
