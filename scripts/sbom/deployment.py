# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The deployment half of the inventory: images, OS packages, and Go binaries.

This is the surface no package manager can see, and it is where the awkward
content lives. ``pip-licenses`` reads PyPI metadata and ``license-checker`` reads
npm metadata; neither has any view of a base image, a Debian package, or a binary
compiled from an upstream Git tag during the build. All three ship inside images
Hegemony publishes.

Parsing is not done here. It is done in :mod:`scripts.image_inventory`, shared
with ``scripts/check-image-licenses.py``, so that the licence gate and the bill of
materials cannot disagree about what the deployment contains -- which they would,
the first time a Dockerfile used a form only one of two parsers understood. This
module turns what that parser found into model components, and attaches the
licence and tier the reviewed allowlists record for each.

THREE HONEST GAPS, each recorded in the output rather than filled in:

* **Image versions.** Only three references in this repository are pinned by
  digest. The rest name a mutable tag, so the strongest true statement is "the tag
  this repository asks for", not "the bytes that were used".
* **OS package versions.** No ``apt-get install`` here pins one. The version is
  whatever the base image's package index resolved at build time, and no text in
  this repository knows it.
* **Image contents.** Nothing here enumerates what is inside ``postgres:15-alpine``
  or even ``python:3.14-slim``. Those are container-scanner questions. The
  documents say so with a CycloneDX composition rather than leaving a reader to
  assume the component list is exhaustive.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from scripts.image_inventory import (
    Entry,
    PackageInstall,
    Reference,
    SourceBuild,
    collect_os_packages,
    collect_references,
    collect_source_builds,
    entry_for,
    parse_allowlist,
    split_reference,
)
from scripts.sbom.model import (
    APPLICATION,
    CONTAINER,
    EXCLUDED,
    LIBRARY,
    OPTIONAL,
    REQUIRED,
    Component,
    purl_docker,
    purl_golang,
    purl_os_package,
)

# The compose overlays, exactly as the two launchers enumerate them. A service
# declared only in one of these is not part of every deployment, unless the
# overlay is one the launchers always apply (see COMPOSE_ALWAYS_APPLIED): some are
# started by default (see COMPOSE_DEFAULTS) and the rest wait for `SERVICES=...`,
# which makes the difference between "this platform contains" and "this platform
# can contain" -- and that difference is the whole of LICENSING.md's position on
# strong-copyleft and source-available services.
#
# Hand-written and gated: a test holds it against the union of the two launchers --
# every file dc.sh adds with `-f` and the VALID_OVERLAYS list in
# deploy/compose/Taskfile.yml. Reading only dc.sh once missed an overlay the
# Taskfile alone offered, so its compose file was classified as a base environment
# file and anything it introduced would have been reported as part of every
# deployment.
#
# `openbao-internal-dev` is no SERVICES name: it is the dev half of
# `openbao-internal`, which both launchers add right after that overlay in dev.
# It is still a file of its own that only an overlay brings in, so it is listed.
COMPOSE_OVERLAYS = (
    "auth",
    "dind",
    "https",
    "logs",
    "openbao-internal",
    "openbao-internal-dev",
    "otel",
    "prod-local",
    "registry",
    "s3",
)


# Which overlays `dc.sh` starts when the operator names none. Hand-written and
# gated against the script, like COMPOSE_OVERLAYS above.
#
# This is the axis `scope` cannot carry. `auth`, `s3` and `otel` are overlays, so
# their services are `optional` -- and they are also started by a plain `dc.sh up`,
# in both environments. Both facts are true, and only one of them fits in a
# CycloneDX scope, so the other is recorded as a property rather than by bending
# the scope. Promoting them to `required` would be worse than the gap it closes:
# the profile-gated GPL-2.0-only `alpine/socat` sits in the same overlay set, and
# marking it required-for-runtime in every deployment is exactly the over-claim the
# optional/required split exists to prevent.
COMPOSE_DEFAULTS: dict[str, tuple[str, ...]] = {
    "dev": ("auth", "s3", "otel", "openbao-internal", "openbao-internal-dev"),
    "prod": ("auth", "s3", "otel"),
}


# The overlays both launchers apply whatever `SERVICES` names, `core` included.
# Hand-written and gated against both, like the two lists above.
#
# The Docker-in-Docker sandbox is the only daemon flow containers may run on, so
# dc.sh and the compose Taskfile append docker-compose.dind.yml to every stack.
# It stays in COMPOSE_OVERLAYS because it is still a file of its own, added with
# its own `-f`, but nothing about it is opt-in any more. That is the difference
# from COMPOSE_DEFAULTS: `SERVICES=auth` still drops `s3` and `otel`, and no value
# drops the sandbox. `optional` on its services would tell a reader they can be
# left out -- egress-nflog among them, which runs the GPL-2.0-only ulogd2 in every
# deployment. That under-claim is the mirror of the over-claim the note on
# COMPOSE_DEFAULTS guards against.
COMPOSE_ALWAYS_APPLIED = ("dind",)


def overlay_of(compose_path: Path) -> str:
    """The opt-in overlay a compose file is, or empty for one every deployment loads.

    ``dc.sh`` starts from ``docker-compose.<env>.yml`` and adds an overlay per name
    in ``SERVICES``. So the file name decides: ``docker-compose.prod.yml`` is a base
    and ``docker-compose.https.yml`` is an overlay nobody gets by default.

    An overlay the launchers always apply answers empty, as a base file does:
    ``docker-compose.dind.yml`` is an overlay in layout only, so its services are
    ``required`` and carry no ``overlay`` property claiming they can be left out.
    """
    stem = compose_path.name.removeprefix("docker-compose.").removesuffix(".yml")
    opt_in = stem in COMPOSE_OVERLAYS and stem not in COMPOSE_ALWAYS_APPLIED
    return stem if opt_in else ""


def allowlists(repo_root: Path) -> tuple[dict[str, Entry], dict[str, Entry], dict[str, Entry]]:
    """The reviewed image, OS-package and source-build allowlists.

    These are the only source of licence data for this half of the inventory, and
    they are a good one: every entry was added deliberately, carries an SPDX
    identifier and a tier, and cannot be added without a written justification --
    ``scripts/check-image-licenses.py`` fails the build otherwise.
    """
    return (
        parse_allowlist(repo_root / "deploy" / ".images-allowed.txt"),
        parse_allowlist(repo_root / "deploy" / ".os-packages-allowed.txt"),
        parse_allowlist(repo_root / "deploy" / ".source-builds-allowed.txt"),
    )


def _licenses(entry: Entry | None) -> tuple[str, ...]:
    """The licence an allowlist entry records, or nothing if it is not listed."""
    return (entry.license_id,) if entry and entry.license_id else ()


def image_component(reference: Reference, entry: Entry | None) -> Component:
    """One image reference as a model component.

    The digest is preferred over the tag for the version, because a tag names
    different bytes over time and a digest names one image forever. Where only a
    tag is available that fact is recorded, so a reader can tell a pinned
    reference from an unpinned one without diffing Dockerfiles.

    A tag the operator supplies is no version at all. The compose files name
    Hegemony's own images as ``ghcr.io/.../api:${HEGEMONY_IMAGE_TAG:?...}``, and
    the shell expansion is resolved by the operator's Docker, not by anything in
    this repository. Copying that text into a ``version`` field would put a shell
    fragment -- braces, a default, an error message and its spaces -- into a
    package URL, which is worse than admitting the version is unknown: it looks
    like data, and a tool would parse it. The variable is recorded instead, so a
    reader can see which one decides the answer.
    """
    repository, tag, digest = split_reference(reference.raw)
    properties: list[tuple[str, str]] = [
        ("hegemony:image:role", reference.role),
        ("hegemony:image:reference", reference.raw),
        ("hegemony:image:declared-in", reference.source.as_posix()),
    ]
    if entry:
        properties.append(("hegemony:image:tier", entry.tier))

    # A service an operator has to ask for is not part of the deployment, and
    # saying otherwise is not a small error. LICENSING.md's position is that no
    # default dev or prod deployment starts a third-party service under a
    # strong-copyleft or source-available licence; an overlay or profile the
    # operator asks for can (the GPL-2.0-only openbao-ui relay is one). A document
    # listing every overlay's services at
    # `scope: required` contradicts that in front of exactly the reader -- a
    # procurement reviewer -- the distinction was drawn for.
    overlay = overlay_of(reference.source) if reference.role == "service" else ""
    if overlay:
        properties.append(("hegemony:image:overlay", overlay))
        # An overlay in the default set is started without anyone asking, which
        # `scope: optional` on its own reads as the opposite of.
        default_in = sorted(
            environment for environment, overlays in COMPOSE_DEFAULTS.items() if overlay in overlays
        )
        if default_in:
            properties.append(("hegemony:image:default-in", " ".join(default_in)))
    if reference.profiles:
        # The other direction: present in a compose file the deployment loads, and
        # still not started, because it sits behind a profile. `temporalio/ui` is
        # `required` by scope and never runs in a normal deployment, which is what
        # deploy/.images-allowed.txt has said in words all along.
        properties.append(("hegemony:image:profile", " ".join(sorted(reference.profiles))))

    # A digest is normally the strongest thing a reference carries, but an
    # unexpanded one is not a digest at all -- the same argument as for a tag, and
    # the case was missed because a non-empty digest also skipped the branch below
    # that records what is unknown. It survives where the ARG has no default, or
    # in a compose `image:`, which no ARG expansion reaches.
    if "$" in digest:
        properties.append(("hegemony:image:digest-source", digest))
        digest = ""
    operator_supplied = "$" in tag
    if operator_supplied:
        properties.append(("hegemony:image:tag-source", tag))
        tag = ""
    version = digest or tag
    if not digest:
        # Three different states, and they are not interchangeable.
        # `unresolved-tag` means the operator decides which bytes to pull, which
        # is a fact about the deployment; a reference with no tag at all resolves
        # to `latest` (or is `scratch`), which is a different and worse fact.
        # Labelling the second as the first told a reader to go looking for an
        # environment variable that does not exist.
        properties.append(
            (
                "hegemony:image:pinned",
                "unresolved-tag" if operator_supplied else ("tag-only" if tag else "no-tag"),
            )
        )

    if reference.role == "build-stage":
        scope = EXCLUDED
    elif overlay:
        scope = OPTIONAL
    else:
        scope = REQUIRED

    purl = purl_docker(repository, version, tag)
    return Component(
        key=purl,
        name=repository,
        kind=CONTAINER,
        version=version,
        purl=purl,
        licenses=_licenses(entry),
        scope=scope,
        properties=tuple(properties),
    )


# What each tier means, in the words a licence reviewer needs, so the claim
# survives leaving this repository. `deploy/.os-packages-allowed.txt` defines the
# vocabulary; this renders it into the one free-text field CycloneDX viewers show.
_TIER_DESCRIPTION = {
    "exec": (
        "Executed as a separate program over a process boundary. Mere aggregation "
        "under GPL-2.0 s.2 and GPL-3.0 s.5, so no copyleft reaches Hegemony's own "
        "code; a copyleft licence here carries notice and source-offer duties only."
    ),
    "linked": (
        "Linked into a Hegemony process, so its licence governs the combined work. "
        "This is the tier where strong copyleft would be a hard failure."
    ),
    "build-only": (
        "Used only while building the image. Present in the published layers "
        "because nothing uninstalls it, but not needed at runtime and not linked."
    ),
}


def os_package_component(install: PackageInstall, entry: Entry | None) -> Component:
    """One ``apt-get install`` or ``apk add`` package as a model component.

    Always ``scope: required``, including for a ``build-only`` package. The tier in
    ``deploy/.os-packages-allowed.txt`` is a licence statement -- how the package is
    *used*, which decides whether copyleft reaches Hegemony's own code -- and not a
    statement that the bytes were removed afterwards. ``gcc`` is tier
    ``build-only`` and no Dockerfile here uninstalls it, so it is in the published
    api and worker images; marking it ``excluded`` told a scanner to ignore a
    compiler that is present. The tier is recorded as a property instead, where it
    means what it says.
    """
    properties: list[tuple[str, str]] = [
        ("hegemony:os:manager", install.manager),
        ("hegemony:os:installed-by", install.source.as_posix()),
    ]
    if entry:
        # The tier is the load-bearing field, not the licence: it records whether
        # the package is executed as a separate program or linked into a Hegemony
        # process, which is what decides whether copyleft reaches Hegemony's own
        # code. See deploy/.os-packages-allowed.txt.
        properties.append(("hegemony:os:tier", entry.tier))
    if not install.version:
        properties.append(("hegemony:os:pinned", "false"))

    purl = purl_os_package(install.manager, install.package, install.version)
    return Component(
        key=purl,
        name=install.package,
        # `application` for a separate program, `library` only for something
        # linked into a Hegemony process. This is the tier expressed in a field
        # generic tooling actually reads. Every OS package used to be `library`,
        # so an SBOM viewer showed `git` (GPL-2.0-only, exec'd, harmless) and
        # `libpq-dev` (linked) identically -- and those two are the licensing
        # opposites of each other. A reader who cannot see the difference in a
        # viewer cannot check the argument the tier is making.
        kind=LIBRARY if entry and entry.tier == "linked" else APPLICATION,
        version=install.version,
        purl=purl,
        licenses=_licenses(entry),
        # Said in words as well as in `type`, because `description` is the other
        # field every viewer renders, and "library" alone does not tell a
        # licence reviewer whether copyleft can reach Hegemony's code.
        description=_TIER_DESCRIPTION.get(entry.tier, "") if entry else "",
        # `optional`, not `required`, for a build-only package. gcc is in the
        # published api and worker images -- no Dockerfile uninstalls it, so
        # `excluded` would tell a scanner to ignore a compiler that is present --
        # but it is not needed for either image to function, and `required` on a
        # GPL-3.0-or-later component invites a licensing reader to infer linkage
        # where the tier says build-time use.
        scope=OPTIONAL if entry and entry.tier == "build-only" else REQUIRED,
        properties=tuple(properties),
    )


def source_build_component(build: SourceBuild, entry: Entry | None) -> Component:
    """One program compiled from upstream source into a published image.

    The licence comes from ``deploy/.source-builds-allowed.txt``, keyed on the same
    module path this component is named after. Before that file existed these two
    binaries -- both conveyed, one of them the most privileged in the deployment --
    were the only components in the documents carrying no licence for a reason other
    than "no machine-readable input asserts one", while THIRD-PARTY-NOTICES.md had
    recorded both all along.

    A tag is mutable, so where the Dockerfile also verifies the checkout against a
    commit that commit is recorded: it, and not the tag, is what was compiled.

    The package URL names the *module*, with the command package as its subpath,
    because that is what advisories identify. Using the ``go install`` path as the
    module -- ``github.com/nicholas-fedor/shoutrrr/shoutrrr`` -- produced a package
    URL for a module that does not exist and a version-control URL that resolves to
    nothing. Where the module boundary is not knowable from the path
    (:func:`scripts.image_inventory._module_root` explains when), no module is
    claimed: the component keeps the package path and says so, rather than
    inventing a repository.
    """
    properties: list[tuple[str, str]] = [
        ("hegemony:source-build:built-in", build.source.as_posix()),
        ("hegemony:source-build:package", build.package_path),
    ]
    if build.revision:
        properties.append(("hegemony:source-build:revision", build.revision))
    else:
        properties.append(("hegemony:source-build:pinned", "tag-only"))

    external: list[tuple[str, str]] = []
    if build.module:
        subpath = build.package_path.removeprefix(build.module).strip("/")
        purl = purl_golang(build.module, build.version, subpath)
        external.append(("vcs", f"https://{build.module}"))
    else:
        purl = purl_golang(build.package_path, build.version)
        properties.append(("hegemony:source-build:module", "unknown"))

    if entry:
        properties.append(("hegemony:source-build:tier", entry.tier))

    return Component(
        key=purl,
        name=build.module or build.package_path,
        kind=APPLICATION,
        version=build.version,
        purl=purl,
        licenses=_licenses(entry),
        properties=tuple(properties),
        external_references=tuple(external),
    )


def _merge(components: list[Component]) -> tuple[Component, ...]:
    """Collapse repeated references to one component, keeping the stronger facts.

    The same base image is referenced by several Dockerfiles and the same OS
    package installed by several of them. Emitting one component per reference
    would produce duplicate ``bom-ref`` values, which is invalid, so they are
    merged -- and the merge keeps the highest-ranking role and the union of the
    source properties, so the collapse loses no information about where the
    reference came from.
    """
    merged: dict[str, Component] = {}
    for candidate in components:
        existing = merged.get(candidate.key)
        if existing is None:
            merged[candidate.key] = candidate
            continue
        scope = REQUIRED if REQUIRED in (existing.scope, candidate.scope) else existing.scope
        # Every role the image was referenced under survives in the property set,
        # so collapsing duplicates loses no provenance; the scope is the one place
        # a single answer is needed, and a reference that puts bytes in the
        # published image outranks one that does not.
        properties = set(existing.properties) | set(candidate.properties)
        if scope == REQUIRED:
            # `overlay` means "you only get this if you ask for it", and a service
            # declared in a base file as well is not that. PostgreSQL is in both
            # docker-compose.prod.yml and the auth overlay; keeping the overlay
            # property from the second declaration would say a required service
            # were opt-in, which is the same misreading in the other direction as
            # the one this property was added to fix.
            #
            # `default-in` goes with it. It is not a statement in its own right: it
            # qualifies `overlay`, saying that this particular opt-in overlay is one
            # the launcher opts into for you. Dropping the anchor and keeping the
            # qualifier left PostgreSQL as the only required image carrying
            # `default-in: dev prod`, while the api, scheduler, ui, worker and
            # temporal images -- every bit as present in both environments -- carried
            # nothing. The contrast is the misreading: a reader compares the rows and
            # concludes the api image is not in the default set. `required` already
            # says what `default-in` would say here, and says it without the contrast.
            qualifies_overlay = ("hegemony:image:overlay", "hegemony:image:default-in")
            properties = {
                (name, value) for name, value in properties if name not in qualifies_overlay
            }
        # Same argument as `overlay`, in the other direction. `profile` means "a
        # plain `up` does not start this", which is only true if it is true of
        # EVERY reference to the image. The api image is referenced twice in
        # docker-compose.prod.yml -- once as the `api` service with no profile, and
        # once as `migrate` behind `profiles: ["tools"]` -- so the union said the
        # api image is profile-gated when the api service starts unconditionally.
        if not all(
            any(name == "hegemony:image:profile" for name, _ in component.properties)
            for component in (existing, candidate)
        ):
            properties = {
                (name, value) for name, value in properties if name != "hegemony:image:profile"
            }
        merged[candidate.key] = replace(
            existing,
            properties=tuple(sorted(properties)),
            licenses=existing.licenses or candidate.licenses,
            scope=scope,
        )
    return tuple(sorted(merged.values(), key=Component.sort_key))


def components_for(
    repo_root: Path,
    dockerfiles: tuple[str, ...],
    include_services: bool = False,
) -> tuple[Component, ...]:
    """Everything the deploy tree contributes to the named Dockerfiles.

    ``dockerfiles`` are repository-relative paths. Restricting by path is what
    makes a per-image document mean something: the Go toolchain belongs to the
    worker image and to no other, and ``ulogd2`` belongs to ``egress-nflog`` and to
    no other. With ``include_services`` the compose ``image:`` references join too,
    which is what the platform-wide document wants and what a single image's
    document must not have.
    """
    images, packages, source_builds = allowlists(repo_root)
    # as_posix() at every path comparison and every emitted path: str(Path) yields
    # backslashes on Windows, which would both break these lookups and put a
    # machine-specific separator into the document.
    wanted = set(dockerfiles)

    found: list[Component] = []
    for reference in collect_references(repo_root):
        # Two reasons to keep a reference: one of the named Dockerfiles declared
        # it, or it is a compose service and the caller asked for those.
        declared_here = reference.source.as_posix() in wanted
        is_wanted_service = include_services and reference.role == "service"
        if declared_here or is_wanted_service:
            found.append(image_component(reference, entry_for(images, reference)))

    for install in collect_os_packages(repo_root):
        if install.source.as_posix() in wanted:
            found.append(os_package_component(install, packages.get(install.package)))

    for build in collect_source_builds(repo_root):
        if build.source.as_posix() in wanted:
            found.append(
                source_build_component(build, source_builds.get(build.module or build.package_path))
            )

    return _merge(found)


def first_party_images(repo_root: Path) -> tuple[str, ...]:
    """The repositories the image allowlist marks as built and published here.

    Used as an independent cross-check on the artefact catalogue: two reviewed
    files -- this allowlist and the publish workflow's matrix -- have to agree
    about which images exist, and a test fails if they drift.
    """
    images, _, _ = allowlists(repo_root)
    return tuple(
        sorted(entry.repository for entry in images.values() if entry.tier == "first-party")
    )
