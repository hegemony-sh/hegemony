# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read the documentation bundles that step-handler plugin wheels ship.

The producer half of this contract lives in the hegemony-step-plugins
repository: a plugin package ships a flat ``docs/`` directory with one
Markdown page per registered handler id (``<package>/docs/<handler_id>.md``),
included in the wheel as ordinary package data and gated in that repo's CI.
This module is the consumer half (Pillar 8 of the documentation-system design
record): it reads the bundle of every wheel installed *on this instance*
through ``importlib.resources``, so what the UI shows always matches what the
worker runs — air-gap-safe by construction, nothing is fetched.

The host is deliberately lenient where the producer gate is strict: a wheel
without a ``docs/`` directory simply has no pages (pre-contract wheels keep
working), and a bundle that violates the contract is logged once and treated
as absent — plugin documentation can never break the handler catalog.

Safety, per the design record's non-negotiables:

- **Enumeration-only lookup.** A requested id is looked up in the loaded
  mapping, never joined onto a path (``Traversable.joinpath`` accepts ``..``).
- **Bounded reads.** At most one byte over the 16 KiB page cap is ever read,
  and a bundle over 128 KiB is rejected, whatever the wheel claims.
- **Third-party markdown is untrusted.** Pages are sanitized here before they
  leave the process — HTML comments and raw HTML dropped, images reduced to
  their alt text, mermaid fences replaced by a placeholder — and the UI
  renderer independently blocks images and raw HTML again, so relaxing one
  layer never silently relaxes both.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import packages_distributions, version

# The platform requires Python >=3.11, where stdlib importlib.resources is the
# right API — the importlib_resources backport the rule suggests is for <3.9.
# nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2
from importlib.resources import files

logger = logging.getLogger(__name__)

DOCS_DIR_NAME = "docs"
MAX_PAGE_BYTES = 16 * 1024
MAX_BUNDLE_BYTES = 128 * 1024
DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_RAW_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1(?!`)", re.DOTALL)
_FENCE_RE = re.compile(r"^[ \t]*(```+|~~~+).*?^[ \t]*\1[ \t]*$", re.DOTALL | re.MULTILINE)
_MERMAID_FENCE_RE = re.compile(
    r"^[ \t]*```mermaid[ \t]*$\n.*?^[ \t]*```[ \t]*$", re.DOTALL | re.MULTILINE
)
_MERMAID_PLACEHOLDER = "> *Diagram omitted - this panel renders no diagrams.*"


class PluginDocsError(ValueError):
    """A plugin documentation bundle violates the contract."""


@dataclass(frozen=True, slots=True)
class HandlerDocPage:
    """One handler's sanitized documentation page and its provenance."""

    handler_id: str
    # Sanitized Markdown (see module docstring); never the raw wheel content.
    markdown: str
    # Import package the page was read from, e.g. "hegemony_steps_netcli".
    source_package: str
    # Distribution (wheel) name and version, for attribution; None when the
    # package maps to no installed distribution (editable installs, tests).
    distribution: str | None
    version: str | None


def _load_bundle(package: str) -> dict[str, str]:
    """Load ``package``'s docs bundle strictly; raise :class:`PluginDocsError`.

    Mirrors the producer-side loader in ``hegemony_step_sdk.docs`` so both
    ends of the contract reject the same bundles. Kept host-side on purpose:
    the pinned SDK on an instance may predate the contract, and the reader of
    untrusted content should not live in the package that shipped it.
    """
    docs_dir = files(package) / DOCS_DIR_NAME
    if not docs_dir.is_dir():
        if docs_dir.is_file():
            raise PluginDocsError(f"{package}: {DOCS_DIR_NAME} is not a directory")
        return {}

    pages: dict[str, str] = {}
    total_bytes = 0
    for entry in docs_dir.iterdir():
        name = entry.name
        if entry.is_dir():
            raise PluginDocsError(f"{package}: docs/{name} is a directory; bundles are flat")
        if not name.endswith(".md"):
            raise PluginDocsError(f"{package}: docs/{name} is not a Markdown page")
        doc_id = name[: -len(".md")]
        if not DOC_ID_RE.match(doc_id):
            raise PluginDocsError(f"{package}: docs/{name} has an invalid doc id")
        # Bounded read: never pull more than the cap plus one sentinel byte.
        with entry.open("rb") as stream:
            raw = stream.read(MAX_PAGE_BYTES + 1)
        if len(raw) > MAX_PAGE_BYTES:
            raise PluginDocsError(f"{package}: docs/{name} exceeds the {MAX_PAGE_BYTES}-byte cap")
        total_bytes += len(raw)
        if total_bytes > MAX_BUNDLE_BYTES:
            raise PluginDocsError(f"{package}: docs bundle exceeds {MAX_BUNDLE_BYTES} bytes")
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise PluginDocsError(f"{package}: docs/{name} is not valid UTF-8") from exc
        if "\x00" in text:
            raise PluginDocsError(f"{package}: docs/{name} contains a NUL byte")
        pages[doc_id] = text
    return pages


def _strip_outside_spans(segment: str) -> str:
    """Drop comments, raw HTML, and images from prose, preserving code spans."""

    def clean(prose: str) -> str:
        prose = _HTML_COMMENT_RE.sub("", prose)
        prose = _IMAGE_RE.sub(
            lambda m: f"*{m.group(1).strip()}*" if m.group(1).strip() else "", prose
        )
        return _RAW_TAG_RE.sub("", prose)

    out: list[str] = []
    last = 0
    for match in _CODE_SPAN_RE.finditer(segment):
        out.append(clean(segment[last : match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(clean(segment[last:]))
    return "".join(out)


def sanitize_markdown(markdown: str) -> str:
    """Server-side sanitation pass for plugin-authored Markdown.

    Fenced code blocks are kept verbatim (a page showing image or HTML syntax
    as an example must keep showing it); everything outside them loses HTML
    comments (the SPDX header included), raw HTML tags, and images, and
    mermaid fences become a placeholder note. The UI renderer blocks images
    and raw HTML a second time - see the module docstring.
    """
    text = _MERMAID_FENCE_RE.sub(_MERMAID_PLACEHOLDER, markdown)
    out: list[str] = []
    last = 0
    for match in _FENCE_RE.finditer(text):
        out.append(_strip_outside_spans(text[last : match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(_strip_outside_spans(text[last:]))
    return "".join(out).strip() + "\n"


def _distribution_of(
    package: str, package_map: Mapping[str, list[str]]
) -> tuple[str | None, str | None]:
    """Best-effort (distribution, version) for an import package, for attribution.

    ``package_map`` is :func:`importlib.metadata.packages_distributions`'s
    result. The caller builds it once: it scans every installed distribution,
    which takes a few hundred milliseconds each time.
    """
    try:
        distributions = package_map.get(package) or []
        distribution = distributions[0] if distributions else None
        return (distribution, version(distribution)) if distribution else (None, None)
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return (None, None)


@lru_cache(maxsize=1)
def _pages_by_handler() -> dict[str, HandlerDocPage]:
    """handler_id -> sanitized page, for every registered handler with one.

    Built once per process, like the handler registry itself - the Installed
    Plugins page already documents that changing wheels needs a restart. Each
    handler's page must come from its own package's bundle; ids a bundle
    documents beyond the package's registered handlers are ignored here (the
    producer gate rejects them at source).
    """
    from packages.core.step_handlers.registry import list_handler_types

    handlers_by_package: dict[str, list[str]] = {}
    for info in list_handler_types():
        package = info.handler_class.__module__.split(".", 1)[0]
        handlers_by_package.setdefault(package, []).append(info.handler_id)

    pages: dict[str, HandlerDocPage] = {}
    package_map: Mapping[str, list[str]] | None = None
    for package, handler_ids in sorted(handlers_by_package.items()):
        try:
            bundle = _load_bundle(package)
        except Exception:  # noqa: BLE001 - a bad bundle must never break the catalog
            logger.warning("Ignoring invalid plugin docs bundle in %s", package, exc_info=True)
            continue
        if not bundle:
            continue
        if package_map is None:
            try:
                package_map = packages_distributions()
            except Exception:  # noqa: BLE001 - attribution is best-effort
                package_map = {}
        distribution, dist_version = _distribution_of(package, package_map)
        for handler_id in handler_ids:
            page = bundle.get(handler_id)
            if page is None:
                continue
            pages[handler_id] = HandlerDocPage(
                handler_id=handler_id,
                markdown=sanitize_markdown(page),
                source_package=package,
                distribution=distribution,
                version=dist_version,
            )
    return pages


def get_handler_doc(handler_id: str) -> HandlerDocPage | None:
    """The sanitized documentation page for ``handler_id``, or ``None``."""
    return _pages_by_handler().get(handler_id)


def handler_ids_with_docs() -> frozenset[str]:
    """Registered handler ids whose installed wheel ships a documentation page."""
    return frozenset(_pages_by_handler())


def clear_cache() -> None:
    """Drop the process-lifetime cache (tests re-register handlers)."""
    _pages_by_handler.cache_clear()
