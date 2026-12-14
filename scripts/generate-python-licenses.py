#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Record the licence each pinned PyPI distribution declares.

WHY THIS FILE EXISTS. ``uv.lock`` has no licence field. Not an empty one -- the
key does not exist in its schema at all, so there is nothing for the bill of
materials generator to read, and every PyPI component came out with no licence.
``apps/ui/package-lock.json`` does carry ``license`` on nearly every entry, so
the npm half of the same documents was ~99% covered while the Python half was
0%. That asymmetry is a property of the two lockfile formats, not of the
generator.

WHY NOT READ THE INSTALLED PACKAGES. ``pip-licenses`` (which
``generate-third-party-notices.py`` uses) reads metadata out of an installed
environment. That needs ``uv sync`` and the sibling plugin checkouts, which is
exactly what ``scripts/generate-sbom.py`` refuses to require: the generator
reads committed files only, so an auditor can reproduce the documents from a
bare clone and ``task sbom:verify`` can run in the cheap static-checks job with
no install. Making the bill of materials depend on an installed environment
would trade that away for licence coverage. Emitting a committed map instead
keeps both.

WHY PYPI RATHER THAN THE WHEELS. A released version's metadata on PyPI is
immutable -- ``fastapi==0.121.2`` describes one artefact for ever -- so querying
it for the exact pinned version is reproducible in the way that matters, and it
needs no install step. This script is the only part of the licence pipeline that
touches the network, it is not on any gate's path, and its output is committed
and reviewed like ``THIRD-PARTY-NOTICES.md`` beside it.

HOW A LICENCE IS DECIDED, in order, with the choice recorded per package so a
reader can tell an assertion from an inference:

``reviewed``
    A human read the distribution's own licence files and recorded the SPDX
    identifier in :data:`_REVIEWED`. This wins over everything below because
    upstream metadata is frequently wrong or imprecise, and because the two
    failure modes below it are not equally safe: PyPI's legacy ``license`` field
    is free text, so ``BSD`` arrives from three distributions that are not all
    the same licence. Each entry carries the evidence that justifies it.
``expression``
    PEP 639 ``license_expression``. Already an SPDX expression; used verbatim.
``declared``
    The legacy ``license`` field, when it is short enough to be an identifier
    rather than a pasted licence text. Free text: what the author wrote.
``classifier``
    Derived from the ``License :: ...`` trove classifiers when neither of the
    above says anything. An inference, and marked as one.
``unknown``
    Nothing usable. Recorded explicitly rather than guessed, and the bill of
    materials then omits the licence for that component -- the same honesty
    contract the rest of the generator follows.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT = REPO_ROOT / "THIRD-PARTY-LICENSES.json"
UV_LOCK = REPO_ROOT / "uv.lock"

sys.path.insert(0, str(REPO_ROOT))

from scripts.sbom.spdx_licenses import SPDX_LICENSE_IDS  # noqa: E402

# A `license` field longer than this is a pasted licence text, not an
# identifier. Setuptools allowed the whole licence body in that field for years,
# and some packages still ship it, so a naive read would put several kilobytes of
# BSD text where an SPDX identifier belongs.
_MAX_DECLARED = 64

# Trove classifiers carry a licence name, not an identifier, so this maps the
# ones this closure actually uses onto SPDX. Deliberately not exhaustive: an
# unmapped classifier yields "unknown" rather than a guess, which shows up in the
# coverage report instead of becoming a wrong claim.
_CLASSIFIERS = {
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: BSD License": "BSD-3-Clause",
    "License :: OSI Approved :: GNU General Public License v2 (GPLv2)": "GPL-2.0-only",
    "License :: OSI Approved :: GNU Lesser General Public License v2 (LGPLv2)": "LGPL-2.0-only",
    "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: The Unlicense (Unlicense)": "Unlicense",
    "License :: Public Domain": "CC0-1.0",
}


# Distributions whose upstream metadata does not yield a usable SPDX identifier,
# resolved by reading the licence files the distribution actually ships. Keyed by
# the same "name==version" the map uses, because a licence is a fact about one
# release: a later version may relicense, and it must then be re-reviewed rather
# than inherit this answer.
#
# Keying on the package rather than on the string is the whole point. Three
# distributions here declare the identical text "BSD" and they are NOT the same
# licence -- wrapt's LICENSE has no non-endorsement clause and is BSD-2-Clause,
# while nodeenv's and pyserial's do and are BSD-3-Clause. A string alias table
# would trade an unrecognised name for a false claim about wrapt.
_REVIEWED: dict[str, tuple[str, str]] = {
    # PyPI reports license_expression "LGPL-2.1", which SPDX deprecated precisely
    # because it is ambiguous between -only and -or-later. paramiko/__init__.py:
    # "either version 2.1 of the License, or (at your option) any later version".
    # THIRD-PARTY-NOTICES.md already states the -or-later form.
    "paramiko==5.1.0": (
        "LGPL-2.1-or-later",
        "__init__.py grants 2.1 or later; metadata says LGPL-2.1",
    ),
    # LICENSE has the two redistribution clauses and no non-endorsement clause.
    "wrapt==1.17.3": ("BSD-2-Clause", "LICENSE has no non-endorsement clause"),
    "python-json-logger==4.0.0": ("BSD-2-Clause", "LICENSE has two clauses"),
    # No licence metadata at all; LICENSE.rst has two clauses, no non-endorsement.
    "pysnmp==7.1.33": ("BSD-2-Clause", "LICENSE.rst has two clauses"),
    # LICENSE carries the third, non-endorsement clause.
    "nodeenv==1.10.0": ("BSD-3-Clause", "LICENSE carries the non-endorsement clause"),
    # LICENSE.txt carries a machine-readable SPDX tag naming BSD-3-Clause.
    # (Spelled out rather than quoted: REUSE reads that tag wherever it appears,
    # including inside a comment, and would take it as this file's own licence.)
    "pyserial==3.5": ("BSD-3-Clause", "LICENSE.txt declares the SPDX identifier"),
    "protobuf==6.33.5": ("BSD-3-Clause", "LICENSE carries the non-endorsement clause"),
    # NAPALM's drivers. Both declare a free-text "BSD": each LICENSE has three
    # clauses, the third the non-endorsement clause, and nothing else.
    "netaddr==1.3.0": ("BSD-3-Clause", "LICENSE.rst carries the non-endorsement clause"),
    "pyeapi==1.0.4": ("BSD-3-Clause", "LICENSE carries the non-endorsement clause"),
    # Each ships the verbatim Apache License 2.0 text under a differently worded
    # legacy `license` field, such as "Apache 2.0", "Apache License 2.0" or
    # "Apache License, Version 2.0".
    "googleapis-common-protos==1.72.0": ("Apache-2.0", "LICENSE is the Apache 2.0 text"),
    "sortedcontainers==2.4.0": ("Apache-2.0", "LICENSE is the Apache 2.0 text"),
    "s3transfer==0.16.0": ("Apache-2.0", "LICENSE.txt is the Apache 2.0 text"),
    "textfsm==2.1.0": ("Apache-2.0", "COPYING and LICENSE.txt are the Apache 2.0 text"),
    "junos-eznc==2.8.3": ("Apache-2.0", "LICENSE is the Apache 2.0 text"),
    # grpcio's LICENSE also reproduces the licences of code it vendors; the
    # distribution's own grant is Apache-2.0.
    "grpcio==1.76.0": ("Apache-2.0", "LICENSE is the Apache 2.0 text for grpcio itself"),
    # LICENSE is the Apache 2.0 text for contributions after 2017-12-01 followed
    # by the full BSD-3-Clause text for the 2003-2016 code. Both apply, hence AND.
    "python-dateutil==2.9.0.post0": ("Apache-2.0 AND BSD-3-Clause", "LICENSE carries both texts"),
    # "PSFL" is the Python Software Foundation License; LICENSE is the PSF-2.0 template.
    "defusedxml==0.7.1": ("PSF-2.0", "LICENSE is the PSF License Version 2 text"),
    # pyproject declares only "MIT License", but README.rst says "uvloop is
    # dual-licensed under MIT and Apache 2.0 licenses" and both texts ship.
    "uvloop==0.22.1": ("Apache-2.0 OR MIT", "ships LICENSE-APACHE and LICENSE-MIT"),
    # No licence metadata at all; the wheel's licenses/LICENSE is the Apache 2.0
    # text. Only the `fuzz` dependency group installs it, never an image.
    "atheris==3.0.0": ("Apache-2.0", "licenses/LICENSE is the Apache 2.0 text"),
}


def spdx_resolves(value: str) -> bool:
    """Whether ``value`` is an SPDX identifier or a compound SPDX expression.

    Compound expressions are checked token by token rather than accepted on the
    presence of an operator: ``Foo OR Bar`` is shaped like an expression and
    names nothing. Parentheses and the ``WITH`` exception operator are tolerated
    because a valid expression may use them.
    """
    tokens = value.replace("(", " ").replace(")", " ").replace(" WITH ", " AND ").split(" AND ")
    parts = [part.strip() for token in tokens for part in token.split(" OR ")]
    return bool(parts) and all(part in SPDX_LICENSE_IDS for part in parts if part)


def pinned_distributions(lock_path: Path) -> list[tuple[str, str]]:
    """Every registry-sourced distribution ``uv.lock`` pins, name and version.

    Path and editable dependencies are excluded: they are Hegemony's own or a
    sibling repository's, PyPI knows nothing about them, and asserting a licence
    for another repository's code is not this file's business.
    """
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    if lock.get("version") != 1:
        raise SystemExit(f"unsupported uv.lock version {lock.get('version')!r}")
    return sorted(
        (package["name"], package["version"])
        for package in lock["package"]
        if package.get("source", {}).get("registry")
    )


def _from_metadata(key: str, info: dict) -> tuple[str, str]:
    """The licence and how it was decided, for the distribution ``key``."""
    reviewed = _REVIEWED.get(key)
    if reviewed:
        return reviewed[0], "reviewed"

    expression = (info.get("license_expression") or "").strip()
    if expression:
        return expression, "expression"

    declared = (info.get("license") or "").strip()
    if declared and len(declared) <= _MAX_DECLARED and "\n" not in declared:
        return declared, "declared"

    # Every mapped classifier, not the first. A distribution that declares two --
    # `packaging` declares Apache-2.0 and BSD -- is offering a choice, and returning
    # whichever came first in the list asserted one arm and discarded the other.
    # Joining them with OR would be worse: `_CLASSIFIERS` maps "BSD License" onto
    # BSD-3-Clause, and a distribution whose BSD text has two clauses would gain a
    # non-endorsement obligation it never imposed. A trove classifier cannot
    # distinguish OR from AND either way, so the honest answer for more than one is
    # that this function does not know: it falls through to `unknown`, which the
    # `--check` gate then reports as an entry needing a reviewed override.
    mapped = {
        found
        for classifier in info.get("classifiers", [])
        if (found := _CLASSIFIERS.get(classifier))
    }
    if len(mapped) == 1:
        return mapped.pop(), "classifier"

    return "", "unknown"


def fetch(name: str, version: str, timeout: int) -> tuple[str, str]:
    """Ask PyPI what ``name==version`` declares."""
    key = f"{name}=={version}"
    if key in _REVIEWED:
        # No request: a reviewed answer cannot be changed by what PyPI replies,
        # so asking would only add a failure mode.
        return _REVIEWED[key][0], "reviewed"
    url = f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
            return _from_metadata(key, json.load(response)["info"])
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        print(f"warning: {name}=={version}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return "", "unknown"


def render(entries: dict[str, dict[str, str]]) -> str:
    """Canonical JSON: sorted, two-space indent, LF, trailing newline."""
    document = {
        "$comment": (
            "Generated by scripts/generate-python-licenses.py from uv.lock and PyPI. "
            "Do not edit by hand; run 'task licenses:python' to refresh."
        ),
        "packages": entries,
    }
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> int:
    """Regenerate the map, or verify the committed one is in sync."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the committed file matches the lockfile's package set, without querying PyPI",
    )
    parser.add_argument("--timeout", type=int, default=30, help="per-request timeout in seconds")
    arguments = parser.parse_args()

    pinned = pinned_distributions(UV_LOCK)

    if arguments.check:
        # Deliberately offline. This is the gate, and it asks the one question a
        # gate can answer without the network: does the map still describe the
        # lockfile? A new dependency fails here until the map is refreshed, which
        # is what stops the coverage rotting back to zero one bump at a time.
        if not OUTPUT.exists():
            print(f"error: {OUTPUT.name} is missing; run 'task licenses:python'", file=sys.stderr)
            return 1
        committed = json.loads(OUTPUT.read_text(encoding="utf-8"))["packages"]
        expected = {f"{name}=={version}" for name, version in pinned}
        missing = sorted(expected - committed.keys())
        extra = sorted(committed.keys() - expected)
        if missing or extra:
            for key in missing:
                print(f"missing from {OUTPUT.name}: {key}", file=sys.stderr)
            for key in extra:
                print(f"no longer in uv.lock: {key}", file=sys.stderr)
            print(f"\nRun 'task licenses:python' and commit {OUTPUT.name}.", file=sys.stderr)
            return 1

        # A reviewed override is keyed to one release. When that release is bumped
        # the key stops matching, the override silently stops applying, and the
        # free text it was written to replace comes back. Fail instead, so the new
        # version is re-reviewed rather than quietly downgraded.
        stale = sorted(set(_REVIEWED) - expected)
        if stale:
            for key in stale:
                print(f"reviewed override no longer matches uv.lock: {key}", file=sys.stderr)
            print(
                "\nRe-read the new version's licence files and update _REVIEWED in "
                f"{Path(__file__).name}.",
                file=sys.stderr,
            )
            return 1

        # Key-set equality above proves the override still matches a pinned
        # release; it does not prove the override was ever applied. Adding a row to
        # _REVIEWED, or correcting one whose old value happened to be SPDX-
        # resolvable, passed every gate here while the committed map -- and so all
        # six documents and the licence summary -- kept the un-reviewed answer. A
        # human reading a licence file and having no effect is the one failure this
        # table exists to prevent.
        unapplied = sorted(
            key
            for key, (license_id, _) in _REVIEWED.items()
            if committed.get(key, {}).get("license") != license_id
            or committed.get(key, {}).get("source") != "reviewed"
        )
        if unapplied:
            for key in unapplied:
                entry = committed.get(key, {})
                print(
                    f"reviewed override not applied: {key} -> "
                    f"{entry.get('license', '(absent)')!r} ({entry.get('source', '-')}), "
                    f"expected {_REVIEWED[key][0]!r} (reviewed)",
                    file=sys.stderr,
                )
            print(f"\nRun 'task licenses:python' and commit {OUTPUT.name}.", file=sys.stderr)
            return 1

        # Free text in a compliance document is inert: CycloneDX routes anything
        # that is not an SPDX identifier to `license.name`, which a viewer or a
        # policy engine cannot match. An entry with no licence at all is honest
        # and allowed; an entry with a licence that names nothing is not.
        unresolved = sorted(
            key
            for key, entry in committed.items()
            if entry.get("license") and not spdx_resolves(entry["license"])
        )
        if unresolved:
            for key in unresolved:
                print(
                    f"not an SPDX identifier: {key} -> {committed[key]['license']!r}",
                    file=sys.stderr,
                )
            print(
                "\nRead the distribution's licence files and add a reviewed override to "
                f"_REVIEWED in {Path(__file__).name}.",
                file=sys.stderr,
            )
            return 1

        print(f"OK: {OUTPUT.name} covers all {len(expected)} pinned distributions")
        return 0

    entries: dict[str, dict[str, str]] = {}
    for name, version in pinned:
        licence, source = fetch(name, version, arguments.timeout)
        entries[f"{name}=={version}"] = {"license": licence, "source": source}

    OUTPUT.write_text(render(entries), encoding="utf-8")

    known = sum(1 for entry in entries.values() if entry["license"])
    print(f"Wrote {OUTPUT.name}: {known} of {len(entries)} distributions carry a licence")
    for source in ("reviewed", "expression", "declared", "classifier", "unknown"):
        count = sum(1 for entry in entries.values() if entry["source"] == source)
        if count:
            print(f"  {source:11} {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
