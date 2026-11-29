# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the documentation index from the pages that actually exist.

A hand-maintained table of contents is the purest form of doc rot: it goes
stale the moment a page is added, renamed, or removed, and nothing fails. This
emitter reads the docs tree and each page's H1, so the index cannot disagree
with reality. Section blurbs live here rather than in the tree because they
describe families of pages, which change far less often than the pages do.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.docs_gen.common import REPO_ROOT, finalize, page_header
from scripts.docs_gen.docs_map import tracked_files

OUTPUT = "docs/index.md"
SOURCES = ["docs/**/*.md"]

#: The page itself, plus files that are not prose pages for a reader to open.
EXCLUDED = frozenset({OUTPUT})

#: Section order, directory, heading, and blurb. A docs subdirectory missing
#: from this table fails the render loudly rather than dropping its pages. An
#: empty blurb leaves the heading to the list under it.
SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("", "Start Here", ""),
    (
        "guides",
        "Using Hegemony",
        "Task-shaped guides to the screens in the application. Read these if"
        " you are running flows rather than deploying or extending the"
        " platform. They are also what the in-app help drawer shows.",
    ),
    (
        "features",
        "Features in Depth",
        "How individual subsystems behave, including the parts you configure"
        " once and the semantics you need when a feature surprises you.",
    ),
    (
        "reference",
        "Reference",
        "Generated from the code on every change - environment variables,"
        " route permissions, enumerations, step handlers, maintenance jobs,"
        " developer commands, and the cryptography inventory. Never edited by"
        " hand.",
    ),
    (
        "architecture",
        "Architecture",
        "How the platform is put together, for readers changing it.",
    ),
    (
        "deployment",
        "Deployment",
        "Getting a real instance up, and what to change before it serves anyone.",
    ),
    (
        "operations",
        "Operations",
        "Runbooks and operational guidance for a running deployment.",
    ),
    (
        "development",
        "Development",
        "Conventions, tooling, and design records for contributors.",
    ),
)

#: Pages listed under a section other than the one their directory names. The
#: file stays where it is, so every link to it keeps working; only the index
#: files it under the audience it is for.
SECTION_OVERRIDES: dict[str, str] = {
    "docs/instance-bootstrap.md": "deployment",
}

#: The three pages a new reader opens first, in order, each with what it is for.
#: Paths are relative to ``docs/``; the link text is the page's own H1.
READ_IN_ORDER: tuple[tuple[str, str], ...] = (
    ("demo.md", "run Hegemony on one machine"),
    ("architecture/overview.md", "how it is put together"),
    ("deployment/production-hardening.md", "what to change before it serves anyone"),
)

H1_RE = re.compile(r"^# (.+)$", re.MULTILINE)


def _title_of(rel: str) -> str:
    """Return a page's H1, which is the name it is known by everywhere."""
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    match = H1_RE.search(text)
    if match is None:
        raise ValueError(
            f"{rel} has no level-1 heading; the docs index has no name to list"
            " it under. Add an H1 (see tests/docs/test_doc_titles.py)."
        )
    return match.group(1).strip()


def _pages_by_directory() -> dict[str, list[tuple[str, str]]]:
    """Group ``(title, path)`` pairs by index section: a page's directory, or its override."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for rel in tracked_files():
        if not rel.startswith("docs/") or not rel.endswith(".md"):
            continue
        if rel in EXCLUDED:
            continue
        directory = str(Path(rel).parent.relative_to("docs"))
        directory = SECTION_OVERRIDES.get(rel, "" if directory == "." else directory)
        grouped.setdefault(directory, []).append((_title_of(rel), rel))
    for pages in grouped.values():
        pages.sort()
    return grouped


def _read_in_order(grouped: dict[str, list[tuple[str, str]]]) -> list[str]:
    """Render the numbered "read in this order" lead from ``READ_IN_ORDER``.

    Every page must be one the index lists, so the lead cannot point at a page
    that was renamed or removed.
    """
    titles = {rel: title for pages in grouped.values() for title, rel in pages}
    missing = [path for path, _ in READ_IN_ORDER if f"docs/{path}" not in titles]
    if missing:
        raise ValueError(
            "READ_IN_ORDER names pages the docs tree does not have: "
            + ", ".join(f"docs/{path}" for path in missing)
            + ". Update it in scripts/docs_gen/emit_docs_index.py."
        )
    lead = ["Read in this order:", ""]
    for number, (path, purpose) in enumerate(READ_IN_ORDER, start=1):
        lead.append(f"{number}. [{titles[f'docs/{path}']}]({path}) - {purpose}.")
    return [*lead, ""]


def render() -> str:
    """Render the index: one section per docs subdirectory, pages by title."""
    grouped = _pages_by_directory()

    known = {directory for directory, _, _ in SECTIONS}
    unknown = sorted(set(grouped) - known)
    if unknown:
        raise ValueError(
            "docs subdirectories with no index section: "
            + ", ".join(f"docs/{d}" for d in unknown)
            + ". Add a heading and blurb to SECTIONS in"
            " scripts/docs_gen/emit_docs_index.py so the pages are listed."
        )

    body = [
        "# Documentation Index",
        "",
        "Everything Hegemony documents about itself, grouped by who needs it.",
        "",
        *_read_in_order(grouped),
    ]
    for directory, heading, blurb in SECTIONS:
        pages = grouped.get(directory)
        if not pages:
            continue
        body += [f"## {heading}", ""]
        if blurb:
            body += [blurb, ""]
        for title, rel in pages:
            body.append(f"- [{title}]({rel[len('docs/') :]})")
        body.append("")

    return finalize(page_header(SOURCES) + "\n" + "\n".join(body))
