# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""CI installs the uv that builds the published images.

The three Python images copy one uv binary from ``ghcr.io/astral-sh/uv``;
every ``astral-sh/setup-uv`` step in the workflows installs uv by its
``version:`` input. If the two disagree, ``uv sync --frozen`` in CI and in the
image build run different resolvers, and a lockfile or resolver change can
pass every check and fail only in the image build (or in a release). Renovate
moves both in one group (the ``uv`` rule in ``.github/renovate.json``); this
test catches a hand edit or a group branch that has only one side so far.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DOCKERFILES = [
    REPO_ROOT / "deploy" / "compose" / f"Dockerfile.{name}"
    for name in ("api", "scheduler", "worker")
]
_UV_COPY = re.compile(r"^COPY --from=ghcr\.io/astral-sh/uv:([^@\s]+)@sha256:", re.MULTILINE)


def _image_uv_version() -> str:
    """Return the uv tag the three Python images copy, asserting they agree."""
    versions = {}
    for dockerfile in DOCKERFILES:
        found = _UV_COPY.findall(dockerfile.read_text(encoding="utf-8"))
        assert len(found) == 1, f"{dockerfile.name}: expected one uv COPY, found {found}"
        versions[dockerfile.name] = found[0]
    assert len(set(versions.values())) == 1, f"the images disagree on uv: {versions}"
    return next(iter(versions.values()))


def _setup_uv_steps() -> list[tuple[str, str, dict]]:
    """Return (workflow file, job id, step) for every astral-sh/setup-uv step."""
    steps = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for job_id, job in (data.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                    steps.append((workflow.name, job_id, step))
    return steps


def test_a_change_to_either_side_runs_this_test() -> None:
    """ci.yml's `python` filter fires for every file the parity test reads."""
    # This file runs in ci.yml's lint-and-test job, which starts only when the
    # `python` paths filter fires. A Dockerfile-only uv bump that missed the
    # filter would skip the test and pass CI with the drift it exists to stop.
    changes = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]["changes"]
    step = next(s for s in changes["steps"] if s.get("id") == "filter")
    patterns = set(yaml.safe_load(step["with"]["filters"])["python"])
    inputs = {path.relative_to(REPO_ROOT).as_posix() for path in DOCKERFILES}
    inputs |= {f".github/workflows/{workflow}" for workflow, _, _ in _setup_uv_steps()}
    assert inputs - patterns == set()


def test_the_workflows_install_uv_at_all() -> None:
    # Guards the scan below: a renamed action or moved workflows would
    # otherwise leave the parity test passing on zero steps.
    assert len(_setup_uv_steps()) >= 10


@pytest.mark.parametrize(
    ("workflow", "job_id", "step"),
    _setup_uv_steps(),
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_setup_uv_pins_the_image_uv_version(workflow: str, job_id: str, step: dict) -> None:
    expected = _image_uv_version()
    # Without an explicit version, setup-uv installs the latest release, which
    # is exactly the drift this test exists to stop.
    actual = (step.get("with") or {}).get("version")
    assert actual == expected, (
        f"{workflow} job {job_id!r} installs uv {actual!r}, the images copy {expected!r}"
    )
