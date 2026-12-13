# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which artefacts get a bill of materials, and what goes into each.

The catalogue below is the one hand-written thing in this generator, and it is
hand-written on purpose. It states, per published image, which Dockerfile builds
it and which dependency closure it installs -- facts that live in three different
files (the publish workflow's matrix, the Dockerfile's ``uv sync`` line, and the
image allowlist) and that no single one of them states in full.

Hand-written lists drift. This one is held against every independent source that
knows part of the answer, field by field:

* ``test_catalogue_matches_publish_matrix`` compares ``slug`` and ``dockerfile``
  with the image matrix in ``.github/workflows/docker-publish.yml``.
* ``test_catalogue_matches_image_allowlist`` compares ``image`` with the
  ``first-party`` entries in ``deploy/.images-allowed.txt``.
* ``test_catalogue_matches_what_each_dockerfile_installs`` compares ``python``,
  ``python_extras`` and ``npm`` with the ``uv sync`` and ``npm ci`` lines in the
  Dockerfile itself.

The third of those was missing for a while, and its absence is worth remembering:
``python_extras`` alone decides which Python closure an image document reports, so
adding ``--extra api`` to ``Dockerfile.worker`` left the worker document describing
the ``worker`` closure while asserting ``compositions.aggregate: complete`` over
it -- and ``--check`` stayed green, because the generator and the committed bytes
still agreed with each other. Two tests covering two of five fields is not the
same as a list that cannot drift.

WHY PER-IMAGE DOCUMENTS AND AN AGGREGATE. A scanner wants one document per thing
it scans: the api image's SBOM must not list ``ulogd2``, which only
``egress-nflog`` installs, or the answer to "what is exposed in api" is wrong. A
reviewer, an auditor and a procurement questionnaire want one document for "the
platform", including the services an operator runs beside it that no image
contains. Both are the same inventory sliced two ways, from the same parsers, so
they cannot disagree.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from scripts import image_inventory
from scripts.license_policy import first_party_packages
from scripts.sbom import deployment, npm_lock, python_lock
from scripts.sbom.model import (
    CONTAINER,
    EXCLUDED,
    OPTIONAL,
    PLATFORM,
    Completeness,
    Component,
    Document,
    normalize_pypi_name,
    purl_docker,
)

IMAGE_PREFIX = "ghcr.io/hegemony-sh/hegemony"
COMPOSE = "deploy/compose"

UV_LOCK = "uv.lock"
PYTHON_LICENCES = python_lock.LICENCE_MAP
NPM_LOCK = "apps/ui/package-lock.json"
PYPROJECT = "pyproject.toml"
IMAGE_ALLOWLIST = "deploy/.images-allowed.txt"
OS_ALLOWLIST = "deploy/.os-packages-allowed.txt"
SOURCE_BUILD_ALLOWLIST = "deploy/.source-builds-allowed.txt"


@dataclass(frozen=True)
class Artifact:
    """One published image, and the closures it carries.

    ``python_extras`` are the ``uv sync --extra`` names the Dockerfile passes; the
    base dependency set is always included because ``uv sync`` always installs it.
    ``python`` distinguishes "installs the base set and no extras" from "installs
    no Python at all", which an empty ``python_extras`` alone cannot.
    """

    slug: str
    dockerfile: str
    description: str
    python: bool = False
    python_extras: tuple[str, ...] = ()
    npm: bool = False

    @property
    def image(self) -> str:
        """The image reference the publish workflow pushes."""
        return f"{IMAGE_PREFIX}/{self.slug}"


# Every image .github/workflows/docker-publish.yml builds, in the order it lists
# them. The `uv sync` invocation quoted in each description is the one line in the
# Dockerfile that decides the Python closure; `--no-dev` is why no development
# dependency appears in an image document.
CATALOGUE: tuple[Artifact, ...] = (
    Artifact(
        slug="api",
        dockerfile=f"{COMPOSE}/Dockerfile.api",
        description=(
            "FastAPI control plane. Installs the base dependency set plus the 'api' "
            "extra (uv sync --frozen --no-dev --extra api) onto python:3.14-slim."
        ),
        python=True,
        python_extras=("api",),
    ),
    Artifact(
        slug="worker",
        dockerfile=f"{COMPOSE}/Dockerfile.worker",
        description=(
            "Temporal worker and step-handler registry. Installs the base dependency "
            "set plus the 'worker' extra (uv sync --frozen --no-dev --extra worker), "
            "and carries three programs compiled from upstream source in discarded Go "
            "build stages: shoutrrr, the Docker CLI and its buildx plugin."
        ),
        python=True,
        python_extras=("worker",),
    ),
    Artifact(
        slug="scheduler",
        dockerfile=f"{COMPOSE}/Dockerfile.scheduler",
        description=(
            "Schedule dispatcher. Installs the base dependency set plus the "
            "'scheduler' extra (uv sync --frozen --no-dev --extra scheduler)."
        ),
        python=True,
        python_extras=("scheduler",),
    ),
    Artifact(
        slug="ui",
        dockerfile=f"{COMPOSE}/Dockerfile.ui.prod",
        description=(
            "React single-page application served by nginx. The runtime image "
            "contains no npm package: a node:24-alpine stage runs 'npm ci' and "
            "'npm run build', and only the built dist/ is copied into nginx:alpine. "
            "The npm components below are therefore what the bundle was built from "
            "(scope 'required') and what the build environment held (scope 'excluded')."
        ),
        npm=True,
    ),
    Artifact(
        slug="egress-nflog",
        dockerfile=f"{COMPOSE}/Dockerfile.egress-nflog",
        description=(
            "Netfilter log sidecar that records blocked egress. Carries no "
            "application dependency closure: two Debian packages on debian:bookworm-slim."
        ),
    ),
)

PLATFORM_SLUG = "platform"

# Where the documents live, relative to the repository root. Defined here rather
# than in the command-line entry point so that the intra-document links below and
# the default output directory cannot disagree.
OUTPUT_DIRNAME = "sbom"


def project_metadata(repo_root: Path) -> tuple[str, str]:
    """The platform's version and licence, read from ``pyproject.toml``.

    These are the two things this generator may state about Hegemony itself
    without guessing, because ``[project]`` declares both. The licence of a
    *sibling* plugin checkout is not here and is not asserted anywhere; see
    :mod:`scripts.sbom.python_lock`.
    """
    data = tomllib.loads((repo_root / PYPROJECT).read_text(encoding="utf-8"))
    project = data.get("project", {})
    return project.get("version", ""), project.get("license", {}).get("text", "")


def _first_party(repo_root: Path) -> frozenset[str]:
    """Distributions built from a local checkout, normalized for comparison.

    Derived from ``[tool.uv.sources]`` through the same helper the licence gate
    uses, rather than by matching a ``hegemony`` name prefix -- see
    :mod:`scripts.license_policy` for why the prefix match is a hole.
    """
    return frozenset(
        normalize_pypi_name(name) for name in first_party_packages(repo_root / PYPROJECT)
    )


# Hegemony is AGPL-3.0-or-later. A document that records only the SPDX identifier
# says which licence applies, but not what it asks of a distributor or how this
# repository applies it to linked and executed components. CycloneDX has no field
# for that, so the subject carries a `license` external reference to the file
# that explains it.
_LICENSING_PATH = "LICENSING.md"
_REPOSITORY_URL = "https://github.com/hegemony-sh/hegemony"


def licensing_url(version: str) -> str:
    """Where to read the licensing terms *this document's* version ships under.

    Pinned to the release tag rather than to ``main``, because the terms are
    part of what the document asserts and a branch URL does not stay put. A reader
    opening a two-year-old bill of materials must land on the terms that applied
    to the artefact it describes, not on whatever ``LICENSING.md`` says today --
    a licence reference that silently changes meaning is worse than no reference.

    The version comes from ``pyproject.toml``, and the release creates a matching
    ``vX.Y.Z`` tag: ``scripts/bump-version.sh`` writes the new version and
    regenerates these documents inside the release commit that ``.releaserc.json``
    then tags, so a released document names the tag it is part of. Between
    releases the version is the last released one, whose tag already exists.

    An unversioned checkout -- ``[project]`` with no ``version`` -- has no tag to
    point at, so it falls back to the default branch. That keeps the reference
    resolvable instead of emitting ``blob/v/LICENSING.md``.
    """
    reference = f"v{version}" if version else "main"
    return f"{_REPOSITORY_URL}/blob/{reference}/{_LICENSING_PATH}"


def _subject(
    name: str,
    kind: str,
    version: str,
    license_id: str,
    description: str,
    purl: str,
    depends_on: tuple[str, ...],
) -> Component:
    """The component a document is *about*, as CycloneDX ``metadata.component``."""
    return Component(
        key=f"hegemony:{name}",
        name=name,
        kind=kind,
        version=version,
        purl=purl,
        licenses=(license_id,) if license_id else (),
        description=description,
        external_references=(("license", licensing_url(version)),),
        depends_on=depends_on,
    )


def _completeness(
    lockfile_refs: tuple[str, ...],
    opaque_refs: tuple[str, ...],
    image_refs: tuple[str, ...],
    npm_complete: bool,
    npm_refs: tuple[str, ...],
) -> tuple[Completeness, ...]:
    """What the document knows completely, and what it does not.

    Three statements, because there are three different kinds of not-knowing here
    and collapsing them would lose the distinction a reader needs:

    * the lockfile-derived dependency relationships are complete -- a lockfile is
      by definition the whole resolved graph;
    * an image's or an OS package's dependency relationships are *unknown*, since
      nothing in this repository describes what a Debian package pulls in;
    * an image's *contents* are enumerated incompletely, because they are not
      enumerated at all. That one is deliberate: reading inside an image is a
      container scanner's job, and ``task security:trivy:images`` does it.
    """
    statements: list[Completeness] = []
    if lockfile_refs:
        statements.append(Completeness("complete", dependencies=lockfile_refs))
    if npm_refs:
        statements.append(
            Completeness("complete" if npm_complete else "incomplete", dependencies=npm_refs)
        )
    if opaque_refs:
        statements.append(Completeness("unknown", dependencies=opaque_refs))
    if image_refs:
        statements.append(Completeness("incomplete", assemblies=image_refs))
    return tuple(statements)


def _opaque(components: tuple[Component, ...]) -> tuple[Component, ...]:
    """Mark components whose own dependencies this repository cannot know.

    An image, a Debian package and a Go binary all have dependencies; none of them
    are described by any file here. Saying so is the point -- a document that
    listed them with an empty dependency set would claim they have none.
    """
    return tuple(replace(component, relationships_known=False) for component in components)


def _link_own_documents(components: tuple[Component, ...]) -> tuple[Component, ...]:
    """Point each of Hegemony's own images at the document that details it.

    The platform document lists the five published images as constituents but
    does not repeat their contents -- that is what the per-image documents are
    for. Without a link, a reader holding the platform document has no way to
    discover that the detail exists; with one, ``externalReferences`` says where.

    The bare file name, not a repository-relative path. ``externalReferences.url``
    is an ``iri-reference``, so a consumer resolves it against the document's own
    location -- and the platform document is itself inside ``sbom/``, so the
    prefixed form named ``sbom/sbom/hegemony-api.cdx.json`` and 404ed from any URL
    the document was actually served at. Every document in a set is written to one
    directory, including under ``--output-dir``, so a sibling name is the form that
    resolves everywhere. This deliberately differs from the ``hegemony:sbom:input``
    properties, which are repository-relative because they name files that are not
    beside the document.
    """
    by_image = {artifact.image: output_name_for(artifact.slug) for artifact in CATALOGUE}
    return tuple(
        replace(component, external_references=component.external_references + (("bom", path),))
        if (path := by_image.get(component.name))
        else component
        for component in components
    )


# The properties through which a deployment component names the file it came
# from. Read back to build the document's input list, so that list is derived from
# what was actually parsed rather than hand-listed beside it. Hand-listing is how
# the platform document came to omit the compose files whose `image:` lines supply
# its external services -- an input the reader could not see, and one the
# pre-commit hook's file filter had also been written without.
_SOURCE_PROPERTIES = (
    "hegemony:image:declared-in",
    "hegemony:os:installed-by",
    "hegemony:source-build:built-in",
)


def _declared_sources(components: tuple[Component, ...]) -> list[str]:
    """Every file the given components say they were derived from."""
    return sorted(
        {
            value
            for component in components
            for name, value in component.properties
            if name in _SOURCE_PROPERTIES
        }
    )


def build(repo_root: Path, artifact: Artifact) -> Document:
    """The bill of materials for one published image."""
    version, license_id = project_metadata(repo_root)
    inputs = [
        PYPROJECT,
        artifact.dockerfile,
        IMAGE_ALLOWLIST,
        OS_ALLOWLIST,
        SOURCE_BUILD_ALLOWLIST,
    ]

    deployment_components = _opaque(deployment.components_for(repo_root, (artifact.dockerfile,)))
    inputs.extend(_declared_sources(deployment_components))
    components: list[Component] = list(deployment_components)
    direct: list[str] = [component.key for component in deployment_components]
    lockfile_refs: list[str] = []
    npm_refs: list[str] = []
    npm_complete = True
    notes: list[tuple[str, str]] = []

    if artifact.python:
        inputs.extend((UV_LOCK, PYTHON_LICENCES))
        lock = python_lock.load(repo_root / UV_LOCK)
        resolved = python_lock.components(
            lock,
            "hegemony",
            artifact.python_extras,
            (),
            _first_party(repo_root),
            python_lock.licences(repo_root),
        )
        components.extend(resolved)
        lockfile_refs.extend(component.key for component in resolved)
        direct.extend(python_lock.root_requirements(lock, "hegemony", artifact.python_extras))

    if artifact.npm:
        inputs.append(NPM_LOCK)
        lock = npm_lock.load(repo_root / NPM_LOCK)
        resolved = npm_lock.components(lock)
        components.extend(resolved)
        npm_refs.extend(component.key for component in resolved)
        direct.extend(npm_lock.root_requirements(lock))
        unmet = npm_lock.unresolved_requirements(lock)
        npm_complete = unmet == 0
        if unmet:
            # Almost always unmet peer dependencies, which npm permits. Recorded
            # rather than hidden: it is the reason the npm half of the graph is
            # declared incomplete, and a reader is entitled to the number.
            notes.append(("hegemony:sbom:npm-unresolved-requirements", str(unmet)))

    ordered = tuple(sorted(components, key=Component.sort_key))
    image_refs = tuple(
        component.key for component in deployment_components if component.kind == CONTAINER
    )
    return Document(
        slug=artifact.slug,
        subject=_subject(
            artifact.image,
            CONTAINER,
            version,
            license_id,
            artifact.description,
            purl_docker(artifact.image, version),
            tuple(sorted(set(direct))),
        ),
        components=ordered,
        completeness=_completeness(
            tuple(lockfile_refs),
            tuple(component.key for component in deployment_components),
            image_refs,
            npm_complete,
            tuple(npm_refs),
        ),
        inputs=tuple(sorted(set(inputs))),
        notes=tuple(sorted(set(notes))),
    )


def build_platform(repo_root: Path) -> Document:
    """The bill of materials for the platform as a whole.

    Wider than the union of the image documents in two ways that matter. It
    includes the services an operator runs beside Hegemony -- PostgreSQL, Temporal,
    Keycloak, OpenBao, the object store -- which no published image contains but
    which the deployment cannot run without. And it includes the Python development
    and test closure, at scope ``excluded``: those packages never ship, but they
    are what the tests and the release pipeline execute, so a supply-chain reader
    asking "what code ran to produce this" needs them listed.
    """
    version, license_id = project_metadata(repo_root)
    dockerfiles = tuple(artifact.dockerfile for artifact in CATALOGUE)

    deployment_components = _link_own_documents(
        _opaque(deployment.components_for(repo_root, dockerfiles, include_services=True))
    )

    lock = python_lock.load(repo_root / UV_LOCK)
    first_party = _first_party(repo_root)
    shipped_extras = tuple(
        sorted({extra for artifact in CATALOGUE for extra in artifact.python_extras})
    )
    licence_map = python_lock.licences(repo_root)
    shipped = {
        component.key
        for component in python_lock.components(
            lock, "hegemony", shipped_extras, (), first_party, licence_map
        )
    }
    # A first-party tree a Dockerfile COPYs into a published image is in that
    # image even though `uv sync` never installed it: not importable, not on the
    # path, and physically present. `excluded` -- "not in the deployed artefact at
    # all" -- is false for those, so they take `optional`, the scope `gcc` already
    # carries for the same reason. The property says which of the two kinds of
    # `optional` this is, since the word alone does not.
    # Candidates from the Dockerfile parser, narrowed to distributions that
    # actually exist. The parser cannot tell a copied directory from a copied file
    # -- it is stdlib-only and the build context is not on disk -- so it offers
    # names and this intersection decides. `hegemony-THIRD-PARTY-NOTICES.md` is
    # what the parser produces for the notices file Dockerfile.ui.prod copies, and
    # it disappears here rather than through a path-shape guess that also excluded
    # real directories written without a trailing slash.
    # Normalized on the way in, because `component.name` is normalized and the
    # membership test below compares the two. A directory whose name differs from
    # its distribution name only by PEP 503 normalization -- case, a dot for a
    # hyphen -- would pass the first-party check here and then fail that test,
    # putting the component back at `excluded` for a reason no reader could see.
    copied = {
        normalize_pypi_name(name)
        for names in image_inventory.collect_copied_trees(repo_root).values()
        for name in names
        if normalize_pypi_name(name) in first_party
    }
    python_components = tuple(
        component
        if component.key in shipped
        else replace(
            component,
            scope=OPTIONAL if component.name in copied else EXCLUDED,
            properties=component.properties
            + (
                (("hegemony:pypi:tree", "source-copied"),)
                if component.name in copied
                else (("hegemony:pypi:tree", "development"),)
            ),
        )
        for component in python_lock.components(
            lock, "hegemony", shipped_extras, ("dev",), first_party, licence_map
        )
    )

    npm = npm_lock.load(repo_root / NPM_LOCK)
    npm_components = npm_lock.components(npm)
    unmet = npm_lock.unresolved_requirements(npm)

    components = tuple(
        sorted(
            (*deployment_components, *python_components, *npm_components),
            key=Component.sort_key,
        )
    )
    direct = (
        tuple(component.key for component in deployment_components)
        + python_lock.root_requirements(lock, "hegemony", shipped_extras, ("dev",))
        + npm_lock.root_requirements(npm)
    )
    notes = [("hegemony:sbom:artifacts", " ".join(artifact.slug for artifact in CATALOGUE))]
    if unmet:
        notes.append(("hegemony:sbom:npm-unresolved-requirements", str(unmet)))

    return Document(
        slug=PLATFORM_SLUG,
        subject=_subject(
            "hegemony",
            PLATFORM,
            version,
            license_id,
            "The Hegemony platform: five published container images, the services a "
            "deployment runs beside them, and the closures used to build and test them.",
            "",
            tuple(sorted(set(direct))),
        ),
        components=components,
        completeness=_completeness(
            tuple(component.key for component in python_components),
            tuple(component.key for component in deployment_components),
            tuple(
                component.key for component in deployment_components if component.kind == CONTAINER
            ),
            unmet == 0,
            tuple(component.key for component in npm_components),
        ),
        inputs=tuple(
            sorted(
                {
                    IMAGE_ALLOWLIST,
                    NPM_LOCK,
                    OS_ALLOWLIST,
                    SOURCE_BUILD_ALLOWLIST,
                    PYPROJECT,
                    PYTHON_LICENCES,
                    UV_LOCK,
                    *dockerfiles,
                    # The compose files too: their `image:` lines are where the
                    # external services come from, and a document that did not
                    # name them left a reader unable to see what to change.
                    *_declared_sources(deployment_components),
                }
            )
        ),
        notes=tuple(sorted(set(notes))),
    )


def documents(repo_root: Path) -> tuple[Document, ...]:
    """Every bill of materials this repository publishes, in file-name order."""
    built = [build(repo_root, artifact) for artifact in CATALOGUE]
    built.append(build_platform(repo_root))
    return tuple(sorted(built, key=lambda document: document.slug))


def output_name_for(slug: str) -> str:
    """The file name the document for ``slug`` is written to."""
    return f"hegemony-{slug}.cdx.json"


def output_name(document: Document) -> str:
    """The file name a document is written to."""
    return output_name_for(document.slug)
