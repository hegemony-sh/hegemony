# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Install the plugin checkouts beside this repository into its virtualenv, editable.

The platform takes every ``hegemony-*`` plugin package from PyPI (``uv.lock``
records the versions and hashes). To change a plugin and the platform
together, this replaces each of those packages in ``.venv`` with an editable
install of the sibling checkout, without touching ``uv.lock``. The next
``uv sync`` puts the PyPI versions back.

Only the packages ``uv.lock`` contains are linked, from the four repositories
pinned in ``.github/plugin-pins.json``; run ``task siblings:checkout`` first to
put them at the pinned commits (or check out the branch you are working on).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

from scripts.release.pins import (
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    ReleaseTrainError,
    load_pins,
    normalize_name,
    read_sibling,
)


def locked_names(lock: Path) -> set[str]:
    """The normalized names of every package ``uv.lock`` records."""
    packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
    return {normalize_name(str(package.get("name", ""))) for package in packages}


def link_command(root: Path) -> list[str]:
    """``uv pip install --no-deps -e …`` for every locked package found in the siblings."""
    wanted = locked_names(root / "uv.lock")
    paths: list[str] = []
    for pin in load_pins(root / PINS_RELATIVE_PATH):
        sibling_root = root.parent / pin.repo
        sibling = read_sibling(pin, sibling_root)
        for package in sibling.all_packages:
            if package.key in wanted:
                paths.append(str(sibling_root / package.location))
    command = ["uv", "pip", "install", "--no-deps"]
    for path in sorted(paths):
        command += ["-e", path]
    return command


def main(argv: Sequence[str] | None = None) -> int:
    """Link the sibling plugin checkouts into ``.venv``; ``--dry-run`` prints the command."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the command only")
    args = parser.parse_args(argv)
    try:
        command = link_command(REPO_ROOT)
    except (ReleaseTrainError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("Run `task siblings:checkout` first.", file=sys.stderr)
        return 1
    if len(command) == 4:
        print("Nothing to link: uv.lock names no package from the sibling checkouts.")
        return 0
    print(" ".join(command))
    if args.dry_run:
        return 0
    status = subprocess.run(command, cwd=REPO_ROOT, check=False).returncode
    if status == 0:
        print(
            "Linked. Every `uv run` (and `task test`) syncs .venv back to the PyPI packages "
            "first: keep UV_NO_SYNC=1 set while you use the links, for example "
            "`UV_NO_SYNC=1 task test`."
        )
    return status
