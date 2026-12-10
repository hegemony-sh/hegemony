# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A throwaway platform checkout with sibling plugin repositories beside it.

The release-train scripts read three things -- the pins file, the sibling
checkouts at ``../<repo>`` and ``pyproject.toml`` -- so the fixture builds all
three under one temporary directory in the same layout CI's ``checkout-siblings``
action produces. The siblings are real (tiny) git repositories, because the
scripts verify each one sits at its pinned commit with ``git rev-parse``.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

_GIT_IDENTITY = ["-c", "user.name=release-train", "-c", "user.email=release-train@example.invalid"]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *_GIT_IDENTITY, "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _pyproject(name: str, version: str) -> str:
    return f'[project]\nname = "{name}"\nversion = "{version}"\n'


def wheel_name(package: str, version: str) -> str:
    """The file name the plugin release workflow publishes for a package."""
    return f"{package.replace('-', '_')}-{version}-py3-none-any.whl"


def digest_for(name: str) -> str:
    """A deterministic fake sha256 for a wheel name."""
    return hashlib.sha256(name.encode()).hexdigest()


@dataclass
class SiblingSpec:
    """What a fake plugin repository ships."""

    repo: str
    sdk: str
    version: str
    packages: dict[str, str] = field(default_factory=dict)  # location -> distribution name
    #: The SDK's own version, when it differs from the release version (the
    #: step SDK's does); ``None`` gives it the release version.
    sdk_version: str | None = None
    #: Packages (by location) a later release left alone: each keeps the
    #: version of the older release that published it.
    older: dict[str, str] = field(default_factory=dict)

    def package_version(self, location: str) -> str:
        """The version the package at ``location`` carries."""
        return self.older.get(location, self.version)

    @property
    def sdk_release(self) -> str:
        """The version the SDK package carries."""
        return self.sdk_version or self.version

    @property
    def tag(self) -> str:
        """The release tag: the highest version a package carries."""
        return f"v{self.version}"


@dataclass
class Workspace:
    """The temporary platform checkout and its siblings."""

    root: Path  # the platform repository
    siblings: dict[str, SiblingSpec]
    commits: dict[str, str]

    @property
    def pins_path(self) -> Path:
        """The pins file inside the platform checkout."""
        return self.root / ".github" / "plugin-pins.json"

    @property
    def pyproject(self) -> Path:
        """The platform's ``pyproject.toml``."""
        return self.root / "pyproject.toml"

    def write_pins(self, pins: dict[str, dict[str, str]]) -> None:
        """Replace the pins file."""
        self.pins_path.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")

    def pin(self, repo: str, *, ref: str | None = None, commit: str | None = None) -> None:
        """Rewrite one pin, defaulting to the repository's release tag and real HEAD."""
        pins = json.loads(self.pins_path.read_text(encoding="utf-8"))
        pins[repo] = {
            "ref": ref if ref is not None else self.siblings[repo].tag,
            "commit": commit if commit is not None else self.commits[repo],
        }
        self.write_pins(pins)

    def write_pyproject(self, requirements: dict[str, list[str]]) -> None:
        """Write a ``pyproject.toml`` whose ``hegemony-*`` requirements are the given ones.

        ``requirements`` maps a section (``dependencies``, an extra name, or a
        ``group:<name>``) to its requirement strings.
        """
        lines = ['[project]\nname = "hegemony"\nversion = "3.2.0"\n']
        base = requirements.get("dependencies", [])
        lines.append("dependencies = [\n" + "".join(f'    "{r}",\n' for r in base) + "]\n")
        extras = {
            k: v
            for k, v in requirements.items()
            if k != "dependencies" and not k.startswith("group:")
        }
        if extras:
            lines.append("\n[project.optional-dependencies]\n")
            for extra, items in extras.items():
                lines.append(f"{extra} = [\n" + "".join(f'    "{r}",\n' for r in items) + "]\n")
        groups = {k[len("group:") :]: v for k, v in requirements.items() if k.startswith("group:")}
        if groups:
            lines.append("\n[dependency-groups]\n")
            for group, items in groups.items():
                lines.append(f"{group} = [\n" + "".join(f'    "{r}",\n' for r in items) + "]\n")
        self.pyproject.write_text("".join(lines), encoding="utf-8")

    def sha256sums(self, repo: str, tag: str | None = None) -> str:
        """The ``SHA256SUMS`` text the release ``tag`` of ``repo`` (default: its tag) publishes.

        A release publishes the packages at its own version; the pinned release
        also publishes the SDK.
        """
        spec = self.siblings[repo]
        version = (tag or spec.tag).removeprefix("v")
        names = [wheel_name(spec.sdk, spec.sdk_release)] if version == spec.version else []
        names += [
            wheel_name(dist, version)
            for location, dist in spec.packages.items()
            if spec.package_version(location) == version
        ]
        return "".join(f"{digest_for(name)}  dist/{name}\n" for name in sorted(names))


DEFAULT_SIBLINGS = [
    SiblingSpec(
        "hegemony-inventory-plugins",
        "hegemony-inventory-sdk",
        "0.4.0",
        {"plugins/inventory_netbox": "hegemony-inventory-netbox"},
    ),
    SiblingSpec(
        "hegemony-step-plugins",
        "hegemony-step-sdk",
        "0.3.1",
        {
            "plugins/steps_general": "hegemony-steps-general",
            "transports/transport_netmiko": "hegemony-transport-netmiko",
            "probes/probe_net": "hegemony-probe-net",
        },
    ),
]

DEFAULT_REQUIREMENTS = {
    "dependencies": ["hegemony-inventory-sdk>=0.4.0,<0.5.0", "hegemony-step-sdk>=0.3.0,<0.4.0"],
    "api": [
        "hegemony-steps-general>=0.3.0,<0.4.0",
        "hegemony-probe-net>=0.3.0,<0.4.0",
        "hegemony-transport-netmiko>=0.3.0,<0.4.0",
    ],
    "group:dev": ["hegemony-steps-general>=0.3.0,<0.4.0"],
}


def build_workspace(base: Path, siblings: list[SiblingSpec] | None = None) -> Workspace:
    """Create the platform checkout and the sibling repositories under ``base``."""
    specs = siblings if siblings is not None else DEFAULT_SIBLINGS
    root = base / "hegemony"
    (root / ".github").mkdir(parents=True)
    commits: dict[str, str] = {}
    for spec in specs:
        sibling = base / spec.repo
        sdk_dir = sibling / "packages" / spec.sdk.removeprefix("hegemony-").replace("-", "_")
        sdk_dir.mkdir(parents=True)
        (sdk_dir / "pyproject.toml").write_text(
            _pyproject(spec.sdk, spec.sdk_release), encoding="utf-8"
        )
        for location, dist in spec.packages.items():
            package_dir = sibling / location
            package_dir.mkdir(parents=True)
            (package_dir / "pyproject.toml").write_text(
                _pyproject(dist, spec.package_version(location)), encoding="utf-8"
            )
        _git(sibling, "init", "-q")
        _git(sibling, "add", ".")
        _git(sibling, "commit", "-q", "-m", f"release {spec.tag}")
        commits[spec.repo] = _git(sibling, "rev-parse", "HEAD")
    workspace = Workspace(root=root, siblings={s.repo: s for s in specs}, commits=commits)
    workspace.write_pins(
        {spec.repo: {"ref": spec.tag, "commit": commits[spec.repo]} for spec in specs}
    )
    workspace.write_pyproject(DEFAULT_REQUIREMENTS)
    return workspace


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    """A release-ready platform checkout: every pin at its tag, every floor satisfied."""
    return build_workspace(tmp_path)
