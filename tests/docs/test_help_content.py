# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Semantic checks for the in-app help bundle (Pillar 5).

Byte-level sync with the committed module is covered by
:mod:`tests.docs.test_reference_sync`; these tests assert the manifest's
meaning: exactly the mapped routes get help, and every bundled page is real
titled Markdown.
"""

from __future__ import annotations

import re

from scripts.docs_gen.common import REPO_ROOT
from scripts.docs_gen.docs_map import iter_entries, load_docs_map
from scripts.docs_gen.emit_help_content import EXCLUDED_SECTIONS, _embeddable, build_manifest


def test_manifest_covers_exactly_the_mapped_routes() -> None:
    """Every ui_routes entry with docs appears in the bundle, in map order."""
    docs, routes = build_manifest()
    expected = {
        entry.key.removeprefix("route:"): list(entry.docs)
        for entry in iter_entries(load_docs_map())
        if entry.key.startswith("route:") and not entry.opted_out
    }
    assert routes == expected
    assert list(routes) == list(expected), "route order must preserve docs-map order"


def test_every_bundled_doc_has_title_and_content() -> None:
    """The whole docs tree is bundled, each page with a real H1 and content."""
    docs, routes = build_manifest()
    referenced = {path for paths in routes.values() for path in paths}
    assert referenced <= set(docs), "every route-mapped page must be bundled"
    every_page = {
        page
        for page in (
            path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "docs").rglob("*.md")
        )
        if not page.startswith(EXCLUDED_SECTIONS)
    }
    assert set(docs) == every_page, "bundle must contain every user-facing page"
    for path, doc in docs.items():
        # A real ATX H1 - the emitter's filename fallback must never be needed
        # for a bundled page (the drawer's topic switcher shows the title).
        assert re.search(r"(?m)^# \S", doc["markdown"]), f"{path}: missing H1"
        assert doc["title"].strip() != path.rsplit("/", 1)[-1], f"{path}: filename fallback title"
        assert len(doc["markdown"]) > 100, f"{path}: suspiciously small page"
        assert doc["path"] == path
        assert "/" not in doc["slug"], f"{path}: slug must be a flat filename"

    slugs = [doc["slug"] for doc in docs.values()]
    assert len(slugs) == len(set(slugs)), "per-page filenames must be unique"


def test_mermaid_fences_survive_embedding() -> None:
    """Diagram source ships in the bundle - the drawer renders it client-side.

    At least one mapped page is expected to carry a diagram (the architecture
    pages are diagram-heavy); if that ever stops holding, this test should be
    revisited together with the drawer's MermaidDiagram component.
    """
    docs, _ = build_manifest()
    source_fences = sum(
        (REPO_ROOT / path).read_text(encoding="utf-8").count("```mermaid") for path in docs
    )
    bundled_fences = sum(doc["markdown"].count("```mermaid") for doc in docs.values())
    assert source_fences > 0, "no mapped page carries a mermaid diagram any more"
    assert bundled_fences == source_fences, "bundle must keep every mermaid fence verbatim"


def test_images_become_their_alt_text() -> None:
    """Inline images keep their caption; image-only lines disappear entirely."""
    assert _embeddable("Before ![The Runs screen](../assets/runs.png) after.") == (
        "Before *The Runs screen* after."
    )
    assert _embeddable("Intro.\n\n![A screenshot](../assets/screenshots/x.png)\n\nAfter.") == (
        "Intro.\n\nAfter."
    )
    assert _embeddable("![](decorative.png)") == ""


def test_image_syntax_inside_a_fence_is_kept_verbatim() -> None:
    """A page documenting Markdown syntax must keep showing that syntax."""
    text = "Write it as:\n\n```md\n![Alt](x.png)\n```\n\nThen ![Real](y.png) renders.\n"
    assert _embeddable(text) == (
        "Write it as:\n\n```md\n![Alt](x.png)\n```\n\nThen *Real* renders.\n"
    )
