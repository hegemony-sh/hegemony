# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Temporal schema job, its guard, and the stepped upgrade stay in step.

Temporal supports upgrading its server one minor release at a time. The
compose files run ``temporalio/server`` behind a ``temporal-schema`` one-shot
that refuses databases more than one minor release behind, and
``deploy/compose/temporal/upgrade.sh`` steps such databases through the releases
in between, using the services in ``docker-compose.temporal-upgrade.yml``.

Those pieces name the same releases in four places. A server bump that misses
one of them either skips a release or refuses a database it should take, and
neither shows until an operator upgrades. These tests hold them together, and
run the script's release choice against a stand-in for Compose.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
SCRIPT = COMPOSE_DIR / "temporal" / "upgrade.sh"
STEP_FILE = COMPOSE_DIR / "docker-compose.temporal-upgrade.yml"
BASE_FILES = ("docker-compose.dev.yml", "docker-compose.prod.yml")


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]


def _script_array(name: str) -> list[str]:
    match = re.search(rf"^{name}=\((.*?)\)$", SCRIPT.read_text(encoding="utf-8"), re.M)
    assert match, f"{SCRIPT.name} defines no {name} array"
    return [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', match.group(1))]


def _env(service: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service.get("environment", []))


def _tag(image: str) -> str:
    return image.split("@", 1)[0].rsplit(":", 1)[1]


def _minor(version: str) -> tuple[int, int]:
    major, minor = version.split(".")[:2]
    return int(major), int(minor)


# --- the compose files ----------------------------------------------------------


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_server_waits_for_the_schema_job(compose_file: str) -> None:
    temporal = _services(COMPOSE_DIR / compose_file)["temporal"]
    assert temporal["depends_on"]["temporal-schema"] == {
        "condition": "service_completed_successfully"
    }


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_admin_tools_match_the_server(compose_file: str) -> None:
    """The schema a release needs ships in that release's admin-tools."""
    services = _services(COMPOSE_DIR / compose_file)
    server = services["temporal"]["image"]
    assert server.startswith("temporalio/server:")
    for job in ("temporal-schema", "temporal-namespace"):
        image = services[job]["image"]
        assert image.startswith("temporalio/admin-tools:")
        assert _tag(image) == _tag(server), f"{compose_file}: {job} runs {image}, server {server}"


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_everything_waiting_on_temporal_starts_the_namespace_job(compose_file: str) -> None:
    """Temporal is healthy only once the namespace exists, so whatever waits on
    that health must pull temporal-namespace in too: a targeted ``up -d api``
    on a fresh database would otherwise wait forever."""
    for name, service in _services(COMPOSE_DIR / compose_file).items():
        depends = service.get("depends_on") or {}
        if not isinstance(depends, dict):  # the short list form has no conditions
            continue
        if depends.get("temporal", {}).get("condition") == "service_healthy":
            assert depends.get("temporal-namespace") == {
                "condition": "service_completed_successfully"
            }, f"{compose_file}: {name}"


def test_upgrade_task_addresses_the_same_project() -> None:
    """``PROJECT_NAME=x`` must reach the step, or it probes another stack."""
    tasks = yaml.safe_load((COMPOSE_DIR / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"]
    task = tasks["_temporal_upgrade"]
    assert "PROJECT_NAME" in task["vars"]["PROJECT_NAME_FLAG"]["sh"]
    assert "{{.PROJECT_NAME_FLAG}}" in task["cmds"][0]


def test_upgrade_task_declares_the_stack_network() -> None:
    """The dind overlay declares the default network's subnets. Without it the
    step's project would not match the network the running stack created."""
    tasks = yaml.safe_load((COMPOSE_DIR / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"]
    assert "-f {{.COMPOSE_DIR}}/docker-compose.dind.yml" in tasks["_temporal_upgrade"]["cmds"][0]


def test_no_compose_file_runs_auto_setup() -> None:
    for path in sorted(COMPOSE_DIR.glob("docker-compose.*.yml")):
        for name, service in _services(path).items():
            assert "auto-setup" not in str(service.get("image", "")), f"{path.name}: {name}"


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_guard_accepts_exactly_the_previous_minor_release(compose_file: str) -> None:
    """The guard's floor is the schema the last stepped release leaves."""
    services = _services(COMPOSE_DIR / compose_file)
    env = _env(services["temporal-schema"])
    history = _script_array("LEAVES")[-1].split()[0]
    assert env["TEMPORAL_SCHEMA_MIN_HISTORY"] == history
    server = _minor(_tag(services["temporal"]["image"]))
    assert _minor(_script_array("STEPS")[-1]) == (server[0], server[1] - 1)


# --- the stepped upgrade ---------------------------------------------------------


def test_steps_are_consecutive_minor_releases() -> None:
    steps = [_minor(s) for s in _script_array("STEPS")]
    assert steps == [(1, minor) for minor in range(steps[0][1], steps[0][1] + len(steps))]
    assert len(_script_array("LEAVES")) == len(steps)


def test_every_step_has_a_pinned_schema_job_and_server() -> None:
    services = _services(STEP_FILE)
    expected = set()
    for step in _script_array("STEPS"):
        name = f"temporal-upgrade-{step.replace('.', '-')}"
        schema, server = services[f"{name}-schema"], services[f"{name}-server"]
        expected |= {f"{name}-schema", f"{name}-server"}
        assert schema["image"].startswith(f"temporalio/admin-tools:{step}")
        assert server["image"].startswith(f"temporalio/server:{step}.")
        for service in (schema, server):
            assert "@sha256:" in service["image"], f"{name}: pin the tested image by digest"
    assert set(services) == expected


def test_steps_stay_out_of_a_normal_up() -> None:
    for name, service in _services(STEP_FILE).items():
        assert service["profiles"] == ["temporal-upgrade"], name
        assert service["restart"] == "no", name


# --- the script's choice of releases ---------------------------------------------

STUB = """#!/usr/bin/env bash
echo "$*" >>"${CALLS}"
# FAIL names a call that exits 1: "<subcommand> <service>", e.g. "up temporal-upgrade-1-27-server".
if [ -n "${FAIL:-}" ] && [[ " $* " == *" ${FAIL%% *} "*" ${FAIL#* } "* ]]; then
  exit 1
fi
case " $* " in
*" run "*"temporal-schema"*) echo "temporal-schema: history=${HISTORY} visibility=${VISIBILITY}" ;;
esac
"""


def _run(
    tmp_path: Path, history: str, visibility: str, *options: str, fail: str = ""
) -> tuple[int, str, list]:
    stub = tmp_path / "compose"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = dict(os.environ, CALLS=str(calls), HISTORY=history, VISIBILITY=visibility, FAIL=fail)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--settle", "0", *options, str(stub)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    lines = calls.read_text(encoding="utf-8").splitlines()
    started = []
    for line in lines:
        match = re.search(r"temporal-upgrade-(\d+-\d+)-server", line)
        if match and " up " in f" {line} ":
            started.append(match.group(1).replace("-", "."))
    return result.returncode, result.stdout + result.stderr, [started, lines]


@pytest.mark.parametrize(
    ("history", "visibility", "first"),
    [
        ("1.12", "1.6", "1.25"),  # temporalio/auto-setup:1.24
        ("1.14", "1.6", "1.25"),  # 1.25 left them: run it again
        ("1.14", "1.7", "1.26"),
        ("1.15", "1.9", "1.26"),  # 1.27's schema step stopped partway
        ("1.18", "1.13", "1.30"),
    ],
)
def test_steps_from_the_release_that_left_the_databases(
    tmp_path: Path, history: str, visibility: str, first: str
) -> None:
    code, output, (started, lines) = _run(tmp_path, history, visibility)
    assert code == 0, output
    steps = _script_array("STEPS")
    assert started == steps[steps.index(first) :]
    # The server goes before any step touches the databases.
    stop = next(
        i for i, line in enumerate(lines) if line.endswith("stop temporal-namespace temporal")
    )
    assert all(
        i > stop
        for i, line in enumerate(lines)
        if "temporal-upgrade-" in line.split(" --profile temporal-upgrade ")[-1]
        and " rm -s -f " not in line
    )


@pytest.mark.parametrize(
    ("history", "visibility"),
    [
        ("none", "none"),
        ("1.19", "1.14"),
        ("1.10", "none"),  # a first run stopped while updating history
        ("1.19", "1.3"),  # ... or visibility
    ],
)
def test_nothing_to_step_through_leaves_the_server_alone(
    tmp_path: Path, history: str, visibility: str
) -> None:
    code, output, (started, lines) = _run(tmp_path, history, visibility)
    assert code == 0, output
    assert started == []
    assert not any(" stop " in f" {line} " for line in lines)
    assert "nothing to step through" in output


def test_from_resumes_at_the_named_release(tmp_path: Path) -> None:
    code, output, (started, _) = _run(tmp_path, "1.19", "1.14", "--from", "1.30")
    assert code == 0, output
    assert started == ["1.30", "1.31"]


@pytest.mark.parametrize(
    "fail",
    [
        "run temporal-upgrade-1-27-schema",
        "up temporal-upgrade-1-27-server",  # its schema job succeeded first
    ],
)
def test_a_failed_step_stops_there_and_says_how_to_resume(tmp_path: Path, fail: str) -> None:
    code, output, (started, lines) = _run(tmp_path, "1.12", "1.6", fail=fail)
    assert code != 0
    # Nothing of a later release after the stack's server stopped (the
    # up-front cleanup names every step server).
    stop = next(
        i for i, line in enumerate(lines) if line.endswith("stop temporal-namespace temporal")
    )
    assert not any("temporal-upgrade-1-28" in line for line in lines[stop:]), lines
    assert "--from 1.27" in output
    assert started == (["1.25", "1.26", "1.27"] if fail.startswith("up ") else ["1.25", "1.26"])
    # The failed release's server runs detached; it is shown, then removed.
    assert lines[-2].endswith(" logs --tail 50 temporal-upgrade-1-27-server"), lines
    assert lines[-1].endswith(" rm -s -f temporal-upgrade-1-27-server"), lines


def test_leftover_step_servers_are_removed_first(tmp_path: Path) -> None:
    """A run killed outright leaves its server; the next run removes it, even
    when there is nothing left to step through."""
    code, output, (_, lines) = _run(tmp_path, "1.19", "1.14")
    assert code == 0, output
    servers = [f"temporal-upgrade-{s.replace('.', '-')}-server" for s in _script_array("STEPS")]
    assert any(line.endswith(" rm -s -f " + " ".join(servers)) for line in lines), lines


def test_from_refuses_a_release_it_does_not_step(tmp_path: Path) -> None:
    code, output, (started, _) = _run(tmp_path, "1.12", "1.6", "--from", "1.24")
    assert code != 0
    assert started == []
    assert "--from must be one of" in output


# --- the schema job's guard ------------------------------------------------------

SQL_TOOL = """#!/bin/sh
# Stand-in temporal-sql-tool: --db <name> <command> ...; versions from the env.
db="$2"
cmd="$3"
echo "$db $cmd" >>"$CALLS"
case "$db" in
temporal) version="$HISTORY" ;;
*) version="$VISIBILITY" ;;
esac
if [ "$cmd" = setup-schema ] && [ "$version" != none ]; then
  echo "Current database schema version $version is greater than initial schema version 0.0"
fi
"""


def _guard(tmp_path: Path, compose_file: str, history: str, visibility: str) -> tuple[int, str]:
    service = _services(COMPOSE_DIR / compose_file)["temporal-schema"]
    script = service["command"][0].replace("$$", "$")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    tool = bin_dir / "temporal-sql-tool"
    tool.write_text(SQL_TOOL, encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CALLS=str(calls),
        HISTORY=history,
        VISIBILITY=visibility,
        **_env(service),
    )
    result = subprocess.run(
        ["/bin/sh", "-euc", script], capture_output=True, text=True, env=env, check=False
    )
    updated = [
        line for line in calls.read_text(encoding="utf-8").splitlines() if "update-schema" in line
    ]
    return result.returncode, result.stdout + result.stderr + "\n".join(updated)


@pytest.mark.parametrize("compose_file", BASE_FILES)
@pytest.mark.parametrize(
    ("history", "visibility"),
    [
        ("none", "none"),  # a fresh volume
        ("1.19", "1.14"),  # the previous minor release
        ("1.10", "none"),  # a first run stopped while updating history
        ("1.19", "1.3"),  # ... or visibility
    ],
)
def test_guard_lets_a_first_run_finish(
    tmp_path: Path, compose_file: str, history: str, visibility: str
) -> None:
    code, output = _guard(tmp_path, compose_file, history, visibility)
    assert code == 0, output
    assert "temporal update-schema" in output
    assert "temporal_visibility update-schema" in output


@pytest.mark.parametrize("compose_file", BASE_FILES)
@pytest.mark.parametrize(
    ("history", "visibility"), [("1.12", "1.6"), ("1.18", "1.13")]
)  # temporalio/auto-setup:1.24, and 1.30
def test_guard_refuses_an_older_release(
    tmp_path: Path, compose_file: str, history: str, visibility: str
) -> None:
    code, output = _guard(tmp_path, compose_file, history, visibility)
    assert code == 1, output
    assert "temporal:upgrade" in output
    assert "update-schema" not in output
