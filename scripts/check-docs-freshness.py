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

Two kinds of change to a watched file are not a reason to touch its docs and
are left out before the check, each printed so the skip stays on the record:

- a workflow or action whose only changed lines are ``uses:`` pins moved to
  another commit SHA of the same action (Renovate's digest updates);
- a lockfile (``uv.lock``, ``package-lock.json``) whose packages and dependency
  links are the same before and after, only versions, hashes and URLs moved
  (Dependabot's and Renovate's version bumps). The docs quote counts drawn
  from the lockfiles' structure, which such a change cannot move.

A change that adds or removes a package, a dependency link or a marker, or
touches any other line, is checked as before.

See ``docs/development/documentation-system.md`` (Pillar 2).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

# A `uses:` line pinned to a full commit SHA, with an optional version comment.
USES_PIN_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<action>[^@\s]+)@[0-9a-f]{40}\s*(?:#.*)?$")
WORKFLOW_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml", ".github/actions/**")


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


def is_pin_only_diff(diff: str) -> bool:
    """True when a unified diff only moves ``uses:`` pins of the same actions.

    Every removed and added line must be a SHA-pinned ``uses:`` line, the two
    sides must name the same actions in the same order, and at least one line
    must change. Anything else (a new step, a changed input, a new action) is
    not a pin-only change.
    """
    removed: list[str] = []
    added: list[str] = []
    for line in diff.splitlines():
        if line.startswith(("---", "+++", "@@", "diff ", "index ")):
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    if not removed or len(removed) != len(added):
        return False
    for old, new in zip(removed, added, strict=True):
        old_match, new_match = USES_PIN_RE.match(old), USES_PIN_RE.match(new)
        if old_match is None or new_match is None:
            return False
        if old_match.group("action") != new_match.group("action"):
            return False
    return True


def uv_lock_structure(text: str) -> frozenset[tuple[Any, ...]]:
    """Packages and dependency links of a uv.lock, without versions or hashes."""
    data = tomllib.loads(text)
    shape: set[tuple[Any, ...]] = set()
    for package in data.get("package", []):
        name = package.get("name")
        source = tuple(sorted(package.get("source", {})))
        shape.add(("package", name, source, "version" in package))
        groups: list[tuple[str, list[dict[str, Any]]]] = [
            ("dependencies", package.get("dependencies", []))
        ]
        for key in ("optional-dependencies", "dev-dependencies"):
            for group, deps in package.get(key, {}).items():
                groups.append((f"{key}:{group}", deps))
        for group, deps in groups:
            for dep in deps:
                extras = tuple(sorted(dep.get("extra", [])))
                shape.add(("edge", name, group, dep.get("name"), dep.get("marker"), extras))
    for key in ("requires-python", "resolution-markers", "manifest"):
        if key in data:
            shape.add(("top", key, json.dumps(data[key], sort_keys=True)))
    return frozenset(shape)


NPM_FLAGS = ("dev", "optional", "devOptional", "peer", "license", "bundled", "inBundle")
NPM_EDGES = ("dependencies", "optionalDependencies", "peerDependencies", "devDependencies")


def npm_lock_structure(text: str) -> frozenset[tuple[Any, ...]]:
    """Packages and dependency links of a package-lock.json, without versions."""
    data = json.loads(text)
    shape: set[tuple[Any, ...]] = set()
    for path, package in data.get("packages", {}).items():
        flags = tuple((flag, json.dumps(package.get(flag), sort_keys=True)) for flag in NPM_FLAGS)
        shape.add(("package", path, flags, "version" in package))
        for kind in NPM_EDGES:
            for dep in package.get(kind, {}):
                shape.add(("edge", path, kind, dep))
    return frozenset(shape)


LOCKFILE_STRUCTURE = {
    "uv.lock": uv_lock_structure,
    "package-lock.json": npm_lock_structure,
}


def is_cosmetic_change(path: str, base_text: str | None, head_text: str | None, diff: str) -> bool:
    """True when a change to ``path`` cannot bear on any doc (see module docstring)."""
    if base_text is None or head_text is None:
        return False  # added or deleted
    if matches_any(path, WORKFLOW_GLOBS):
        return is_pin_only_diff(diff)
    structure = LOCKFILE_STRUCTURE.get(Path(path).name)
    if structure is None:
        return False
    try:
        return structure(base_text) == structure(head_text)
    except (ValueError, tomllib.TOMLDecodeError):
        return False


def _git_show(rev: str, path: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{rev}:{path}"], cwd=REPO_ROOT, capture_output=True, text=True
    )
    return result.stdout if result.returncode == 0 else None


def find_cosmetic_changes(base: str, changed_paths: list[str]) -> list[str]:
    """The changed paths whose change is cosmetic for the docs, base...HEAD."""
    merge_base = _git_lines("merge-base", base, "HEAD")[0]
    cosmetic: list[str] = []
    for path in changed_paths:
        if not (matches_any(path, WORKFLOW_GLOBS) or Path(path).name in LOCKFILE_STRUCTURE):
            continue
        diff = subprocess.run(
            ["git", "diff", "-U0", f"{merge_base}..HEAD", "--", path],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        if is_cosmetic_change(path, _git_show(merge_base, path), _git_show("HEAD", path), diff):
            cosmetic.append(path)
    return cosmetic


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
    cosmetic = find_cosmetic_changes(args.base, changed)
    for path in cosmetic:
        print(f"::notice::docs freshness: {path} changed only pins or versions; not checked")
    changed = [path for path in changed if path not in cosmetic]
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
