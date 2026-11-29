# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the in-app help bundle from the docs-map and the pages it maps.

The docs-map is the single binding between UI routes and documentation
(Pillar 2); this emitter is its third consumer (Pillar 5): every ``ui_routes``
entry with mapped docs gets its pages offered as that route's topics in the
Help drawer. The bundle covers every **user-facing** documentation page,
mapped or not - the drawer's All-topics index browses the whole user corpus,
and cross-references between bundled pages open in place, fully
offline/air-gap-safe. Developer-audience sections (``EXCLUDED_SECTIONS``)
stay web-only; links to them open the documentation site.

The bundle is *per-page*, not monolithic: each mapped page becomes one small
generated Markdown file under ``apps/ui/src/generated/help/``, and a thin
manifest module (``help-manifest.ts``) maps routes to pages, pages to titles,
and pages to dynamic ``?raw`` imports - so Vite code-splits one tiny chunk
per page, loaded the first time the drawer shows it. The earlier design
embedded the whole corpus as string literals in one generated TS module; that
chunk grew linearly forever and the file was the repo's top merge-conflict
source, so it was redone (see the design record).

Embedded content is the source Markdown with two transforms, both because
the drawer is not a docs site (``mermaid`` fences pass through verbatim -
the drawer renders them client-side with the bundled mermaid library):

- Images: a line that is only an image (the screenshots) is dropped - the
  drawer's reader is looking at the real screen already; an image inside a
  sentence becomes its alt text (the caption carries the meaning). Their
  URLs are relative to the page inside ``docs/``, which resolves against
  the SPA's current route once embedded, so the image would always break.
- HTML comments are dropped - every page opens with the SPDX license header
  as one, and that is repository metadata, not help content (the generated
  copies are covered by a REUSE.toml annotation instead).

This emitter must run last (see ``EMITTER_NAMES``): it embeds pages that
other emitters generate.
"""

from __future__ import annotations

import json
import re

from scripts.docs_gen.common import REPO_ROOT, finalize
from scripts.docs_gen.docs_map import iter_entries, load_docs_map

#: The manifest module; the per-page files live beside it in HELP_DIR.
OUTPUT = "apps/ui/src/generated/help-manifest.ts"
HELP_DIR = "apps/ui/src/generated/help"
#: Directories owned by this emitter: files there that a fresh render does
#: not produce are orphans (an unmapped page's copy) and are removed/flagged.
OWNED_DIRS = (HELP_DIR,)

H1_RE = re.compile(r"^# (.+)$", re.MULTILINE)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
IMAGE_ONLY_LINE_RE = re.compile(rf"^[ \t]*{IMAGE_RE.pattern}[ \t]*$\n?", re.MULTILINE)
# A fenced block, kept verbatim: a page that shows Markdown image syntax as an
# example must keep showing it.
FENCE_BLOCK_RE = re.compile(r"^[ \t]*```.*?^[ \t]*```[ \t]*$", re.DOTALL | re.MULTILINE)

TS_HEADER = """\
// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
// Sources: docs/docs-map.yaml (route binding) and every docs/**/*.md page.
"""


def _mapped_route_docs() -> dict[str, list[str]]:
    """Route pattern -> doc paths, preserving docs-map declaration order."""
    routes: dict[str, list[str]] = {}
    for entry in iter_entries(load_docs_map()):
        if entry.opted_out or not entry.key.startswith("route:"):
            continue
        routes[entry.key.removeprefix("route:")] = list(entry.docs)
    return routes


#: The docs-map (route binding) plus the whole documentation tree: every
#: user-facing page is bundled, mapped or not. ``expand_selection``
#: glob-matches other emitters' outputs against these patterns, keeping this
#: emitter last.
SOURCES = ["docs/docs-map.yaml", "docs/*.md", "docs/**/*.md"]

#: Developer-audience sections stay web-only: platform users read the app's
#: help, platform developers read the site. A route mapping a page from one
#: of these is a docs-map mistake and fails generation.
EXCLUDED_SECTIONS = ("docs/architecture/", "docs/development/")


def _all_doc_pages() -> list[str]:
    """Every user-facing documentation page, sorted deterministically."""
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "docs").rglob("*.md")
        if not path.relative_to(REPO_ROOT).as_posix().startswith(EXCLUDED_SECTIONS)
    )


def _title_of(markdown: str, fallback: str) -> str:
    """Return the first H1 heading of a Markdown page, or a fallback."""
    match = H1_RE.search(markdown)
    return match.group(1).strip() if match else fallback


def _strip_image(match: re.Match[str]) -> str:
    """Replace an image with its alt text, italicized, or with nothing."""
    alt = match.group(1).strip()
    return f"*{alt}*" if alt else ""


def _embeddable(markdown: str) -> str:
    """Transform source Markdown for drawer embedding.

    Images become their alt text and HTML comments (the SPDX header
    included) are dropped; see the module docstring for why. Fenced blocks -
    mermaid fences included, the drawer renders those as diagrams - are kept
    verbatim.
    """

    def clean(prose: str) -> str:
        without_comments = HTML_COMMENT_RE.sub("", prose)
        stripped = IMAGE_RE.sub(_strip_image, IMAGE_ONLY_LINE_RE.sub("", without_comments))
        # Dropping a comment that sat between blank lines leaves a run of
        # blanks; collapse them so the generated copies stay markdownlint-clean.
        return re.sub(r"\n{3,}", "\n\n", stripped)

    parts = FENCE_BLOCK_RE.split(markdown)
    fences = FENCE_BLOCK_RE.findall(markdown)
    rebuilt = [clean(parts[0])]
    for fence, prose in zip(fences, parts[1:], strict=True):
        rebuilt.append(fence)
        rebuilt.append(clean(prose))
    return "".join(rebuilt).lstrip("\n")


def _slug(path: str) -> str:
    """A page's generated filename: its repo path flattened, ``/`` -> ``__``."""
    return path.removeprefix("docs/").replace("/", "__")


def build_manifest() -> tuple[dict[str, dict[str, str]], dict[str, list[str]]]:
    """Build the tables the manifest module and the per-page files come from.

    Returns:
        ``(docs, routes)`` where ``docs`` maps doc path to ``{path, title,
        slug, markdown}`` (``markdown`` already transformed for embedding;
        first-seen order) and ``routes`` maps a UI route pattern
        (react-router syntax, no leading slash) to its doc paths, both
        preserving docs-map declaration order.
    """
    routes = _mapped_route_docs()
    # Mapped pages first (docs-map declaration order keeps diffs small),
    # then the rest of the user-facing documentation tree.
    doc_paths: dict[str, None] = {}
    for paths in routes.values():
        for path in paths:
            if path.startswith(EXCLUDED_SECTIONS):
                msg = (
                    f"docs-map maps developer-audience page {path} to a route; "
                    "app help is for platform users - map a user-facing page "
                    "(see EXCLUDED_SECTIONS in emit_help_content)"
                )
                raise ValueError(msg)
            doc_paths.setdefault(path, None)
    for path in _all_doc_pages():
        doc_paths.setdefault(path, None)

    docs: dict[str, dict[str, str]] = {}
    for path in doc_paths:
        markdown = (REPO_ROOT / path).read_text(encoding="utf-8")
        docs[path] = {
            "path": path,
            "title": _title_of(markdown, fallback=path.rsplit("/", 1)[-1]),
            "slug": _slug(path),
            "markdown": _embeddable(markdown),
        }
    return docs, routes


def _ts_string(value: str) -> str:
    """Render a deterministic TypeScript string literal (JSON double-quoted)."""
    return json.dumps(value, ensure_ascii=False)


def render_manifest(docs: dict[str, dict[str, str]], routes: dict[str, list[str]]) -> str:
    """Render the help-manifest TypeScript module."""
    lines: list[str] = [TS_HEADER]
    lines.append("/** First-level heading of each bundled page, by repo path. */")
    lines.append("export const HELP_TITLES: Record<string, string> = {")
    for path, doc in docs.items():
        lines.append(f"  {_ts_string(path)}: {_ts_string(doc['title'])},")
    lines.append("};")
    lines.append("")
    lines.append("/** Route pattern (react-router syntax, no leading slash) -> doc paths. */")
    lines.append("export const ROUTE_HELP: Record<string, readonly string[]> = {")
    for route, paths in routes.items():
        rendered_paths = ", ".join(_ts_string(p) for p in paths)
        lines.append(f"  {_ts_string(route)}: [{rendered_paths}],")
    lines.append("};")
    lines.append("")
    lines.append("// One dynamic import per page: Vite code-splits each into its own tiny")
    lines.append("// chunk, fetched the first time the drawer shows that page.")
    lines.append("export const HELP_LOADERS: Record<string, () => Promise<string>> = {")
    for path, doc in docs.items():
        loader = f"() => import({_ts_string('./help/' + doc['slug'] + '?raw')})"
        lines.append(f"  {_ts_string(path)}: {loader}.then((m) => m.default),")
    lines.append("};")
    return finalize("\n".join(lines))


def render() -> str:
    """Render only the manifest module (the framework's single-file view)."""
    docs, routes = build_manifest()
    return render_manifest(docs, routes)


#: Every generated copy opens with this banner so it is recognizable as a
#: build artifact rather than a fork of its source page. It is an HTML
#: comment: the drawer's renderer emits no raw HTML, so readers never see it.
PAGE_BANNER = """\
<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: {source} (transformed for the in-app Help drawer).
-->

"""


def render_all() -> dict[str, str]:
    """Every file this emitter owns: the manifest plus one file per page."""
    docs, routes = build_manifest()
    files = {OUTPUT: render_manifest(docs, routes)}
    for doc in docs.values():
        banner = PAGE_BANNER.format(source=doc["path"])
        files[f"{HELP_DIR}/{doc['slug']}"] = banner + doc["markdown"]
    return files
