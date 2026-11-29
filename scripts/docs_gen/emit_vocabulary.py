# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the platform vocabulary reference from :mod:`packages.core.enums`."""

from __future__ import annotations

import inspect
from enum import Enum

from scripts.docs_gen.common import code_span, finalize, page_header, table

OUTPUT = "docs/reference/vocabulary.md"
SOURCES = ["packages/core/enums.py"]


def render() -> str:
    """Render one section per enum, in source definition order."""
    from packages.core import enums as enums_module

    sections: list[str] = []
    for _, obj in vars(enums_module).items():
        if not (inspect.isclass(obj) and issubclass(obj, Enum)):
            continue
        if obj.__module__ != enums_module.__name__ or obj is Enum:
            continue
        doc = inspect.getdoc(obj) or ""
        rows = [(code_span(member.name), code_span(str(member.value))) for member in obj]
        section = f"## {obj.__name__}\n\n"
        if doc:
            section += doc.strip() + "\n\n"
        section += table(("Name", "Value"), rows)
        sections.append(section)

    body = (
        "# Vocabulary\n"
        "\n"
        "The canonical enumerations shared across the API, worker, scheduler, "
        f"and UI, defined in {code_span('packages/core/enums.py')}. Statuses, "
        "phases, node types, outcomes, and event kinds used anywhere in the "
        "platform come from this vocabulary.\n"
        "\n" + "\n".join(sections)
    )
    return finalize(page_header(SOURCES) + "\n" + body)
