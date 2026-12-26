# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Keep the ``hegemony-*`` version floors in ``pyproject.toml`` in step with the pins.

Each first-party plugin package is declared as ``hegemony-<pkg>>=X.Y.Z,<X.(Y+1).0``:
a floor at the version the platform was built against and a one-minor window
above it. uv resolves the packages from PyPI within those ranges, but a pin
can still move past one: Renovate bumps ``.github/plugin-pins.json`` without
touching ``pyproject.toml``, and ``task plugins:link`` (editable checkouts)
bypasses the ranges. This script is what makes a bump that crosses a floor
visible.

Two modes::

    python3 scripts/release/sync-plugin-floors.py           # rewrite the floors
    python3 scripts/release/sync-plugin-floors.py --check   # fail if a pin crosses one

``--check`` (``task release:manifest:check``, run by CI on every pull request)
fails when a pinned version falls outside its declared range, or when a range is
not a one-minor window. It does *not* fail merely because a floor sits below the
pinned version -- a patch release of a plugin lands green, as it should.

The rewrite raises (or lowers) every floor to the pinned version and sets the
window above it. ``uv.lock`` records the requirement strings too, so it has to
be refreshed afterwards, at the pinned versions: ``--lock`` (what
``task release:floors:sync`` runs) does both.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

from scripts.release.pins import (
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    ReleaseTrainError,
    Sibling,
    floor_violations,
    git_head,
    hegemony_requirements,
    load_pins,
    next_minor,
    normalize_name,
    pinned_versions,
    read_sibling,
)

#: A quoted requirement line in ``pyproject.toml``; the specifier is rewritten,
#: everything around it (indentation, extras, trailing comma, comment) is kept.
_FLOOR_LINE_RE = re.compile(
    r'^(?P<lead>\s*")(?P<name>hegemony-[A-Za-z0-9._-]+)(?P<extras>\[[^\]]*\])?'
    r'(?P<spec>\s*>=[^"]*)(?P<tail>".*)$'
)


LOCK_COMMAND = ("uv", "lock")


def load_siblings(root: Path) -> tuple[list[Sibling], list[str]]:
    """The siblings the pins name, with every reason one could not be trusted."""
    problems: list[str] = []
    siblings: list[Sibling] = []
    pins = load_pins(root / PINS_RELATIVE_PATH)
    for pin in pins:
        sibling_root = root.parent / pin.repo
        try:
            sibling = read_sibling(pin, sibling_root)
        except ReleaseTrainError as exc:
            problems.append(str(exc))
            continue
        head = git_head(sibling_root)
        if head != pin.commit:
            where = f"at {head[:12]}" if head else "not a git checkout"
            problems.append(
                f"{pin.repo}: the checkout at {sibling_root} is {where} but "
                f"{PINS_RELATIVE_PATH} pins {pin.short_commit}"
            )
            continue
        siblings.append(sibling)
    return siblings, problems


def rewrite_floors(text: str, pinned: dict[str, tuple[str, str]]) -> tuple[str, list[str]]:
    """``pyproject.toml`` with every known ``hegemony-*`` floor set to its pinned version.

    Returns the new text and one line per requirement that changed. Requirement
    lines naming a package the pins do not ship, or not written with a ``>=``
    floor, are left as they are: the check mode reports those.
    """
    changes: list[str] = []
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = _FLOOR_LINE_RE.match(line.rstrip("\r\n"))
        if match is None:
            continue
        pin = pinned.get(normalize_name(match.group("name")))
        if pin is None:
            continue
        version, _source = pin
        spec = f">={version},<{next_minor(version)}"
        if match.group("spec") == spec:
            continue
        newline = line[len(line.rstrip("\r\n")) :]
        lines[index] = (
            f"{match.group('lead')}{match.group('name')}{match.group('extras') or ''}"
            f"{spec}{match.group('tail')}{newline}"
        )
        changes.append(f"{match.group('name')}{match.group('spec')} -> {match.group('name')}{spec}")
    return "".join(lines), changes


def check_floors(pyproject: Path, pinned: dict[str, tuple[str, str]]) -> list[str]:
    """Every way the floors disagree with the pins, or depart from the window shape."""
    problems = floor_violations(pyproject, pinned)
    for where, requirement in hegemony_requirements(pyproject):
        if not requirement.is_one_minor_window():
            problems.append(
                f"{pyproject.name} [{where}] {requirement.raw!r} is not a one-minor window "
                "(>=X.Y.Z,<X.(Y+1).0)"
            )
    return problems


#: The one package index the pinned plugin packages may come from. uv records a
#: package from PyPI as ``source = { registry = "https://pypi.org/simple" }``.
PYPI_INDEX = "https://pypi.org/simple"


def lock_mismatches(lock: Path, pinned: dict[str, tuple[str, str]]) -> list[str]:
    """Every pinned package ``uv.lock`` does not take from PyPI at the pinned version.

    The images install what ``uv.lock`` records, so the lock is what a release
    ships: a re-lock that picked a newer patch from PyPI than the pinned plugin
    release, or a package left on a local path, would ship something other than
    what ``hegemony-release.json`` names. So would a package from another index,
    which the threat model (TB8) does not cover. Packages the lock does not
    contain are not checked here (an optional plugin is not a platform dependency).
    """
    if not lock.is_file():
        return []
    packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
    problems: list[str] = []
    for package in packages:
        key = normalize_name(str(package.get("name", "")))
        if key not in pinned:
            continue
        version, source = pinned[key]
        registry = package.get("source", {}).get("registry")
        if registry is None:
            problems.append(f"{lock.name}: {key} is not taken from a package index ({source})")
        elif str(registry).rstrip("/") != PYPI_INDEX:
            problems.append(
                f"{lock.name}: {key} comes from {registry}, not from PyPI ({PYPI_INDEX}) ({source})"
            )
        elif package.get("version") != version:
            problems.append(
                f"{lock.name}: {key} {package.get('version')} differs from the pinned {version} "
                f"({source})"
            )
    return problems


def lock_command(siblings: Sequence[Sibling]) -> tuple[str, ...]:
    """``uv lock``, holding every package of every pinned release to its version.

    A floor admits every patch release in its window, and ``uv lock`` alone
    keeps whatever the lock already holds while it still fits, or takes the
    newest release once it does not. Naming the exact version moves the lock to
    the release the pin describes, no older and no newer, which is what
    ``release:manifest:check`` then requires. All pinned siblings are named,
    not only the one being bumped: the floor sync refreshes every pin's floors,
    and a Renovate branch moves several pins at once. A package the lock did not
    hold yet (a wheel just declared) is held the same way, and uv ignores a
    named package that nothing requires.
    """
    upgrades: list[str] = []
    for sibling in siblings:
        for package in sibling.all_packages:
            upgrades += ["--upgrade-package", f"{package.name}=={package.version}"]
    return (*LOCK_COMMAND, *upgrades)


def main(argv: list[str] | None = None) -> int:
    """Rewrite the floors, or with ``--check`` report the pins that cross one."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--check", action="store_true", help="report, change nothing")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="platform repository root")
    parser.add_argument(
        "--lock",
        action="store_true",
        help="after the rewrite, refresh uv.lock to the pinned versions",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    pyproject = root / "pyproject.toml"

    try:
        siblings, problems = load_siblings(root)
        pinned = pinned_versions(siblings)
        if args.check:
            problems.extend(check_floors(pyproject, pinned))
            problems.extend(lock_mismatches(root / "uv.lock", pinned))
    except ReleaseTrainError as exc:
        problems = [str(exc)]
    if problems:
        # A sibling that is missing or not at its pinned commit reports versions
        # that are not the pinned ones, so neither mode can proceed from it.
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        if args.check:
            print(
                "version floors: run `task release:floors:sync` to move them to the pinned "
                "versions (and refresh uv.lock)",
                file=sys.stderr,
            )
        return 1
    if args.check:
        print(
            "✓ pyproject.toml version floors admit every pinned plugin version, and "
            f"uv.lock takes each from PyPI at that version ({len(pinned)} packages)"
        )
        return 0

    rewritten, changes = rewrite_floors(pyproject.read_text(encoding="utf-8"), pinned)
    if changes:
        pyproject.write_text(rewritten, encoding="utf-8")
        for change in changes:
            print(change)
        refresh = "refreshing uv.lock" if args.lock else "run `uv lock` to refresh uv.lock"
        print(f"rewrote {len(changes)} floor(s) in {pyproject}; {refresh}")
    else:
        print("pyproject.toml version floors already match the pinned versions")
    # Whatever is still wrong is a requirement the rewrite cannot touch: a
    # package no pinned sibling ships, or a floor not written with `>=`.
    leftovers = check_floors(pyproject, pinned)
    for problem in leftovers:
        print(f"error: {problem}", file=sys.stderr)
    if leftovers:
        return 1
    if args.lock:
        # Plain `uv lock` keeps a newer patch the window still admits, which
        # `--check` then reports; the lock is held to each pinned version.
        return subprocess.run(lock_command(siblings), cwd=root, check=False).returncode
    return 0
