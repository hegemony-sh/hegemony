# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One meaning for the soft-delete parameters of list endpoints.

Every list that hides soft-deleted rows by default takes the same two flags:

- ``include_deleted=true`` returns active **and** deleted rows, as the name says.
- ``deleted_only=true`` returns deleted rows only (the UI's "Deleted" tabs). It
  wins when both are set.
"""

from fastapi import Query
from sqlalchemy import ColumnElement
from sqlalchemy.orm import InstrumentedAttribute

INCLUDE_DELETED = Query(False, description="Return soft-deleted rows as well as active ones.")
DELETED_ONLY = Query(
    False,
    description="Return soft-deleted rows only. Takes precedence over include_deleted.",
)


def deleted_filter(
    deleted_at: InstrumentedAttribute, *, include_deleted: bool, deleted_only: bool
) -> list[ColumnElement[bool]]:
    """The ``where`` clauses for a list's soft-delete flags (none for "all rows").

    ``is True`` rather than truthiness: a handler called directly, as tests and
    some internal callers do, receives the unresolved ``Query`` default for a
    flag it does not pass, and that object is truthy.
    """
    if deleted_only is True:
        return [deleted_at.isnot(None)]
    if include_deleted is True:
        return []
    return [deleted_at.is_(None)]
