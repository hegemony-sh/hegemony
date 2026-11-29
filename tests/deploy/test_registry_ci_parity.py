# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry round-trip job exercises the registry the compose overlay ships.

``tests/integration/test_registry_roundtrip.py`` proves something about a
deployment only if the job runs the overlay's zot image with the overlay's
storage and bearer settings, against a token endpoint that runs the API's
own grant policy and signing code. A tag bump in one place but not the
other would leave the round trip green against a registry nobody deploys.
Both workflow copies are checked, and the pull-request job must be
paths-filtered on the files that meet the registry.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
OVERLAY = REPO_ROOT / "deploy" / "compose" / "docker-compose.registry.yml"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
JOB = "registry-compat"
START_STEP = "Start zot with bearer authentication"
STUB_STEP = "Start the token stub"
RESTART_STEP = "Restart zot without its local metadata"


def _overlay() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))


def _job(workflow: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    assert JOB in data["jobs"], f"{workflow} lost its {JOB} job"
    return data["jobs"][JOB]


def _step(job: dict, name: str) -> dict:
    steps = [s for s in job["steps"] if s.get("name") == name]
    assert len(steps) == 1, f"expected exactly one step named {name!r}"
    return steps[0]


def _default(reference: str) -> str:
    """``image:${VAR:-default}`` → ``image:default``."""
    return re.sub(r"\$\{[A-Z_]+:-([^}]+)\}", r"\1", reference)


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_starts_the_zot_image_the_overlay_ships(workflow: str) -> None:
    services = _overlay()["services"]
    zot = _default(services["registry"]["image"])
    assert re.search(r"ghcr\.io/project-zot/zot:v\d", zot), zot
    start = _step(_job(workflow), START_STEP)["run"]
    restart = _step(_job(workflow), RESTART_STEP)["run"]
    assert zot in start and zot in restart, f"{workflow} starts a different zot than the overlay"
    # Nothing in front of zot: the job's client talks to zot's published port.
    assert "caddy" not in start and "proxy" not in start.lower()
    assert "HEGEMONY_TEST_REGISTRY_URL=http://127.0.0.1:${zot_port}" in start


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_zot_storage_matches_the_overlay(workflow: str) -> None:
    overlay_config = _overlay()["configs"]["registry_zot_config"]["content"]
    start = _step(_job(workflow), START_STEP)["run"]
    for setting in (
        '"name": "s3"',
        '"dedupe": false',
        '"forcepathstyle": true',
        '"rootdirectory": "/zot"',
        '"compat": ["docker2s2"]',
    ):
        assert setting in overlay_config
        assert setting in start, f"{workflow}'s zot config lacks {setting}"
    # The job's zot reaches the gateway by the alias the overlay's default names.
    assert '"regionendpoint": "http://objectstore:9000"' in start
    assert "${HEGEMONY_S3_ENDPOINT_URL:-http://objectstore:9000}" in overlay_config


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_zot_stores_under_the_account_the_api_makes(workflow: str) -> None:
    """zot's own S3 key, as a deployment that sets HEGEMONY_REGISTRY_ZOT_S3_* runs it: the
    job makes the account with the API's own code, then zot stores under it."""
    overlay_config = _overlay()["configs"]["registry_zot_config"]["content"]
    assert (
        '"accesskey": "${HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID:-${HEGEMONY_S3_ACCESS_KEY_ID'
        in (overlay_config)
    )
    assert (
        '"secretkey": "${HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY:-${HEGEMONY_S3_SECRET_ACCESS_KEY'
        in overlay_config
    )
    job = _job(workflow)
    gateway = _step(job, "Start Versity S3 Gateway with the registry bucket")["run"]
    start = _step(job, START_STEP)["run"]
    assert "-e VGW_IAM_DIR=/iam" in gateway
    assert "uv run python -m tests.integration.registry_store_setup" in gateway
    key = re.search(r"HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID=(\S+)", gateway)
    secret = re.search(r"HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY=(\S+)", gateway)
    assert key and secret, "the setup step makes no account for zot"
    assert f'"accesskey": "{key.group(1)}"' in start
    assert f'"secretkey": "{secret.group(1)}"' in start
    assert '"accesskey": "objectstoreadmin"' not in start, "zot would store under the root key"


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_zot_bearer_configuration_matches_the_overlay(workflow: str) -> None:
    """Same service name and key file as the overlay; the realm is the job's stub."""
    overlay_config = _overlay()["configs"]["registry_zot_config"]["content"]
    job = _job(workflow)
    start = _step(job, START_STEP)["run"]
    for setting in ('"service": "hegemony-registry"', '"cert": "/etc/zot/token/public.pem"'):
        assert setting in overlay_config
        assert setting in start, f"{workflow}'s zot config lacks {setting}"
    assert '"realm": "http://127.0.0.1:${REGISTRY_TOKEN_PORT}/registry/token"' in start
    assert '"ui": {"enable": true}' not in start, "the overlay runs no web page either"
    # The stub writes the public key the job mounts for zot, and signs with
    # the same code the API uses.
    stub = _step(job, STUB_STEP)["run"]
    assert "python -m tests.integration.registry_token_stub" in stub
    assert 'HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH="$RUNNER_TEMP/registry-token-public.pem"' in stub
    for step in (start, _step(job, RESTART_STEP)["run"]):
        assert '-v "$RUNNER_TEMP/registry-token-public.pem:/etc/zot/token/public.pem:ro"' in step


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-heavy.yml"])
def test_ci_gateway_is_the_object_store_overlays(workflow: str) -> None:
    s3 = yaml.safe_load((REPO_ROOT / "deploy" / "compose" / "docker-compose.s3.yml").read_text())
    image = s3["services"]["objectstore"]["image"]
    start = _step(_job(workflow), "Start Versity S3 Gateway with the registry bucket")["run"]
    assert image in start, f"{workflow} starts a different gateway than the s3 overlay"


def test_pr_job_is_filtered_on_the_files_that_meet_the_registry() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    job = ci["jobs"][JOB]
    assert "needs.changes.outputs.registry == 'true'" in job["if"]
    changes = ci["jobs"]["changes"]
    assert "registry" in changes["outputs"]
    filters = yaml.safe_load(changes["steps"][1]["with"]["filters"])
    paths = filters["registry"]
    for required in (
        # The registry extension, whole: its token route, its zot client,
        # image import and export.
        "extensions/registry/**",
        "apps/worker/step_handlers/docker_config.py",
        "tests/integration/**",
        "deploy/compose/docker-compose.registry.yml",
    ):
        assert required in paths, f"registry filter is missing {required}"


def test_pr_job_runs_the_same_commands_as_the_weekly_job() -> None:
    """The two copies drift independently; keep their start and test steps identical."""
    pr = {s["name"]: s for s in _job("ci.yml")["steps"] if "name" in s}
    weekly = {s["name"]: s for s in _job("ci-heavy.yml")["steps"] if "name" in s}
    for name in (
        "Start Versity S3 Gateway with the registry bucket",
        STUB_STEP,
        START_STEP,
        "Round-trip tests",
        RESTART_STEP,
        "Round-trip tests after the restart",
    ):
        assert pr[name]["run"] == weekly[name]["run"], f"{name!r} differs between workflows"
        assert pr[name].get("env") == weekly[name].get("env"), f"{name!r} env differs"


def test_the_job_fails_when_the_tests_are_skipped() -> None:
    run = _step(_job("ci.yml"), "Round-trip tests")["run"]
    assert "skipped" in run and "exit 1" in run
