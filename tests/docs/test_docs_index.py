# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the generated documentation index.

The index is rendered from the docs tree, so these tests pin what the emitter
adds on top of the tree: the "read in this order" lead, the page filed under a
section other than its directory's, and the failure when the lead names a page
that is gone. That the committed ``docs/index.md`` equals the render is
``test_reference_sync``'s job.
"""

from __future__ import annotations

import pytest

from scripts.docs_gen import emit_docs_index


def _section(rendered: str, heading: str) -> str:
    """Return the text of one ``## heading`` section, up to the next heading."""
    _, _, rest = rendered.partition(f"\n## {heading}\n")
    return rest.split("\n## ", 1)[0]


def test_lead_numbers_the_pages_to_read_first_above_start_here() -> None:
    """The lead lists every ``READ_IN_ORDER`` page, in order, before any section."""
    rendered = emit_docs_index.render()
    lead = rendered.split("\n## ", 1)[0]

    assert "Read in this order:" in lead
    positions = [lead.index(f"]({path})") for path, _ in emit_docs_index.READ_IN_ORDER]
    assert positions == sorted(positions)
    assert len(positions) == 3


def test_instance_bootstrap_is_filed_under_deployment_not_start_here() -> None:
    """The override moves the entry; the page itself stays at ``docs/``."""
    rendered = emit_docs_index.render()

    assert "(instance-bootstrap.md)" in _section(rendered, "Deployment")
    assert "(instance-bootstrap.md)" not in _section(rendered, "Start Here")


def test_process_sentences_are_gone() -> None:
    """The page says what it indexes, not how it was produced."""
    rendered = emit_docs_index.render()

    assert "generated from the documentation tree" not in rendered
    assert "Where to begin, and the vocabulary" not in rendered


def test_lead_naming_a_missing_page_fails_the_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """A renamed or removed page must not leave a dead link in the lead."""
    monkeypatch.setattr(emit_docs_index, "READ_IN_ORDER", (("no-such-page.md", "does not exist"),))

    with pytest.raises(ValueError, match="docs/no-such-page.md"):
        emit_docs_index.render()
