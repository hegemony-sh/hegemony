# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``include_deleted`` and ``deleted_only`` mean the same on every list that takes them."""

import pytest

from apps.api.models import Variable
from apps.api.soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter


def _sql(clauses) -> list[str]:
    return [str(clause) for clause in clauses]


@pytest.mark.parametrize(
    ("include_deleted", "deleted_only", "expected"),
    [
        (False, False, ["variables.deleted_at IS NULL"]),
        (True, False, []),
        (False, True, ["variables.deleted_at IS NOT NULL"]),
        (True, True, ["variables.deleted_at IS NOT NULL"]),
    ],
)
def test_the_flags_select_active_all_or_deleted(include_deleted, deleted_only, expected):
    clauses = deleted_filter(
        Variable.deleted_at, include_deleted=include_deleted, deleted_only=deleted_only
    )
    assert _sql(clauses) == expected


def test_an_unresolved_query_default_counts_as_false():
    """A handler called directly receives the ``Query`` object for a flag it omits."""
    clauses = deleted_filter(
        Variable.deleted_at, include_deleted=INCLUDE_DELETED, deleted_only=DELETED_ONLY
    )
    assert _sql(clauses) == ["variables.deleted_at IS NULL"]


LISTS = ["/sites", "/flows", "/variables", "/schedules", "/runs", "/runs/filter-options"]


def test_every_list_documents_both_flags():
    """The published schema carries both flags, with one description each."""
    from apps.api.main import app

    schema = app.openapi()
    descriptions: dict[str, set[str]] = {"include_deleted": set(), "deleted_only": set()}
    for path in LISTS:
        params = {p["name"]: p for p in schema["paths"][path]["get"]["parameters"]}
        for name in descriptions:
            assert name in params, f"{path} lacks {name}"
            descriptions[name].add(
                params[name]["schema"].get("description") or params[name].get("description", "")
            )
    assert all(len(found) == 1 for found in descriptions.values()), descriptions
