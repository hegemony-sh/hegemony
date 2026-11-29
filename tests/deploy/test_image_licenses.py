# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the container-image and OS-package licence gate.

``scripts/check-image-licenses.py`` is the only gate that sees the deployment
surface. pip-licenses reads PyPI metadata and license-checker reads npm
metadata; neither has any view of a container image or a Debian package, which
is how a BUSL-1.1 secrets server, an AGPL object store and two GPL-2.0-only
binaries all entered this repository without tripping anything.

A gate nobody has watched fail is not a gate, so these tests exercise the
failure paths as well as the passing one: an unlisted image, an unlisted OS
package, and the case the tier system exists for -- copyleft on a library that
would be linked into a Hegemony process rather than executed beside it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-image-licenses.py"
IMAGE_ALLOWLIST = REPO_ROOT / "deploy" / ".images-allowed.txt"
PACKAGE_ALLOWLIST = REPO_ROOT / "deploy" / ".os-packages-allowed.txt"


def run_gate(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the committed script against an arbitrary tree.

    ``--root`` exists precisely so these tests exercise the real script rather
    than a copy: a gate verified only against a duplicate proves nothing about
    the one CI runs.
    """
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    """A minimal deploy/ tree the gate can be pointed at.

    Copying the real repository would make these tests fail whenever someone
    legitimately adds an image, so the fixture builds the smallest tree that
    exercises the parser: one compose file, one Dockerfile, two allowlists.
    """
    deploy = tmp_path / "deploy"
    (deploy / "compose").mkdir(parents=True)

    (deploy / "compose" / "docker-compose.test.yml").write_text(
        "services:\n  db:\n    image: postgres:15-alpine\n"
    )
    (deploy / "compose" / "Dockerfile.test").write_text(
        "FROM python:3.12-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
        "    git \\\n"
        "    libpq-dev \\\n"
        "    && rm -rf /var/lib/apt/lists/*\n"
    )
    (deploy / ".images-allowed.txt").write_text(
        "postgres | PostgreSQL | external-service | Separate server.\n"
        "python | Python-2.0 AND GPL-2.0-or-later | base-image | Unmodified Debian userland.\n"
    )
    (deploy / ".os-packages-allowed.txt").write_text(
        "git | GPL-2.0-only | exec | Subprocess only; nothing links libgit2.\n"
        "libpq-dev | PostgreSQL | linked | Permissive, so linking is fine.\n"
    )
    # Empty but present. The gate reads all three allowlists and a missing one is a
    # hard error rather than an empty set, which is the behaviour worth having: an
    # allowlist deleted in a refactor must not read as "nothing needs review".
    (deploy / ".source-builds-allowed.txt").write_text("# no source builds in this tree\n")
    return tmp_path


def test_a_copyleft_arm_inside_an_expression_is_not_missed(sandbox: Path) -> None:
    """A compound licence is judged per identifier, not as one opaque string.

    Base-image rows name several licences at once, because an unmodified
    distribution userland carries more than one. Before the gate split them, the
    check was a membership test over the whole field -- so "MIT AND GPL-2.0-only"
    on a linked package matched nothing in the list of forbidden licences the
    gate then used, and passed, while the bare "GPL-2.0-only" it contains would
    have failed. Expressions entered this file for the base images; this is what
    stops them becoming a way to smuggle an AGPL-incompatible linked package
    past the gate.
    """
    (sandbox / "deploy" / ".os-packages-allowed.txt").write_text(
        "git | GPL-2.0-only | exec | Subprocess only; nothing links libgit2.\n"
        "libpq-dev | PostgreSQL AND GPL-2.0-only | linked | Compound, and one arm is fatal.\n"
    )
    result = run_gate(sandbox)
    assert result.returncode != 0, result.stdout
    assert "libpq-dev" in result.stderr + result.stdout


def test_clean_tree_passes(sandbox: Path) -> None:
    """A tree whose every image and package is allow-listed reports success."""
    result = run_gate(sandbox)
    assert result.returncode == 0, result.stderr
    assert "1 image(s)" in result.stdout or "image(s)" in result.stdout


def test_unlisted_image_fails(sandbox: Path) -> None:
    """An image nobody reviewed must stop the build, not slip through."""
    compose = sandbox / "deploy" / "compose" / "docker-compose.test.yml"
    compose.write_text(compose.read_text() + "  search:\n    image: elastic/elasticsearch:8.0.0\n")

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "elastic/elasticsearch" in result.stderr
    assert "is not in" in result.stderr


def test_unlisted_os_package_fails(sandbox: Path) -> None:
    """Same rule for a package a Dockerfile here installs onto the base image."""
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(dockerfile.read_text().replace("    git \\", "    git \\\n    ulogd2 \\"))

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "ulogd2" in result.stderr


def test_copyleft_package_marked_linked_fails(sandbox: Path) -> None:
    """The whole point of the tier system.

    GPL-2.0-only on a program Hegemony executes is mere aggregation and fine.
    The same licence on a library linked into a Hegemony process would combine
    it with Hegemony's own code, and GPL-2.0-only cannot be combined with
    AGPL-3.0-or-later, so it must fail loudly rather than pass with a note.
    """
    allowlist = sandbox / "deploy" / ".os-packages-allowed.txt"
    allowlist.write_text(
        allowlist.read_text().replace(
            "git | GPL-2.0-only | exec |", "git | GPL-2.0-only | linked |"
        )
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "marked 'linked'" in result.stderr


def test_agpl_compatible_copyleft_marked_linked_passes(sandbox: Path) -> None:
    """Copyleft that AGPL-3.0-or-later can combine with is not a failure.

    The rule is AGPL compatibility, not the absence of copyleft: AGPL-3.0
    section 13 permits combining with GPL-3.0 work, so a GPL-3.0-or-later
    library linked into a Hegemony process is acceptable.
    """
    allowlist = sandbox / "deploy" / ".os-packages-allowed.txt"
    allowlist.write_text(
        allowlist.read_text().replace(
            "git | GPL-2.0-only | exec |", "git | GPL-3.0-or-later | linked |"
        )
    )

    result = run_gate(sandbox)

    assert result.returncode == 0, result.stderr
    assert "marked 'linked'" not in result.stderr


@pytest.mark.parametrize("licence", ["APSL-2.0", "CPAL-1.0", "MS-PL", "NASA-1.3"])
def test_a_linked_licence_not_known_to_be_compatible_fails(sandbox: Path, licence: str) -> None:
    """The linked tier fails closed.

    None of these is on any short list of incompatible licences, and each is
    one the FSF lists as GPL-incompatible. A gate that forbade only the
    licences someone thought to list would pass every one of them; this one
    passes only the licences it knows to be compatible.
    """
    allowlist = sandbox / "deploy" / ".os-packages-allowed.txt"
    allowlist.write_text(
        allowlist.read_text().replace("git | GPL-2.0-only | exec |", f"git | {licence} | linked |")
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert f"OS package 'git' is {licence} and is marked 'linked'" in result.stderr
    assert "COMPATIBLE_WHEN_LINKED" in result.stderr


def test_review_licence_warns_but_does_not_block(sandbox: Path) -> None:
    """Review-tier licences are recorded, not silently allowed, and not yet fatal.

    No real entry is under review today. While one exists the gate reports it
    on every run so it cannot be forgotten, and ``--strict`` is the switch that
    turns the reporting into a block. The fixture uses a made-up image so the
    test outlives whichever real one is under review.
    """
    allowlist = sandbox / "deploy" / ".images-allowed.txt"
    allowlist.write_text(
        allowlist.read_text()
        + "example/agpl-store | AGPL-3.0-or-later | external-service | Being replaced.\n"
    )
    compose = sandbox / "deploy" / "compose" / "docker-compose.test.yml"
    compose.write_text(compose.read_text() + "  s3:\n    image: example/agpl-store:1.0\n")

    lenient = run_gate(sandbox)
    strict = run_gate(sandbox, "--strict")

    assert lenient.returncode == 0
    assert "example/agpl-store" in lenient.stderr
    assert strict.returncode == 1


def test_named_build_stages_are_not_treated_as_images(sandbox: Path) -> None:
    """`COPY --from=builder` names a stage, not a registry pull.

    The same is true of the named build contexts docker-publish.yml passes in
    (`inventory_plugins` and friends). Treating either as an image would demand
    an allowlist entry for something that does not exist in any registry.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "FROM python:3.12-slim AS builder\n"
        "FROM python:3.12-slim\n"
        "COPY --from=builder /app /app\n"
        "COPY --from=step_plugins /plugins /plugins\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 0, result.stderr
    assert "builder" not in result.stderr
    assert "step_plugins" not in result.stderr


def test_shell_expansion_in_tag_does_not_corrupt_the_repository(sandbox: Path) -> None:
    """`image: repo:${TAG:?must be set}` contains a colon AND a space.

    Naive parsing takes the first whitespace-delimited token and then splits on
    the last colon, which mangles the repository into `repo:${TAG`. The real
    prod compose file uses exactly this form for all five first-party images.
    """
    allowlist = sandbox / "deploy" / ".images-allowed.txt"
    allowlist.write_text(
        allowlist.read_text()
        + "ghcr.io/hegemony-sh/hegemony/api | AGPL-3.0-or-later | first-party | Our own image.\n"
    )
    compose = sandbox / "deploy" / "compose" / "docker-compose.test.yml"
    compose.write_text(
        compose.read_text()
        + "  api:\n"
        + "    image: ghcr.io/hegemony-sh/hegemony/api:${HEGEMONY_IMAGE_TAG:?HEGEMONY_IMAGE_TAG must be set}\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 0, result.stderr


def test_lowercase_dockerfile_instructions_are_not_a_bypass(sandbox: Path) -> None:
    """Dockerfile keywords are case-insensitive; the gate must be too.

    `from`, `copy` and `run` build exactly like their uppercase spellings. A
    gate that matched only the conventional uppercase would wave an unreviewed
    image and its apt packages straight through.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "from elastic/elasticsearch:8.0.0\nrun apt-get install -y --no-install-recommends ulogd2\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "elastic/elasticsearch" in result.stderr
    assert "ulogd2" in result.stderr


def test_pinned_package_versions_are_still_enforced(sandbox: Path) -> None:
    """`apt-get install pkg=1.2.3` must not slip past the allowlist.

    The first version of this gate skipped any token containing `=` before it
    ever reached the version-stripping split, so a pin was an exemption.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "FROM python:3.12-slim\nRUN apt-get install -y ulogd2=2.0.8-1 git=1:2.39.5-0+deb12u2\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "ulogd2" in result.stderr, "the pinned package must be reported by bare name"
    # `git` is allow-listed in the fixture, so the pin must resolve to it and pass.
    assert "'git'" not in result.stderr


def test_shell_noise_is_not_mistaken_for_a_package(sandbox: Path) -> None:
    """Redirects, paths and globs share a RUN line with the package list."""
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "FROM python:3.12-slim\n"
        "RUN apt-get install -y git 2>/dev/null && rm -rf /var/lib/apt/lists/*\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 0, result.stderr


def test_duplicate_allowlist_entries_fail_fast(sandbox: Path) -> None:
    """A second line for the same package silently rewrote the first one.

    That would let a duplicate change the recorded licence, tier and
    justification with nothing in review to show for it.
    """
    allowlist = sandbox / "deploy" / ".os-packages-allowed.txt"
    allowlist.write_text(
        allowlist.read_text() + "git | MIT | exec | Contradicts the entry above.\n"
    )

    result = run_gate(sandbox)

    assert result.returncode != 0
    assert "listed twice" in result.stderr


def test_indented_instructions_are_not_a_bypass(sandbox: Path) -> None:
    """Docker ignores leading whitespace before an instruction.

    The RUN guard already allowed it; FROM and COPY required column zero, so an
    indented instruction was invisible to the image allowlist while building
    exactly the same.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "  FROM elastic/elasticsearch:8.0.0\n"
        "\tCOPY --from=ghcr.io/unreviewed/tool:1.0 /tool /tool\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "elastic/elasticsearch" in result.stderr
    assert "ghcr.io/unreviewed/tool" in result.stderr


def test_copy_flags_are_position_independent(sandbox: Path) -> None:
    """`COPY --chown=... --from=...` builds the same as `--from` first.

    Docker parses COPY flags in any order, so anchoring on `--from` coming
    first let a source image slip past the allowlist.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text(
        "FROM python:3.12-slim\n"
        "COPY --chown=1000:1000 --from=ghcr.io/unreviewed/tool:1.0 /tool /tool\n"
    )

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "ghcr.io/unreviewed/tool" in result.stderr


def test_semicolon_separated_commands_still_yield_package_names(sandbox: Path) -> None:
    """`apt-get install ulogd2; ...` must report `ulogd2`, not `ulogd2;`.

    Only `&&` was treated as a separator, so a semicolon stayed glued to the
    package name, failed the package-name shape, and was silently dropped —
    leaving the package unreviewed.
    """
    dockerfile = sandbox / "deploy" / "compose" / "Dockerfile.test"
    dockerfile.write_text("FROM python:3.12-slim\nRUN apt-get install -y ulogd2; echo done\n")

    result = run_gate(sandbox)

    assert result.returncode == 1
    assert "ulogd2" in result.stderr
    assert "ulogd2;" not in result.stderr
    # `echo` and `done` follow the separator and are not package names.
    assert "'echo'" not in result.stderr


def test_real_repository_passes_its_own_gate() -> None:
    """The committed allowlists must actually describe the committed tree."""
    result = run_gate(REPO_ROOT)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_every_allowlist_entry_carries_a_statement() -> None:
    """A bare licence identifier is not a review; the statement is the review."""
    for path in (IMAGE_ALLOWLIST, PACKAGE_ALLOWLIST):
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            fields = [field.strip() for field in line.split("|")]
            assert len(fields) == 4, f"{path.name}:{lineno}: expected 4 fields, got {len(fields)}"
            assert fields[3], f"{path.name}:{lineno}: '{fields[0]}' has no statement"
