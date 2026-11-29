# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The step SDK versions the platform claims to support, and the wheel of the oldest.

``hegemony-step-sdk`` has its own version, separate from the release version of
the other hegemony-step-plugins wheels (docs/development/compatibility.md,
"Step SDK Versions"). ``pyproject.toml`` declares a one-minor window on it; the
pinned sibling checkout is the newest SDK in that window, and the window's
floor is the oldest. CI runs the SDK contract test against both:

    python3 scripts/release/sdk-range.py                     # print "<floor> <pinned>"
    python3 scripts/release/sdk-range.py --download DIR      # fetch the floor's wheel

``--download`` writes nothing and says so when the floor is the pinned version
(the editable sibling already is that SDK). Otherwise it finds a release of
hegemony-step-plugins that published the floor's wheel -- an unchanged SDK
builds to the same wheel in every release, so any of them will do -- checks it
against that release's ``SHA256SUMS`` and writes it into ``DIR``.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path
from typing import Protocol

from scripts.release.manifest import (
    DEFAULT_OWNER,
    GitHubResolver,
    ReleaseNotFoundError,
    ResolverError,
    parse_sha256sums,
    wheel_for,
)
from scripts.release.pins import (
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    ReleaseTrainError,
    hegemony_requirements,
    load_pins,
    normalize_name,
    parse_version,
    read_sibling,
)

SDK = "hegemony-step-sdk"
REPO = "hegemony-step-plugins"


class AssetResolver(Protocol):
    """What finding the floor's wheel asks of GitHub."""

    def release_tags(self, repo_url: str) -> list[str]:
        """Every release tag of the repository, oldest version first."""

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:
        """The ``SHA256SUMS`` text of the release under ``tag``.

        Raises :class:`ReleaseNotFoundError` when there is no such release or
        asset, and :class:`ResolverError` for any other failure.
        """

    def release_asset(self, owner: str, repo: str, tag: str, name: str) -> bytes:
        """The bytes of the asset ``name`` of the release under ``tag``."""


def sdk_floor(pyproject: Path) -> str:
    """The lower bound of the platform's ``hegemony-step-sdk`` requirement."""
    floors = {
        bound
        for _where, requirement in hegemony_requirements(pyproject)
        if requirement.key == normalize_name(SDK)
        for operator, bound in requirement.specifiers
        if operator == ">="
    }
    if len(floors) != 1:
        raise ReleaseTrainError(
            f"{pyproject.name}: expected one {SDK}>=X.Y.Z floor, found {sorted(floors) or 'none'}"
        )
    return floors.pop()


def sdk_bounds(root: Path) -> tuple[str, str]:
    """``(floor, pinned)``: the oldest and newest step SDK the platform claims to support."""
    pins = {pin.repo: pin for pin in load_pins(root / PINS_RELATIVE_PATH)}
    if REPO not in pins:
        raise ReleaseTrainError(f"{PINS_RELATIVE_PATH} pins no {REPO}")
    sibling = read_sibling(pins[REPO], root.parent / REPO)
    if sibling.sdk.name != SDK:
        raise ReleaseTrainError(f"{REPO}: its SDK is {sibling.sdk.name}, not {SDK}")
    floor = sdk_floor(root / "pyproject.toml")
    if parse_version(floor) > parse_version(sibling.sdk.version):
        raise ReleaseTrainError(
            f"the {SDK} floor {floor} is above the pinned SDK {sibling.sdk.version}"
        )
    return floor, sibling.sdk.version


def find_wheel(resolver: AssetResolver, owner: str, version: str) -> tuple[str, str, bytes]:
    """``(tag, file name, bytes)`` of the SDK wheel ``version`` from the newest release with it.

    Every release is searched, newest first: a floor can be far older than the
    pin on a maintenance line. A release that does not exist or has no
    ``SHA256SUMS`` is skipped; any other failure (a refused token, a rate
    limit, the network) ends the search with its own message rather than a
    misleading "no release publishes it". The bytes are checked against that
    release's ``SHA256SUMS``.
    """
    tags = resolver.release_tags(f"https://github.com/{owner}/{REPO}")
    for tag in reversed(tags):
        try:
            sums = parse_sha256sums(resolver.sha256sums(owner, REPO, tag))
        except ReleaseNotFoundError:
            continue  # a tag without a release, or one cut before SHA256SUMS
        found = wheel_for(SDK, version, sums)
        if found is None:
            continue
        name, digest = found
        data = resolver.release_asset(owner, REPO, tag, name)
        actual = hashlib.sha256(data).hexdigest()
        if actual != digest:
            raise ResolverError(
                f"{owner}/{REPO}: {name} of {tag} has sha256 {actual}, SHA256SUMS says {digest}"
            )
        return tag, name, data
    raise ResolverError(f"{owner}/{REPO}: no release publishes {SDK} {version}")


def main(argv: list[str] | None = None, resolver: AssetResolver | None = None) -> int:
    """Print the SDK range, or with ``--download`` fetch the floor's wheel."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="platform repository root")
    parser.add_argument("--download", type=Path, metavar="DIR", help="write the floor's wheel here")
    parser.add_argument("--owner", default=DEFAULT_OWNER)
    args = parser.parse_args(argv)
    try:
        floor, pinned = sdk_bounds(args.root.resolve())
    except ReleaseTrainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.download is None:
        print(f"{floor} {pinned}")
        return 0
    if floor == pinned:
        print(f"{SDK}: the floor is the pinned version {pinned}; nothing to download")
        return 0
    if resolver is None:
        token = os.environ.get("SIBLING_REPOS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        resolver = GitHubResolver(token)
    try:
        tag, name, data = find_wheel(resolver, args.owner, floor)
    except ResolverError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    args.download.mkdir(parents=True, exist_ok=True)
    (args.download / name).write_bytes(data)
    print(f"{SDK} {floor}: wrote {args.download / name} (from release {tag})")
    return 0
