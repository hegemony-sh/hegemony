# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Core option source: static list."""

from __future__ import annotations

from typing import Any

from ....schemas import InterfaceOptionItem, OptionSourceManifest
from ..base import OptionSource, OptionSourceFetchResult, RequestContext


class StaticOptionSource(OptionSource):
    """Serves options from a hard-coded list in the field definition."""

    kind_id = "core.static"

    def manifest(self) -> OptionSourceManifest:
        """Return the ``core.static`` manifest, advertising search but not cascading."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="Static list",
            category="Core",
            supports_cascading=False,
            supports_search=True,
        )

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Serve the options authored in the field definition.

        The filter resolver injects the authored list via the reserved
        ``__static_options`` key. Non-dict entries are skipped, ``value`` and
        ``label`` each fall back to the other, and ``search`` matches label or
        value case-insensitively before the list is truncated to ``limit``.
        """
        static: list[dict[str, Any]] = filters.get("__static_options", [])
        items = [
            InterfaceOptionItem(
                value=str(opt.get("value", opt.get("label", ""))),
                label=str(opt.get("label", opt.get("value", ""))),
                description=opt.get("description"),
            )
            for opt in static
            if isinstance(opt, dict)
        ]
        if search:
            q = search.lower()
            items = [i for i in items if q in i.label.lower() or q in i.value.lower()]
        total = len(items)
        return OptionSourceFetchResult(
            options=items[:limit],
            total=total,
            truncated=total > limit,
        )
