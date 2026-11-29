#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Print the distributions the license gate may skip, one per line.

Thin entrypoint; the implementation lives in :mod:`scripts.license_policy` so
that the notice generator can import the same set and tests can exercise it
directly. See that module for why the set is derived from
``[tool.uv.sources]`` rather than matched on a ``hegemony*`` name prefix.

With ``--with-reviewed`` it also prints the third-party distributions whose
licence was reviewed by hand to an allowed one (see
:func:`scripts.license_policy.reviewed_packages`); only the gate passes it.

Usage:
    python3 scripts/first-party-packages.py            # newline-separated
    python3 scripts/first-party-packages.py --sep ' '  # for a shell argv
    python3 scripts/first-party-packages.py --with-reviewed  # gate skips
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.license_policy import (  # noqa: E402
    DEFAULT_PYPROJECT,
    first_party_packages,
    reviewed_packages,
)


def main() -> int:
    """Print the first-party distribution names; return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sep", default="\n", help="separator between names")
    parser.add_argument("--pyproject", type=Path, default=DEFAULT_PYPROJECT)
    parser.add_argument(
        "--with-reviewed",
        action="store_true",
        help="also print third-party distributions reviewed to an allowed licence",
    )
    args = parser.parse_args()

    names = first_party_packages(args.pyproject)
    if not names:
        print("error: no first-party distributions found", file=sys.stderr)
        return 1
    if args.with_reviewed:
        names = sorted(set(names) | set(reviewed_packages()))
    print(args.sep.join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
