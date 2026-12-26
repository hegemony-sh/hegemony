# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Releases from an LTS maintenance branch (``N.x``) leave the newest release alone.

SECURITY.md promises security fixes for LTS lines, which release from ``N.x``
branches (docs/development/release-process.md, "Long-Term Support Lines"). Such
a release is never the newest one, so it must not move what points at the
newest: the ``latest`` image tag, GitHub's "Latest" release mark and the demo's
adoption dispatch. A release from ``main`` keeps all three.

The shell step that decides the ``latest`` image tag is run here as written in
the workflow, with a stand-in ``gh`` that answers from a JSON fixture through
the real ``jq``, so the filter the step passes to ``gh --jq`` is exercised too.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
# The GitHub branch filter for N.x, in every workflow that has to see those
# branches. GitHub filter patterns read `+` as "one or more of the preceding
# character" and `.` literally, so this matches 3.x and 12.x, not 3.4.x.
MAINTENANCE_FILTER = "[0-9]+.x"
REPOSITORY = "hegemony-sh/hegemony"

needs_shell_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "jq", "sort")),
    reason="runs the workflow step with bash, jq and sort",
)

FAKE_GH = """#!/usr/bin/env bash
# Records each call, answers `gh api PATH --jq EXPR` from a fixture through jq.
printf '%s\\n' "$*" >> "$GH_CALLS"
if [ "$1" != api ]; then exit 0; fi
shift
if [ "$1" = --paginate ]; then shift; fi
path="$1"
if [ "$2" != --jq ]; then echo "fake gh: expected --jq after $path" >&2; exit 2; fi
case "$path" in
  */git/matching-refs/tags/v) fixture=refs.json ;;
  *) echo "fake gh: unexpected path $path" >&2; exit 2 ;;
esac
exec jq -r "$3" "$FIXTURES/$fixture"
"""


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    return workflow.get("on", workflow.get(True))


def _step(steps: list[dict], name: str) -> dict:
    return next(step for step in steps if step.get("name") == name)


def _run_step(
    script: str, tmp_path: Path, fixtures: dict[str, object], **env: str
) -> tuple[list[str], dict[str, str]]:
    """Run a workflow step's script; return the ``gh`` calls and step outputs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    for name, content in fixtures.items():
        (fixture_dir / name).write_text(json.dumps(content), encoding="utf-8")
    calls = tmp_path / "gh-calls"
    calls.touch()
    output = tmp_path / "github-output"
    output.touch()
    subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GH_CALLS": str(calls),
            "FIXTURES": str(fixture_dir),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": REPOSITORY,
            **env,
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if line
    )
    return calls.read_text(encoding="utf-8").splitlines(), outputs


def test_semantic_release_releases_from_main_and_maintenance_branches() -> None:
    """``main`` is the release branch, ``N.x`` maintenance and ``next`` pre-release.

    ``+([0-9]).x`` is a micromatch extglob for ``3.x``, ``12.x``. The default
    channel (``false``) matters: semantic-release otherwise gives each
    maintenance branch a channel of its own, and its first run on a new
    ``N.x`` adds the tag's existing release to that channel and repeats the
    success step, whose ``successCmd`` reports a new release and so can start
    a second image publish of a version already published.
    """
    releaserc = json.loads((REPO_ROOT / ".releaserc.json").read_text(encoding="utf-8"))
    assert releaserc["branches"] == [
        {"name": "+([0-9]).x", "channel": False},
        "main",
        {"name": "next", "prerelease": "rc"},
    ]


def test_ci_and_semgrep_check_the_release_candidate_branch() -> None:
    """Pull requests into ``next`` and pushes to it are checked as on ``main``."""
    for name in ("ci.yml", "semgrep.yml"):
        triggers = _triggers(_workflow(name))
        assert "next" in triggers["pull_request"]["branches"], name
        assert "next" in triggers["push"]["branches"], name


def test_the_release_workflow_is_started_by_hand_on_a_release_branch() -> None:
    """Releases are dispatched by hand; no push starts one."""
    workflow = _workflow("release.yml")
    assert list(_triggers(workflow)) == ["workflow_dispatch"]
    check = _step(workflow["jobs"]["release"]["steps"], "Check the release branch")
    assert workflow["jobs"]["release"]["steps"][0] is check, "checked before anything else runs"
    # The backport reaches N.x by pull request, which CI and Semgrep have to check.
    for name in ("ci.yml", "semgrep.yml"):
        assert MAINTENANCE_FILTER in _triggers(_workflow(name))["pull_request"]["branches"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="runs the workflow step with bash")
@pytest.mark.parametrize(
    ("ref", "allowed"),
    [
        ("refs/heads/main", True),
        ("refs/heads/next", True),
        ("refs/heads/nextgen", False),
        ("refs/heads/2.x", True),
        ("refs/heads/12.x", True),
        ("refs/heads/2.4.x", False),
        ("refs/heads/feature/login", False),
        ("refs/heads/mainline", False),
        ("refs/tags/v3.0.0", False),
    ],
)
def test_the_release_branch_check(ref: str, allowed: bool) -> None:
    """The same branches as ``.releaserc.json``: ``main``, ``next`` and ``N.x``."""
    check = _step(_workflow("release.yml")["jobs"]["release"]["steps"], "Check the release branch")
    assert check["env"]["REF"] == "${{ github.ref }}"
    result = subprocess.run(
        ["bash", "-c", check["run"]],
        env={"PATH": os.environ["PATH"], "REF": ref},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) is allowed, result.stdout + result.stderr
    if not allowed:
        assert "::error::" in result.stdout


def test_only_a_release_from_main_notifies_the_demo() -> None:
    notify = _workflow("release.yml")["jobs"]["notify-demo"]
    assert notify["if"] == (
        "needs.release.outputs.new_release == 'true' && github.ref == 'refs/heads/main'"
    )


def test_a_maintenance_release_is_published_without_the_latest_mark() -> None:
    """GitHub's "Latest" release mark is decided when the release is published.

    GitHub marks every newly published release "Latest" unless the request
    says otherwise. @semantic-release/github says so from 12.0.6 on, also when
    it publishes the draft that carries ``hegemony-release.json``:
    ``make_latest`` is ``"true"`` for the release branch, ``main``, and
    ``"false"`` for a maintenance branch. A step that moved the mark back after
    publication raced a release from ``main``, and a failed step before it
    skipped it for good, so none is left.
    """
    workflow = _workflow("release.yml")
    install = _step(workflow["jobs"]["release"]["steps"], "Install semantic-release")["run"]
    # Installed from the lockfile only (Scorecard Pinned-Dependencies), with
    # every version pinned exactly (compliance REL-5), at one that has the
    # behaviour.
    assert install.startswith("npm ci --prefix .github/release-tools "), install
    tools = REPO_ROOT / ".github" / "release-tools"
    dependencies = json.loads((tools / "package.json").read_text(encoding="utf-8"))["dependencies"]
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in dependencies.values()), dependencies
    locked = json.loads((tools / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    github = locked["node_modules/@semantic-release/github"]["version"]
    assert github == dependencies["@semantic-release/github"]
    assert (12, 0, 6) <= tuple(int(part) for part in github.split(".")) < (13, 0, 0), github
    run = _step(workflow["jobs"]["release"]["steps"], "Run semantic-release")["run"]
    assert run == ".github/release-tools/node_modules/.bin/semantic-release"
    # @semantic-release/github 12 requires Node ^22.14.0 or >= 24.10.0; the
    # workflow names a major, and only 24 or later satisfies that for every patch.
    assert int(workflow["env"]["NODE_VERSION"]) >= 24, workflow["env"]["NODE_VERSION"]
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "--latest" not in text
    assert "releases/latest" not in text


def _promote_steps() -> tuple[dict, dict, dict]:
    steps = _workflow("docker-publish.yml")["jobs"]["build-and-push"]["steps"]
    names = [step.get("name") for step in steps]
    decide = names.index("Decide whether this run takes latest")
    promote = names.index("Promote scanned digest to release tags")
    assert decide == promote - 1, "decided right before the promotion, after build and scan"
    return _step(steps, "Docker metadata"), steps[decide], steps[promote]


def test_latest_image_tag_is_decided_right_before_the_promotion() -> None:
    """No `latest` reaches the image except through the decision step.

    docker/metadata-action's default ``flavor: latest=auto`` adds ``latest``
    for every ``type=semver`` tag, so the flavor is ``false``, and a
    ``type=raw,value=latest`` line would add it regardless of the flavor. The
    decision runs after the build and the scan rather than when the run starts,
    so a lower release that finishes after a higher one has been tagged does
    not take ``latest`` back.
    """
    meta, decide, promote = _promote_steps()
    assert meta["with"]["flavor"] == "latest=false"
    assert "latest" not in meta["with"]["tags"]
    assert decide["id"] == "newest"
    assert promote["env"]["LATEST"] == "${{ steps.newest.outputs.latest }}"
    assert 'if [ "$LATEST" = true ]; then' in promote["run"]
    assert 'args+=("--tag" "${IMAGE}:latest")' in promote["run"]


@needs_shell_tools
@pytest.mark.parametrize(
    ("ref", "latest"),
    [
        ("refs/tags/v3.10.0", "true"),  # the highest: 3.10 sorts above 3.9
        ("refs/tags/v3.9.0", "false"),  # a re-run, or a release finishing late
        ("refs/tags/v2.4.1", "false"),  # a release from the LTS line 2.x
        ("refs/heads/main", "true"),  # a manual run on main, as before
        ("refs/heads/2.x", "false"),  # a manual run on any other branch
        ("refs/heads/feature/login", "false"),
    ],
)
def test_newest_release_check(tmp_path: Path, ref: str, latest: str) -> None:
    _, decide, _ = _promote_steps()
    tags = ["v2.4.0", "v2.4.1", "v3.9.0", "v3.10.0", "v4.0.0-rc.1", "vnext"]
    refs = [{"ref": f"refs/tags/{tag}"} for tag in tags]
    _, outputs = _run_step(decide["run"], tmp_path, {"refs.json": refs}, REF=ref)
    assert outputs == {"latest": latest}
