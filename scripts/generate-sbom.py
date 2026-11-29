#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Generate the CycloneDX bills of materials under ``sbom/``.

One document per published container image, plus one for the platform as a whole.
Every fact comes from a committed file -- ``uv.lock``, ``apps/ui/package-lock.json``,
the Dockerfiles under ``deploy/compose/``, and the two reviewed licence allowlists
-- so the output is a pure function of the repository and is byte-identical on any
machine, with no network, no virtual environment and no ``node_modules``.

The generated files are committed and CI verifies they are in sync, the same
arrangement as ``apps/api/openapi.json`` and the generated reference docs. That is
what makes the bill of materials reviewable: a dependency change and the change to
what the platform contains arrive in one commit, and neither can happen without
the other. ``--check`` is the gate.

Deliberately stdlib-only. An auditor should be able to clone this repository and
reproduce the bill of materials with nothing but Python; needing to install the
dependency set first would make the artefact depend on what it describes.

Usage:
    python3 scripts/generate-sbom.py                      # write sbom/
    python3 scripts/generate-sbom.py --check              # fail if out of date
    python3 scripts/generate-sbom.py --list               # summarise, write nothing
    python3 scripts/generate-sbom.py --output-dir DIR     # write elsewhere
    python3 scripts/generate-sbom.py --root DIR           # read another checkout
    python3 scripts/generate-sbom.py --timestamp 2026-09-09T00:00:00Z
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.sbom import artifacts, cryptography, cyclonedx, summary  # noqa: E402

# RFC 3339 UTC, which is what CycloneDX's `metadata.timestamp` is defined as. The
# flag is validated rather than passed through so that a malformed value fails here
# instead of producing a document a schema validator rejects later.
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def _timestamp(value: str) -> str:
    """Validate an RFC 3339 UTC timestamp for ``--timestamp``.

    The shape check alone accepted ``2026-13-45T99:99:99Z``: month 13, day 45, hour
    99. It matches the pattern, no schema rejects it -- ``format: date-time`` is an
    annotation JSON Schema validators do not enforce by default -- so an impossible
    instant would have been written into ``metadata.timestamp`` of all six published
    documents, which is the outcome validating here was meant to prevent. Parsing is
    the only thing that actually decides it.

    ``fromisoformat`` and not ``strptime``: the pattern deliberately allows
    fractional seconds, and a ``%Y-%m-%dT%H:%M:%SZ`` format string rejects them.
    """
    if not _TIMESTAMP_RE.match(value):
        raise argparse.ArgumentTypeError(
            f"expected an RFC 3339 UTC timestamp such as 2026-09-09T00:00:00Z, got {value!r}"
        )
    try:
        datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a real instant: {value!r} ({error})") from error
    return value


def main() -> int:
    """Write or verify the bills of materials; return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository to read (default: the repository this script lives in)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="where to write the documents (default: <root>/sbom)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the committed documents match the sources; write nothing",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print one line per document and exit; write nothing",
    )
    parser.add_argument(
        "--timestamp",
        type=_timestamp,
        default=None,
        help=(
            "record this RFC 3339 UTC time as metadata.timestamp. Omitted by default, "
            "and never taken from the environment, so that the committed documents are "
            "a pure function of the sources and --check cannot fail because of the clock."
        ),
    )
    args = parser.parse_args()

    repo_root = args.root.resolve()
    output_dir = (args.output_dir or repo_root / artifacts.OUTPUT_DIRNAME).resolve()

    documents = artifacts.documents(repo_root)
    rendered = {
        artifacts.output_name(document): cyclonedx.render(document, args.timestamp)
        for document in documents
    }
    # The reading guide is emitted here, beside the documents, rather than by its
    # own script: it is derived from the same `Document` objects, so putting it in
    # `rendered` means --check compares it byte for byte and the pre-commit hook
    # and the CI step already cover it. A summary that can drift from what it
    # summarises would be worse than not having one.
    rendered[summary.OUTPUT_NAME] = summary.render(
        documents, repo_root, artifacts.project_metadata(repo_root)[0]
    )
    # The cryptography bill is written by hand rather than read from a
    # lock file, and lists algorithms rather than packages, so it is not one of
    # the documents above; it sits beside them and --check holds it the same way.
    rendered[cryptography.OUTPUT_NAME] = cryptography.render(
        artifacts.project_metadata(repo_root)[0], args.timestamp
    )

    if args.list:
        for document in documents:
            name = artifacts.output_name(document)
            print(
                f"{name:34} {len(document.components):5} components  {len(rendered[name]):9} bytes"
            )
        return 0

    if args.check:
        return _check(output_dir, rendered)

    output_dir.mkdir(parents=True, exist_ok=True)
    for name, text in sorted(rendered.items()):
        # newline="" keeps the "\n" already in the text from being translated to
        # the platform line ending, so a Windows checkout writes the same bytes a
        # Linux one does -- and .gitattributes is not left as the only defence.
        (output_dir / name).write_text(text, encoding="utf-8", newline="")
    documents_written = len(documents)
    print(
        f"Wrote {documents_written} bill(s) of materials, {cryptography.OUTPUT_NAME} "
        f"and {summary.OUTPUT_NAME} to {output_dir}"
    )
    return 0


def _check(output_dir: Path, rendered: dict[str, str]) -> int:
    """Compare the committed documents with what the sources say they should be.

    Prints a real diff rather than only "out of date". The whole point of
    committing a generated artefact is that a human reads the change, so a gate
    that fails without showing what changed has thrown away the benefit.
    """
    problems: list[str] = []
    for name, expected in sorted(rendered.items()):
        path = output_dir / name
        if not path.is_file():
            problems.append(f"{name}: missing")
            continue
        # Bytes, not text. `read_text` opens in universal-newline mode, which turns
        # a committed CRLF back into "\n" before the comparison -- so a document
        # with Windows line endings passed a check whose whole claim is that the
        # committed bytes are the generated bytes.
        raw = path.read_bytes()
        actual = raw.decode("utf-8", errors="replace")
        if raw == expected.encode("utf-8"):
            continue
        if actual == expected:
            problems.append(f"{name}: byte difference with identical text (line endings or a BOM)")
            continue
        diff = difflib.unified_diff(
            actual.splitlines(),
            expected.splitlines(),
            fromfile=f"{name} (committed)",
            tofile=f"{name} (from sources)",
            lineterm="",
            n=1,
        )
        problems.append(f"{name}: out of date\n" + "\n".join(list(diff)[:40]))

    unexpected = sorted(
        path.name
        for path in output_dir.glob("*.cdx.json")
        if path.is_file() and path.name not in rendered
    )
    for name in unexpected:
        # A left-over document is a real failure: it describes an artefact this
        # repository no longer publishes, and nothing else would ever notice.
        problems.append(f"{name}: no longer generated; delete it")

    if problems:
        print("\nSBOM check FAILED:\n", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "\nRun 'task sbom:generate' and commit the result.",
            file=sys.stderr,
        )
        return 1

    # ASCII, deliberately. This runs in pre-commit and in CI, and a check mark
    # raises UnicodeEncodeError the moment stdout's encoding is ASCII -- which is
    # what `LC_ALL=C` gives you. A gate that fails on the locale rather than on the
    # thing it checks is worse than one with a plainer message.
    print(f"OK: {len(rendered) - 1} bill(s) of materials and the reading guide are in sync")
    return 0


if __name__ == "__main__":
    sys.exit(main())
