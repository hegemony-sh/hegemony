# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tag keys already in use, offered to the flow editor as suggestions.

Step tags are free-typed: nobody registers a vocabulary, and no key is
special. That makes discovery the whole problem — an author cannot reuse
``env=prod`` if they never learn the org already writes it. This endpoint
reads the keys and values the org's own flows carry and hands them back, so
the editor can show them without constraining what may be typed. The two
conventional keys (``phase``, ``kind``) are always in the list with their
usual values, so the editor can offer them before any flow has used them.
"""

from collections import Counter, defaultdict
from typing import Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.step_tags import DEFAULT_TAG_KEYS, node_tags

from ...db import get_db
from ...models import FlowDefinition as FlowDefinitionModel
from ...schemas import (
    AUTH_ERROR_RESPONSES,
    StepTagKeySuggestion,
    StepTagSuggestionsResponse,
)

router = APIRouter(prefix="/flows", tags=["flows"])

# A suggestion list is a hint, not an index: past these sizes it stops helping
# anyone read the editor, and the scan stops paying for itself.
MAX_SUGGESTED_KEYS = 50
MAX_SUGGESTED_VALUES_PER_KEY = 20

_BUILTIN_ORDER: dict[str, int] = {key: rank for rank, key in enumerate(DEFAULT_TAG_KEYS)}


def _builtin_rank(key: str) -> int:
    """Sort the conventional keys first, in declaration order; everything else after."""
    return _BUILTIN_ORDER.get(key, len(_BUILTIN_ORDER))


def _iter_node_tags(definition: Any) -> list[dict[str, str]]:
    """Yield every node's tag map from one flow definition.

    Read through :func:`node_tags`: ``tags`` is the only place a node keeps
    them (migration 053 folded the former ``phase``/``kind`` fields in), and
    a node without a map contributes nothing.
    """
    if not isinstance(definition, dict):
        return []
    graph = definition.get("graph")
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    if not isinstance(nodes, list):
        return []
    maps: list[dict[str, str]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        tags = node_tags(node)
        if tags:
            maps.append(tags)
    return maps


def _suggested_values(key: str, observed: Counter[str]) -> list[str]:
    """The conventional values first (in their usual order), then the org's own by use."""
    values = list(DEFAULT_TAG_KEYS.get(key, ()))
    for value, _ in observed.most_common():
        if value not in values:
            values.append(value)
    return values[:MAX_SUGGESTED_VALUES_PER_KEY]


@router.get(
    "/step-tag-keys",
    response_model=StepTagSuggestionsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_step_tag_keys(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> StepTagSuggestionsResponse:
    """Return the step-tag keys this organization's flows already use.

    The conventional keys are always present, with their usual values ahead
    of whatever the org has written under them, so the editor can offer
    ``phase``/``kind`` before any flow has used them.
    """
    response.headers["Cache-Control"] = "no-store"
    result = await db.execute(
        select(FlowDefinitionModel.definition_json).where(FlowDefinitionModel.deleted_at.is_(None))
    )

    value_counts: defaultdict[str, Counter[str]] = defaultdict(Counter)
    key_counts: Counter[str] = Counter()
    for (definition,) in result.all():
        for tags in _iter_node_tags(definition):
            for key, value in tags.items():
                key_counts[key] += 1
                if value:
                    value_counts[key][value] += 1

    for key in DEFAULT_TAG_KEYS:
        key_counts.setdefault(key, 0)

    keys = [
        StepTagKeySuggestion(
            key=key,
            builtin=key in DEFAULT_TAG_KEYS,
            values=_suggested_values(key, value_counts[key]),
        )
        # Conventional keys first, in the order the editor shows them, then
        # the org's own by how widely they are used.
        for key, _ in sorted(
            key_counts.items(),
            key=lambda item: (_builtin_rank(item[0]), -item[1], item[0]),
        )[:MAX_SUGGESTED_KEYS]
    ]
    return StepTagSuggestionsResponse(keys=keys)
