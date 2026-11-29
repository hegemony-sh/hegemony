# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Storage-kind registry and per-repository connections for file repositories."""

from .registry import (
    STORAGE_KIND_ENTRY_POINT_GROUP,
    StorageConnectionTestOutcome,
    StorageKindInfo,
    StorageKindValidationError,
    get_storage_kind,
    is_known_storage_kind,
    known_storage_kind_names,
    list_storage_kinds,
    normalize_storage_config,
    register_storage_kind,
    validate_storage_config,
)

__all__ = [
    "STORAGE_KIND_ENTRY_POINT_GROUP",
    "StorageConnectionTestOutcome",
    "StorageKindInfo",
    "StorageKindValidationError",
    "get_storage_kind",
    "is_known_storage_kind",
    "known_storage_kind_names",
    "list_storage_kinds",
    "normalize_storage_config",
    "register_storage_kind",
    "validate_storage_config",
]
