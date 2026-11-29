# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the shared generated-docs helpers.

The escaping in :func:`escape_cell` is the boundary between text this repo
does not control - step-handler titles and field descriptions read from
installed plugin wheels - and Markdown that a site renders as HTML.
"""

from __future__ import annotations

from scripts.docs_gen.common import escape_cell, table


def test_placeholders_are_escaped_so_the_prose_survives() -> None:
    """`<word>` would otherwise be parsed as an HTML tag and dropped."""
    assert escape_cell("appends sh -c <script>") == "appends sh -c &lt;script&gt;"
    assert escape_cell("format <abs-src>:<abs-dst>") == "format &lt;abs-src&gt;:&lt;abs-dst&gt;"


def test_vue_interpolation_is_escaped() -> None:
    """The documentation site is Vue-based; `{{` would start interpolation."""
    assert escape_cell("Use {{ variable }} syntax") == "Use &#123;&#123; variable }} syntax"


def test_code_spans_are_left_verbatim() -> None:
    """Renderers already treat code-span content literally; escaping it would show entities."""
    assert escape_cell("via `volume-subpath=<run_id>`") == "via `volume-subpath=<run_id>`"
    assert escape_cell("`a<b>c` and d<e>f") == "`a<b>c` and d&lt;e&gt;f"


def test_ampersand_is_escaped_before_the_rest() -> None:
    """Escaping `<` first would turn a literal `&lt;` in the source into `<`."""
    assert escape_cell("A & B") == "A &amp; B"
    assert escape_cell("&lt;kept&gt;") == "&amp;lt;kept&amp;gt;"


def test_pipes_and_newlines_still_collapse() -> None:
    """The original contract: cells are single-line and pipes are escaped."""
    assert escape_cell(" a | b \r\n c \n") == "a \\| b   c"


def test_table_escapes_every_cell() -> None:
    """Escaping belongs to the writer, so no emitter can forget it."""
    rendered = table(("Name", "Detail"), [("`x`", "runs <script>")])
    assert "| `x` | runs &lt;script&gt; |" in rendered
