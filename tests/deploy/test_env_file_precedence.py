# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A setting the env file holds comes from the env file, not the shell.

Compose fills ``${VAR}`` in the compose files from the calling shell first and
from ``--env-file`` only after it. The Python services load the same file
through ``env_file:``, which the shell does not reach, so a ``POSTGRES_PASSWORD``
exported in an operator's shell or a CI job gave postgres-app one password and
the API another. Both launchers therefore run compose through
deploy/compose/with-env-file.sh, which removes from compose's environment every
variable the env file sets.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
HELPER = COMPOSE_DIR / "with-env-file.sh"

# Every form compose's env-file reader takes as a setting, and the lines it does not.
# A quoted value can run over several lines, and compose reads a line inside it
# as part of the value however much it looks like a setting.
_ENV_FILE = """\
# COMMENTED=file
SET_IN_FILE=file
export EXPORTED_IN_FILE=file
YAML_STYLE: file
  INDENTED=file
SPACED = file
BARE
SINGLE_QUOTED='first line
INSIDE_SINGLE: part of the value
last line'
DOUBLE_QUOTED="an \\" escaped quote
INSIDE_DOUBLE=part of the value
last line"
CLOSED_ON_ITS_LINE="c:\\\\"
AFTER_QUOTED=file
"""
_REMOVED = {
    "SET_IN_FILE",
    "EXPORTED_IN_FILE",
    "YAML_STYLE",
    "INDENTED",
    "SPACED",
    "SINGLE_QUOTED",
    "DOUBLE_QUOTED",
    "CLOSED_ON_ITS_LINE",
    "AFTER_QUOTED",
}
_KEPT = {"COMMENTED", "BARE", "ONLY_IN_SHELL", "INSIDE_SINGLE", "INSIDE_DOUBLE"}

# A stub `docker` that reports the variable the launchers must not pass on, then its argv.
_STUB = '#!/bin/sh\nprintf "POSTGRES_PASSWORD=%s\\n" "${POSTGRES_PASSWORD-<unset>}"\nprintf "%s\\n" "$@"\n'


def _base_env(**extra: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/"),
        **extra,
    }


def _stub_docker(tmp_path: Path) -> Path:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "docker"
    stub.write_text(_STUB, encoding="utf-8")
    stub.chmod(0o755)
    return stub_dir


def _environment_after(env_file: Path) -> dict[str, str]:
    shell = dict.fromkeys(_REMOVED | _KEPT, "shell")
    result = subprocess.run(
        ["bash", str(HELPER), str(env_file), "env"],
        capture_output=True,
        text=True,
        check=False,
        env=_base_env(**shell),
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def test_the_helper_removes_each_variable_the_env_file_sets(tmp_path: Path) -> None:
    """Assignments in every form go; comments, bare names and other variables stay."""
    env_file = tmp_path / ".env.prod"
    env_file.write_text(_ENV_FILE, encoding="utf-8")

    environment = _environment_after(env_file)

    assert not _REMOVED & environment.keys()
    assert {name: environment.get(name) for name in _KEPT} == dict.fromkeys(_KEPT, "shell")


def test_a_byte_order_mark_does_not_hide_the_first_setting(tmp_path: Path) -> None:
    """Compose skips a UTF-8 byte-order mark before the first line, so the helper does too."""
    env_file = tmp_path / ".env.prod"
    env_file.write_bytes(b"\xef\xbb\xbfSET_IN_FILE=file\n")

    environment = _environment_after(env_file)

    assert "SET_IN_FILE" not in environment
    assert environment["ONLY_IN_SHELL"] == "shell"


def test_a_missing_env_file_removes_nothing(tmp_path: Path) -> None:
    """Compose reports a missing env file; the helper does not decide for it."""
    environment = _environment_after(tmp_path / "absent")

    assert {name: environment.get(name) for name in _REMOVED | _KEPT} == dict.fromkeys(
        _REMOVED | _KEPT, "shell"
    )


def test_compose_takes_the_env_file_value_through_the_helper(tmp_path: Path) -> None:
    """The precedence the helper exists for, with the docker CLI where it is installed."""
    docker = shutil.which("docker") or ""
    if not docker:
        pytest.skip("no docker CLI on PATH; the helper's own checks above still ran")
    environment = _base_env(FROM_FILE="shell", ONLY_IN_SHELL="shell")
    if "DOCKER_CONFIG" in os.environ:
        environment["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
    probe = subprocess.run(
        [docker, "compose", "version"], capture_output=True, text=True, check=False, env=environment
    )
    if probe.returncode != 0:
        pytest.skip(f"docker compose is not available: {(probe.stderr or probe.stdout).strip()}")
    compose_file = tmp_path / "compose.yml"
    compose_file.write_text(
        "services:\n"
        "  probe:\n"
        "    image: busybox\n"
        "    environment:\n"
        "      FROM_FILE: ${FROM_FILE}\n"
        "      ONLY_IN_SHELL: ${ONLY_IN_SHELL}\n",
        encoding="utf-8",
    )
    env_file = tmp_path / "settings.env"
    env_file.write_text("FROM_FILE=file\n", encoding="utf-8")
    compose = [docker, "compose", "-f", str(compose_file), "--env-file", str(env_file)]
    config = ["config", "--format", "json"]

    def render(argv: list[str]) -> dict[str, str]:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, env=environment)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["services"]["probe"]["environment"]

    # Without the helper the shell wins, which is the rule the launchers work around.
    assert render([*compose, *config])["FROM_FILE"] == "shell"
    assert render(["bash", str(HELPER), str(env_file), *compose, *config]) == {
        "FROM_FILE": "file",
        "ONLY_IN_SHELL": "shell",
    }


def test_dc_sh_runs_compose_through_the_helper(tmp_path: Path) -> None:
    """dc.sh passes compose its env file and no shell value the file overrides.

    It reads ``./.env.<ENV>`` from the directory it runs in, so it runs from a
    temporary copy of itself and the helper rather than writing an env file
    into the checkout.
    """
    for script in ("dc.sh", HELPER.name):
        shutil.copy(COMPOSE_DIR / script, tmp_path / script)
    (tmp_path / ".env.prod").write_text("POSTGRES_PASSWORD=file\n", encoding="utf-8")
    stub_dir = _stub_docker(tmp_path)

    result = subprocess.run(
        ["bash", "./dc.sh", "config"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin",
            "ENV": "prod",
            "SERVICES": "core",
            "POSTGRES_PASSWORD": "shell",
        },
    )

    assert result.returncode == 0, result.stderr
    reported, *argv = result.stdout.splitlines()
    assert reported == "POSTGRES_PASSWORD=<unset>"
    assert argv[0] == "compose"
    assert argv[argv.index("--env-file") + 1] == "./.env.prod"


def test_the_compose_taskfile_runs_compose_through_the_helper(tmp_path: Path) -> None:
    """``_compose`` hands the helper the env file it passes compose, then compose's argv."""
    taskfile = yaml.safe_load((COMPOSE_DIR / "Taskfile.yml").read_text(encoding="utf-8"))
    [command] = taskfile["tasks"]["_compose"]["cmds"]
    env_file = tmp_path / ".env.dev"
    env_file.write_text("POSTGRES_PASSWORD=file\n", encoding="utf-8")
    filled = {
        "COMPOSE_DIR": str(COMPOSE_DIR),
        "ENV_FILE": str(env_file),
        "BASE_FILE": str(COMPOSE_DIR / "docker-compose.dev.yml"),
        "OVERLAY_FLAGS": "",
        "PROJECT_NAME_FLAG": "",
        "PROFILE_FLAGS": "",
        "LOG_DRIVER": "json-file",
        "CMD": "config",
    }
    for name, value in filled.items():
        command = command.replace("{{." + name + "}}", value)
    assert "{{" not in command, "_compose grew a template variable this test does not fill"
    stub_dir = _stub_docker(tmp_path)

    result = subprocess.run(
        ["bash", "-c", command],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin", "POSTGRES_PASSWORD": "shell"},
    )

    assert result.returncode == 0, result.stderr
    reported, *argv = result.stdout.splitlines()
    assert reported == "POSTGRES_PASSWORD=<unset>"
    assert argv[:3] == ["compose", "-f", filled["BASE_FILE"]]
    assert argv[argv.index("--env-file") + 1] == str(env_file)
