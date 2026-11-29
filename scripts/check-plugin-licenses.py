#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hold the first-party plugin repositories to the platform's licence process.

The platform ships the plugin repositories it pins in ``.github/plugin-pins.json``:
their wheels are installed into the published images. Their Python dependencies
are already under ``task py:licenses:check``, which scans the installed
environment, siblings included. What that gate cannot see, per pinned checkout:

* **Their own code's licences.** Every text in a plugin repository's
  ``LICENSES/`` must be one the project licenses its own code under:
  AGPL-3.0-or-later, and MIT for the few files that run inside a third-party
  GPL program (see LICENSING.md). Anything else fails here, before a pin can
  move to it. The CC-BY-4.0 text for Contributor Covenant is allowed only
  for CODE_OF_CONDUCT.md, never for code or package metadata.
* **Their container images.** A plugin repository that builds images under
  ``images/`` publishes them, or points its steps at them, and must carry its
  own licence gate, ``scripts/check_image_licenses.py``, which reviews every
  image, OS package, Python package and collection those images use and every
  image its steps pull by default. This script runs that gate against the
  pinned checkout, so a pin can only move to a release whose images passed it.

Stdlib only; needs the sibling checkouts (``../<name>``, as the
``checkout-siblings`` action lays them out), not an installed environment.

Usage:
    python3 scripts/check-plugin-licenses.py
    python3 scripts/check-plugin-licenses.py --strict     # pass --strict to each gate
    python3 scripts/check-plugin-licenses.py --siblings DIR --pins FILE
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: The licences first-party plugin code may be under. AGPL-3.0-or-later is the
#: project licence; MIT is for a file that runs inside a third-party GPL program
#: and is copied there on its own (LICENSING.md).
FIRST_PARTY_LICENCES = {"AGPL-3.0-or-later", "MIT"}

#: Plugin repositories whose pinned release builds images but predates their
#: licence gate, keyed to the pinned ref the allowance is for. It applies only
#: while ``.github/plugin-pins.json`` pins exactly that ref; once the pin moves,
#: this script fails until the entry is removed, so the gate cannot stay skipped.
ALLOW_MISSING_GATE: dict[str, str] = {}

GATE = Path("scripts") / "check_image_licenses.py"


def check_conduct_licence(checkout: Path) -> list[str]:
    """Allow CC-BY-4.0 only for the attributed Code of Conduct, not plugin code."""
    licence = "CC-BY-4.0"
    conduct = checkout / "CODE_OF_CONDUCT.md"
    # REUSE-IgnoreStart
    header = re.compile(r"^\s*(?:(?:#|//|/\*|\*)\s*)?SPDX-License-Identifier:\s*(.+)$", re.M)
    # REUSE-IgnoreEnd
    if not conduct.is_file() or header.findall(conduct.read_text(encoding="utf-8")) != [licence]:
        return ["CC-BY-4.0 requires CODE_OF_CONDUCT.md with its own CC-BY-4.0 SPDX header"]

    # Git excludes local environments/build output; temporary test fixtures can
    # be plain directories. Include untracked, non-ignored files for local checks.
    listed = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    paths = (
        (checkout / name for name in listed.stdout.split("\0") if name)
        if listed.returncode == 0
        else checkout.rglob("*")
    )
    failures = []
    for path in paths:
        if not path.is_file() or path == conduct or path.parent == checkout / "LICENSES":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        relative = path.relative_to(checkout)
        if any(licence in expression for expression in header.findall(text)):
            failures.append(f"{relative}: CC-BY-4.0 is reserved for CODE_OF_CONDUCT.md")
        if path.name == "pyproject.toml":
            declared = tomllib.loads(text).get("project", {}).get("license", "")
            if licence in str(declared):
                failures.append(f"{relative}: CC-BY-4.0 is not a plugin package licence")
        if path.name == "REUSE.toml":
            for annotation in tomllib.loads(text).get("annotations", []):
                if licence not in str(annotation.get("SPDX-License-Identifier", "")):
                    continue
                paths_annotated = annotation.get("path", [])
                if (
                    paths_annotated not in ("CODE_OF_CONDUCT.md", ["CODE_OF_CONDUCT.md"])
                    or path.parent != checkout
                ):
                    failures.append(
                        f"{relative}: CC-BY-4.0 annotation must cover only CODE_OF_CONDUCT.md"
                    )
    return failures


def check_repository(
    name: str, checkout: Path, *, allow_missing_gate: set[str], strict: bool
) -> tuple[list[str], list[str], str]:
    """``(failures, warnings, summary)`` for one pinned plugin repository."""
    failures: list[str] = []
    warnings: list[str] = []
    if not checkout.is_dir():
        return (
            [
                f"{name}: not checked out at {checkout}.\n"
                f"      Clone it next to this repository at its pinned ref, or run the\n"
                f"      checkout-siblings action, which CI does."
            ],
            [],
            "",
        )

    licences = {path.stem for path in (checkout / "LICENSES").glob("*.txt")}
    if not licences & FIRST_PARTY_LICENCES:
        failures.append(f"{name}: has no approved first-party code licence text in LICENSES/.")
    if "CC-BY-4.0" in licences:
        failures.extend(f"{name}: {problem}" for problem in check_conduct_licence(checkout))
    for licence in sorted(licences - FIRST_PARTY_LICENCES - {"CC-BY-4.0"}):
        failures.append(
            f"{name}: LICENSES/{licence}.txt is not a licence first-party code may use\n"
            f"      ({', '.join(sorted(FIRST_PARTY_LICENCES))}). Relicensing plugin code is a\n"
            f"      decision for LICENSING.md, not a pin bump."
        )

    gate = checkout / GATE
    dockerfiles = sorted(checkout.glob("images/*/Dockerfile"))
    if gate.exists():
        command = [sys.executable, str(gate), "--root", str(checkout)]
        if strict:
            command.append("--strict")
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        for line in result.stderr.splitlines():
            if line.startswith("warning: "):
                warnings.append(f"{name}: {line.removeprefix('warning: ')}")
        if result.returncode != 0:
            failures.append(
                f"{name}: its image licence gate failed at the pinned ref:\n"
                + "\n".join(f"      {line}" for line in result.stderr.strip().splitlines())
            )
            return failures, warnings, ""
        summary = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "passed"
        return failures, warnings, f"{name}: {', '.join(sorted(licences))}; {summary}"

    if dockerfiles:
        if name in allow_missing_gate:
            warnings.append(
                f"{name}: builds images ({', '.join(p.parent.name for p in dockerfiles)}) "
                f"with no licence gate at its pinned ref; allowed until the pin moves."
            )
        else:
            failures.append(
                f"{name}: builds images under images/ but has no {GATE}.\n"
                f"      Every component of an image Hegemony publishes or defaults to must be\n"
                f"      reviewed; see hegemony-step-plugins for the gate and allowlists."
            )
        return failures, warnings, f"{name}: {', '.join(sorted(licences))}; images not gated"
    return failures, warnings, f"{name}: {', '.join(sorted(licences))}; builds no images"


def main(argv: list[str] | None = None) -> int:
    """Check every pinned plugin repository; return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--siblings", type=Path, default=REPO_ROOT.parent)
    parser.add_argument("--pins", type=Path, default=REPO_ROOT / ".github" / "plugin-pins.json")
    parser.add_argument(
        "--allow-missing-gate",
        nargs="*",
        default=[],
        metavar="NAME",
        help="also allow these repositories to build images without a gate",
    )
    parser.add_argument("--strict", action="store_true", help="pass --strict to each gate")
    args = parser.parse_args(argv)

    pins = json.loads(args.pins.read_text(encoding="utf-8"))
    names = sorted(pins)
    failures: list[str] = []
    warnings: list[str] = []
    summaries: list[str] = []
    allow = set(args.allow_missing_gate)
    for name, ref in sorted(ALLOW_MISSING_GATE.items()):
        if name not in pins:
            continue
        pinned = pins[name].get("ref")
        if pinned == ref:
            allow.add(name)
        else:
            failures.append(
                f"{name}: ALLOW_MISSING_GATE in scripts/check-plugin-licenses.py is for\n"
                f"      {ref}, but the pin is {pinned}. Remove the entry: the release the pin\n"
                f"      names must carry its image licence gate."
            )
    for name in names:
        repo_failures, repo_warnings, summary = check_repository(
            name, args.siblings / name, allow_missing_gate=allow, strict=args.strict
        )
        failures += repo_failures
        warnings += repo_warnings
        if summary:
            summaries.append(summary)

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if failures:
        print(f"\nPlugin licence check FAILED ({len(failures)} problem(s)):\n", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    for summary in summaries:
        print(summary)
    print(f"Plugin licence check passed: {len(names)} pinned plugin repositories")
    return 0


if __name__ == "__main__":
    sys.exit(main())
