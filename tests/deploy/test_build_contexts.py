# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every named build context a Dockerfile needs is supplied by every builder.

WHY THIS FILE EXISTS. `COPY --from=<name>` resolves `<name>` in three ways: a
build stage declared in the same Dockerfile, a named context passed by the
builder, or -- failing both -- an image reference to pull. That last fallback is
what makes the mistake silent: a Dockerfile that needs a named context nobody
supplies does not report a missing argument, it tries to pull an image called
`notices` and fails at build time, in whichever pipeline happens to build it
next.

The mistake this guards against was real. `Dockerfile.ui.prod` builds from
`apps/ui`, so the repository-root `THIRD-PARTY-NOTICES.md` -- the written GPL
source offer that has to travel inside the image -- arrives as a named context.
`docker-publish.yml` and `docker-compose.prod-local.yml` were both updated to
pass it; `ci-heavy.yml` builds the same Dockerfile and was not. Nothing caught it,
because `ci-heavy.yml` runs only on pushes to `main`, on a weekly schedule and on
manual dispatch -- never on a pull request. The pull request that introduced the
`COPY --from=notices` line was green.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"

_COPY_FROM_RE = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*?--from=(\S+)", re.MULTILINE | re.IGNORECASE)
_STAGE_RE = re.compile(r"^\s*FROM\s+\S+(?:\s+--\S+)*\s+AS\s+(\S+)", re.MULTILINE | re.IGNORECASE)


def _required_contexts(dockerfile: Path) -> set[str]:
    """Named contexts ``dockerfile`` needs its builder to supply.

    A `COPY --from=` target is a named context when it is neither a stage this
    file declares nor an image reference. Registry references are excluded by
    the characters only they carry -- a registry host or path (``/``), a tag
    (``:``) or a digest (``@``) -- which leaves the bare identifiers that must
    come from somewhere else.
    """
    text = dockerfile.read_text(encoding="utf-8")
    stages = {stage.lower() for stage in _STAGE_RE.findall(text)}
    return {
        target
        for target in _COPY_FROM_RE.findall(text)
        if target.lower() not in stages and not set(target) & set("/:@$")
    }


def _compose_builders() -> dict[Path, set[str]]:
    """``{dockerfile: supplied contexts}`` for every compose service that builds."""
    supplied: dict[Path, set[str]] = {}
    for compose in sorted(COMPOSE_DIR.glob("*.yml")):
        document = yaml.safe_load(compose.read_text(encoding="utf-8")) or {}
        for service in (document.get("services") or {}).values():
            build = service.get("build") if isinstance(service, dict) else None
            if not isinstance(build, dict) or "dockerfile" not in build:
                continue
            # Compose resolves `dockerfile` relative to `context`, not to the
            # compose file, and this tree uses both forms: a service building
            # from apps/ui reaches back out, one building from the root does not.
            base = (compose.parent / build.get("context", ".")).resolve()
            target = (base / build["dockerfile"]).resolve()
            names = set((build.get("additional_contexts") or {}).keys())
            supplied.setdefault(target, set()).update(names)
    return supplied


def _workflow_builders() -> list[tuple[str, Path, set[str]]]:
    """``(where, dockerfile, supplied contexts)`` for every workflow image build.

    A matrix build names its Dockerfile through an expression rather than a
    literal, so the step's contexts are attributed to every Dockerfile the job's
    matrix lists. That is what the publish workflow does, and skipping it would
    leave the workflow that ships the images unchecked.
    """
    builds: list[tuple[str, Path, set[str]]] = []
    for workflow in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(workflow.read_text(encoding="utf-8")) or {}
        for job_name, job in (document.get("jobs") or {}).items():
            matrix = ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []
            matrix_files = [entry["dockerfile"] for entry in matrix if "dockerfile" in entry]
            for step in job.get("steps") or []:
                if "build-push-action" not in str(step.get("uses", "")):
                    continue
                with_block = step.get("with") or {}
                declared = str(with_block.get("file", ""))
                names = set(
                    line.split("=", 1)[0].strip()
                    for line in str(with_block.get("build-contexts", "")).splitlines()
                    if "=" in line
                )
                targets = matrix_files if "matrix." in declared else [declared]
                where = f"{workflow.name}:{job_name}:{step.get('name', 'build')}"
                for target in targets:
                    if target:
                        builds.append((where, (REPO_ROOT / target).resolve(), names))
    return builds


def test_every_dockerfile_that_needs_a_named_context_declares_a_real_one() -> None:
    """The requirement itself is well-formed: at least one, and it is not a stage."""
    needed = {
        path.name: _required_contexts(path) for path in sorted(COMPOSE_DIR.glob("Dockerfile.*"))
    }
    assert needed["Dockerfile.ui.prod"] == {"notices"}, needed["Dockerfile.ui.prod"]
    # The Python images install their plugins from PyPI through uv.lock, so they
    # need no named context: no sibling plugin checkout is copied in.
    for python_image in ("Dockerfile.api", "Dockerfile.worker", "Dockerfile.scheduler"):
        assert needed[python_image] == set(), (python_image, needed[python_image])
    # A Dockerfile whose build context is the repository root copies the notices
    # directly, so it needs no named context for them.
    assert needed["Dockerfile.egress-nflog"] == set(), needed["Dockerfile.egress-nflog"]


def test_every_builder_supplies_the_contexts_its_dockerfile_needs() -> None:
    """No pipeline builds a Dockerfile while withholding a context it requires.

    Covers compose services and workflow build steps alike, because the failure
    is per-builder: one pipeline passing the context says nothing about another.
    """
    compose = _compose_builders()
    missing: list[str] = []

    for dockerfile, supplied in sorted(compose.items()):
        for name in sorted(_required_contexts(dockerfile) - supplied):
            missing.append(
                f"{dockerfile.name} needs context {name!r}, compose build does not pass it"
            )

    for where, dockerfile, supplied in _workflow_builders():
        if not dockerfile.exists():
            continue
        for name in sorted(_required_contexts(dockerfile) - supplied):
            missing.append(f"{dockerfile.name} needs context {name!r}, {where} does not pass it")

    assert not missing, "\n".join(missing)


# The generated per-package attribution list. Not committed -- its correct
# content depends on which extras are installed -- so the publish workflow builds
# it and hands it to every image build.
DEPENDENCIES_LIST = "THIRD-PARTY-NOTICES-DEPENDENCIES.md"
_NOTICES_COPY_RE = re.compile(
    r"^\s*COPY\s+(?:--\S+\s+)*(?P<sources>\S*THIRD-PARTY-NOTICES\S*(?:\s+\S*THIRD-PARTY-NOTICES\S*)*)",
    re.MULTILINE | re.IGNORECASE,
)


def _notices_sources(dockerfile: Path) -> list[str]:
    """The THIRD-PARTY-NOTICES operands a Dockerfile copies into its image."""
    text = dockerfile.read_text(encoding="utf-8")
    return [
        source
        for match in _NOTICES_COPY_RE.finditer(text)
        for source in match.group("sources").split()
    ]


def test_every_image_with_a_dependency_closure_ships_its_package_list() -> None:
    """Attribution that names no packages discharges no attribution obligation.

    MIT, ISC and the BSD licences all require the copyright notice to accompany
    every copy. The published ``ui`` image serves a bundle built from several
    hundred of them with the comment headers stripped by bundling, and
    THIRD-PARTY-NOTICES.md says so in as many words -- then points at a generated
    list for the names. That list was written on demand and copied into nothing,
    so ``docker pull`` delivered the bundle with the notices in neither the
    artifact nor anything beside it.

    ``egress-nflog`` is exempt and the exemption is the point: it installs no
    Python environment and no npm closure, so a list would describe packages it
    does not contain. The narrow COPY is what keeps it honest -- a glob there
    would bake in whichever other image's list happened to be in the working
    tree.
    """
    # Installs a dependency closure (uv sync, or an npm build) -> owes a list.
    expected_glob = {
        "Dockerfile.api",
        "Dockerfile.worker",
        "Dockerfile.scheduler",
        "Dockerfile.ui.prod",
    }
    wrong = {}
    for path in sorted(COMPOSE_DIR.glob("Dockerfile.*")):
        sources = _notices_sources(path)
        if not sources:
            # Skipping here is what let the strongest form of the failure pass:
            # deleting the COPY outright leaves no sources to judge, and every
            # other check in this file looks at the workflow rather than the
            # Dockerfiles. An image that owes a list and ships nothing is the
            # defect, not an absence of evidence.
            if path.name in expected_glob:
                wrong[path.name] = sources
            continue
        globbed = any("*" in source for source in sources)
        if globbed != (path.name in expected_glob):
            wrong[path.name] = sources
    assert not wrong, (
        f"wrong notices COPY for: {wrong}. An image that installs a dependency closure "
        "copies THIRD-PARTY-NOTICES*.md so its per-package list travels with it; one that "
        "installs none names THIRD-PARTY-NOTICES.md outright, so no other image's list can "
        "be swept in."
    )


def test_the_publish_workflow_builds_one_attribution_list_per_image() -> None:
    """Each image's list is built from what that image installs, and only that.

    One shared list copied into five unlike images is a compliance document that
    overstates four of them: the list states how many distributions are installed
    into the image virtual environment and how many packages the bundle was built
    from, and the ``ui`` image has no virtual environment while the three Python
    images have no bundle. Each also installs a different extra. Over-attribution
    is not a licence breach, but a false statement in a compliance artefact is the
    same defect this change exists to remove.

    So the pins here are: a list per image, built with that image's own extra and
    ``--no-dev`` as its Dockerfile uses, and every image build waiting on the one
    that matches it.
    """
    document = yaml.safe_load((WORKFLOW_DIR / "docker-publish.yml").read_text(encoding="utf-8"))
    jobs = document["jobs"]

    assert "attribution" in jobs, (
        "docker-publish.yml no longer generates the per-package attribution lists"
    )
    legs = {entry["image"]: entry for entry in jobs["attribution"]["strategy"]["matrix"]["include"]}
    # The Python images each pass their own extra; the ui leg passes none and
    # takes the npm half instead.
    assert {"api", "worker", "scheduler", "ui"} == set(legs)
    for image in ("api", "worker", "scheduler"):
        assert legs[image]["extra"] == image, legs[image]
    assert legs["ui"]["extra"] == ""

    steps = " ".join(str(step) for step in jobs["attribution"]["steps"])
    assert "generate-third-party-notices.py --python-only" in steps
    assert "generate-third-party-notices.py --npm-only" in steps
    # The Dockerfiles install --no-dev; a list built without it names ruff and
    # pytest as shipped.
    assert "--no-dev" in steps, "the attribution sync must match what the images install"
    # A list that names each licence without its text discharges nothing the
    # licence asks to accompany the copy, so publishing stops without them.
    assert "^### License texts" in steps, "the publish workflow no longer checks for license texts"
    assert "upload-artifact" in steps

    build = jobs["build-and-push"]
    needs = build.get("needs")
    needs = [needs] if isinstance(needs, str) else (needs or [])
    assert "attribution" in needs, "the image builds no longer wait for their attribution list"

    # Each image takes its own artifact; egress-nflog takes none, because it
    # installs no closure to attribute.
    artifacts = {
        entry["image"]: entry.get("attribution") for entry in build["strategy"]["matrix"]["include"]
    }
    assert artifacts == {
        "api": "attribution-api",
        "worker": "attribution-worker",
        "scheduler": "attribution-scheduler",
        "ui": "attribution-ui",
        "egress-nflog": "",
    }, artifacts

    build_steps = [str(step) for step in build["steps"]]
    download = next((i for i, s in enumerate(build_steps) if "download-artifact" in s), None)
    built = next((i for i, s in enumerate(build_steps) if "build-push-action" in s), None)
    assert download is not None, "the attribution list is never downloaded into the build context"
    assert built is not None and download < built, (
        "the attribution list must land in the build context before the image is built"
    )


def test_every_dockerfile_that_syncs_an_extra_has_an_attribution_leg_for_it() -> None:
    """The two lists cannot drift apart: the Dockerfiles decide what is correct.

    ``ci-heavy.yml`` documents having been caught by exactly this once already --
    a sync that named some extras and not others. Reading the extra out of each
    Dockerfile rather than restating it here means a new image, or an image that
    changes which extra it installs, fails this test instead of silently shipping
    an attribution list for a different dependency closure.
    """
    syncs = {}
    for path in sorted(COMPOSE_DIR.glob("Dockerfile.*")):
        found = re.findall(r"uv sync[^\n]*--extra\s+(\S+)", path.read_text(encoding="utf-8"))
        if found:
            syncs[path.name] = set(found)

    document = yaml.safe_load((WORKFLOW_DIR / "docker-publish.yml").read_text(encoding="utf-8"))
    # Keyed by image, not flattened into one set. Comparing the sets alone asks
    # only whether the same extras appear somewhere on each side, so two images
    # exchanging extras compares equal while each ships attribution for the
    # other's dependency closure -- a wrong list in both, and invisible.
    legs = {
        f"Dockerfile.{entry['image']}": {entry["extra"]}
        for entry in document["jobs"]["attribution"]["strategy"]["matrix"]["include"]
        if entry["extra"]
    }
    assert syncs == legs, (
        f"Dockerfiles install {syncs} but the attribution job builds lists for {legs}. "
        "Every published image needs a leg carrying its own extra, or it ships an "
        "attribution list for a dependency closure it does not have."
    )
