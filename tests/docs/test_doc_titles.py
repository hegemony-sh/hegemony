# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Title-convention gate for the pages under ``docs/``.

A page's H1 is its identity: it names the page in the docs index, in the
in-app help drawer, and on the site. Titles that carry authoring process in
them ("FINAL SPEC", "(Improved)", "Feasibility Study") leak the document's
history into the reader's navigation, and duplicate titles make two pages
indistinguishable wherever they are listed side by side. Both classes existed
in this repo until they were swept; this test keeps them swept.

The convention is recorded in ``docs/development/documentation-system.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scripts.docs_gen.docs_map import tracked_files

REPO_ROOT = Path(__file__).resolve().parents[2]

# Words that describe a document's authoring stage rather than its subject.
# Matched as whole words anywhere in the title.
PROCESS_WORDS = (
    "draft",
    "final",
    "improved",
    "new",
    "obsolete",
    "proposal",
    "revised",
    "tbd",
    "todo",
    "updated",
    "wip",
)

# Trailing nouns that restate the page's genre rather than naming its
# subject - "Notifications Architecture" is the notifications page whether or
# not the reader is told it describes architecture.
REDUNDANT_SUFFIXES = (
    "architecture",
    "doc",
    "docs",
    "documentation",
    "guide",
    "notes",
    "plan",
    "readme",
    "spec",
    "specification",
    "study",
)

PROCESS_RE = re.compile(r"\b(" + "|".join(PROCESS_WORDS) + r")\b", re.IGNORECASE)
SUFFIX_RE = re.compile(r"\b(" + "|".join(REDUNDANT_SUFFIXES) + r")\s*$", re.IGNORECASE)

# The escape hatch the word-lists need, mirroring docs/.claims-ignore.yaml:
# word-lists lie eventually (a page about a product literally named "New
# Relic" trips the process-word rule), and the alternative - weakening a rule
# for everyone - is worse. An entry maps a docs page path to the reason its
# title legitimately trips the word rules. Entries are audited: one that
# names a missing page, lacks a reason, or no longer trips any word rule
# fails the gate, so the list prunes itself. Only the two word-list rules are
# waived - the mechanical rules (subtitle, version, case, period) always hold.
TITLE_ALLOWLIST: dict[str, str] = {}
VERSION_RE = re.compile(r"\bv\d+(\.\d+)*\b", re.IGNORECASE)
SUBTITLE_RE = re.compile(r"\s[-–—]\s|:")

# Words that stay lowercase in title case, so the case check skips them.
STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "but",
        "by",
        "for",
        "from",
        "in",
        "into",
        "nor",
        "of",
        "on",
        "or",
        "over",
        "per",
        "the",
        "to",
        "via",
        "vs",
        "with",
        "without",
    }
)


def _doc_pages() -> list[Path]:
    pages = sorted(
        REPO_ROOT / rel
        for rel in tracked_files()
        if rel.startswith("docs/") and rel.endswith(".md")
    )
    assert pages, "no docs pages found - is the git index readable?"
    return pages


def _headings(path: Path) -> list[str]:
    """Return the ATX headings of a page, ignoring fenced code blocks."""
    headings: list[str] = []
    in_fence = False
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"#{1,6} ", line):
            headings.append(line)
    return headings


DOC_PAGES = _doc_pages()
PAGE_IDS = [str(p.relative_to(REPO_ROOT)) for p in DOC_PAGES]


@pytest.mark.parametrize("page", DOC_PAGES, ids=PAGE_IDS)
def test_page_has_exactly_one_h1_and_it_comes_first(page: Path) -> None:
    headings = _headings(page)
    h1s = [h for h in headings if h.startswith("# ")]
    rel = page.relative_to(REPO_ROOT)
    assert len(h1s) == 1, (
        f"{rel} has {len(h1s)} level-1 headings; every page needs exactly one, "
        "because the H1 is what the docs index and the help drawer show."
    )
    assert headings[0] == h1s[0], (
        f"{rel} opens with {headings[0]!r} before its H1; the title must be "
        "the first heading on the page."
    )


@pytest.mark.parametrize("page", DOC_PAGES, ids=PAGE_IDS)
def test_title_names_the_subject_not_the_process(page: Path) -> None:
    title = next(h[2:].strip() for h in _headings(page) if h.startswith("# "))
    rel = page.relative_to(REPO_ROOT)
    hint = (
        " Put status, phase, and revision history in a note under the title "
        "instead - see docs/development/documentation-system.md."
    )

    if str(rel) in TITLE_ALLOWLIST:
        assert PROCESS_RE.search(title) or SUFFIX_RE.search(title), (
            f"{rel} is allowlisted but its title {title!r} no longer trips a "
            "word rule - remove the stale TITLE_ALLOWLIST entry."
        )
    else:
        match = PROCESS_RE.search(title)
        assert match is None, (
            f"{rel} title {title!r} contains the process word {match.group(0)!r}."
            + hint
            + " A title that legitimately contains this word gets a TITLE_ALLOWLIST entry."
        )

        match = SUFFIX_RE.search(title)
        assert match is None, (
            f"{rel} title {title!r} ends in {match.group(1)!r}, which restates "
            "that the page is documentation." + hint
        )

    match = VERSION_RE.search(title)
    assert match is None, (
        f"{rel} title {title!r} pins a version; versions move and titles should not." + hint
    )

    assert not SUBTITLE_RE.search(title), (
        f"{rel} title {title!r} carries a subtitle after a dash or colon. "
        "Titles are a single phrase; the first paragraph carries the rest."
    )

    lowercase = [
        word
        for word in title.split()
        if "`" not in word
        and re.search(r"[A-Za-z]", word)
        and word.casefold().strip("()[],") not in STOPWORDS
        and not word.lstrip("(\"'").startswith(tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    ]
    assert not lowercase, (
        f"{rel} title {title!r} is not in title case: {', '.join(lowercase)}. "
        "Titles are capitalized so they read the same in the docs index, the "
        "help drawer, and the site nav."
    )

    assert not title.startswith("Hegemony "), (
        f"{rel} title {title!r} is prefixed with the product name, which is "
        "redundant inside the product's own docs."
    )
    assert not title.endswith("."), f"{rel} title {title!r} ends with a period."
    assert title == title.strip(), f"{rel} title {title!r} has stray whitespace."
    assert title != title.upper() or len(title) <= 4, (
        f"{rel} title {title!r} is shouted in all caps."
    )


def test_title_allowlist_entries_are_live() -> None:
    """Every allowlist entry names a tracked page and carries a reason."""
    tracked = set(PAGE_IDS)
    for path, reason in TITLE_ALLOWLIST.items():
        assert path in tracked, f"TITLE_ALLOWLIST entry {path!r} is not a tracked docs page"
        assert reason.strip(), f"TITLE_ALLOWLIST entry {path!r} needs a reason"


def test_titles_are_unique_across_the_docs_tree() -> None:
    """Two pages sharing a title are indistinguishable in any list of pages."""
    by_title: dict[str, list[str]] = {}
    for page in DOC_PAGES:
        title = next(h[2:].strip() for h in _headings(page) if h.startswith("# "))
        by_title.setdefault(title.casefold(), []).append(str(page.relative_to(REPO_ROOT)))
    collisions = {t: paths for t, paths in by_title.items() if len(paths) > 1}
    assert not collisions, "Duplicate page titles: " + "; ".join(
        f"{title!r} used by {', '.join(paths)}" for title, paths in sorted(collisions.items())
    )
