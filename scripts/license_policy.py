# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which distributions are first-party, and therefore outside the license gate.

``pip-licenses --allow-only`` checks every installed distribution against
``.licenses-allowed.txt``. The first-party ``hegemony*`` distributions are AGPL
like the platform itself and would fail that allowlist, so they are excluded
with ``--ignore-packages``; the same set is excluded from the generated
third-party attribution, because Hegemony's own code is not third-party.

This module exists because the obvious shortcut for both is wrong. Selecting by
name prefix -- every distribution matching ``hegemony*`` -- looks equivalent and
is not: ``pip-licenses`` matches ``--ignore-packages`` by exact normalized name,
so a third-party distribution that merely starts with ``hegemony`` would be
handed a permanent exemption from the license gate by nothing more than its
name, and would simultaneously be dropped from the attribution file it belongs
in. Both consumers therefore derive the set from the same authoritative place.

That place is ``[tool.uv.sources]`` in ``pyproject.toml``: the local path
dependencies resolved from the sibling plugin checkouts.

Implementation lives here rather than in ``scripts/first-party-packages.py``
because a hyphenated filename is not importable; that script is a thin CLI over
this function.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PYPROJECT = REPO_ROOT / "pyproject.toml"


def _is_local_path_source(spec: object) -> bool:
    """Whether a ``[tool.uv.sources]`` value always resolves to a local checkout.

    uv allows a source to be a single table, or a list of tables disambiguated
    by PEP 508 environment markers. A marker means the source is conditional:
    when it does not apply, uv falls back to the registry, and the distribution
    that actually gets installed is one nobody here reviewed.

    Rather than evaluate markers -- which would make the answer depend on the
    machine asking -- anything conditional is treated as not-first-party. The
    cost of being wrong in that direction is a first-party package facing the
    allowlist, which is noisy; the cost of the other direction is a third-party
    package silently exempt from it, which is the hole this module exists to
    close.
    """
    if isinstance(spec, dict):
        return "path" in spec and "marker" not in spec
    if isinstance(spec, list):
        # Every alternative must be an unconditional local path for the
        # distribution to be first-party under all resolutions. uv requires the
        # markers of a multi-entry list to be disjoint, so a list holds at most
        # one unmarked entry -- which makes this True only for the single-entry
        # unmarked local path, the table form spelled differently. Rejecting
        # the list form outright instead would push a distribution built from a
        # local checkout at the allowlist, and the cure for that noise is a
        # first-party AGPL entry in .licenses-allowed.txt, which would exempt
        # that licence for genuinely third-party packages too.
        return bool(spec) and all(_is_local_path_source(entry) for entry in spec)
    return False


def _requirement_name(text: str) -> str:
    """The distribution name of a PEP 508 requirement string."""
    return re.split(r"[\s\[<>=!~;@(]", text.strip(), maxsplit=1)[0]


def pinned_plugin_packages(pyproject: Path = DEFAULT_PYPROJECT) -> list[str]:
    """The ``hegemony-*`` packages ``pyproject.toml`` itself declares.

    These are the plugin packages (SDKs, core steps, probes, transports, the core
    notification transports and the Vault backend) that the platform installs
    from PyPI. Each is Hegemony's own AGPL code from a plugin repository pinned in
    ``.github/plugin-pins.json``, and the release-train check
    (``task release:manifest:check``, run by CI on every pull request) fails when
    a declared ``hegemony-*`` requirement is not a package of a pinned plugin
    release, or when ``uv.lock`` takes it at another version. That check is what
    makes the name safe to trust here. A ``hegemony-*`` distribution that only
    arrives as somebody else's dependency is not declared here, so it still faces
    the allowlist like any third-party package.
    """
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project", {})
    sections = [project.get("dependencies", [])]
    sections += list(project.get("optional-dependencies", {}).values())
    sections += list(data.get("dependency-groups", {}).values())
    names = {
        _requirement_name(item)
        for items in sections
        if isinstance(items, list)
        for item in items
        if isinstance(item, str) and item.lower().startswith("hegemony-")
    }
    return sorted(names)


def first_party_packages(pyproject: Path = DEFAULT_PYPROJECT) -> list[str]:
    """The project itself, every unconditional local-path dependency, and the
    pinned plugin packages (:func:`pinned_plugin_packages`).

    Other registry, Git and URL sources are excluded deliberately, even under the
    hegemony-sh organisation: nothing here ties them to a release this repository
    pins, so they face the allowlist like any other third-party distribution. The
    safe default is to check, not to skip.
    """
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))

    names: list[str] = []
    project_name = data.get("project", {}).get("name")
    if project_name:
        names.append(project_name)

    sources = data.get("tool", {}).get("uv", {}).get("sources", {})
    names.extend(name for name, spec in sources.items() if _is_local_path_source(spec))
    names.extend(pinned_plugin_packages(pyproject))

    return sorted(set(names))


DEFAULT_LICENSE_MAP = REPO_ROOT / "THIRD-PARTY-LICENSES.json"
DEFAULT_ALLOWLIST = REPO_ROOT / ".licenses-allowed.txt"
DEFAULT_LOCK = REPO_ROOT / "uv.lock"


def allowed_licenses(allowlist: Path = DEFAULT_ALLOWLIST) -> set[str]:
    """The allowlist entries, lower-cased as ``pip-licenses`` compares them."""
    lines = allowlist.read_text(encoding="utf-8").splitlines()
    return {line.strip().lower() for line in lines if line.strip() and not line.startswith("#")}


def reviewed_packages(
    lock: Path = DEFAULT_LOCK,
    license_map: Path = DEFAULT_LICENSE_MAP,
    allowlist: Path = DEFAULT_ALLOWLIST,
) -> list[str]:
    """Locked distributions whose licence was read by hand and is allowed.

    Some distributions ship a permissive licence file but no licence metadata
    at all, so ``pip-licenses`` reports ``UNKNOWN`` and the gate fails on a
    licence nobody disputes. ``THIRD-PARTY-LICENSES.json`` records the reviewed
    answer for one exact release (``source: reviewed``).

    ``pip-licenses`` ignores by name, not by version, so a name is returned
    only when EVERY version ``uv.lock`` pins for it has a reviewed entry whose
    licence is on the allowlist. A bump to an unreviewed release therefore
    drops the exemption and the gate checks it again; and
    ``generate-python-licenses.py --check`` fails on that release until it is
    reviewed. The gate installs from the lock (``--frozen``), so the lock is
    what is installed.
    """
    allowed = allowed_licenses(allowlist)
    entries = json.loads(license_map.read_text(encoding="utf-8")).get("packages", {})
    reviewed = {
        key
        for key, entry in entries.items()
        if entry.get("source") == "reviewed" and entry.get("license", "").lower() in allowed
    }
    locked: dict[str, set[str]] = {}
    for package in tomllib.loads(lock.read_text(encoding="utf-8")).get("package", []):
        locked.setdefault(package["name"], set()).add(str(package.get("version", "")))
    return sorted(
        name
        for name, versions in locked.items()
        if all(f"{name}=={version}" in reviewed for version in versions)
    )
