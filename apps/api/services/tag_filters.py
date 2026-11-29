# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tag filters of search routes: ``tags[role]=core`` in the query string.

Device search and the file list read the same shape: the OpenAPI deepObject
form ``tags[<key>]=<value>``, a JSON object in ``tags``, or the legacy
``tag.<key>=<value>``. Each filter names one key and the exact value it
must have; several filters must all match.
"""

import json
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import func


def coerce_tag_filter_object(value: object | None, *, exact: bool = False) -> dict[str, str]:
    """Validate a JSON/object tag filter payload into string filters.

    By default a value is trimmed and an empty one is no filter (device
    search). With ``exact`` the value is kept as sent, an empty one
    included, for tags whose values may be empty or padded (stored files).
    """
    if value is None:
        return {}
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return {}
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=422,
                detail="tags must be an object of string tag filters",
            ) from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="tags must be an object of string tag filters")

    tag_filters: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise HTTPException(status_code=422, detail="tag filter keys must be non-empty strings")
        if raw_value is None:
            continue
        if not isinstance(raw_value, str):
            raise HTTPException(status_code=422, detail="tag filter values must be strings")
        tag_key = raw_key.strip()
        tag_value = raw_value if exact else raw_value.strip()
        if exact or tag_value:
            tag_filters[tag_key] = tag_value
    return tag_filters


def extract_tag_filters(
    request: Request, tags: object | None = None, *, exact: bool = False
) -> dict[str, str]:
    """Return typed and legacy tag filters from a search route's query params.

    ``exact`` keeps each value as sent, as :func:`coerce_tag_filter_object` does.
    """
    tag_filters = coerce_tag_filter_object(tags, exact=exact)

    # Accept the canonical OpenAPI deepObject shape: tags[role]=core.
    # Preserve legacy dynamic query params: tag.role=core.
    # If a key appears multiple times, later query parameters win.
    def _add_filter(key: str, value: str) -> None:
        tag_key = key.strip()
        tag_value = value if exact else value.strip()
        if tag_key and (exact or tag_value):
            tag_filters[tag_key] = tag_value

    for key, value in request.query_params.multi_items():
        if key.startswith("tags[") and key.endswith("]"):
            _add_filter(key[5:-1], value)
        elif key.startswith("tag."):
            _add_filter(key[4:], value)
    return tag_filters


def json_text_value(column: Any, key: str, dialect_name: str) -> Any:
    """Return a JSON object key as text for the active SQL dialect."""
    if dialect_name == "sqlite":
        return func.json_extract(column, f"$.{json.dumps(key)}")
    return column[key].astext
