# SPDX-FileCopyrightText: 2026 Mohd Hamed
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One cap for the repeatable list filters of list endpoints.

A repeatable query parameter (``?actions=a&actions=b&...``) lands in a SQL
``IN (...)`` clause, so how many values one parameter may carry is capped:
without a cap, a caller could grow the ``IN`` list without bound just by
repeating the parameter. Over the cap, FastAPI validation answers 422
rather than silently truncating the filter.
"""

#: Most values one repeatable list filter parameter accepts.
MAX_LIST_FILTER_VALUES = 100
