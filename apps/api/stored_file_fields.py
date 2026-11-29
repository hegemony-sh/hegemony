# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tags and attributes of a stored file: their rules and how edits apply.

A stored file carries the same two kinds of operator data as a device:

- ``tags``, a flat ``key=value`` map of text for grouping and filtering
  (``GET /files?tags[role]=firmware``);
- ``attributes``, a JSON object for any other fact about the file, with the
  bounds of device attributes (:mod:`apps.api.device_attributes`).

Both live only in the database, so editing them never touches the stored
object.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, TypeAdapter, ValidationError

from packages.core.step_tags import TAG_KEY_PATTERN, coerce_tag_map

from .device_attributes import Attributes, validate_attributes

MAX_FILE_TAGS = 64
MAX_FILE_TAG_KEY_LENGTH = 64
MAX_FILE_TAG_VALUE_LENGTH = 255


def validate_file_tags(value: Mapping[str, str]) -> dict[str, str]:
    """Enforce the tag map's size, key shape and value hygiene."""
    if len(value) > MAX_FILE_TAGS:
        raise ValueError(f"A file may carry at most {MAX_FILE_TAGS} tags (got {len(value)})")
    for key, item in value.items():
        if len(key) > MAX_FILE_TAG_KEY_LENGTH:
            raise ValueError(
                f"Tag key '{key[:MAX_FILE_TAG_KEY_LENGTH]}…' is longer than "
                f"{MAX_FILE_TAG_KEY_LENGTH} characters"
            )
        if not TAG_KEY_PATTERN.match(key):
            raise ValueError(
                f"Tag key '{key}' must start with a letter or digit and contain "
                "only letters, digits, '_', '.' or '-'"
            )
        if len(item) > MAX_FILE_TAG_VALUE_LENGTH:
            raise ValueError(
                f"Tag '{key}' has a value longer than {MAX_FILE_TAG_VALUE_LENGTH} characters"
            )
        if any(unicodedata.category(ch) == "Cc" for ch in item):
            raise ValueError(f"Tag '{key}' must not contain control characters")
    return dict(value)


FileTags = Annotated[
    dict[str, str],
    BeforeValidator(lambda value: {} if value is None else value),
    BeforeValidator(coerce_tag_map),
    AfterValidator(validate_file_tags),
]

FileAttributes = Attributes

_TAGS_ADAPTER: TypeAdapter[dict[str, str]] = TypeAdapter(FileTags)
_ATTRIBUTES_ADAPTER: TypeAdapter[dict[str, Any]] = TypeAdapter(FileAttributes)


class FileFieldError(ValueError):
    """A tags or attributes value that breaks the rules; the text says why."""


def _first_error(exc: ValidationError) -> str:
    error = exc.errors()[0]
    message = str(error.get("msg", "invalid value"))
    return message.removeprefix("Value error, ")


def parse_tags(value: Any) -> dict[str, str]:
    """Validate a tag map from outside a Pydantic model (a form field, a bundle)."""
    try:
        return _TAGS_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise FileFieldError(f"tags: {_first_error(exc)}") from None


def parse_attributes(value: Any) -> dict[str, Any]:
    """Validate an attribute object from outside a Pydantic model."""
    if value is None:
        return {}
    try:
        return _ATTRIBUTES_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise FileFieldError(f"attributes: {_first_error(exc)}") from None


def parse_json_object_field(name: str, raw: str | None) -> dict[str, Any] | None:
    """Decode a multipart form field that carries a JSON object; None when absent."""
    if raw is None or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise FileFieldError(f"{name} must be a JSON object") from None
    if not isinstance(value, dict):
        raise FileFieldError(f"{name} must be a JSON object")
    return value


def merge_map(
    current: Mapping[str, Any],
    set_values: Mapping[str, Any] | None,
    remove_keys: Iterable[str],
) -> dict[str, Any]:
    """Apply one field-by-field edit: drop ``remove_keys``, then set ``set_values``.

    Removing a key the map does not have is not an error, so a retried edit
    lands the same way.
    """
    removed = set(remove_keys)
    merged = {key: value for key, value in current.items() if key not in removed}
    merged.update(set_values or {})
    return merged


__all__ = [
    "MAX_FILE_TAGS",
    "MAX_FILE_TAG_KEY_LENGTH",
    "MAX_FILE_TAG_VALUE_LENGTH",
    "FileAttributes",
    "FileFieldError",
    "FileTags",
    "merge_map",
    "parse_attributes",
    "parse_json_object_field",
    "parse_tags",
    "validate_attributes",
    "validate_file_tags",
]
