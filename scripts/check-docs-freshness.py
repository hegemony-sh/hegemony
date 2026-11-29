#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PR gate: sources mapped in docs/docs-map.yaml must not change without docs.

For each mapped entry (UI route or subsystem), a diff that touches the entry's
watched sources but none of its mapped docs is a violation. Overridable per PR
with the ``docs-not-needed`` label (delivered via the
``HEGEMONY_DOCS_OVERRIDE_LABEL`` env var) or a ``Docs-Not-Needed: <reason>``
commit-message trailer; overrides are printed so skips stay on the record.

See ``docs/development/documentation-system.md`` (Pillar 2).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.docs_gen.docs_map import (  # noqa: E402
    MappedEntry,
    iter_entries,
    load_docs_map,
    matches_any,
)

TRAILER_RE = re.compile(r"^Docs-Not-Needed:\s*(?P<reason>\S.*)$", re.MULTILINE)
MAX_LISTED_FILES = 5


@dataclass(frozen=True)
class Violation:
    """A mapped entry whose watched sources changed without its docs."""

    entry: MappedEntry
    changed: tuple[str, ...]


def find_violations(entries: list[MappedEntry], changed_paths: list[str]) -> list[Violation]:
    """Pure core: compute violations for a diff set (unit-tested directly)."""
    violations: list[Violation] = []
    changed_set = set(changed_paths)
    for entry in entries:
        if entry.opted_out:
            continue
        touched = tuple(sorted(p for p in changed_set if matches_any(p, entry.watch)))
        if not touched:
            continue
        if any(doc in changed_set for doc in entry.docs):
            continue
        violations.append(Violation(entry=entry, changed=touched))
    return violations


def _git_lines(*args: str) -> list[str]:
    out = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.splitlines() if line]


def find_trailer_override(base: str) -> str | None:
    """Return the first ``Docs-Not-Needed:`` trailer reason in base..HEAD, if any."""
    messages = subprocess.run(
        ["git", "log", "--format=%B", f"{base}..HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    match = TRAILER_RE.search(messages)
    return match.group("reason").strip() if match else None


def _print_violation(violation: Violation) -> None:
    entry = violation.entry
    listed = ", ".join(violation.changed[:MAX_LISTED_FILES])
    if len(violation.changed) > MAX_LISTED_FILES:
        listed += f" (+{len(violation.changed) - MAX_LISTED_FILES} more)"
    docs = ", ".join(entry.docs)
    print(f"\n{entry.key}", file=sys.stderr)
    print(f"  changed sources: {listed}", file=sys.stderr)
    print(f"  mapped docs (unchanged): {docs}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run the freshness gate; returns a process exit code."""
    parser = argparse.ArgumentParser(description="Docs freshness gate (docs/docs-map.yaml).")
    parser.add_argument("--base", required=True, help="Base commit SHA/ref of the PR.")
    args = parser.parse_args(argv)

    changed = _git_lines("diff", "--name-only", f"{args.base}...HEAD")
    violations = find_violations(iter_entries(load_docs_map()), changed)
    if not violations:
        print("✓ docs freshness: no mapped sources changed without their docs")
        return 0

    label_override = os.environ.get("HEGEMONY_DOCS_OVERRIDE_LABEL", "").lower() == "true"
    trailer_reason = find_trailer_override(args.base)
    if label_override or trailer_reason:
        how = (
            "PR label 'docs-not-needed'"
            if label_override
            else f"commit trailer 'Docs-Not-Needed: {trailer_reason}'"
        )
        print(f"::notice::docs freshness gate overridden via {how}; skipped entries:")
        for violation in violations:
            print(f"::notice::  {violation.entry.key} -> {', '.join(violation.entry.docs)}")
        return 0

    print(
        "::error::Mapped sources changed but their docs did not "
        f"({len(violations)} entr{'y' if len(violations) == 1 else 'ies'}).",
        file=sys.stderr,
    )
    for violation in violations:
        _print_violation(violation)
    print(
        "\nFix one of these ways:\n"
        "  1. Update the mapped doc(s) in this PR, or\n"
        "  2. Narrow the 'watch' globs in docs/docs-map.yaml if these sources "
        "genuinely do not affect the doc, or\n"
        "  3. Override honestly: add the 'docs-not-needed' PR label, or a "
        "'Docs-Not-Needed: <reason>' commit trailer.\n"
        "See docs/development/documentation-system.md.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
