# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Python half of the inventory, read out of ``uv.lock``.

WHY THE LOCKFILE AND NOT THE INSTALLED ENVIRONMENT. ``pip-licenses`` -- what
``task py:licenses:check`` runs -- reports what is installed, which means the
answer depends on which extras the machine happened to sync, and getting an answer
at all requires the sibling plugin checkouts to be present. The lockfile is
committed, is the same on every machine, and states the closure of every extra at
once. It is also the file a reviewer changes when the dependency set changes, so a
bill of materials derived from it moves in the same commit as its cause.

The cost is licences: ``uv.lock`` records no licence metadata whatsoever, and this
module does not invent any. That gap is stated in the output rather than papered
over -- see ``docs/development/sbom.md``.

WHAT IS EASY TO GET WRONG, and is therefore handled explicitly here:

* **Extras of a dependency.** A requirement can name an extra of the package it
  depends on -- ``{ name = "uvicorn", extra = ["standard"] }``. Following only
  ``dependencies`` and ignoring ``extra`` drops four packages that the published
  api image installs (``httptools``, ``uvloop``, ``watchfiles``, ``websockets``),
  and drops them silently, because every one of them is reachable no other way.
* **Environment markers.** Evaluating a PEP 508 marker would make the output
  depend on the machine that generated it -- the interpreter version, the
  platform, the architecture -- which is exactly what a reproducible artefact
  cannot do. Marked edges are therefore followed unconditionally and the marker is
  recorded on the component. That over-reports (Windows-only ``colorama`` is
  listed for a Linux image) rather than under-reports, and the direction matters:
  a package listed but absent is a false positive a reader can see and dismiss,
  while a package installed but unlisted is the failure an SBOM exists to prevent.
* **Per-platform wheels.** A package can carry two dozen wheels, one per
  platform-and-interpreter combination. Recording one of their hashes would assert
  something false about every other platform, so hashes are recorded only where
  they are platform-independent; :func:`_hashes` says exactly when.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

from scripts.sbom.model import (
    LIBRARY,
    Component,
    normalize_pypi_name,
    purl_pypi,
)

# The source kinds ``uv.lock`` uses for a dependency resolved from a local
# checkout rather than a registry. All of them mean the same thing here: the
# distribution is built from a path this repository controls, so no package URL
# can honestly point at it -- a `pkg:pypi/...` would name a registry release that
# may not exist and, if it does, may not be these bytes.
_LOCAL_SOURCES = ("editable", "directory", "path", "virtual")

# Resolved from an index. The only shape for which a `pkg:pypi/...` package URL is
# true, because it is the only one whose name and version identify a release
# anybody else can fetch.
_REGISTRY_SOURCES = ("registry",)

# The lockfile format this walk was written against. `uv` records a `version` for
# the format and a `revision` for additive changes within it; only the former is
# asserted. Pinning the revision too would fail the gate on a routine `uv` upgrade
# that added a field nothing here reads, and a gate that fires on unrelated
# upgrades is a gate that gets removed.
_SUPPORTED_LOCK_VERSION = 1


def load(lock_path: Path) -> dict[str, Any]:
    """Parse ``uv.lock``.

    Split out so the closure walk can be exercised against a hand-built lockfile
    in tests without touching the filesystem twice.
    """
    return tomllib.loads(lock_path.read_text(encoding="utf-8"))


def _index(lock: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Packages by name, refusing a lockfile that holds one name at two versions.

    ``uv`` writes one entry per name for a single resolution, but a lockfile whose
    resolution forks -- this one already carries top-level ``resolution-markers``
    at the 3.13 boundary -- records the same distribution once per fork. Building
    the index with a plain comprehension kept whichever came last and dropped the
    other silently: the surviving entry would absorb the wrong version and the
    wrong wheel hash, every edge would point at it, and any package reachable only
    through the dropped fork would vanish from the documents with no error and no
    composition saying so.

    So it fails instead. Every other lockfile hazard this module can meet is loud
    -- an unsupported format version, a requirement with no entry, an unreadable
    source -- and this was the one that was not.
    """
    index: dict[str, dict[str, Any]] = {}
    for package in lock.get("package", []):
        name = package["name"]
        if (previous := index.get(name)) is not None:
            raise SystemExit(
                f"uv.lock: '{name}' appears twice, at "
                f"{previous.get('version', '?')} and {package.get('version', '?')}. "
                f"That is a forked resolution, which scripts/sbom/python_lock.py "
                f"cannot represent: it would report one version and hide the other. "
                f"Teach the closure walk to carry a version per fork before "
                f"trusting the bill of materials."
            )
        index[name] = package
    return index


def _requirements(package: dict[str, Any], extras: frozenset[str]) -> list[dict[str, Any]]:
    """The requirement records a package contributes when ``extras`` are selected.

    Dependency groups are read only for the root project: ``uv`` records
    ``[package.dev-dependencies]`` there, and a transitive dependency's own dev
    group is not installed by anything, so following it would inflate the closure
    with packages that never ship.
    """
    requirements = list(package.get("dependencies", []))
    optional = package.get("optional-dependencies", {})
    for extra in sorted(extras):
        requirements.extend(optional.get(extra, []))
    return requirements


def closure(
    lock: dict[str, Any],
    root: str,
    extras: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
) -> tuple[dict[str, frozenset[str]], dict[str, tuple[str, ...]]]:
    """Resolve which packages, and which of their extras, ``root`` pulls in.

    Returns the selected packages mapped to the union of extras selected for each,
    and the environment markers seen on the edges that reached each package.

    The walk is a fixed point rather than a single pass because an extra can be
    selected after the package carrying it was already visited: ``sqlalchemy``
    arrives as a plain requirement of one extra and as ``sqlalchemy[asyncio]``
    from another, and whichever order the queue happens to reach them in, the
    result has to include ``greenlet``. Iterating until nothing changes makes the
    answer independent of that order, which is a determinism requirement and not
    only a correctness one.
    """
    if (found := lock.get("version", _SUPPORTED_LOCK_VERSION)) != _SUPPORTED_LOCK_VERSION:
        raise SystemExit(
            f"uv.lock: format version {found}, expected {_SUPPORTED_LOCK_VERSION}. "
            f"Re-read the closure walk in scripts/sbom/python_lock.py against the "
            f"new format before trusting the bill of materials."
        )
    index = _index(lock)
    root_package = index[root]

    seeds = list(root_package.get("dependencies", []))
    optional = root_package.get("optional-dependencies", {})
    for extra in extras:
        seeds.extend(optional.get(extra, []))
    dev = root_package.get("dev-dependencies", {})
    for group in groups:
        seeds.extend(dev.get(group, []))

    selected: dict[str, frozenset[str]] = {}
    markers: dict[str, set[str]] = {}
    # Packages reached by at least one requirement that carries no marker. Such a
    # package is installed on every platform whatever the *other* requirements for
    # it say, so its markers must be discarded rather than unioned.
    #
    # `greenlet` is the case that matters and it is not hypothetical: `sqlalchemy`
    # lists it under `dependencies` with a `platform_machine == ...` marker and
    # again under `optional-dependencies.asyncio` with none. All three Python
    # images install `sqlalchemy[asyncio]`, so greenlet ships everywhere -- yet
    # recording the marker told a reader it is absent on s390x, i686 and armv7l,
    # which is the under-report direction the honesty contract exists to prevent.
    unconditional: set[str] = set()

    def offer(requirements: list[dict[str, Any]]) -> bool:
        """Record each requirement; report whether anything new was learned."""
        changed = False
        for requirement in requirements:
            name = requirement["name"]
            if name not in index:
                # A requirement naming a package the lockfile does not contain
                # means the lockfile is inconsistent with itself. Reporting the
                # inconsistency beats emitting a bill of materials with a hole.
                raise SystemExit(f"uv.lock: '{name}' is required but has no [[package]] entry")
            wanted = frozenset(requirement.get("extra", ()))
            current = selected.get(name)
            if current is None or not wanted <= current:
                selected[name] = wanted if current is None else current | wanted
                changed = True
            marker = requirement.get("marker")
            if not marker:
                if name not in unconditional:
                    unconditional.add(name)
                    changed = True
            elif marker not in markers.get(name, ()):
                markers.setdefault(name, set()).add(marker)
                changed = True
        return changed

    offer(seeds)
    while True:
        # A list, not a generator: `any` short-circuits, and skipping the rest of
        # a pass the moment one package reports progress would make the number of
        # passes -- though not the result -- depend on dictionary order.
        progress = [
            offer(_requirements(index[name], extras_for))
            for name, extras_for in sorted(selected.items())
        ]
        if not any(progress):
            break

    return (
        selected,
        {
            name: tuple(sorted(found))
            for name, found in markers.items()
            if name not in unconditional
        },
    )


def _sha256(artifact: dict[str, Any]) -> str:
    """The SHA-256 hex digest ``uv`` recorded for one distribution file."""
    algorithm, _, value = artifact.get("hash", "").partition(":")
    return value if algorithm == "sha256" else ""


def _hashes(package: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """The hash of the artefact that is actually installed, or nothing.

    CycloneDX's ``hashes`` means "the hashes of this component", and a ``hash``
    object carries only an algorithm and a value -- there is nowhere to say which
    file a digest belongs to. Emitting both the sdist and the wheel digest as
    ``SHA-256`` therefore produced two contradictory values per component, at most
    one of which could ever match what the image installed, with nothing to tell
    them apart.

    So this returns the wheel digest, and only when the release has exactly one
    wheel: that is the ``py3-none-any`` case, where the same file is installed on
    every platform. Where several wheels exist, ``uv`` installs one of them chosen
    by platform, and no single hash is true of the component -- the sdist's least of
    all, since those bytes never enter the image. The sdist digest is still
    recorded, as ``hegemony:pypi:sdist-sha256``, where its meaning is explicit.
    """
    wheels = package.get("wheels", [])
    if len(wheels) == 1 and (digest := _sha256(wheels[0])):
        return (("SHA-256", digest),)
    return ()


def _source_kind(package: dict[str, Any]) -> str:
    """Which of ``uv``'s source tables this package was resolved from.

    An unrecognised shape stops the generator. ``uv`` can also resolve a package
    from a Git revision or a direct URL, and neither is a PyPI release: treating
    one as ``registry`` -- which is what any "everything not local is a registry"
    default does -- would emit ``pkg:pypi/<name>@<version>`` for code that came
    from a branch, and a scanner would then look up the advisories of a
    completely different artefact. Failing is the only safe response to a source
    shape nobody here has decided how to describe.
    """
    kind = next(iter(package.get("source", {})), "")
    if kind not in (*_LOCAL_SOURCES, *_REGISTRY_SOURCES):
        raise SystemExit(
            f"uv.lock: '{package['name']}' has an unsupported source "
            f"{kind or '(none)'!r}. Teach scripts/sbom/python_lock.py how to build "
            f"a package URL for it before regenerating the bill of materials."
        )
    return kind


LICENCE_MAP = "THIRD-PARTY-LICENSES.json"


def licences(repo_root: Path) -> dict[str, str]:
    """The licence each pinned distribution declares, keyed ``name==version``.

    ``uv.lock`` has no licence field -- the key does not exist in its schema --
    so without this every PyPI component came out unlicensed while the npm half
    of the same document sat near complete, because ``package-lock.json`` does
    carry one. The map is generated by ``scripts/generate-python-licenses.py``
    and committed, which keeps this generator reading committed files only.

    Entries whose ``source`` is ``unknown`` are dropped rather than emitted as a
    placeholder: an absent licence still has to mean "nobody knows", not
    "nobody looked".
    """
    path = repo_root / LICENCE_MAP
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    return {
        key: entry["license"]
        for key, entry in document.get("packages", {}).items()
        if entry.get("license")
    }


def component_key(package: dict[str, Any]) -> str:
    """The ``bom-ref`` a package will carry, without building the whole component.

    Dependency edges need the identity of a package the walk has not necessarily
    reached yet, and deriving it twice in two places is how a graph ends up
    pointing at references that do not exist.
    """
    normalized = normalize_pypi_name(package["name"])
    version = package.get("version", "")
    if _source_kind(package) in _LOCAL_SOURCES:
        return f"pypi-local:{normalized}@{version}"
    return purl_pypi(normalized, version)


def component(
    package: dict[str, Any],
    markers: tuple[str, ...],
    first_party: frozenset[str],
    licence_map: dict[str, str] | None = None,
) -> Component:
    """One ``[[package]]`` entry as a model component."""
    name = package["name"]
    version = package.get("version", "")
    kind = _source_kind(package)
    local = kind in _LOCAL_SOURCES
    normalized = normalize_pypi_name(name)

    properties: list[tuple[str, str]] = [("hegemony:pypi:source", kind)]
    external: list[tuple[str, str]] = []

    if local:
        # A local path is not a package URL. Recording the path instead says
        # where the code came from without claiming a registry release exists.
        properties.append(("hegemony:pypi:local-path", str(package["source"][kind])))
        purl = ""
    else:
        purl = purl_pypi(name, version)
        if registry := package.get("source", {}).get("registry", ""):
            external.append(("distribution", registry))

    if normalized in first_party:
        # First-party distributions are Hegemony's own code: built from this
        # checkout, or published to PyPI by the hegemony-sh organisation from the
        # plugin repositories. Flagged rather than licensed: the flag is derivable
        # from pyproject.toml, whereas each plugin's licence is a fact about
        # another repository that this one does not record.
        properties.append(("hegemony:first-party", "true"))

    # Named rather than left as a bare entry in `hashes`: a digest whose artefact
    # nobody states is a digest nobody can check. See :func:`_hashes`.
    if sdist := _sha256(package.get("sdist", {})):
        properties.append(("hegemony:pypi:sdist-sha256", sdist))
    wheels = package.get("wheels", [])
    if len(wheels) > 1:
        properties.append(("hegemony:pypi:wheels", str(len(wheels))))
    # One property per requirement that carried a marker. The package is installed
    # when ANY of them holds -- they are alternatives, not a conjunction -- and a
    # package required unconditionally anywhere carries none of them at all.
    for marker in markers:
        properties.append(("hegemony:pypi:marker", marker))

    # Only third-party registry distributions get a licence. A local or
    # first-party package is Hegemony's own, the licence map does not cover it,
    # and the flag above already says which it is.
    declared = (
        ""
        if local or normalized in first_party
        else (licence_map or {}).get(f"{name}=={version}", "")
    )

    return Component(
        key=component_key(package),
        name=normalized,
        kind=LIBRARY,
        version=version,
        purl=purl,
        licenses=(declared,) if declared else (),
        hashes=_hashes(package),
        properties=tuple(properties),
        external_references=tuple(external),
    )


def components(
    lock: dict[str, Any],
    root: str,
    extras: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
    first_party: frozenset[str] = frozenset(),
    licence_map: dict[str, str] | None = None,
) -> tuple[Component, ...]:
    """Every Python distribution in the closure of ``root`` under ``extras``.

    Dependency edges are filled in on each component so the document can carry a
    real graph: the lockfile knows who requires whom, and dropping that would make
    every dependency look like a direct one.
    """
    selected, markers = closure(lock, root, extras, groups)
    index = _index(lock)

    resolved: list[Component] = []
    for name, extras_for in sorted(selected.items()):
        edges = {
            component_key(index[requirement["name"]])
            for requirement in _requirements(index[name], extras_for)
            if requirement["name"] in selected
        }
        resolved.append(
            replace(
                component(index[name], markers.get(name, ()), first_party, licence_map),
                depends_on=tuple(sorted(edges)),
            )
        )
    return tuple(sorted(resolved, key=Component.sort_key))


def root_requirements(
    lock: dict[str, Any],
    root: str,
    extras: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """The keys of the packages ``root`` requires directly, for the top of the graph."""
    index = _index(lock)
    root_package = index[root]
    direct = list(root_package.get("dependencies", []))
    for extra in extras:
        direct.extend(root_package.get("optional-dependencies", {}).get(extra, []))
    for group in groups:
        direct.extend(root_package.get("dev-dependencies", {}).get(group, []))
    return tuple(sorted({component_key(index[r["name"]]) for r in direct if r["name"] in index}))
