# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The draft revision: a fingerprint of everything a draft save overwrites.

Every flow response carries it, computed from the same row as the definition
it returns, so an editor always holds the revision of the draft it shows. A
save sends it back; when the stored draft no longer has it (saved meanwhile
from the YAML tab, another session, a Git pull), the save is refused instead
of silently replacing that newer draft. Attachments are left out: a draft save
does not write them.

Kept free of other API imports so the schemas and the routers can share it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def compute_draft_revision(
    *,
    name: str,
    description: str | None,
    tags: dict[str, Any] | None,
    definition_json: dict[str, Any],
) -> str:
    """The revision of a draft with these stored fields."""
    serialized = json.dumps(
        {
            "name": name,
            "description": description or None,
            "tags": tags or {},
            "definition": definition_json,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode()).hexdigest()[:32]
