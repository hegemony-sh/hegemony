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
- a Dockerfile or compose file whose only changed text is image digests
  (``sha256:...`` after the ``@`` of an image reference, or in an ``ARG`` such
  a reference uses) moved to another digest, the image names and tags unchanged
  (Renovate's digest updates of base and service images);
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
from collections.abc import Callable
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
USES_PIN_RE = re.compile(
    r"^(?P<head>\s*(?:-\s*)?uses:\s*(?P<quote>[\"']?)[^@\s\"']+)@[0-9a-f]{40}(?P=quote)\s*(?:#.*)?$"
)
# Source keys that name where a local package lives. A registry URL or a git
# revision moves with a version bump; a local path does not.
LOCAL_SOURCE_KEYS = frozenset({"editable", "virtual", "path", "directory"})
WORKFLOW_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml", ".github/actions/**")
# Where an image reference sits: the Dockerfile syntax directive, `FROM`,
# `COPY`/`ADD --from=`, a `RUN --mount=...from=`, and a compose `image:` key.
# Each pattern captures the reference alone (group `ref`), so the rest of the
# line (a RUN command, a comment) never counts. A sha256 anywhere else (a
# checksum in a RUN line, a compose environment value) stays in the compared
# text, so changing it is not digest-only.
IMAGE_REF_RES = (
    re.compile(r"^(\s*#\s*syntax\s*=\s*)(?P<ref>\S+)", re.IGNORECASE),
    re.compile(r"^(\s*FROM\s+(?:--\S+\s+)*)(?P<ref>\S+)", re.IGNORECASE),
    re.compile(r"^(\s*(?:COPY|ADD)\s+(?:--\S+\s+)*?--from=)(?P<ref>[^\s,]+)", re.IGNORECASE),
)
# A YAML mapping key and its indent. A compose file's image is the `image:`
# key of a service, at the key path services -> <service> -> image; an `image`
# key anywhere else (an environment variable, a label) is not one.
YAML_KEY_RE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z0-9_.-]+)\s*:")
COMPOSE_IMAGE_RE = re.compile(r"^(\s*image\s*:\s*)(?P<ref>\S+)")
# A RUN instruction's options, the `--flag` words before its command: only a
# `--mount=...from=` among them names an image, never text in the command.
RUN_OPTIONS_RE = re.compile(r"^(?P<options>\s*RUN\s+(?:--\S+\s+)*)", re.IGNORECASE)
MOUNT_FROM_RE = re.compile(r"(--mount=\S*?\bfrom=)(?P<ref>[^\s,]+)")
# An image digest right after the image's `@`. Only the digest is blanked: the
# image name and tag around it stay in the compared text, so a new image or tag
# is still a change.
IMAGE_DIGEST_RE = re.compile(r"(?<=@)sha256:[0-9a-f]{64}\b")
# An ARG used as an image reference's digest (`FROM x@${NAME}`).
ARG_USE_RE = re.compile(r"@\$\{?([A-Za-z_][A-Za-z0-9_]*)")
# A digest held in an ARG (`ARG X_DIGEST=sha256:...`). It counts as an image
# digest only when an image reference in the same file uses it.
ARG_DIGEST_RE = re.compile(r"^(\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=)sha256:[0-9a-f]{64}\b", re.M)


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


def _blank_pins(text: str) -> str:
    """The text with every SHA pin of a ``uses:`` line, and its comment, blanked."""
    return "\n".join(USES_PIN_RE.sub(r"\g<head>@<pin>", line) for line in text.splitlines())


def is_pin_only_change(base_text: str, head_text: str) -> bool:
    """True when two versions of a workflow differ only in ``uses:`` SHA pins.

    The whole files are compared with every pin blanked, so each action keeps
    its place: moving a step to another job, adding or removing one, or
    swapping one action for another is not a pin-only change.
    """
    return base_text != head_text and _blank_pins(base_text) == _blank_pins(head_text)


def is_image_file(path: str) -> bool:
    """True for a Dockerfile or a compose file, the files that pin images."""
    name = Path(path).name
    if name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile"):
        return True
    return name.startswith(("docker-compose", "compose")) and name.endswith((".yml", ".yaml"))


def is_digest_only_change(base_text: str, head_text: str) -> bool:
    """True when two versions of a Dockerfile or compose file differ only in image digests.

    As with ``uses:`` pins, the whole files are compared with every digest
    blanked, so a changed image name, tag or any other line is not
    digest-only. Adding a digest to an image that had none is not either.
    """
    return base_text != head_text and _blank_image_digests(base_text) == (
        _blank_image_digests(head_text)
    )


def _blank_image_digests(text: str) -> str:
    """Blank the digests of image references, and of the ARGs those references use."""
    blank = "sha256:<digest>"
    used_args: set[str] = set()

    def blank_ref(match: re.Match[str]) -> str:
        ref = match.group("ref")
        used_args.update(ARG_USE_RE.findall(ref))
        return match.group(1) + IMAGE_DIGEST_RE.sub(blank, ref)

    lines = text.splitlines(keepends=True)
    key_path: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        for pattern in IMAGE_REF_RES:
            line = pattern.sub(blank_ref, line)
        key = YAML_KEY_RE.match(line)
        if key:
            indent = len(key.group("indent"))
            while key_path and key_path[-1][0] >= indent:
                key_path.pop()
            key_path.append((indent, key.group("key")))
            names = [name for _, name in key_path]
            if len(names) == 3 and names[0] == "services" and names[2] == "image":
                line = COMPOSE_IMAGE_RE.sub(blank_ref, line)
        run = RUN_OPTIONS_RE.match(line)
        if run:
            options = MOUNT_FROM_RE.sub(blank_ref, run.group("options"))
            line = options + line[run.end() :]
        lines[i] = line

    def blank_arg(match: re.Match[str]) -> str:
        return match.group(1) + blank if match.group(2) in used_args else match.group(0)

    return ARG_DIGEST_RE.sub(blank_arg, "".join(lines))


def _uv_source(package: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        sorted(
            (key, value if key in LOCAL_SOURCE_KEYS else None)
            for key, value in package.get("source", {}).items()
        )
    )


def uv_lock_structure(text: str) -> frozenset[tuple[Any, ...]]:
    """Packages and dependency links of a uv.lock, without versions or hashes."""
    data = tomllib.loads(text)
    shape: set[tuple[Any, ...]] = set()
    for package in data.get("package", []):
        name = package.get("name")
        shape.add(("package", name, _uv_source(package), "version" in package))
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
    versions: dict[Any, list[Any]] = {}
    for package in data.get("package", []):
        versions.setdefault(package.get("name"), []).append(package.get("version"))
    for name, seen in versions.items():
        shape.add(("versions", name, len(seen), len(set(seen))))
    for key in ("requires-python", "resolution-markers", "manifest"):
        if key in data:
            shape.add(("top", key, json.dumps(data[key], sort_keys=True)))
    return frozenset(shape)


UvLinks = dict[tuple[Any, ...], set[Any]]
# A locked package: version, source as written, source as uv_lock_structure
# sees it (registry and URL values dropped), and its links.
UvOwner = tuple[Any, str, tuple[Any, ...], UvLinks]


def _uv_lock_links(text: str) -> tuple[dict[Any, set[Any]], dict[Any, list[UvOwner]]]:
    """The locked versions of each package, and each locked package's links.

    Links are kept per locked package, not per name, so two versions of one
    package keep their own links. Each link (group, dependency, marker,
    extras) maps to the versions it names: uv names one only when it locks
    several versions of that package.
    """
    data = tomllib.loads(text)
    locked: dict[Any, set[Any]] = {}
    owners: dict[Any, list[UvOwner]] = {}
    for package in data.get("package", []):
        name, version = package.get("name"), package.get("version")
        locked.setdefault(name, set()).add(version)
        links: UvLinks = {}
        source = json.dumps(package.get("source"), sort_keys=True)
        owners.setdefault(name, []).append((version, source, _uv_source(package), links))
        groups = [("dependencies", package.get("dependencies", []))]
        for key in ("optional-dependencies", "dev-dependencies"):
            groups.extend((f"{key}:{group}", deps) for group, deps in package.get(key, {}).items())
        for group, deps in groups:
            for dep in deps:
                extras = tuple(sorted(dep.get("extra", [])))
                link = (group, dep.get("name"), dep.get("marker"), extras)
                targets = links.setdefault(link, set())
                if "version" in dep:
                    targets.add(dep["version"])
    return locked, owners


def _links_follow(
    before: UvLinks,
    after: UvLinks,
    base_locked: dict[Any, set[Any]],
    head_locked: dict[Any, set[Any]],
) -> bool:
    """True when ``after`` has the links of ``before``, each on its own package.

    A bump replaces the version a link names with one that was not locked
    before, so the link follows its package. A link that moves onto a version
    already locked, or off one that is still locked, now points at another
    package.
    """
    if before.keys() != after.keys():
        return False
    for link, old in before.items():
        new, dep = after[link], link[1]
        if any(version in base_locked.get(dep, set()) for version in new - old):
            return False
        if any(version in head_locked.get(dep, set()) for version in old - new):
            return False
    return True


def _take(owners: list[UvOwner], wanted: Callable[[UvOwner], bool]) -> UvOwner | None:
    """Remove and return the first owner ``wanted`` accepts, if any."""
    for owner in owners:
        if wanted(owner):
            owners.remove(owner)
            return owner
    return None


def uv_lock_retargeted(base_text: str, head_text: str) -> bool:
    """True when a locked package's links do not follow it across the change.

    Each locked version in base is paired with one in head: the same version
    and source first, then the same version from the same kind of source (an
    index URL that moved). The versions left over were bumped, and each pairs
    with any version left in head whose links follow it. Links swapped or
    moved between two versions of one package therefore count, while a bump
    that keeps its links does not, however it crosses the other versions.
    """
    base_locked, base_owners = _uv_lock_links(base_text)
    head_locked, head_owners = _uv_lock_links(head_text)

    def follows(before: UvOwner, after: UvOwner) -> bool:
        return _links_follow(before[3], after[3], base_locked, head_locked)

    for name in base_owners.keys() | head_owners.keys():
        gone, new = list(base_owners.get(name, [])), list(head_owners.get(name, []))
        if len(gone) != len(new):
            return True
        for same in (lambda o: (o[0], o[1]), lambda o: (o[0], o[2])):
            for owner in list(gone):
                match = _take(new, lambda o, owner=owner, same=same: same(o) == same(owner))
                if match is not None:
                    if not follows(owner, match):
                        return True
                    gone.remove(owner)
        for owner in gone:
            if _take(new, lambda other, owner=owner: follows(owner, other)) is None:
                return True
    return False


NPM_MARKER = "node_modules/"
# Every field scripts/sbom/npm_lock.py reads besides the version: flags,
# licence, workspace links, bundled packages and optional peers.
NPM_FLAGS = (
    "dev",
    "optional",
    "devOptional",
    "peer",
    "license",
    "bundled",
    "inBundle",
    "link",
    "bundleDependencies",
    "peerDependenciesMeta",
)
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
    # The SBOM merges copies of one package at one version into one component
    # (scripts/sbom/npm_lock.py), so which copies share a version is structure:
    # a bump that brings two copies to the same version changes the count.
    copies: dict[str, dict[Any, set[str]]] = {}
    for path, package in data.get("packages", {}).items():
        if NPM_MARKER in path:
            name = path.rsplit(NPM_MARKER, 1)[1]
            copies.setdefault(name, {}).setdefault(package.get("version"), set()).add(path)
    for name, by_version in copies.items():
        groups = frozenset(frozenset(paths) for paths in by_version.values())
        shape.add(("copies", name, groups))
    return frozenset(shape)


LOCKFILE_STRUCTURE = {
    "uv.lock": uv_lock_structure,
    "package-lock.json": npm_lock_structure,
}


def is_cosmetic_change(path: str, base_text: str | None, head_text: str | None) -> bool:
    """True when a change to ``path`` cannot bear on any doc (see module docstring)."""
    if base_text is None or head_text is None:
        return False  # added or deleted
    if matches_any(path, WORKFLOW_GLOBS):
        return is_pin_only_change(base_text, head_text)
    if is_image_file(path):
        return is_digest_only_change(base_text, head_text)
    structure = LOCKFILE_STRUCTURE.get(Path(path).name)
    if structure is None:
        return False
    try:
        if structure(base_text) != structure(head_text):
            return False
        return not (structure is uv_lock_structure and uv_lock_retargeted(base_text, head_text))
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
        if not (
            matches_any(path, WORKFLOW_GLOBS)
            or is_image_file(path)
            or Path(path).name in LOCKFILE_STRUCTURE
        ):
            continue
        if is_cosmetic_change(path, _git_show(merge_base, path), _git_show("HEAD", path)):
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
