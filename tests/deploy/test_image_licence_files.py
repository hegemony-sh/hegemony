# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every published image carries the licence texts its contents ask for.

WHY THIS FILE EXISTS. The notices inside an image named licences without
carrying their texts, in two places nothing checked:

* Hegemony's own licence. AGPL-3.0 sections 4 and 6 ask for a copy of the
  licence with every copy of the program. No Dockerfile copied ``LICENSE``, and
  the project is not installed as a package, so no ``dist-info`` carried it
  either: not one of the five images held the text of the licence it is under.
* The programs the worker image compiles from source. THIRD-PARTY-NOTICES.md
  said docker/cli's NOTICE file was "reproduced in the generated dependency
  list"; that list covers Python and npm packages only, so it was reproduced
  nowhere. Apache-2.0 section 4 asks for both the licence and the NOTICE file.

These tests read the Dockerfiles and the publish workflow, so they need no image
build.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_DIR = "/usr/share/doc/hegemony/"

_STAGE_RE = re.compile(r"^\s*FROM\s+\S+(?:\s+--\S+)*\s+AS\s+(\S+)", re.MULTILINE | re.IGNORECASE)
_FROM_RE = re.compile(r"^\s*FROM\s", re.MULTILINE | re.IGNORECASE)
_COPY_RE = re.compile(r"^\s*COPY\s+(?P<rest>.+?)\s*$", re.MULTILINE | re.IGNORECASE)


def _published_dockerfiles() -> dict[str, Path]:
    """``{image: Dockerfile}`` for every image the publish workflow pushes."""
    workflow = REPO_ROOT / ".github" / "workflows" / "docker-publish.yml"
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    matrix = document["jobs"]["build-and-push"]["strategy"]["matrix"]["include"]
    return {entry["image"]: REPO_ROOT / entry["dockerfile"] for entry in matrix}


def _final_stage(text: str) -> str:
    """The instructions after the last ``FROM``: what the published image holds."""
    starts = [match.start() for match in _FROM_RE.finditer(text)]
    return text[starts[-1] :]


def _stage(text: str, name: str) -> str:
    """The instructions of build stage ``name``, up to the next ``FROM``."""
    for match in _STAGE_RE.finditer(text):
        if match.group(1).lower() == name.lower():
            following = _FROM_RE.search(text, match.end())
            return text[match.start() : following.start() if following else len(text)]
    raise AssertionError(f"no build stage named {name!r}")


def _copies(stage: str) -> list[tuple[str | None, list[str]]]:
    """``(--from target or None, operands)`` for each COPY in ``stage``."""
    copies = []
    for match in _COPY_RE.finditer(stage):
        words = match.group("rest").split()
        source = next((w.split("=", 1)[1] for w in words if w.startswith("--from=")), None)
        copies.append((source, [w for w in words if not w.startswith("--")]))
    return copies


def test_the_publish_matrix_is_what_these_tests_read() -> None:
    """A test over an empty or partial matrix would pass by checking nothing."""
    assert set(_published_dockerfiles()) == {"api", "worker", "scheduler", "ui", "egress-nflog"}


def test_every_published_image_carries_hegemonys_own_licence() -> None:
    """``LICENSE`` and ``LICENSES/`` land beside the notices in all five images."""
    missing = {}
    for image, dockerfile in sorted(_published_dockerfiles().items()):
        operands = [ops for _, ops in _copies(_final_stage(dockerfile.read_text(encoding="utf-8")))]
        wanted = {
            ("LICENSE", f"{DOC_DIR}LICENSE"),
            ("LICENSES/", f"{DOC_DIR}LICENSES/"),
        }
        absent = wanted - {tuple(ops) for ops in operands}
        if absent:
            missing[image] = sorted(absent)
    assert not missing, (
        f"images without Hegemony's licence texts: {missing}. AGPL-3.0 asks for a copy of "
        "the licence with every copy of the program."
    )


def test_every_program_built_from_source_ships_its_licence_files() -> None:
    """A binary copied out of a build stage is copied with that stage's licences.

    Read from the Dockerfile rather than listed here, so a fourth program built
    the same way is held to the same rule without anyone remembering this test.
    """
    problems = []
    for image, dockerfile in sorted(_published_dockerfiles().items()):
        text = dockerfile.read_text(encoding="utf-8")
        stages = {name.lower() for name in _STAGE_RE.findall(text)}
        final = _copies(_final_stage(text))
        built = {
            source
            for source, ops in final
            if source
            and source.lower() in stages
            and any(op.startswith("/out/") and not op.startswith("/out/licenses") for op in ops)
        }
        for stage in sorted(built):
            if (stage, ["/out/licenses/", f"{DOC_DIR}third-party/"]) not in final:
                problems.append(f"{image}: copies a program from {stage} but not its licences")
            if "/out/licenses/" not in _stage(text, stage):
                problems.append(f"{image}: build stage {stage} writes no licence files")
    assert not problems, "\n".join(problems)


def test_the_docker_cli_notice_file_is_shipped() -> None:
    """THIRD-PARTY-NOTICES.md says it is; this is what makes that true.

    docker/cli is Apache-2.0 and ships a NOTICE file, and section 4(d) asks for
    its text to go with the binary. buildx ships none at its pinned tag.
    """
    text = (REPO_ROOT / "deploy" / "compose" / "Dockerfile.worker").read_text(encoding="utf-8")
    assert re.search(
        r"install\b[^\n]*/out/licenses/docker-cli\s+LICENSE\s+NOTICE",
        _stage(text, "docker-cli-builder"),
    )
    notices = (REPO_ROOT / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    assert f"{DOC_DIR}third-party/docker-cli/NOTICE" in notices
