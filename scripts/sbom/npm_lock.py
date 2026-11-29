# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The UI half of the inventory, read out of ``apps/ui/package-lock.json``.

WHAT THE UI IMAGE ACTUALLY CONTAINS is the thing to get right here, and it is not
what ``node_modules`` contains. ``deploy/compose/Dockerfile.ui.prod`` runs
``npm ci`` and ``npm run build`` in a ``node:24-alpine`` stage, then starts again
from ``nginx:alpine`` and copies in only the built ``dist/``. So no npm package
ships as a package: what ships is a bundle whose bytes came from the source and
from the libraries the source imports.

That makes a plain "drop the devDependencies" filter the wrong answer in both
directions. It would drop packages whose code a bundler inlines into the shipped
bundle, and it would imply that everything remaining is present in the runtime
image, which none of it is. Both trees are therefore listed, distinguished by
CycloneDX ``scope``: the production tree is ``required`` -- it is what the bundle
is built out of -- and the development tree is ``excluded``, which is CycloneDX's
way of saying "present in the build, not in the deployed artefact, and not to be
counted against it in vulnerability analysis". Nothing is silently dropped, and
nothing is silently promoted.

DEPENDENCY EDGES are resolved rather than guessed. A lockfile entry lists its
requirements by name and semver range, not by lockfile path, so the graph has to
be reconstructed with npm's own lookup rule: search the requiring package's own
``node_modules``, then each parent's, up to the top. :func:`_resolve` implements
exactly that. Skipping it and emitting a flat component list would produce a
document in which every one of 734 packages looks like a direct dependency of the
application.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from scripts.sbom.model import (
    EXCLUDED,
    LIBRARY,
    REQUIRED,
    Component,
    purl_npm,
)

# npm writes Subresource Integrity strings: `<alg>-<base64>`, occasionally several
# space-separated. Only these algorithms appear in practice, and each maps to a
# CycloneDX hash algorithm name; anything else is skipped rather than guessed at.
_INTEGRITY_ALGORITHMS = {"sha512": "SHA-512", "sha384": "SHA-384", "sha256": "SHA-256"}

_MARKER = "node_modules/"


def load(lock_path: Path) -> dict[str, Any]:
    """Parse ``package-lock.json``."""
    return json.loads(lock_path.read_text(encoding="utf-8"))


def package_name(lock_path: str) -> str:
    """The package name a lockfile path denotes.

    The name is everything after the *last* ``node_modules/``, which is what makes
    a nested ``node_modules/vite/node_modules/esbuild`` resolve to ``esbuild`` and
    a scoped ``node_modules/@babel/code-frame`` resolve to ``@babel/code-frame``
    rather than to ``code-frame``. Splitting on ``/`` and taking the last segment
    gets the second case wrong and would merge distinct scoped packages.
    """
    _, _, name = lock_path.rpartition(_MARKER)
    return name


def _resolve(importer: str, dependency: str, paths: set[str]) -> str | None:
    """The lockfile path ``dependency`` resolves to when required from ``importer``.

    Node's resolution walks outward: the requiring package's own ``node_modules``
    first, then its parent's, and so on to the top level. npm's dedupe relies on
    that, so the same rule is the only one that reproduces the tree npm installed.
    """
    prefix = importer
    while True:
        candidate = f"{prefix}/{_MARKER}{dependency}" if prefix else f"{_MARKER}{dependency}"
        if candidate in paths:
            return candidate
        if not prefix:
            return None
        cut = prefix.rfind(f"/{_MARKER}")
        prefix = "" if cut == -1 else prefix[:cut]


def _licenses(entry: dict[str, Any]) -> tuple[str, ...]:
    """The licence strings an entry declares, in whatever shape npm wrote them.

    npm normalises most manifests to a plain SPDX string, but the field is
    whatever the package author put in ``package.json``: older packages use
    ``{"type": ...}`` and a few use a list of those. An unrecognised shape yields
    nothing, which the serializer renders as "unknown" -- the honest outcome, and
    distinguishable from a package that genuinely declares no licence.
    """
    declared = entry.get("license")
    if isinstance(declared, str):
        return (declared,) if declared else ()
    if isinstance(declared, dict):
        kind = declared.get("type")
        return (kind,) if isinstance(kind, str) and kind else ()
    if isinstance(declared, list):
        found = []
        for item in declared:
            if isinstance(item, str) and item:
                found.append(item)
            elif isinstance(item, dict) and isinstance(item.get("type"), str):
                found.append(item["type"])
        return tuple(sorted(set(found)))
    return ()


def _hashes(entry: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """The integrity hashes an entry carries, converted to hex.

    Subresource Integrity encodes the digest in base64; every SBOM format wants
    hex. The conversion is done here rather than left as base64 so that a reader
    can compare the value against ``sha512sum`` output directly.
    """
    hashes: list[tuple[str, str]] = []
    for token in entry.get("integrity", "").split():
        algorithm, _, encoded = token.partition("-")
        name = _INTEGRITY_ALGORITHMS.get(algorithm)
        if not name or not encoded:
            continue
        try:
            digest = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
        hashes.append((name, digest.hex()))
    return tuple(sorted(hashes))


def _component(path: str, entry: dict[str, Any]) -> Component:
    """One lockfile entry as a model component.

    The name comes from the path, which is where npm actually installed the package.
    An aliased install (``"dep": "npm:real-pkg@1.2.3"``) breaks that: the directory
    carries the alias and ``entry["name"]`` carries the real package. Emitting the
    alias would publish a package URL naming a package that does not exist on the
    registry, and if the alias collided with a genuinely installed package at the
    same version the two would merge into one component carrying both licences.
    Neither is a document worth shipping, so an alias stops generation instead --
    the same choice this package makes for every other lockfile shape it has not
    been taught to read.
    """
    name = package_name(path)
    if (declared := entry.get("name")) and declared != name:
        raise SystemExit(
            f"apps/ui/package-lock.json: '{path}' is an aliased install of "
            f"'{declared}'. Teach scripts/sbom/npm_lock.py to carry the real name "
            f"through _component, components() and root_requirements() before "
            f"trusting the bill of materials."
        )
    version = entry.get("version", "")
    development = bool(entry.get("dev") or entry.get("devOptional"))

    properties: list[tuple[str, str]] = [
        ("hegemony:npm:tree", "development" if development else "production")
    ]
    if entry.get("optional"):
        # npm reached this package only through an optional edge, so it may be
        # absent from a given install. Platform-gated binaries are the familiar
        # case but not the only one: an ordinary `optionalDependencies` entry whose
        # install script fails is skipped too. Listing it without saying so would
        # imply every one of them is present in every build.
        properties.append(("hegemony:npm:optional", "true"))
    if "integrity" not in entry:
        # 36 entries in the current lockfile carry neither `resolved` nor
        # `integrity`. Recording the absence keeps an empty hash list from being
        # read as "this generator does not extract hashes".
        properties.append(("hegemony:npm:integrity", "absent"))
    bundled = entry.get("bundleDependencies")
    if isinstance(bundled, list) and bundled:
        # A bundled dependency's code is physically inside this package's tarball.
        # Each is also a component of its own here -- verified by a test, because a
        # bundled package with no separate entry would otherwise be code that ships
        # and appears nowhere. Recording the set says the bytes exist in two
        # places, which a reader chasing a vulnerability to its file needs to know.
        properties.append(("hegemony:npm:bundles", " ".join(sorted(bundled))))

    external: list[tuple[str, str]] = []
    if resolved := entry.get("resolved", ""):
        external.append(("distribution", resolved))

    return Component(
        key=purl_npm(name, version),
        name=name,
        kind=LIBRARY,
        version=version,
        purl=purl_npm(name, version),
        licenses=_licenses(entry),
        hashes=_hashes(entry),
        scope=EXCLUDED if development else REQUIRED,
        properties=tuple(properties),
        external_references=tuple(external),
    )


def _requirement_names(entry: dict[str, Any]) -> list[str]:
    """Every package name an entry depends on, across npm's dependency fields.

    ``peerDependencies`` are included because npm 7 and later install them, and
    they are in this lockfile as ordinary entries; excluding them would leave
    real edges out of the graph. ``devDependencies`` appear only on the root
    entry, where they are the whole point.

    A peer marked optional in ``peerDependenciesMeta`` is still named here, because
    whether npm installed it is a question about the lockfile rather than about the
    declaration: in this lockfile 135 of the 149 optional peers resolve to an entry
    npm did install and 14 do not. Subtracting all 149 up front dropped those 135
    real edges. :func:`_optional_peers` names the exception so the two callers that
    need it can apply it where it is true -- an unresolvable optional peer is not a
    hole in the graph, a resolvable one is an edge.
    """
    names: set[str] = set()
    for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        required = entry.get(field)
        if isinstance(required, dict):
            names.update(required)
    return sorted(names)


def _optional_peers(entry: dict[str, Any]) -> frozenset[str]:
    """Peers ``peerDependenciesMeta`` marks optional and no other field demands.

    npm may or may not install one of these, and the lockfile is the only place
    that says which. So the name is kept as a requirement -- it becomes an edge
    when it resolves -- but its absence is not counted against the graph. Without
    that second half every one of the 14 unresolvable names in this lockfile looked
    like a hole, which made the documents declare the npm dependency relationships
    incomplete: the generator asserting an ignorance it did not have, about the one
    ecosystem whose graph it resolves in full. An *optionalDependency* npm skipped
    for a platform mismatch is a different case and still counts, because there the
    package really is missing.
    """
    meta = entry.get("peerDependenciesMeta")
    if not isinstance(meta, dict):
        return frozenset()
    declared_elsewhere = {
        name
        for field in ("dependencies", "devDependencies", "optionalDependencies")
        for name in (entry.get(field) or {})
    }
    return frozenset(
        name
        for name, flags in meta.items()
        if isinstance(flags, dict) and flags.get("optional") and name not in declared_elsewhere
    )


def components(lock: dict[str, Any]) -> tuple[Component, ...]:
    """Every npm package in the lockfile, with resolved dependency edges.

    Entries that resolve to the same package and version at different lockfile
    paths are one component, because they are one package: npm nests a second copy
    only when the version differs, and where it does the versions make the package
    URLs -- and therefore the components -- distinct.

    The merge reconciles every derived fact, not only the scope. Reconciling scope
    alone left a component whose ``hegemony:npm:tree`` said ``development`` while
    its scope said ``required`` -- because the tree property is computed per entry
    and whichever path sorted first won -- along with an ``optional`` flag
    inherited from a copy that was optional when the other was a hard dependency.
    A reader trusting either field would have been misled by the other.
    """
    packages: dict[str, Any] = lock.get("packages", {})
    paths = set(packages)

    merged: dict[str, Component] = {}
    for path in sorted(packages):
        entry = packages[path]
        if not path or entry.get("link") or _MARKER not in path:
            # The empty path is the application itself, which is the document's
            # subject rather than one of its components. A `link` entry is a
            # workspace symlink pointing at another entry in this same lockfile,
            # so following it would double-count that entry. And a key with no
            # `node_modules/` segment is a workspace directory -- npm writes those
            # as bare paths like `packages/ui`, which would otherwise be named
            # after their directory and given a version-less package URL.
            continue
        built = _component(path, entry)
        edges = {
            purl_npm(package_name(target), packages[target].get("version", ""))
            for name in _requirement_names(entry)
            if (target := _resolve(path, name, paths)) is not None
            and not packages[target].get("link")
        }
        existing = merged.get(built.key)
        if existing is None:
            merged[built.key] = replace(built, depends_on=tuple(sorted(edges)))
            continue
        merged[built.key] = _reconcile(existing, built, edges)
    return tuple(sorted(merged.values(), key=Component.sort_key))


def _reconcile(existing: Component, other: Component, edges: set[str]) -> Component:
    """Merge two views of one package so no field contradicts another.

    Scope takes the stronger of the two -- a package the production tree needs is
    not demoted because a development path also reached it -- and every derived
    fact then follows from that scope rather than from whichever entry was read
    first. ``optional`` survives only when both copies were optional, since one
    hard requirement makes the package required. Hashes, licences and distribution
    URLs are unioned: they describe the same name and version, so both are true.
    """
    scope = REQUIRED if REQUIRED in (existing.scope, other.scope) else existing.scope
    tree = "production" if scope == REQUIRED else "development"
    both_optional = all(
        ("hegemony:npm:optional", "true") in component.properties for component in (existing, other)
    )
    properties = {
        name: value
        for name, value in sorted(set(existing.properties) | set(other.properties))
        if name not in ("hegemony:npm:tree", "hegemony:npm:optional")
    }
    properties["hegemony:npm:tree"] = tree
    if both_optional:
        properties["hegemony:npm:optional"] = "true"
    return replace(
        existing,
        scope=scope,
        properties=tuple(sorted(properties.items())),
        hashes=tuple(sorted(set(existing.hashes) | set(other.hashes))),
        licenses=tuple(sorted(set(existing.licenses) | set(other.licenses))),
        external_references=tuple(
            sorted(set(existing.external_references) | set(other.external_references))
        ),
        depends_on=tuple(sorted(set(existing.depends_on) | edges)),
    )


def root_requirements(lock: dict[str, Any]) -> tuple[str, ...]:
    """The keys of the packages the UI application depends on directly.

    A ``link`` target is skipped for the same reason :func:`components` refuses to
    emit one: a workspace symlink is not a component of this document, so naming it
    here would put a bom-ref in the subject's ``dependsOn`` that no component in the
    document carries -- a dangling reference, which is worse than a missing edge
    because a consumer cannot tell it from data corruption.
    """
    packages: dict[str, Any] = lock.get("packages", {})
    paths = set(packages)
    root = packages.get("", {})
    keys = set()
    for name in _requirement_names(root):
        target = _resolve("", name, paths)
        if target is not None and not packages[target].get("link"):
            keys.add(purl_npm(package_name(target), packages[target].get("version", "")))
    return tuple(sorted(keys))


def unresolved_requirements(lock: dict[str, Any]) -> int:
    """How many dependency edges could not be resolved to a lockfile entry.

    Expected to be zero for a lockfile npm wrote in full. It is reported rather
    than asserted because a non-zero count is a statement about the document --
    that its dependency graph is incomplete -- and the document says so through a
    CycloneDX composition instead of the generator failing and producing nothing.
    """
    packages: dict[str, Any] = lock.get("packages", {})
    paths = set(packages)
    missing = 0
    for path, entry in sorted(packages.items()):
        optional_peers = _optional_peers(entry)
        for name in _requirement_names(entry):
            if name in optional_peers:
                # Declared as "use it if it is there". Not being there is what the
                # declaration allows for, so it is not a gap in what we know.
                continue
            if _resolve(path, name, paths) is None:
                missing += 1
    return missing
