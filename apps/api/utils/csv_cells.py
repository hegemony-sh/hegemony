# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cells for CSV exports that people open in a spreadsheet."""

from __future__ import annotations

from datetime import UTC, datetime

# A spreadsheet runs a cell that starts with one of these as a formula. Names,
# paths and other values users choose can start with one, so such a cell is
# written as text.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: object) -> str:
    """``value`` as a CSV cell: empty for None, ISO 8601 in UTC for a datetime.

    A text cell that a spreadsheet would run as a formula gets a leading ``'``.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        # SQLite hands back naive datetimes; they are UTC.
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    text = str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text
