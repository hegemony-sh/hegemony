# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Small process-local LRU+TTL preview cache for safe inventory payloads."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

from packages.core.settings import get_settings


@dataclass(slots=True)
class CacheEntry:
    """One cached value and the monotonic time it expires at."""

    value: Any
    expires_at: float


class InventoryPreviewCache:
    """A small TTL cache for inventory previews.

    Preview queries hit a remote provider, so repeating one while an operator
    adjusts a filter should not repeat the round trip. Entries are evicted on read
    once expired and bounded in number, so a stale preview is never served and the
    cache cannot grow without limit.
    """

    def __init__(self) -> None:
        self._entries: OrderedDict[Hashable, CacheEntry] = OrderedDict()

    def get(self, key: Hashable) -> Any | None:
        """Return the cached value for ``key``, or ``None`` on a miss or expiry.

        An expired entry is evicted by this read; a hit refreshes the key's
        LRU recency.
        """
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at < time.monotonic():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return entry.value

    def set(self, key: Hashable, value: Any, ttl_seconds: int | None = None) -> None:
        """Store ``value`` under ``key`` as the most recently used entry.

        ``ttl_seconds`` defaults to the ``inventory_cache_default_ttl_seconds``
        setting (negative values clamp to zero); the least recently used
        entries are evicted while the cache exceeds
        ``inventory_cache_max_entries``.
        """
        settings = get_settings()
        ttl = (
            ttl_seconds if ttl_seconds is not None else settings.inventory_cache_default_ttl_seconds
        )
        self._entries[key] = CacheEntry(value=value, expires_at=time.monotonic() + max(ttl, 0))
        self._entries.move_to_end(key)
        while len(self._entries) > settings.inventory_cache_max_entries:
            self._entries.popitem(last=False)

    def invalidate_provider(self, provider_id: str) -> None:
        """Drop every entry whose tuple key has ``provider_id`` as its first element."""
        for key in list(self._entries):
            if isinstance(key, tuple) and key and key[0] == provider_id:
                self._entries.pop(key, None)

    def clear(self) -> None:
        """Drop all cached entries."""
        self._entries.clear()


_PREVIEW_CACHE = InventoryPreviewCache()


def get_preview_cache() -> InventoryPreviewCache:
    """Return the process-wide :class:`InventoryPreviewCache` singleton."""
    return _PREVIEW_CACHE
