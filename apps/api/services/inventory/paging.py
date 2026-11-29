# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Page sizes and the slicing helper behind every bulk inventory statement.

asyncpg refuses a statement carrying more than 32,767 bind parameters, and a
multi-row ``INSERT ... VALUES`` spends one bind per column per row: at 24 binds
a device row, one unpaged upsert topped out around 1,365 devices, and a provider
reporting more failed every interval. The lookups that follow an upsert
(``tuple_(...).in_(keys)``, ``id.in_(ids)``) spend a bind per element too.

Every bulk statement therefore runs in fixed-size pages inside the same
transaction, so atomicity and rollback-on-error are unchanged; only the
statement count grows. The sizes are module attributes read at call time rather
than constants baked into each loop, so a test can shrink them and drive the
page loops on SQLite, where a single row fits any statement.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TypeVar

T = TypeVar("T")

#: Rows per multi-row upsert. Sized against the widest row (a device, 24 binds)
#: with room to grow: 500 rows spend 12,000 of the 32,767 binds allowed.
UPSERT_PAGE_ROWS = 500

#: Elements per ``IN (...)`` lookup. A composite key spends up to three binds,
#: so 5,000 keys is at most 15,000 binds.
KEY_PAGE_ROWS = 5000


def pages(items: Iterable[T], size: int) -> Iterator[list[T]]:
    """Yield ``items`` as consecutive lists of at most ``size`` elements."""
    if size < 1:
        raise ValueError("page size must be positive")
    page: list[T] = []
    for item in items:
        page.append(item)
        if len(page) >= size:
            yield page
            page = []
    if page:
        yield page


def upsert_pages(rows: Iterable[T]) -> Iterator[list[T]]:
    """Pages sized for a multi-row upsert; the size is read when called."""
    return pages(rows, UPSERT_PAGE_ROWS)


def key_pages(keys: Iterable[T]) -> Iterator[list[T]]:
    """Pages sized for an ``IN (...)`` lookup; the size is read when called."""
    return pages(keys, KEY_PAGE_ROWS)
