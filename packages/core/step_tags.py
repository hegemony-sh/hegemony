# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step-tag contract, shared by the API and the worker.

A step carries a small ``key=value`` map called *tags*, in the same shape as
device, site and flow tags. Nothing here is a vocabulary: every key is the
author's, and every value is free text within the size and character rules
below. Two keys are *conventional* — ``phase`` and ``kind`` — and the editor
suggests them with their usual values, but nothing enforces those values.
They are keys of the map and nothing else: a node has no ``phase`` or
``kind`` field of its own, and ``tags`` is the only place a reader looks.

This module MUST NOT import FastAPI, Pydantic, SQLAlchemy or Temporal. The
API wraps :func:`coerce_tag_map` and :func:`validate_step_tags` in a Pydantic
type; the worker calls :func:`node_tags` on raw definition nodes.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

MAX_STEP_TAGS = 12
MAX_TAG_KEY_LENGTH = 40
MAX_TAG_VALUE_LENGTH = 80

# Keys are identifiers, not prose: they group and are typed into a chip editor
# that splits on the first '='. Values are free text minus the characters that
# break a chip, a YAML line or a log record.
TAG_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

# Keys every step is invited to carry, with the values they conventionally
# take. Suggestions only — the editor offers them first, and any other value
# passes the contract just the same.
DEFAULT_TAG_KEYS: dict[str, tuple[str, ...]] = {
    "phase": ("PREPARE", "IMPLEMENTATION", "VERIFY", "CLEANUP"),
    "kind": ("CHECK", "ACTION", "WAIT", "TRANSFER", "EXECUTE"),
}

# The limits bind the author and are enforced where a definition is saved
# through the API. Reading is lenient: :func:`node_tags` never fails, and a
# run records what its definition carried.


class StepTagError(ValueError):
    """A tag map that breaks the contract. A ``ValueError`` so Pydantic reports it."""


def coerce_tag_value(key: str, value: Any) -> str:
    """Render a scalar tag value as the string the rest of the stack stores."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    raise StepTagError(
        f"Tag '{key}' must be a scalar value, not {type(value).__name__} — "
        "tags are a flat key=value map"
    )


def coerce_tag_map(value: Any) -> Any:
    """Render scalar values as strings before ``dict[str, str]`` validation sees them.

    YAML authors write ``tags: {retries: 3}``; JSON clients send strings. Both
    must mean the same thing. Keys get the same courtesy, minus the silence:
    two keys that stringify alike (``1`` and ``"1"``) are rejected rather than
    collapsed onto one another. Anything that is not a mapping passes through
    untouched so the caller's own type check reports it.
    """
    if not isinstance(value, Mapping):
        return value
    normalized: dict[str, str] = {}
    for key, item in value.items():
        name = str(key)
        if name in normalized:
            raise StepTagError(
                f"Tag key '{name}' is given twice — keys are compared as text, "
                'so 1 and "1" are the same tag'
            )
        normalized[name] = coerce_tag_value(name, item)
    return normalized


def validate_step_tags(value: Mapping[str, str]) -> dict[str, str]:
    """Enforce the map's size, key shape and value hygiene. Returns a plain dict."""
    if len(value) > MAX_STEP_TAGS:
        raise StepTagError(f"A step may carry at most {MAX_STEP_TAGS} tags (got {len(value)})")
    for key, item in value.items():
        if len(key) > MAX_TAG_KEY_LENGTH:
            raise StepTagError(
                f"Tag key '{key[:MAX_TAG_KEY_LENGTH]}…' is longer than "
                f"{MAX_TAG_KEY_LENGTH} characters"
            )
        if not TAG_KEY_PATTERN.match(key):
            raise StepTagError(
                f"Tag key '{key}' must start with a letter or digit and contain "
                "only letters, digits, '_', '.' or '-'"
            )
        if len(item) > MAX_TAG_VALUE_LENGTH:
            raise StepTagError(
                f"Tag '{key}' has a value longer than {MAX_TAG_VALUE_LENGTH} characters"
            )
        control = next((ch for ch in item if unicodedata.category(ch) == "Cc"), None)
        if control is not None:
            raise StepTagError(
                f"Tag '{key}' must not contain control characters (found {control!r})"
            )
    return dict(value)


def parse_step_tags(value: Any) -> dict[str, str]:
    """Validate a tag map arriving outside Pydantic (the worker's internal calls).

    ``None`` means no tags. Anything that is not a mapping is an error, and a
    mapping goes through the same coercion and rules as the API models.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise StepTagError(f"Tags must be a key=value map, not {type(value).__name__}")
    return validate_step_tags(coerce_tag_map(value))


def node_tags(node: Mapping[str, Any]) -> dict[str, str]:
    """Read a definition node's tags: its ``tags`` map when it has one, else nothing.

    ``phase`` and ``kind`` are ordinary keys of that map — nothing else on the
    node is consulted. Values are rendered as text but NOT validated: this is
    the read path, and a stored definition must never fail to load because a
    rule tightened after it was written. ``None`` values are absent, not tags,
    and two keys that stringify alike keep the first.
    """
    source = node.get("tags")
    if not isinstance(source, Mapping):
        return {}
    tags: dict[str, str] = {}
    for key, item in source.items():
        name = str(key)
        if name in tags or item is None:
            continue
        tags[name] = _render_read_value(item)
    return tags


def _render_read_value(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, bool):
        return "true" if item else "false"
    # An enum member carries ``.value``; str() of one would read
    # "StepKind.CHECK", not "CHECK".
    value = getattr(item, "value", item)
    return str(value)
