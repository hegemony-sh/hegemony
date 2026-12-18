# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every pinned plugin's dependencies have a wheel for the images' Python.

An operator installs a plugin wheel the images do not bundle (the 1Password
secret backend, for one) together with its dependencies, as wheels: an
offline install builds nothing, and the images carry no
compiler. So a dependency without a wheel for the images' Python cannot be
installed at all. Nothing else in CI sees this: the images install only what
``uv.lock`` records, and the plugin repositories test on their own Python
versions. Moving the images to a Python release a plugin dependency has no
wheel for therefore went unnoticed until an operator's upgrade refused it.

This check resolves, for each pinned plugin repository, the locked runtime
dependencies of all its packages (``uv export --no-dev --all-packages
--all-extras``, workspace members left out) with wheels only, for the Python
version the api, worker and scheduler images run and their platform. It runs
on a pull request that moves a pin or the images' Python, and in the release
gate.

A dependency that has no such wheel yet, and that has a documented way round,
is listed in ``EXCEPTIONS`` with the reason. An exception that is no longer
needed fails the check too, so it cannot outlive the gap it covers.

Needs ``uv`` on ``PATH``, the sibling checkouts at the pinned commits, and
access to the package index.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from scripts.release.pins import (
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    Pin,
    ReleaseTrainError,
    git_head,
    load_pins,
    normalize_name,
)

#: The images whose Python the plugins load into: each must install the same one.
DOCKERFILES = (
    "deploy/compose/Dockerfile.api",
    "deploy/compose/Dockerfile.worker",
    "deploy/compose/Dockerfile.scheduler",
)

#: The images' platform as uv names it. They are built for amd64 only, on the
#: Debian of the ``python:X.Y-slim`` base (glibc 2.41 in trixie); 2.40 is the
#: newest manylinux uv offers, and a wheel for an older glibc installs as well.
PLATFORM = "x86_64-manylinux_2_40"

#: (repository, distribution) -> why it may lack a wheel for now. Each needs a
#: way round written down for operators, and goes once the wheel exists.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("hegemony-secret-plugins", "onepassword-sdk"): (
        "onepassword-sdk publishes one wheel per CPython version and none yet for 3.14. "
        "Its native library is loaded with ctypes and does not depend on the Python version, "
        "so a CPython wheel of it retagged cp314-none works; plugins/secret_1password/README.md in "
        "hegemony-secret-plugins gives the steps. Remove this entry once onepassword-sdk "
        "ships a wheel for the images' Python."
    ),
    ("hegemony-step-plugins", "pyeapi"): (
        "pyeapi, which NAPALM imports for its EOS driver, publishes only an sdist. It is "
        "pure Python: the api and worker images build it while they install (they are "
        "online then), and an offline install takes a wheel built beforehand on any machine "
        "with `pip wheel --no-deps pyeapi==<locked version>` (py3-none-any); "
        "docs/guides/plugins.md gives the steps. Remove this entry once pyeapi ships a wheel."
    ),
}

_FROM_PYTHON = re.compile(r"^FROM\s+python:(\d+\.\d+)[-@:\s]", re.MULTILINE)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")
#: How uv reports a distribution that has no wheel for the target, as opposed
#: to a failure to reach or read the index.
_NO_WHEEL = re.compile(
    r"has no (?:usable )?wheels|has no wheels with a matching|Wheels are required for"
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


def image_python(root: Path = REPO_ROOT) -> str:
    """The ``X.Y`` Python version every plugin-loading image is built on."""
    versions: dict[str, set[str]] = {}
    for relative in DOCKERFILES:
        path = root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ReleaseTrainError(f"{relative}: missing") from exc
        found = set(_FROM_PYTHON.findall(text))
        if not found:
            raise ReleaseTrainError(f"{relative}: no 'FROM python:X.Y-...' line")
        versions[relative] = found
    every = set().union(*versions.values())
    if len(every) != 1:
        listed = "; ".join(f"{name}: {', '.join(sorted(v))}" for name, v in versions.items())
        raise ReleaseTrainError(f"the images disagree about their Python version: {listed}")
    return every.pop()


def locked_requirements(checkout: Path, run: Runner = subprocess.run) -> list[str]:
    """The exact third-party runtime requirements of every package in a checkout."""
    result = run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--all-packages",
            "--all-extras",
            "--no-emit-workspace",
            "--no-hashes",
            "--no-header",
            "--no-annotate",
            "--quiet",
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ReleaseTrainError(f"{checkout.name}: uv export failed:\n{result.stderr.strip()}")
    lines = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "-")):
            lines.append(line)
    return lines


def requirement_name(line: str) -> str:
    """The normalized distribution name a requirement line names."""
    match = _NAME.match(line)
    if match is None:
        raise ReleaseTrainError(f"unreadable requirement line: {line!r}")
    return normalize_name(match.group(0))


def wheel_gap(lines: Sequence[str], python: str, run: Runner = subprocess.run) -> str | None:
    """Resolve exact requirements with wheels only; return uv's reason, or None."""
    if not lines:
        return None
    result = run(
        [
            "uv",
            "pip",
            "compile",
            "-",
            "--no-config",
            "--no-deps",
            "--only-binary",
            ":all:",
            "--python-version",
            python,
            "--python-platform",
            PLATFORM,
            "--no-header",
            "--quiet",
            # No --output-file: uv writes one by renaming a temporary file over
            # it, which replaces /dev/null itself for root and fails for others.
            # The resolution goes to stdout, captured and dropped.
        ],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    return None if result.returncode == 0 else (result.stderr.strip() or "uv pip compile failed")


def check(
    pins: Sequence[Pin],
    siblings: Path,
    python: str,
    run: Runner = subprocess.run,
    exceptions: dict[tuple[str, str], str] | None = None,
) -> list[str]:
    """Return every problem found across the pinned repositories."""
    exceptions = EXCEPTIONS if exceptions is None else exceptions
    problems: list[str] = []
    known = {pin.repo for pin in pins}
    for repo, name in sorted(exceptions):
        if repo not in known:
            problems.append(
                f"{repo}: exception for {name}, but no such repository is pinned; remove it"
            )
    for pin in pins:
        checkout = siblings / pin.repo
        head = git_head(checkout)
        if head != pin.commit:
            where = f"at {head[:12]}" if head else "not a git checkout"
            problems.append(
                f"{pin.repo}: {checkout} is {where}, not the pinned {pin.short_commit} "
                f"({pin.ref}); run `task siblings:checkout`"
            )
            continue
        try:
            lines = locked_requirements(checkout, run)
        except ReleaseTrainError as exc:
            problems.append(str(exc))
            continue
        excepted = {name for repo, name in exceptions if repo == pin.repo}
        kept = [line for line in lines if requirement_name(line) not in excepted]
        gap = wheel_gap(kept, python, run)
        if gap:
            problems.append(
                f"{pin.repo} ({pin.ref}): a dependency has no wheel for Python {python} "
                f"on {PLATFORM}, so operators cannot install it into the images:\n{gap}"
            )
        # A lock can pin one distribution more than once, each line under its
        # own environment marker; uv picks the line that applies to the target.
        pinned: dict[str, list[str]] = {}
        for line in lines:
            pinned.setdefault(requirement_name(line), []).append(line)
        for name in sorted(excepted):
            these = pinned.get(name)
            if not these:
                problems.append(
                    f"{pin.repo}: exception for {name}, which {pin.ref} no longer depends on; remove it"
                )
                continue
            reason = wheel_gap(these, python, run)
            if reason is None:
                problems.append(
                    f"{pin.repo}: {'; '.join(these)} now has a wheel for Python {python}; remove its "
                    "exception and the workaround documented for it"
                )
            elif not _NO_WHEEL.search(reason):
                # Only a confirmed missing wheel keeps an exception; a resolver or
                # index failure proves nothing either way.
                problems.append(f"{pin.repo}: could not check the exception for {name}:\n{reason}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--pins", type=Path, default=REPO_ROOT / PINS_RELATIVE_PATH)
    parser.add_argument("--siblings", type=Path, default=REPO_ROOT.parent)
    parser.add_argument(
        "--python",
        help="check this X.Y Python version instead of the images' (to try a move ahead of time)",
    )
    args = parser.parse_args(argv)
    try:
        python = args.python or image_python()
        problems = check(load_pins(args.pins), args.siblings, python)
    except ReleaseTrainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    print(f"Every pinned plugin dependency has a wheel for Python {python} on {PLATFORM}.")
    return 0
