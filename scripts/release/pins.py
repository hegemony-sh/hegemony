# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The pins file, the sibling checkouts it names, and the host's version floors.

Three facts about a plugin repository live in three places and have to agree:

* ``.github/plugin-pins.json`` names the revision this repository is built and
  tested against -- a ``ref`` (tag, branch or SHA) and the ``commit`` it resolved
  to when it was pinned. CI's ``checkout-siblings`` action fetches the commit.
* The sibling checkout at ``../<repo>`` carries the packages and their versions:
  the SDK under ``packages/`` and every distributable wheel under ``plugins/``,
  ``transports/`` and ``probes/``. Every package but the SDK carries the
  release version, the tag ``vX.Y.Z``; the SDK may carry its own version
  (hegemony-step-sdk does, and changes it only when its contract changes).
* ``pyproject.toml`` declares a compatible range for each of those packages,
  ``hegemony-<pkg>>=X.Y.Z,<X.(Y+1).0``. ``[tool.uv.sources]`` overrides them
  with the editable checkouts, so uv never enforces the ranges: they are the
  declared contract for an install without the override, and the release
  manifest is where that contract is checked against what was actually built.

This module reads all three and is shared by the release-manifest builder and
the floor synchroniser; it is deliberately stdlib-only so both entrypoints run
from a bare clone with ``python3``, the same way ``scripts/generate-sbom.py``
does. Neither entrypoint is importable by its hyphenated filename, which is why
the logic lives here.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PINS_RELATIVE_PATH = ".github/plugin-pins.json"
#: Where each sibling keeps its SDK, and where it keeps everything else it ships.
SDK_DIR = "packages"
PACKAGE_DIRS = ("plugins", "transports", "probes")

SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
#: Plugin repositories tag releases ``vX.Y.Z``; every package in the repository
#: except, possibly, the SDK carries that version (their release workflow
#: verifies it before publishing).
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_SPECIFIER_RE = re.compile(r"^(>=|<=|==|!=|~=|>|<)\s*(.+)$")
_REQUIREMENT_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?P<extras>\[[^\]]*\])?\s*(?P<spec>.*?)\s*$"
)


class ReleaseTrainError(ValueError):
    """An input the release train cannot proceed from; the message says which."""


# --- versions ------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, int, int]:
    """``X.Y.Z`` as a comparable tuple; anything else is an error.

    Plugin releases carry plain three-part versions, and the one-minor windows
    the floors describe are only meaningful for those. A pre-release or a
    two-part version is reported rather than guessed at.
    """
    match = VERSION_RE.match(text.strip())
    if match is None:
        raise ReleaseTrainError(f"{text!r} is not a version of the form X.Y.Z")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def next_minor(version: str) -> str:
    """The exclusive upper bound of a one-minor window starting at ``version``."""
    major, minor, _ = parse_version(version)
    return f"{major}.{minor + 1}.0"


def normalize_name(name: str) -> str:
    """Distribution names compare case-insensitively with ``-``, ``_`` and ``.`` alike."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


# --- pins ----------------------------------------------------------------------


@dataclass(frozen=True)
class Pin:
    """One entry of ``.github/plugin-pins.json``."""

    repo: str
    ref: str
    commit: str

    @property
    def is_tag(self) -> bool:
        """Whether the ref is shaped like a plugin release tag (``vX.Y.Z``)."""
        return TAG_RE.match(self.ref) is not None

    @property
    def short_commit(self) -> str:
        """The commit abbreviated the way ``git`` prints it."""
        return self.commit[:12]


def load_pins(path: Path) -> list[Pin]:
    """Read and validate the pins file, in file order.

    Every problem is reported at once rather than the first one found, since a
    pin bump that went wrong usually went wrong in more than one entry.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReleaseTrainError(f"{path}: missing") from exc
    except json.JSONDecodeError as exc:
        raise ReleaseTrainError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise ReleaseTrainError(f"{path}: expected a non-empty JSON object of repo -> pin")

    problems: list[str] = []
    pins: list[Pin] = []
    for repo, entry in raw.items():
        if not isinstance(entry, dict):
            problems.append(
                f'{repo}: expected {{"ref": ..., "commit": ...}}, got {type(entry).__name__} '
                "(the bare-SHA format is no longer accepted)"
            )
            continue
        unknown = sorted(set(entry) - {"ref", "commit"})
        if unknown:
            problems.append(f"{repo}: unknown key(s) {', '.join(unknown)}")
        ref = entry.get("ref")
        commit = entry.get("commit")
        if not isinstance(ref, str) or not ref.strip():
            problems.append(f"{repo}: ref must be a non-empty string (a tag, branch or SHA)")
        if not isinstance(commit, str) or not SHA1_RE.match(commit):
            problems.append(f"{repo}: commit must be a full 40-hex SHA, got {commit!r}")
        if problems:
            continue
        assert isinstance(ref, str) and isinstance(commit, str)  # narrowed above
        pins.append(Pin(repo=repo, ref=ref.strip(), commit=commit))
    if problems:
        raise ReleaseTrainError(f"{path}:\n  " + "\n  ".join(problems))
    return pins


# --- siblings ------------------------------------------------------------------


@dataclass(frozen=True)
class Package:
    """A distributable package in a sibling checkout, as its ``pyproject.toml`` states it."""

    name: str
    version: str
    location: str  # relative to the sibling root, e.g. ``plugins/steps_general``

    @property
    def key(self) -> str:
        """The normalized distribution name."""
        return normalize_name(self.name)


@dataclass(frozen=True)
class Sibling:
    """A pinned repository as found in the sibling checkout."""

    pin: Pin
    root: Path
    sdk: Package
    packages: tuple[Package, ...]
    #: The version every package but the SDK carries: the release the tag names.
    #: The SDK's when the repository ships nothing else.
    release_version: str

    @property
    def expected_tag(self) -> str:
        """The release tag the pinned revision must carry: ``v<release version>``."""
        return f"v{self.release_version}"

    @property
    def all_packages(self) -> tuple[Package, ...]:
        """The SDK first, then the other packages, sorted by name."""
        return (self.sdk, *self.packages)


def _read_package(pyproject: Path, sibling_root: Path) -> Package:
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
        name, version = project["name"], project["version"]
    except (KeyError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseTrainError(f"{pyproject}: cannot read [project] name/version ({exc})") from exc
    if not isinstance(name, str) or not isinstance(version, str):
        raise ReleaseTrainError(f"{pyproject}: [project] name and version must be strings")
    parse_version(version)  # a package with a version the train cannot compare is an error
    return Package(
        name=name, version=version, location=pyproject.parent.relative_to(sibling_root).as_posix()
    )


def read_sibling(pin: Pin, root: Path) -> Sibling:
    """Read the SDK and packages of the sibling checkout at ``root``.

    Every distribution under ``packages/`` besides the SDK counts as an ordinary
    package, so the version floors and the wheel check cover it as well. Those
    packages must all carry one version, the release version; the SDK may carry
    its own.
    """
    if not root.is_dir():
        raise ReleaseTrainError(
            f"{pin.repo}: no checkout at {root} (clone it beside this repository, "
            f"or let CI's checkout-siblings action do it)"
        )
    sdks = [_read_package(p, root) for p in sorted((root / SDK_DIR).glob("*/pyproject.toml"))]
    if not sdks:
        raise ReleaseTrainError(f"{pin.repo}: no SDK package under {root / SDK_DIR}")
    if len(sdks) == 1:
        sdk = sdks[0]
    else:
        # More than one distribution under packages/: the SDK is the one named
        # *-sdk and the rest are ordinary packages. Two SDKs, or none, is a
        # layout the train cannot read, so it says so rather than guessing.
        named = [package for package in sdks if package.name.endswith("-sdk")]
        if len(named) != 1:
            names = ", ".join(package.name for package in sdks)
            raise ReleaseTrainError(
                f"{pin.repo}: cannot tell which package under {SDK_DIR}/ is the SDK "
                f"(expected exactly one named *-sdk): {names}"
            )
        sdk = named[0]
    packages = [
        _read_package(p, root)
        for directory in PACKAGE_DIRS
        for p in sorted((root / directory).glob("*/pyproject.toml"))
    ]
    packages.extend(package for package in sdks if package is not sdk)
    packages.sort(key=lambda package: package.key)
    versions = sorted({package.version for package in packages}, key=parse_version)
    if len(versions) > 1:
        names = ", ".join(f"{package.name} {package.version}" for package in packages)
        raise ReleaseTrainError(
            f"{pin.repo}: the packages disagree about the release version (every package "
            f"but the SDK carries the release tag's version): {names}"
        )
    release_version = versions[0] if versions else sdk.version
    return Sibling(
        pin=pin,
        root=root,
        sdk=sdk,
        packages=tuple(packages),
        release_version=release_version,
    )


def git_head(root: Path) -> str | None:
    """The commit a checkout sits at, or ``None`` when it is not a git work tree."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    head = result.stdout.strip()
    return head if result.returncode == 0 and SHA1_RE.match(head) else None


def pinned_versions(siblings: list[Sibling]) -> dict[str, tuple[str, str]]:
    """``{normalized package name: (version, "<repo> @ <ref>")}`` across the siblings."""
    versions: dict[str, tuple[str, str]] = {}
    for sibling in siblings:
        for package in sibling.all_packages:
            versions[package.key] = (package.version, f"{sibling.pin.repo} @ {sibling.pin.ref}")
    return versions


# --- version floors in pyproject.toml ------------------------------------------


@dataclass(frozen=True)
class Requirement:
    """A parsed PEP 508 requirement, restricted to the operators the floors use."""

    raw: str
    name: str
    specifiers: tuple[tuple[str, str], ...]

    @property
    def key(self) -> str:
        """The normalized distribution name."""
        return normalize_name(self.name)

    def admits(self, version: str) -> bool:
        """Whether ``version`` satisfies every specifier."""
        candidate = parse_version(version)
        for operator, bound_text in self.specifiers:
            bound = parse_version(bound_text)
            if operator == ">=" and not candidate >= bound:
                return False
            if operator == ">" and not candidate > bound:
                return False
            if operator == "<=" and not candidate <= bound:
                return False
            if operator == "<" and not candidate < bound:
                return False
            if operator == "==" and candidate != bound:
                return False
            if operator == "!=" and candidate == bound:
                return False
            if operator == "~=" and not (
                candidate >= bound and candidate < (bound[0], bound[1] + 1, 0)
            ):
                return False
        return True

    def is_one_minor_window(self) -> bool:
        """Whether the specifiers are exactly ``>=X.Y.Z,<X.(Y+1).0``."""
        if len(self.specifiers) != 2:
            return False
        (low_op, low), (high_op, high) = self.specifiers
        return low_op == ">=" and high_op == "<" and high == next_minor(low)


def parse_requirement(text: str) -> Requirement:
    """Parse ``name[extras]>=X.Y.Z,<A.B.C``; markers and URLs are not supported."""
    match = _REQUIREMENT_RE.match(text)
    if match is None or ";" in text or "@" in text:
        raise ReleaseTrainError(f"cannot parse requirement {text!r}")
    spec = match.group("spec").strip()
    specifiers: list[tuple[str, str]] = []
    if spec:
        for part in spec.split(","):
            spec_match = _SPECIFIER_RE.match(part.strip())
            if spec_match is None:
                raise ReleaseTrainError(f"cannot parse specifier {part.strip()!r} in {text!r}")
            operator, bound = spec_match.group(1), spec_match.group(2).strip()
            parse_version(bound)
            specifiers.append((operator, bound))
    return Requirement(raw=text, name=match.group("name"), specifiers=tuple(specifiers))


def hegemony_requirements(pyproject: Path) -> list[tuple[str, Requirement]]:
    """Every ``hegemony-*`` requirement in ``pyproject.toml`` with where it was declared.

    The base dependencies, every optional-dependency extra and every dependency
    group are read: the SDK floors sit in the base list, the plugin wheels in the
    ``api``/``worker`` extras, and the opt-in wheels the tests exercise in ``dev``.
    """
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReleaseTrainError(f"{pyproject}: missing") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseTrainError(f"{pyproject}: not valid TOML: {exc}") from exc
    project = data.get("project", {})
    sections: list[tuple[str, object]] = [("project.dependencies", project.get("dependencies", []))]
    for extra, items in project.get("optional-dependencies", {}).items():
        sections.append((f"project.optional-dependencies.{extra}", items))
    for group, items in data.get("dependency-groups", {}).items():
        sections.append((f"dependency-groups.{group}", items))

    found: list[tuple[str, Requirement]] = []
    for where, items in sections:
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, str) or not item.lower().startswith("hegemony-"):
                continue
            found.append((where, parse_requirement(item)))
    return found


def in_repo_versions(pyproject: Path) -> dict[str, tuple[str, str]]:
    """``{normalized package name: (version, "this repository: <path>")}`` for the
    packages this repository ships itself.

    Those are the ``[tool.uv.sources]`` path sources inside the repository (the
    extensions under ``extensions/``, the registry's among them), as opposed to
    the sibling checkouts beside it. No pin names them: their requirement is held
    to the version in their own ``pyproject.toml``, built from the same commit.
    """
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReleaseTrainError(f"{pyproject}: missing") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseTrainError(f"{pyproject}: not valid TOML: {exc}") from exc
    root = pyproject.parent.resolve()
    versions: dict[str, tuple[str, str]] = {}
    for spec in data.get("tool", {}).get("uv", {}).get("sources", {}).values():
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str):
            continue
        directory = (root / spec["path"]).resolve()
        if not directory.is_relative_to(root):
            continue
        package = _read_package(directory / "pyproject.toml", root)
        versions[package.key] = (package.version, f"this repository: {package.location}")
    return versions


def floor_violations(pyproject: Path, pinned: dict[str, tuple[str, str]]) -> list[str]:
    """Every ``hegemony-*`` requirement the pinned versions do not satisfy.

    A package this repository ships itself (:func:`in_repo_versions`) is held to
    its own version instead. A requirement naming a package neither a pinned
    sibling nor this repository ships is a violation too: the host cannot claim
    a compatible range for something it was not built with, and a typo in a
    name would otherwise be checked against nothing.
    """
    known = {**in_repo_versions(pyproject), **pinned}
    problems: list[str] = []
    for where, requirement in hegemony_requirements(pyproject):
        pin = known.get(requirement.key)
        if pin is None:
            problems.append(
                f"{pyproject.name} [{where}] requires {requirement.raw!r} but no pinned "
                "sibling ships that package"
            )
            continue
        version, source = pin
        if not requirement.admits(version):
            problems.append(
                f"{pyproject.name} [{where}] {requirement.raw!r} does not admit the pinned "
                f"{requirement.name} {version} ({source})"
            )
    return problems


def lock_mismatches(lock: Path, pinned: dict[str, tuple[str, str]]) -> list[str]:
    """Every pinned package ``uv.lock`` holds at another version or from elsewhere.

    The images and CI install the plugin packages from PyPI at the versions
    ``uv.lock`` records, while the release manifest, the floors and the docs
    follow the pins. The two must name the same releases, or an image would ship
    a plugin the manifest does not describe. A pinned package the lock does not
    hold at all is fine: the platform does not install every wheel a plugin
    release publishes.
    """
    data = tomllib.loads(lock.read_text(encoding="utf-8"))
    problems: list[str] = []
    for package in data.get("package", []):
        pin = pinned.get(normalize_name(package["name"]))
        if pin is None:
            continue
        version, source = pin
        if "registry" not in package.get("source", {}):
            problems.append(
                f"{lock.name}: {package['name']} does not come from the package index "
                f"({package.get('source')}); install the published release instead"
            )
        elif package.get("version") != version:
            problems.append(
                f"{lock.name}: {package['name']} is locked at {package.get('version')} but "
                f"the pin is {version} ({source}); run `uv lock --upgrade-package "
                f"{package['name']}`"
            )
    return problems
