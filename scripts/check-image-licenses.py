#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Verify every container image the deploy tree references is licence-reviewed.

The Python and npm gates (``task py:licenses:check`` / ``task ui:licenses:check``)
only see PyPI and npm distributions. They cannot see a container image, and the
deployment surface is where the awkward licences actually live -- a
source-available secrets server and an AGPL object store both entered this
repository through a ``docker-compose`` overlay without tripping anything.

This script closes that hole the only way a text-based check can, over the two
surfaces a text check can actually see:

* every image referenced in ``deploy/`` -- a compose ``image:``, a Dockerfile
  ``FROM``, or a ``COPY --from=<registry ref>`` -- must appear in
  ``deploy/.images-allowed.txt``;
* every package a Dockerfile here installs with ``apt-get install`` or
  ``apk add`` must appear in ``deploy/.os-packages-allowed.txt``, which is how
  ulogd2 and git (both GPL-2.0-only) reached a published image unreviewed.

Adding either becomes an explicit, reviewable edit rather than a silent one.
What it cannot see is the inherited base-OS userland; that is mere aggregation,
is the same for every container image in existence, and is covered by
THIRD-PARTY-NOTICES.md rather than by a gate.

This file is the policy: which licences need review, and which are unacceptable
on a library linked into a Hegemony process. The parsing it applies lives in
:mod:`scripts.image_inventory`, shared with the SBOM generator so that the two
cannot disagree about what the deployment contains.

Deliberately stdlib-only so it can run in the cheap static-checks CI job and in
pre-commit without a dependency install.

Usage:
    python3 scripts/check-image-licenses.py            # gate: unlisted entries fail
    python3 scripts/check-image-licenses.py --strict   # also fail on review-tier licences
    python3 scripts/check-image-licenses.py --list     # print what is referenced
    python3 scripts/check-image-licenses.py --root DIR # scan a tree other than this one
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.image_inventory import (  # noqa: E402
    allowlist_keys,
    collect_os_packages,
    collect_references,
    collect_source_builds,
    entry_for,
    license_identifiers as identifiers,
    parse_allowlist,
)

DEFAULT_ROOT = REPO_ROOT

# Licences that may never appear without an explicit, written acceptance. These
# are the ones whose terms reach past notices and a source offer: they either
# attach source obligations to offering the software over a network (AGPL,
# SSPL) or restrict who may use or offer it at all (BUSL, Elastic, RSAL,
# Commons Clause), which an operator redistributing a deployment takes on.
REVIEW_LICENSES = {
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
    "BUSL-1.1",
    "Elastic-2.0",
    "RSAL-1.0",
    "SSPL-1.0",
    "Commons-Clause",
}


# Any licence is fine for a program Hegemony merely executes -- separate
# processes are mere aggregation under GPL-2.0 s.2 and GPL-3.0 s.5. A library
# linked into a Hegemony process is different: it forms one work with
# Hegemony's own code, which is AGPL-3.0-or-later, so its licence must be
# compatible with the AGPL. That distinction is a property of HOW a package is
# used, not of its licence, which is why the allowlist records a tier per
# package.
#
# The set below is the licences known to be compatible, and a linked row passes
# only when every identifier in its licence is in it. The check fails closed: a
# licence the set does not name fails until a reviewer either adds it here, with
# the reason it is compatible, or moves the package to 'exec'. A list of the
# incompatible licences instead would let any licence nobody thought to list --
# APSL, CPAL, MS-PL, a LicenseRef -- pass unexamined.
#
# GPL-3.0, AGPL-3.0, GPL-2.0-or-later and GPL-1.0-or-later (which may be taken
# as GPL-3.0) are in the set because AGPL-3.0 section 13 permits combining with
# GPL-3.0 work. LGPL-2.x lets a recipient take the code under GPL-2.0 or any
# later version, and MPL-2.0 names the GPL as a secondary licence. The
# permissive entries are ones the FSF lists as compatible with GPL-3.0.
# GPL-2.0-only, AGPL-1.0-only, EPL, CDDL, MPL-1.x, the original BSD and Apache
# 1.x licences, and the source-available licences are absent because they are
# not compatible.
COMPATIBLE_WHEN_LINKED = {
    # Copyleft licences that AGPL-3.0 code may be combined with.
    "AGPL-1.0-or-later",
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
    "GPL-1.0-or-later",
    "GPL-2.0-or-later",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "LGPL-2.0-only",
    "LGPL-2.0-or-later",
    "LGPL-2.1-only",
    "LGPL-2.1-or-later",
    "LGPL-3.0-only",
    "LGPL-3.0-or-later",
    "MPL-2.0",
    # Permissive licences.
    "0BSD",
    "Apache-2.0",
    "Artistic-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "BSL-1.0",
    "CC0-1.0",
    "curl",
    "ISC",
    "MIT",
    "MIT-0",
    "NCSA",
    "PostgreSQL",
    "PSF-2.0",
    "Python-2.0",
    "Unicode-3.0",
    "Unicode-DFS-2016",
    "Unlicense",
    "UPL-1.0",
    "X11",
    "Zlib",
}


def not_known_compatible(license_id: str) -> set[str]:
    """The identifiers in ``license_id`` that are not known to be AGPL-compatible."""
    return identifiers(license_id) - COMPATIBLE_WHEN_LINKED


def main() -> int:
    """Check the deploy tree against both allowlists; return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="also fail on images whose licence is only provisionally accepted",
    )
    parser.add_argument("--list", action="store_true", help="print every reference found and exit")
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="repository root to scan (default: the repository this script lives in)",
    )
    args = parser.parse_args()

    repo_root = args.root.resolve()
    image_allowlist = repo_root / "deploy" / ".images-allowed.txt"
    package_allowlist = repo_root / "deploy" / ".os-packages-allowed.txt"
    source_build_allowlist = repo_root / "deploy" / ".source-builds-allowed.txt"

    refs = collect_references(repo_root)
    installs = collect_os_packages(repo_root)
    builds = collect_source_builds(repo_root)
    if args.list:
        for ref in sorted(set((r.repository, r.raw, str(r.source)) for r in refs)):
            print(f"{ref[0]:55} {ref[1]:55} {ref[2]}")
        for pkg in sorted(set((p.package, str(p.source)) for p in installs)):
            print(f"{'(os package) ' + pkg[0]:55} {'':55} {pkg[1]}")
        for build in sorted(
            set((b.module or b.package_path, b.version, str(b.source)) for b in builds)
        ):
            print(f"{'(source build) ' + build[0]:55} {build[1]:55} {build[2]}")
        return 0

    allowed = parse_allowlist(image_allowlist)
    allowed_packages = parse_allowlist(package_allowlist)
    allowed_builds = parse_allowlist(source_build_allowlist)
    failures: list[str] = []
    warnings: list[str] = []

    unlisted: dict[str, set[str]] = {}
    for ref in refs:
        if entry_for(allowed, ref) is None:
            unlisted.setdefault(ref.repository, set()).add(str(ref.source))

    for repository, sources in sorted(unlisted.items()):
        failures.append(
            f"'{repository}' is not in {image_allowlist.relative_to(repo_root)}\n"
            f"      referenced by: {', '.join(sorted(sources))}\n"
            f"      Add it with its verified licence, or use a different image."
        )

    unlisted_packages: dict[str, set[str]] = {}
    for install in installs:
        if install.package not in allowed_packages:
            unlisted_packages.setdefault(install.package, set()).add(str(install.source))

    for package, sources in sorted(unlisted_packages.items()):
        failures.append(
            f"OS package '{package}' is not in "
            f"{package_allowlist.relative_to(repo_root)}\n"
            f"      installed by: {', '.join(sorted(sources))}\n"
            f"      Record its licence, or drop the package. A package installed\n"
            f"      here is conveyed inside an image Hegemony publishes."
        )

    unlisted_builds: dict[str, set[str]] = {}
    for build in builds:
        key = build.module or build.package_path
        if key not in allowed_builds:
            unlisted_builds.setdefault(key, set()).add(str(build.source))

    for key, sources in sorted(unlisted_builds.items()):
        failures.append(
            f"source build '{key}' is not in "
            f"{source_build_allowlist.relative_to(repo_root)}\n"
            f"      built by: {', '.join(sorted(sources))}\n"
            f"      Record its licence. A program compiled here is a whole work\n"
            f"      conveyed inside an image Hegemony publishes, and no package\n"
            f"      manager can see it."
        )

    for entry in sorted(allowed_builds.values(), key=lambda e: e.repository):
        # The copyleft branch below keys on the exact string "linked", so a
        # misspelled tier skips it -- and a GPL row would then pass, because
        # nothing else in this loop looks at a forbidden licence. Validate the
        # vocabulary first rather than letting a typo decide a licence question.
        if entry.tier not in {"exec", "linked"}:
            failures.append(
                f"source build '{entry.repository}' has tier {entry.tier!r}, which is "
                f"not one of 'exec' or 'linked'.\n      The copyleft check keys on "
                f"'linked' exactly, so an unrecognised tier would skip it."
            )
            continue
        breaking = not_known_compatible(entry.license_id)
        if entry.tier == "linked" and breaking:
            failures.append(
                f"source build '{entry.repository}' is {entry.license_id} and is "
                f"marked 'linked'.\n      Compiling it into a Hegemony process would "
                f"combine it with Hegemony's own code,\n      and "
                f"{', '.join(sorted(breaking))} is not in COMPATIBLE_WHEN_LINKED, the "
                f"licences known\n      to be compatible with AGPL-3.0-or-later. Exec it "
                f"instead, drop it, or add the\n      licence to that set with the "
                f"reason it is compatible."
            )
        elif identifiers(entry.license_id) & REVIEW_LICENSES:
            message = f"source build '{entry.repository}' is {entry.license_id}: {entry.statement}"
            (failures if args.strict else warnings).append(message)

    # The key each reference actually matched, not its bare repository: a row
    # written `python:3.13-alpine` is matched by `entry_for` above, so reconciling
    # against repositories alone would report that row as unreferenced while the
    # reference it governs is accepted. Both directions have to use one rule.
    referenced = {key for ref in refs for key in allowlist_keys(ref) if key in allowed}
    reviewed_repositories = {r.repository for r in refs}
    installed = {p.package for p in installs}
    built = {b.module or b.package_path for b in builds}

    for entry in sorted(allowed_packages.values(), key=lambda e: e.repository):
        if entry.repository not in installed:
            continue
        # A library linked into a Hegemony process under a licence not known to
        # be AGPL-compatible is a hard failure, not a note: if the licence is
        # incompatible, the combined work could not be distributed under
        # AGPL-3.0-or-later at all.
        #
        # This judges EVERY arm, so a linked row reading "EPL-2.0 OR
        # GPL-2.0-or-later" fails here even though one arm is acceptable. That
        # is deliberate, and it differs on purpose from `_is_agpl_incompatible` in
        # tests/deploy/test_sbom.py, which reads a disjunction as the choice a
        # distributor makes and passes on the compatible arm. The two
        # populations are not alike. This file is hand-curated and every row is
        # reviewed by a person, so a dual-licensed dependency that is LINKED
        # should have its elected arm written down here rather than left as a
        # disjunction for a gate to resolve -- failing is how the reviewer is
        # asked to make that election explicit. The PyPI closure the bills of
        # materials describe is generated from upstream metadata, where no such
        # election exists to record, so there the elected-arm reading is the
        # only correct one. No current row is a disjunction; this is about the
        # next one.
        breaking = not_known_compatible(entry.license_id)
        if entry.tier == "linked" and breaking:
            failures.append(
                f"OS package '{entry.repository}' is {entry.license_id} and is marked "
                f"'linked'.\n      Linking it would combine it with Hegemony's own code, "
                f"and {', '.join(sorted(breaking))} is not\n      in COMPATIBLE_WHEN_LINKED, "
                f"the licences known to be compatible with AGPL-3.0-or-later.\n      "
                f"Use it as a separate process (tier 'exec'), drop it, or add the licence "
                f"to that\n      set with the reason it is compatible."
            )
        elif identifiers(entry.license_id) & REVIEW_LICENSES:
            message = f"OS package '{entry.repository}' is {entry.license_id}: {entry.statement}"
            (failures if args.strict else warnings).append(message)

    for entry in sorted(allowed.values(), key=lambda e: e.repository):
        # Hegemony's own images are AGPL by design -- that is the project
        # licence, not a third-party obligation, and flagging it would bury the
        # entries that do need a decision.
        if entry.tier == "first-party":
            continue
        if identifiers(entry.license_id) & REVIEW_LICENSES and entry.repository in referenced:
            message = (
                f"'{entry.repository}' is {entry.license_id} ({entry.tier}): {entry.statement}"
            )
            (failures if args.strict else warnings).append(message)

    stale = sorted(
        (set(allowed) - referenced)
        | (set(allowed_packages) - installed)
        | (set(allowed_builds) - built)
    )

    for repository in stale:
        print(f"note: '{repository}' is allow-listed but no longer referenced", file=sys.stderr)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    if failures:
        print(f"\nImage licence check FAILED ({len(failures)} problem(s)):\n", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print(
        f"Image licence check passed: {len(reviewed_repositories)} image(s), "
        f"{len(installed)} OS package(s) and {len(built)} source build(s) reviewed"
        + (f", {len(warnings)} under provisional acceptance" if warnings else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
