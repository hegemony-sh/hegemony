#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Verify that local documentation links resolve to files in the repository.

Checks two classes of references:

1. Relative links in tracked Markdown files: ``[text](path/to/file.md)``.
    External URLs, mailto links, and pure anchors are ignored.
2. ``docs/**/*.md`` paths mentioned in sources (docstrings, comments, config
    strings routinely point readers at docs; those pointers go stale when
    docs move). Python files are scanned under apps/ and packages/ only
    (tests embed fake docs paths as fixtures); TypeScript, JSON, YAML, TOML,
    and Markdown files are scanned repo-wide. Only repo-root-relative
    mentions count - a path qualified by another repository (for example
    ``hegemony-demo/docs/walkthrough.md``) is ignored.

Exits non-zero and lists every broken reference.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

MARKDOWN_LINK_RE = re.compile(
    r"\[[^\]]*\]\((?P<target><[^>]+>|[^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\)"
)
SOURCE_DOC_REF_RE = re.compile(r"(?<![\w/])docs/[\w./-]+\.md")
SKIP_PREFIXES = ("http://", "https://", "mailto:", "#")
PY_SCAN_PREFIXES = ("apps", "packages")
SOURCE_SCAN_SUFFIXES = (
    ".ts",
    ".tsx",
    ".mjs",
    ".json",
    ".jsonc",
    ".yaml",
    ".yml",
    ".toml",
    ".md",
    # Config templates and shell scripts cite docs pages too (.example covers
    # the committed *.env.example / *.ini.example templates).
    ".ini",
    ".sh",
    ".example",
)


def tracked_files(pattern: str) -> list[Path]:
    """Return the git-tracked files matching ``pattern``, as absolute paths."""
    out = subprocess.run(
        ["git", "ls-files", pattern],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [REPO_ROOT / line for line in out.splitlines() if line]


def _resolve_within_repo(path: Path) -> Path | None:
    resolved = path.resolve()
    if not resolved.is_relative_to(REPO_ROOT):
        return None
    return resolved


def _normalize_markdown_link_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">"):
        return target[1:-1].strip()
    return target


def check_markdown_links() -> list[str]:
    """Check that every relative link in tracked Markdown resolves to a file."""
    errors: list[str] = []
    for md_file in tracked_files("*.md"):
        # The generated per-page help copies live in a flattened directory,
        # so their relative links (valid in their docs/ sources, which this
        # scan checks in place) do not resolve from there by design.
        if str(md_file.relative_to(REPO_ROOT)).startswith("apps/ui/src/generated/help/"):
            continue
        text = md_file.read_text(encoding="utf-8")
        for match in MARKDOWN_LINK_RE.finditer(text):
            target = _normalize_markdown_link_target(match.group("target"))
            if target.startswith(SKIP_PREFIXES):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = _resolve_within_repo(md_file.parent / path_part)
            if resolved is None or not resolved.exists():
                rel = md_file.relative_to(REPO_ROOT)
                errors.append(f"{rel}: broken link -> {target}")
    return errors


def check_source_doc_refs() -> list[str]:
    """Check that ``docs/*.md`` paths cited in tracked source files exist."""
    errors: list[str] = []
    for source_file in tracked_files("*"):
        rel = source_file.relative_to(REPO_ROOT)
        if rel.suffix == ".py":
            if rel.parts[0] not in PY_SCAN_PREFIXES:
                continue
        elif rel.suffix not in SOURCE_SCAN_SUFFIXES:
            continue
        text = source_file.read_text(encoding="utf-8")
        for match in SOURCE_DOC_REF_RE.finditer(text):
            target = match.group(0)
            resolved = _resolve_within_repo(REPO_ROOT / target)
            if resolved is None or not resolved.exists():
                errors.append(f"{rel}: references missing doc -> {target}")
    return errors


def main() -> int:
    """Run both checks and report broken references; exit 1 if any."""
    errors = check_markdown_links() + check_source_doc_refs()
    if errors:
        print("Broken documentation references found:", file=sys.stderr)
        for error in sorted(errors):
            print(f"  {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
