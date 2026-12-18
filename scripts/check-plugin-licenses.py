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
  for CODE_OF_CONDUCT.md, never for code or package metadata. A third-party
  file under ``tests/`` that keeps its upstream licence (``THIRD_PARTY_TEST_LICENCES``)
  may bring that licence's text, as long as nothing outside ``tests/`` uses it:
  no wheel ships ``tests/``, so the licence never reaches what the platform installs.
  The one other place it may appear is a file named in ``VENDORED_FILES``: an
  unmodified third-party file a plugin wheel ships under its upstream licence (or
  a file compiled straight from one), reviewed and listed here one path at a time.
  The package that ships it declares both licences. Text between
  ``REUSE-IgnoreStart`` and ``REUSE-IgnoreEnd`` is skipped, as the REUSE tool does.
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

#: Upstream licences a third-party test file may keep. Such a file lives under
#: ``tests/``, which no plugin wheel ships, so the licence never reaches what the
#: platform installs. Each must be one-way compatible with AGPL-3.0-or-later.
THIRD_PARTY_TEST_LICENCES = {"Apache-2.0"}

#: Third-party files a plugin wheel ships under their upstream licence, by
#: repository and path. Each is unmodified upstream code, or compiled straight
#: from it, under a licence in ``THIRD_PARTY_TEST_LICENCES`` (one-way compatible
#: with AGPL-3.0-or-later). LICENSING.md, "Plugin repositories", says why each
#: is allowed. A listed path that no longer exists fails, so the list stays true.
VENDORED_FILES: dict[str, dict[str, str]] = {
    # openconfig/gnmi's protocol files, kept as published, and the descriptors
    # the gnmi steps compile from them (their only copy of the gNMI schema).
    "hegemony-step-plugins": {
        "plugins/steps_gnmi/src/hegemony_steps_gnmi/proto/gnmi.proto": "Apache-2.0",
        "plugins/steps_gnmi/src/hegemony_steps_gnmi/proto/gnmi_ext.proto": "Apache-2.0",
        "plugins/steps_gnmi/src/hegemony_steps_gnmi/_descriptors.py": "Apache-2.0",
    },
}

#: Files whose release still carries an SPDX tag in a template it writes out, not
#: as its own licence, keyed to the pinned ref the allowance is for. Later
#: releases wrap such a template in REUSE-IgnoreStart/End. It applies only while
#: ``.github/plugin-pins.json`` pins exactly that ref; once the pin moves, this
#: script fails until the entry is removed, so the exception cannot outlive it.
TEMPLATE_HEADERS_AT_REF: dict[str, tuple[str, frozenset[str]]] = {
    # gen_gnmi_descriptors.py writes _descriptors.py's Apache-2.0 header;
    # hegemony-step-plugins fixed it after v0.72.0.
    "hegemony-step-plugins": ("v0.72.0", frozenset({"scripts/gen_gnmi_descriptors.py"})),
}

#: The directory a third-party test file must sit in, at the repository root.
TESTS_DIR = "tests"

GATE = Path("scripts") / "check_image_licenses.py"

# REUSE-IgnoreStart
SPDX_HEADER = re.compile(
    r"^\s*(?:(?:#|//|/\*|\*|<!--)\s*)?SPDX-License-Identifier:\s*(.+?)\s*(?:\*/|-->)?\s*$", re.M
)
REUSE_IGNORED = re.compile(r"REUSE-IgnoreStart.*?(?:REUSE-IgnoreEnd|\Z)", re.S)
# REUSE-IgnoreEnd


def spdx_expressions(text: str) -> list[str]:
    """The SPDX licence expressions ``text`` declares, outside REUSE-Ignore regions."""
    return SPDX_HEADER.findall(REUSE_IGNORED.sub("", text))


def reuse_glob(pattern: str) -> re.Pattern[str]:
    """Compile a REUSE.toml ``path`` pattern: ``*`` stops at ``/``, ``**`` crosses it."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("\\*", i):
            out.append(re.escape("*"))
            i += 2
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def listed_files(checkout: Path) -> list[Path]:
    """Every file git tracks or would track in ``checkout``, outside ``LICENSES/``.

    Git excludes local environments and build output; temporary test fixtures can
    be plain directories, so untracked, non-ignored files are included too.
    """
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
        [checkout / name for name in listed.stdout.split("\0") if name]
        if listed.returncode == 0
        else list(checkout.rglob("*"))
    )
    return [p for p in paths if p.is_file() and p.parent != checkout / "LICENSES"]


def check_test_only_licence(
    checkout: Path,
    licence: str,
    vendored: dict[str, str] | None = None,
    templates: frozenset[str] = frozenset(),
) -> list[str]:
    """Allow ``licence`` only for third-party files under ``tests/`` or named in ``vendored``.

    ``vendored`` maps a path to the licence it keeps (``VENDORED_FILES``); the
    package that ships such a file may declare ``licence`` next to its own.
    ``templates`` are files whose ``licence`` tag is a template they write out
    (``TEMPLATE_HEADERS_AT_REF``); their tags are not read.
    """
    failures = []
    used = False
    allowed = {path for path, kept in (vendored or {}).items() if kept == licence}
    for path in sorted(allowed):
        if not (checkout / path).is_file():
            failures.append(
                f"{path}: is listed in VENDORED_FILES for {licence} but does not exist; "
                f"remove the entry"
            )
    # The package that ships a vendored file: the nearest pyproject.toml above it.
    shipping_dirs = {
        next(
            (
                d.as_posix()
                for d in Path(path).parents
                if (checkout / d / "pyproject.toml").is_file()
            ),
            None,
        )
        for path in allowed
    } - {None}
    files = listed_files(checkout)
    test_files = [
        path.relative_to(checkout).as_posix()
        for path in files
        if path.relative_to(checkout).parts[0] == TESTS_DIR
    ]
    for path in files:
        relative = path.relative_to(checkout)
        in_tests = relative.parts[0] == TESTS_DIR
        if relative.as_posix() in templates:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if any(licence in expression for expression in spdx_expressions(text)):
            if in_tests or relative.as_posix() in allowed:
                used = True
            else:
                failures.append(
                    f"{relative}: {licence} is allowed only for third-party files under {TESTS_DIR}/"
                )
        if path.name == "pyproject.toml":
            declared = tomllib.loads(text).get("project", {}).get("license", "")
            if licence in str(declared):
                if relative.parent.as_posix() not in shipping_dirs:
                    failures.append(f"{relative}: {licence} is not a plugin package licence")
                elif " OR " in f" {declared} " or not FIRST_PARTY_LICENCES & set(
                    re.findall(r"[\w.+-]+", str(declared))
                ):
                    # It ships first-party code too, under the project's licence,
                    # so both apply: "AGPL-3.0-or-later AND Apache-2.0".
                    failures.append(
                        f"{relative}: a package that ships vendored {licence} files must declare "
                        f"its own licence AND {licence}"
                    )
        if path.name == "REUSE.toml":
            # Annotation paths are relative to the REUSE.toml that holds them.
            base = relative.parent.as_posix()
            prefix = "" if base == "." else f"{base}/"
            for annotation in tomllib.loads(text).get("annotations", []):
                if licence not in str(annotation.get("SPDX-License-Identifier", "")):
                    continue
                annotated = annotation.get("path", [])
                annotated = [annotated] if isinstance(annotated, str) else annotated
                resolved = [f"{prefix}{pattern}" for pattern in map(str, annotated)]
                if not resolved or not all(
                    (full.startswith(f"{TESTS_DIR}/") and ".." not in full.split("/"))
                    or full in allowed
                    for full in resolved
                ):
                    failures.append(
                        f"{relative}: an annotation for {licence} must cover only paths under "
                        f"{TESTS_DIR}/ or files named in VENDORED_FILES"
                    )
                elif any(full in allowed for full in resolved) or any(
                    reuse_glob(full).match(name) for full in resolved for name in test_files
                ):
                    used = True
    if not used and not failures:
        failures.append(f"LICENSES/{licence}.txt is used by no third-party file under {TESTS_DIR}/")
    return failures


def check_conduct_licence(checkout: Path) -> list[str]:
    """Allow CC-BY-4.0 only for the attributed Code of Conduct, not plugin code."""
    licence = "CC-BY-4.0"
    conduct = checkout / "CODE_OF_CONDUCT.md"
    if not conduct.is_file() or spdx_expressions(conduct.read_text(encoding="utf-8")) != [licence]:
        return ["CC-BY-4.0 requires CODE_OF_CONDUCT.md with its own CC-BY-4.0 SPDX header"]

    failures = []
    for path in listed_files(checkout):
        if path == conduct:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        relative = path.relative_to(checkout)
        if any(licence in expression for expression in spdx_expressions(text)):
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
    name: str,
    checkout: Path,
    *,
    allow_missing_gate: set[str],
    strict: bool,
    templates: frozenset[str] = frozenset(),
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
    vendored = VENDORED_FILES.get(name, {})
    for licence in sorted(set(vendored.values()) - licences):
        failures.append(
            f"{name}: VENDORED_FILES lists {licence} files, but LICENSES/{licence}.txt is missing"
        )
        failures.extend(
            f"{name}: {problem}"
            for problem in check_test_only_licence(checkout, licence, vendored, templates)
            if "is listed in VENDORED_FILES" in problem
        )
    for licence in sorted((licences - FIRST_PARTY_LICENCES) & THIRD_PARTY_TEST_LICENCES):
        failures.extend(
            f"{name}: {problem}"
            for problem in check_test_only_licence(checkout, licence, vendored, templates)
        )
    allowed = FIRST_PARTY_LICENCES | THIRD_PARTY_TEST_LICENCES | {"CC-BY-4.0"}
    for licence in sorted(licences - allowed):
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
    templates: dict[str, frozenset[str]] = {}
    for name, (ref, paths) in sorted(TEMPLATE_HEADERS_AT_REF.items()):
        if name not in pins:
            continue
        pinned = pins[name].get("ref")
        if pinned == ref:
            templates[name] = paths
        else:
            failures.append(
                f"{name}: TEMPLATE_HEADERS_AT_REF in scripts/check-plugin-licenses.py is for\n"
                f"      {ref}, but the pin is {pinned}. Remove the entry: the release the pin\n"
                f"      names must keep its templates inside REUSE-IgnoreStart/End."
            )
    for name in names:
        repo_failures, repo_warnings, summary = check_repository(
            name,
            args.siblings / name,
            allow_missing_gate=allow,
            strict=args.strict,
            templates=templates.get(name, frozenset()),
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
