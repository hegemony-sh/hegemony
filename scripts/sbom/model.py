# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The format-neutral inventory the parsers produce and the serializer consumes.

WHY AN INTERMEDIATE MODEL. Four parsers read four unrelated file formats, and the
result has to come out as one document. Writing CycloneDX directly from each
parser would put the format's rules -- which fields exist, how licences are
expressed, what makes a reference unique -- in four places, and the parsers would
drift apart on exactly the things a bill of materials is judged on. With a model
in between, a parser's only job is to say what it found, and the serializer's only
job is to say it in CycloneDX. It also means the parsers are testable against
plain data instead of against a 3000-line JSON document.

The model is deliberately narrow: it carries what this repository can honestly
state about a dependency and nothing more. There is no field for a licence the
generator would have to guess at, and no field for a hash it would have to
compute from bytes it does not have.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote

from scripts.sbom.spdx_licenses import SPDX_LICENSE_IDS

# Component types, as CycloneDX spells them. Narrowed to the four this repository
# can produce so that a typo becomes an import error rather than an invalid
# document that only a schema validator would catch.
LIBRARY = "library"
APPLICATION = "application"
CONTAINER = "container"
PLATFORM = "platform"

# CycloneDX component scopes, and each is a distinct claim:
#   required  present, and the artefact needs it
#   optional  present, and the artefact does not need it -- a build-only OS package
#             left in the image, or a compose overlay an operator has to ask for
#   excluded  not in the deployed artefact at all -- a discarded build stage, or
#             the npm development tree, neither of which reaches the runtime image
# The middle one matters commercially: "can contain" and "contains" are different
# statements to a licence reviewer, and the deployment makes that distinction.
REQUIRED = "required"
OPTIONAL = "optional"
EXCLUDED = "excluded"

_PEP503_SEPARATORS = re.compile(r"[-_.]+")


def normalize_pypi_name(name: str) -> str:
    """The PEP 503 normalized form of a distribution name.

    ``uv.lock`` already stores normalized names, so this is a guard rather than a
    transformation: it keeps the package URL stable if that ever stops being true,
    and it is what makes a name comparable with
    :func:`scripts.license_policy.first_party_packages`, which normalizes the
    same way.
    """
    return _PEP503_SEPARATORS.sub("-", name).lower()


def _segment(value: str) -> str:
    """Percent-encode one package-URL path segment, leaving ``/`` separators.

    Package URL requires each namespace and name segment to be percent-encoded.
    ``safe`` keeps the separator so a multi-segment namespace such as
    ``ghcr.io/astral-sh`` survives, and keeps ``.`` and ``-`` readable rather than
    escaping characters that need no escaping.
    """
    return quote(value, safe="/.-_~")


def purl_pypi(name: str, version: str) -> str:
    """Package URL for a PyPI distribution."""
    return f"pkg:pypi/{_segment(normalize_pypi_name(name))}@{quote(version, safe='.-_~+!')}"


def purl_npm(name: str, version: str) -> str:
    """Package URL for an npm package, scope included.

    A scoped name keeps its ``@`` percent-encoded as ``%40`` and stays one
    namespace segment, per the package-URL npm type: ``@babel/code-frame``
    becomes ``pkg:npm/%40babel/code-frame``. Dropping the scope would collide
    distinct packages that share a bare name.
    """
    if name.startswith("@") and "/" in name:
        scope, _, bare = name.partition("/")
        return f"pkg:npm/{quote(scope, safe='')}/{_segment(bare)}@{quote(version, safe='.-_~+')}"
    return f"pkg:npm/{_segment(name)}@{quote(version, safe='.-_~+')}"


def purl_docker(repository: str, version: str, tag: str = "") -> str:
    """Package URL for a container image.

    The ``docker`` type rather than ``oci`` deliberately. ``oci`` requires the
    version to be a digest, and most images this repository references are pinned
    only by tag -- so an ``oci`` package URL could be built for three of them and
    not for the other twenty. The ``docker`` type accepts either a digest or a
    tag, which lets every image carry a well-formed identifier and lets the
    difference between them be stated rather than implied: where a digest is
    known it is the version, and the mutable tag is preserved as a qualifier.

    An empty ``version`` yields a package URL with no version. That is valid, and
    it is the only truthful form for a reference whose tag the operator supplies
    at deploy time; see :func:`scripts.sbom.deployment.image_component`.
    """
    base = f"pkg:docker/{_segment(repository)}"
    if not version:
        return base
    encoded = quote(version, safe=":.-_~+")
    if tag and version != tag:
        return f"{base}@{encoded}?tag={quote(tag, safe='.-_~+')}"
    return f"{base}@{encoded}"


def purl_os_package(manager: str, name: str, version: str) -> str:
    """Package URL for a Debian or Alpine package.

    The distribution namespace follows from the package manager: every image here
    that runs ``apt-get`` is Debian-based (``python:3.12-slim`` and
    ``debian:bookworm-slim``) and every one that runs ``apk`` is Alpine-based.
    The version is omitted when the Dockerfile does not pin one, which is the
    normal case; see :class:`scripts.image_inventory.PackageInstall`.
    """
    namespace = "apk/alpine" if manager == "apk" else "deb/debian"
    base = f"pkg:{namespace}/{_segment(name)}"
    return f"{base}@{quote(version, safe='.-_~+:')}" if version else base


def purl_golang(module: str, version: str, subpath: str = "") -> str:
    """Package URL for a Go module, keeping the ``v`` prefix Go versions carry.

    ``subpath`` is the command package inside the module, which package URL spells
    as a trailing ``#``. Keeping the two apart is what makes the identifier match
    the module advisories are filed against: ``pkg:golang/github.com/x/y@v1#cmd/z``
    is the module ``github.com/x/y``, whereas ``pkg:golang/github.com/x/y/cmd/z@v1``
    claims a module that does not exist.
    """
    base = f"pkg:golang/{_segment(module)}@{quote(version, safe='.-_~+')}"
    return f"{base}#{_segment(subpath)}" if subpath else base


def license_kind(value: str) -> str:
    """Classify a licence string as ``expression``, ``id`` or ``name``.

    CycloneDX distinguishes the three, and the distinction is a claim about the
    string: ``id`` asserts it is an SPDX licence identifier, ``expression`` that
    it is a compound SPDX expression, and ``name`` that it is free text making no
    such promise.

    ``license.id`` is a reference to the SPDX enumeration, so putting anything
    else there does not merely overclaim -- it produces a document that fails
    schema validation. Membership of :data:`SPDX_LICENSE_IDS` is therefore the
    test, not the shape of the string. A shape test looks sufficient and is not:
    ``BSD`` is shaped exactly like ``MIT`` and is not an SPDX identifier, SPDX
    spelling it ``BSD-2-Clause`` or ``BSD-3-Clause``, and it is a common licence
    field in older npm packages.

    That matters because the strings reaching here are not all reviewed. The two
    deploy allowlists hold identifiers and a test keeps them that way, but an npm
    licence field is whatever a package author wrote -- ``SEE LICENSE IN LICENSE``,
    ``UNLICENSED``, ``Apache 2.0``, ``MIT/X11``, ``BSD`` -- so the next dependency
    bump is the thing this guards against, not the current lockfile.
    """
    if any(operator in value for operator in (" OR ", " AND ", " WITH ")):
        return "expression"
    return "id" if value in SPDX_LICENSE_IDS else "name"


@dataclass(frozen=True)
class Component:
    """One thing that is in, or was used to build, a published artefact.

    ``key`` is the CycloneDX ``bom-ref``: the identity a dependency edge points
    at. It is the package URL wherever one exists, which makes it unique by
    construction -- two package URLs are equal only when they name the same
    ecosystem, name and version -- and a prefixed synthetic string otherwise.

    An empty ``version`` or an empty ``licenses`` means *unknown*, and is
    serialized by omitting the field rather than by writing a placeholder. That
    is the whole honesty contract in one sentence: a reader must be able to tell
    "nobody knows" from "nothing applies".
    """

    key: str
    name: str
    kind: str
    version: str = ""
    purl: str = ""
    licenses: tuple[str, ...] = ()
    hashes: tuple[tuple[str, str], ...] = ()
    scope: str = REQUIRED
    description: str = ""
    properties: tuple[tuple[str, str], ...] = ()
    external_references: tuple[tuple[str, str], ...] = ()
    depends_on: tuple[str, ...] = ()
    relationships_known: bool = True
    """Whether ``depends_on`` is an answer or an absence.

    CycloneDX gives an empty ``dependsOn`` and an absent one different meanings:
    empty says "this depends on nothing", absent says "nobody asked". A lockfile
    knows the difference and a Dockerfile does not, so components derived from a
    container image or an OS package set this ``False`` and are covered instead by
    a composition that states their relationships are unknown.
    """

    def sort_key(self) -> tuple[str, str, str]:
        """Total order for serialization: by ecosystem-bearing ref, then identity.

        Sorting on ``key`` alone would be enough today because keys are unique,
        but ties are where reproducibility breaks quietly, so the name and version
        are appended to make the order total regardless.
        """
        return (self.key, self.name, self.version)


@dataclass(frozen=True)
class Completeness:
    """A statement about how much of some part of the inventory is known.

    Serialized as a CycloneDX ``composition``. This exists so the document can
    say "these components are the complete set" for a lockfile-derived closure
    and "the contents of this are not enumerated here" for a container image,
    instead of leaving a reader to assume the first everywhere.
    """

    aggregate: str
    assemblies: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class Document:
    """One bill of materials: a subject, its contents, and what is unknown.

    ``subject`` is the artefact the document is about -- a published image, or
    the platform as a whole -- and becomes CycloneDX's ``metadata.component``.
    ``inputs`` are the repository-relative paths the content was derived from;
    they are recorded in the document so that a reader can tell which files to
    change to change the answer.
    """

    slug: str
    subject: Component
    components: tuple[Component, ...]
    completeness: tuple[Completeness, ...] = ()
    inputs: tuple[str, ...] = ()
    notes: tuple[tuple[str, str], ...] = field(default_factory=tuple)
