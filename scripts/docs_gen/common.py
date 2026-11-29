# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers enforcing the generated-docs determinism contract.

Generated pages must be byte-stable: sorted iteration, no timestamps, no
version strings, LF endings, one trailing newline, and markdownlint-clean
output under the repo config. See ``docs/development/documentation-system.md``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# REUSE-IgnoreStart — this literal is the header *emitted into* generated
# pages; it is not this file's own licensing declaration (that is above).
SPDX_HEADER = (
    "<!--\n"
    "SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.\n"
    "SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>\n"
    "\n"
    "SPDX-License-Identifier: AGPL-3.0-or-later\n"
    "-->\n"
)
# REUSE-IgnoreEnd


def page_header(sources: Sequence[str]) -> str:
    """Return the SPDX header plus the generated-file banner for a page.

    Args:
        sources: Repo-relative paths of the sources of truth for the page.
    """
    banner = (
        "<!-- GENERATED FILE - DO NOT EDIT."
        " Regenerate with: task docs:generate."
        f" Sources: {', '.join(sources)} -->"
    )
    return f"{SPDX_HEADER}\n{banner}\n"


#: A backtick-delimited code span. Content inside one is rendered verbatim by
#: CommonMark, so it needs no markup escaping - only the GFM pipe escape.
CODE_SPAN_RE = re.compile(r"`+[^`]*`+")


def escape_markup(text: str) -> str:
    """Neutralize markup that would otherwise consume a cell's prose.

    Two classes of text arrive here from sources outside this repo's control -
    most importantly step-handler titles and field descriptions read from
    installed plugin wheels:

    - ``<word>`` is a valid HTML tag to CommonMark, so ``sh -c <script>``
      renders as ``sh -c`` with the rest silently swallowed (and, on a site
      that passes raw HTML through, as a live ``<script>`` tag).
    - ``{{ ... }}`` is interpolation syntax to Vue, which the documentation
      site is built on, so ``Use {{ variable }} syntax`` breaks the page.

    Escaping is done with character references, which every Markdown renderer
    turns back into the original characters.

    :func:`escape_cell` applies this to table cells; emitters that place the
    same untrusted strings in *prose* call it directly, since cell escaping
    also flattens newlines.
    """
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("{{", "&#123;&#123;")
    )


def escape_cell(text: str) -> str:
    """Escape a value for use inside a Markdown table cell."""
    flat = text.replace("\r\n", " ").replace("\n", " ").strip()
    parts: list[str] = []
    cursor = 0
    for match in CODE_SPAN_RE.finditer(flat):
        parts.append(escape_markup(flat[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(escape_markup(flat[cursor:]))
    return "".join(parts).replace("|", "\\|")


def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """Render a Markdown table with escaped cells and a trailing blank line."""
    lines = [
        "| " + " | ".join(escape_cell(h) for h in headers) + " |",
        "|" + "|".join(" --- " for _ in headers) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(escape_cell(cell) for cell in row) + " |")
    return "\n".join(lines) + "\n"


def code_span(text: str) -> str:
    """Render text as an inline code span, tolerating embedded backticks."""
    if "`" in text:
        return f"`` {text} ``"
    return f"`{text}`"


def finalize(text: str) -> str:
    """Normalize a rendered page: LF endings and exactly one trailing newline."""
    normalized = text.replace("\r\n", "\n").rstrip("\n") + "\n"
    while "\n\n\n" in normalized:
        normalized = normalized.replace("\n\n\n", "\n\n")
    return normalized
