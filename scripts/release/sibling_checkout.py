# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Put the four plugin checkouts beside this repository at their pinned commits.

``uv sync`` installs the plugin repositories from ``../<repo>``, and the
lockfile, the version floors and the release manifest are all checked against
the commits in ``.github/plugin-pins.json``. A checkout at its default branch
is usually ahead of the pin, and then those checks fail. This does what CI's
``checkout-siblings`` action does, for a local clone: clone a missing
repository, fetch the pinned commit, and check it out detached.

A checkout with uncommitted changes is left alone and reported, so a
contributor working on a plugin never loses work.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from scripts.release.pins import PINS_RELATIVE_PATH, REPO_ROOT, Pin, ReleaseTrainError, load_pins

GITHUB_ORG_URL = "https://github.com/hegemony-sh"

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


#: Variables that point git at a repository. Set in the caller (a git hook
#: sets them), they would override ``git -C <sibling>`` and act on this one.
_GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


def git_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """``environ`` (default: this process's) without the git repository-location variables."""
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items() if key not in _GIT_LOCATION_VARS}


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False, env=git_env())


def plan(pin: Pin, root: Path) -> list[list[str]]:
    """The git commands that put ``../<repo>`` at the pinned commit."""
    target = root.parent / pin.repo
    commands: list[list[str]] = []
    if not (target / ".git").exists():
        commands.append(["git", "clone", "-q", f"{GITHUB_ORG_URL}/{pin.repo}.git", str(target)])
    commands.append(["git", "-C", str(target), "fetch", "-q", "origin", pin.commit])
    commands.append(["git", "-C", str(target), "checkout", "-q", "--detach", pin.commit])
    return commands


def is_dirty(target: Path, run: Runner = _run) -> bool:
    """Whether the checkout has uncommitted changes (a missing one has none)."""
    if not (target / ".git").exists():
        return False
    status = run(["git", "-C", str(target), "status", "--porcelain"])
    return bool(status.stdout.strip())


def checkout(
    pins: Sequence[Pin], root: Path, *, dry_run: bool = False, run: Runner = _run
) -> list[str]:
    """Check each sibling out at its pin; return the problems, empty when all went well."""
    problems: list[str] = []
    for pin in pins:
        target = root.parent / pin.repo
        if is_dirty(target, run):
            problems.append(f"{pin.repo}: has uncommitted changes, left as it is")
            continue
        for command in plan(pin, root):
            if dry_run:
                print(" ".join(command))
                continue
            result = run(command)
            if result.returncode != 0:
                problems.append(
                    f"{pin.repo}: {' '.join(command[3:])} failed: {result.stderr.strip()}"
                )
                break
        else:
            if not dry_run:
                print(f"{pin.repo}: at {pin.ref} ({pin.short_commit})")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """Check every pinned sibling out; exit 1 if any could not be."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the git commands only")
    args = parser.parse_args(argv)
    try:
        pins = load_pins(REPO_ROOT / PINS_RELATIVE_PATH)
    except ReleaseTrainError as exc:
        print(exc, file=sys.stderr)
        return 1
    problems = checkout(pins, REPO_ROOT, dry_run=args.dry_run)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0
