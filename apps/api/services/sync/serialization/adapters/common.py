# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Coercion helpers shared by the adapters.

Bundle payloads are hand-written YAML, so incoming values arrive in whatever shape
the author used. These normalize them to the types the ORM expects, and build the
filesystem-safe slugs that give each record its path in a bundle.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from packages.core.enums import PlatformSyncResourceFamily
from packages.core.templates import env_file_refs_error, find_env_file_refs

from ...platform.errors import PlatformSyncError

_SLUG_RE = re.compile(r"[^a-z0-9._-]+")

# Families whose payloads may keep env()/file(): platform configuration that only
# platform admins manage, literal secret values that are never rendered, and
# families that carry no templates at all. Every other family is org content.
_ENV_FILE_ALLOWED_FAMILIES = frozenset(
    {
        PlatformSyncResourceFamily.SECRET_BACKEND,
        PlatformSyncResourceFamily.INVENTORY_PROVIDER_CONFIG,
        PlatformSyncResourceFamily.SECRET,
        PlatformSyncResourceFamily.PERMISSION_OVERRIDE,
        PlatformSyncResourceFamily.PERMISSION_ACTION_OVERRIDE,
        PlatformSyncResourceFamily.PERMISSION_STEP_UP_OVERRIDE,
        PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE,
    }
)


def reject_env_file_refs(family: PlatformSyncResourceFamily, payload: Mapping[str, Any]) -> None:
    """Refuse an imported org-content item that calls ``env()``/``file()``.

    The REST routes refuse the same content with a 422; imports bypass those
    schemas, so every import path runs this before validating an item. Flow
    attachments are file content that is never rendered, so they pass.

    Raises:
        PlatformSyncError: ``BUNDLE_INVALID`` naming the offending fields.
    """
    if family in _ENV_FILE_ALLOWED_FAMILIES:
        return
    if family == PlatformSyncResourceFamily.FLOW and payload.get("kind") == "attachment":
        return
    found = find_env_file_refs(dict(payload), family.value)
    if found:
        raise PlatformSyncError("BUNDLE_INVALID", detail=env_file_refs_error(found))


def _slug(value: str) -> str:
    normalized = value.lower().strip().replace(" ", "-")
    normalized = _SLUG_RE.sub("-", normalized)
    normalized = normalized.strip("-")
    return normalized or "item"


def _coerce_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        candidate = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            return None
    return None


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(cast(Any, value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _coerce_string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _coerce_sorted_unique_string_list(value: object) -> list[str]:
    return sorted(dict.fromkeys(_coerce_string_list(value)))


def _coerce_string_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items()}


def _coerce_optional_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _coerce_tags(value: object) -> dict[str, Any]:
    """Read a bundle's key=value tag map, defaulting to empty.

    A missing or malformed ``tags`` entry imports as no tags rather than
    failing the bundle: tags are metadata, not structure, and an older bundle
    written before flows had them carries none at all.
    """
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _set_orm_attr(instance: object, name: str, value: object) -> None:
    setattr(instance, name, value)
