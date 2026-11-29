# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The CI round-trip jobs exercise the same store the compose overlay ships.

``tests/integration/test_objectstore_roundtrip.py`` only proves anything about
production if the gateway it runs against is the one ``docker-compose.s3.yml``
starts: same image tag, same backend, same health path. A tag bump in one
place but not the other would leave the round-trip green against a store
nobody deploys. Both workflow copies (ci.yml on pull requests, ci-heavy.yml
weekly) are checked, and the PR job must be paths-filtered on the files that
meet the store.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
OVERLAY = REPO_ROOT / "deploy" / "compose" / "docker-compose.s3.yml"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
JOB = "objectstore-compat"


def _overlay_service() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["services"]["objectstore"]


def _job(workflow: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert JOB in data["jobs"], f"{workflow} lost its {JOB} job"
    return data["jobs"][JOB]


def _start_step(job: dict) -> str:
    steps = [s for s in job["steps"] if s.get("name") == "Start Versity S3 Gateway"]
    assert len(steps) == 1, "expected exactly one gateway start step"
    return steps[0]["run"]


def _docker_run_env(run: str) -> dict[str, str]:
    return dict(re.findall(r"-e ([A-Z_]+)=(\S+)", run))


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_starts_the_image_the_overlay_ships(workflow: str) -> None:
    service = _overlay_service()
    run = _start_step(_job(workflow))
    image = service["image"]
    assert re.search(r"versity/versitygw:v\d", image), image
    assert image in run, f"{workflow} starts a different image than the overlay ({image})"


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_gateway_settings_match_the_overlay(workflow: str) -> None:
    env = _overlay_service()["environment"]
    ci_env = _docker_run_env(_start_step(_job(workflow)))
    for key in ("VGW_PORT", "VGW_HEALTH", "VGW_BACKEND", "VGW_BACKEND_ARGS", "VGW_IAM_DIR"):
        assert ci_env.get(key) == str(env[key]), f"{workflow}: {key} differs from the overlay"
    # The overlay's healthcheck and the CI readiness poll hit the same path.
    health = env["VGW_HEALTH"]
    assert health in " ".join(_overlay_service()["healthcheck"]["test"])
    assert f'"$endpoint{health}"' in _start_step(_job(workflow))


def test_the_gateways_user_store_is_a_volume_of_its_own() -> None:
    """The gateway exits when its user store's directory is missing, and the
    store holds only accounts the API makes again at every start (zot's), so
    it is a named volume beside the data, which the backup leaves out."""
    service = _overlay_service()
    iam_dir = service["environment"]["VGW_IAM_DIR"]
    assert not iam_dir.startswith("/data"), iam_dir
    assert f"objectstore-iam:{iam_dir}" in service["volumes"]
    overlay = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))
    assert "objectstore-iam" in overlay["volumes"]


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_round_trip_step_fails_on_skips(workflow: str) -> None:
    """The module skips itself without an endpoint; CI must not let that pass."""
    steps = [s for s in _job(workflow)["steps"] if s.get("name") == "Round-trip tests"]
    assert len(steps) == 1
    run = steps[0]["run"]
    assert "tests/integration" in run
    assert "skipped" in run and "exit 1" in run, f"{workflow}: no skip guard"
    assert "passed" in run, f"{workflow}: does not assert that tests ran"
    # The endpoint is exported by the start step (ephemeral port), never
    # hard-coded on the test step; the step refuses to run without it.
    assert "HEGEMONY_TEST_S3_ENDPOINT" not in steps[0]["env"]
    assert 'test -n "${HEGEMONY_TEST_S3_ENDPOINT:-}"' in run


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_gateway_container_is_per_run_and_cleaned_up(workflow: str) -> None:
    """Self-hosted runners share a Docker daemon: no fixed name, no fixed port, no leftovers.

    A run that reused the name ``objectstore`` failed with "container name
    already in use" the moment a previous job's gateway was still around.
    """
    job = _job(workflow)
    start = _start_step(job)
    assert 'name="objectstore-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in start
    assert "-p 127.0.0.1::9000" in start, f"{workflow}: host port must be ephemeral"
    assert "-p 127.0.0.1:9000:9000" not in start
    assert 'echo "OBJECTSTORE_CONTAINER=$name" >> "$GITHUB_ENV"' in start
    assert 'echo "HEGEMONY_TEST_S3_ENDPOINT=$endpoint" >> "$GITHUB_ENV"' in start

    cleanup = [
        s for s in job["steps"] if s.get("name") == "Remove the gateway container and its data"
    ]
    assert len(cleanup) == 1, f"{workflow}: no cleanup step"
    assert cleanup[0]["if"] == "always()"
    assert 'docker rm -f "$OBJECTSTORE_CONTAINER"' in cleanup[0]["run"]
    assert cleanup[0] is job["steps"][-1], f"{workflow}: cleanup must be the last step"
    for step in job["steps"]:
        run = step.get("run", "")
        assert "docker logs objectstore" not in run and "docker exec objectstore" not in run


def test_pr_job_is_paths_filtered_on_the_files_that_meet_the_store() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    job = ci["jobs"][JOB]
    assert "changes" in job["needs"]
    assert "needs.changes.outputs.objectstore == 'true'" in job["if"]
    assert "!cancelled()" in job["if"], "must survive the skipped `changes` job on push"

    changes = ci["jobs"]["changes"]
    assert "objectstore" in changes["outputs"]
    filters = yaml.safe_load(changes["steps"][1]["with"]["filters"])
    paths = filters["objectstore"]
    for required in (
        "apps/api/services/s3_client.py",
        "apps/api/services/storage/**",
        "apps/api/routers/repositories.py",
        # zot's own account on the gateway (TestZotsOwnKey).
        "extensions/registry/src/hegemony_registry/services/zot_s3_key.py",
        "tests/integration/**",
        "deploy/compose/docker-compose.s3.yml",
    ):
        assert required in paths, f"objectstore filter is missing {required}"


def test_pr_job_runs_the_same_command_as_the_weekly_job() -> None:
    """The two copies drift independently; keep their start and test steps identical."""
    pr = {s["name"]: s for s in _job("ci.yml")["steps"] if "name" in s}
    weekly = {s["name"]: s for s in _job("ci-heavy.yml")["steps"] if "name" in s}
    for name in ("Start Versity S3 Gateway", "Round-trip tests"):
        assert pr[name]["run"] == weekly[name]["run"], f"{name!r} differs between workflows"
        assert pr[name].get("env") == weekly[name].get("env"), f"{name!r} env differs"
