# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The object store backup script runs compose on the stack the operator runs.

``scripts/objectstore-backup.sh`` stops api, worker and scheduler and brings
them back with ``up -d`` (``start_writers``, and the end of a restore), and
compose recreates them from the files it is handed. The script used to hand it
a list of its own, the base file plus s3 and the sandbox, which left out every
other overlay the stack was started with: the writers could come back without
openbao-internal's wiring. (Until the dev base file's bare ``openbao`` entry
moved to docker-compose.openbao-internal-dev.yml, that list did not even render
in dev.)

It now runs every compose command through ``dc.sh``. These tests run a whole
backup and a restore of that backup against a stub ``docker`` on PATH, in the
style of the ``dc.sh`` tests in ``test_dind_overlay.py``, and hold every
compose call to the flags ``dc.sh`` itself produces for the same environment:
the same ``-f`` files in the same order, the same env file, from the same
directory. The compose Taskfile's ``objectstore`` task is held to handing the
script the stack its other tasks run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
COMPOSE_TASKFILE = COMPOSE_DIR / "Taskfile.yml"
DC_SH = COMPOSE_DIR / "dc.sh"
BACKUP_SCRIPT = REPO_ROOT / "scripts" / "objectstore-backup.sh"

# Records every call, then answers the few whose output the script reads. The
# object store only exists when the s3 overlay is among the files, as in the
# real config, so a stack without it can be told apart.
_STUB = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
record = {"argv": args, "cwd": os.getcwd()}
if args[:1] == ["compose"] and "pg_restore" in args[-1]:
    record["stdin"] = sys.stdin.read()
with open(os.environ["DOCKER_STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(record) + "\n")

VALUE_FLAGS = {"-f", "--file", "--env-file", "-p", "--project-name", "--profile"}


def compose(argv):
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in VALUE_FLAGS else 1
    files = [Path(argv[j + 1]).name for j in range(i - 1) if argv[j] in ("-f", "--file")]
    sub = argv[i:]
    if sub[:1] == ["config"]:
        services = {}
        if "docker-compose.s3.yml" in files:
            mount = {"type": "bind", "source": os.environ["DOCKER_STUB_DATA_DIR"], "target": "/data"}
            services["objectstore"] = {"volumes": [mount]}
        print(json.dumps({"name": "stub", "services": services}))
    elif sub[:1] == ["ps"]:
        print("api\nworker\nscheduler")
    elif sub[:2] == ["up", "--help"]:
        print("      --wait-timeout int   Maximum duration to wait for the project")
    elif sub[:1] == ["exec"] and "pg_dump" in sub[-1]:
        print("stub dump")


def run(argv):
    if argv[-1:] == ["--version"]:
        print("tar (GNU tar) 1.35")
        return
    # The archiving run writes its tarball into the bind-mounted work directory.
    if "/work/objectstore-data.tar.gz" in argv:
        work = next(argv[j + 1] for j in range(len(argv) - 1)
                    if argv[j] == "-v" and argv[j + 1].endswith(":/work"))
        Path(work[: -len(":/work")], "objectstore-data.tar.gz").write_bytes(b"")


if args[:1] == ["compose"]:
    compose(args[1:])
elif args[:1] == ["run"]:
    run(args[1:])
"""


def _compose_files(argv: list[str]) -> list[str]:
    """The basenames of every ``-f``/``--file`` file in a compose argv, in order."""
    return [Path(argv[i + 1]).name for i, arg in enumerate(argv[:-1]) if arg in ("-f", "--file")]


# A Python that actions/setup-python installs finds libpython through the
# LD_LIBRARY_PATH it sets; a runner without a system copy of the library
# cannot start the test interpreter in an environment that drops it.
_LIBRARY_PATH = {name: os.environ[name] for name in ("LD_LIBRARY_PATH",) if name in os.environ}


def _stub_env(tmp_path: Path, **env: str) -> dict[str, str]:
    """A PATH whose ``docker`` is the stub, plus the files the stub reads and writes."""
    stub_dir = tmp_path / "bin"
    if not stub_dir.exists():
        stub_dir.mkdir()
        (stub_dir / "docker_stub.py").write_text(_STUB, encoding="utf-8")
        docker = stub_dir / "docker"
        docker.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{stub_dir / "docker_stub.py"}" "$@"\n',
            encoding="utf-8",
        )
        docker.chmod(0o755)
        (tmp_path / "objectstore-data").mkdir()
    # The script runs python3 itself; the test interpreter's directory has one.
    path = os.pathsep.join([str(stub_dir), str(Path(sys.executable).parent), "/usr/bin", "/bin"])
    return {
        "PATH": path,
        **_LIBRARY_PATH,
        "DOCKER_STUB_LOG": str(tmp_path / "docker-calls.jsonl"),
        "DOCKER_STUB_DATA_DIR": str(tmp_path / "objectstore-data"),
        **env,
    }


def _calls(tmp_path: Path) -> list[dict[str, Any]]:
    """Every compose call the stub has seen since the last one, and clear the log."""
    log = tmp_path / "docker-calls.jsonl"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    log.unlink()
    return [call for call in calls if call["argv"][:1] == ["compose"]]


def _dc_sh_prefix(tmp_path: Path, **env: str) -> list[str]:
    """What dc.sh hands compose ahead of the subcommand, for this environment."""
    result = subprocess.run(
        ["bash", str(DC_SH), "config"],
        cwd=COMPOSE_DIR,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=_stub_env(tmp_path, **env),
    )
    assert result.returncode == 0, result.stderr
    [call] = _calls(tmp_path)
    assert call["argv"][-1] == "config", call
    return call["argv"][:-1]


def _run_script(
    tmp_path: Path, **env: str
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """Run the backup script from the repository root against the stub."""
    result = subprocess.run(
        ["bash", str(BACKUP_SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=_stub_env(tmp_path, BACKUP_DIR=str(tmp_path / "backups"), **env),
    )
    return result, _calls(tmp_path)


def _subcommands(calls: list[dict[str, Any]], prefix: list[str]) -> list[list[str]]:
    """Each call's argv after dc.sh's flags, once every call is shown to carry them."""
    for call in calls:
        head = call["argv"][: len(prefix)]
        rest = call["argv"][len(prefix) :]
        assert _compose_files(head) == _compose_files(prefix), call
        assert head == prefix, call
        # Nothing after dc.sh's flags is another global flag of the script's own.
        assert rest and not rest[0].startswith("-"), call
        # dc.sh names its files relative to the directory it runs in.
        assert call["cwd"] == str(COMPOSE_DIR), call
    return [call["argv"][len(prefix) :] for call in calls]


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"ENV": "dev"}, id="dev-default"),
        pytest.param({"ENV": "prod"}, id="prod-default"),
        pytest.param(
            {
                "ENV": "prod",
                "SERVICES": "auth,s3",
                "BUILD": "local",
                "EXTRA_FILES": "-f ./docker-compose.otel.yml",
            },
            id="explicit-services-build-extra-files",
        ),
    ],
)
def test_backup_and_restore_run_compose_with_dc_sh_files(
    tmp_path: Path, env: dict[str, str]
) -> None:
    """Every compose call of a backup and a restore carries exactly dc.sh's flags.

    Those include the `up -d` that brings api, worker and scheduler back, which
    is where a different file list recreates them with another configuration.
    """
    prefix = _dc_sh_prefix(tmp_path, **env)
    files = _compose_files(prefix)
    if "SERVICES" not in env:
        # The overlays the script's own list used to leave out.
        assert {"docker-compose.auth.yml", "docker-compose.otel.yml"} <= set(files), files

    backup, calls = _run_script(tmp_path, ACTION="backup", **env)
    assert backup.returncode == 0, backup.stderr
    subcommands = _subcommands(calls, prefix)
    assert ["up", "-d", "postgres-app", "objectstore"] in subcommands
    assert ["stop", "scheduler", "worker", "api"] in subcommands
    # start_writers, resuming the writers the backup stopped.
    assert subcommands[-1] == ["up", "-d", "api", "worker", "scheduler"], subcommands

    restore, calls = _run_script(tmp_path, ACTION="restore", CONFIRM="restore", **env)
    assert restore.returncode == 0, restore.stderr
    subcommands = _subcommands(calls, prefix)
    assert ["stop", "scheduler", "worker", "api", "objectstore"] in subcommands
    assert ["run", "--rm", "migrate"] in subcommands
    assert ["up", "-d", "objectstore", "api", "worker", "scheduler"] in subcommands
    # The dump went out through the wrapper's stdout into the bundle, and comes
    # back in through its stdin.
    restores = [call for call in calls if "pg_restore" in call["argv"][-1]]
    assert [call["stdin"] for call in restores] == ["stub dump\n"]


def test_backup_and_restore_refuse_a_stack_without_the_s3_overlay(tmp_path: Path) -> None:
    """`SERVICES=core` runs no bundled store, so there is nothing to back up or restore.

    The script used to add the s3 overlay whatever the stack ran, so a restore
    created and started a store the stack does not use. It now reads the
    stack's own config, and refuses on that first call, before stopping anything.
    """
    # A bundle to restore, taken from the default stack.
    backup, _ = _run_script(tmp_path, ENV="prod", ACTION="backup")
    assert backup.returncode == 0, backup.stderr
    prefix = _dc_sh_prefix(tmp_path, ENV="prod", SERVICES="core")

    for action in ("backup", "restore"):
        result, calls = _run_script(
            tmp_path, ENV="prod", SERVICES="core", ACTION=action, CONFIRM="restore"
        )

        assert result.returncode == 1, action
        assert "SERVICES=core does not include s3" in result.stderr, action
        assert _subcommands(calls, prefix) == [["config", "--format", "json"]], action


def test_compose_objectstore_task_hands_the_script_the_stack() -> None:
    """The task passes the SERVICES the other tasks run, and dc.sh's BUILD and EXTRA_FILES.

    The script reads them from its environment, and `task compose:objectstore
    SERVICES=...` sets a task variable, which reaches no command's environment
    unless the task passes it on: the script would silently run dc.sh's
    defaults instead of the stack it was given.
    """
    tasks = yaml.safe_load(COMPOSE_TASKFILE.read_text(encoding="utf-8"))["tasks"]
    variables = tasks["objectstore"]["vars"]

    # One resolution, so an unset SERVICES means this Taskfile's default for
    # ENV here too. It reads ENV, which therefore has to be defined first.
    assert variables["SERVICES"] == tasks["_compose"]["vars"]["SERVICES"]
    assert list(variables).index("ENV") < list(variables).index("SERVICES")

    command = "\n".join(tasks["objectstore"]["cmds"])
    assert "scripts/objectstore-backup.sh" in command
    for name in ("SERVICES", "BUILD", "EXTRA_FILES"):
        assert f'{name}="{{{{.{name}}}}}"' in command, name


def test_ci_runs_these_tests_when_only_a_script_changes() -> None:
    """A pull request that touches only the backup script still runs this module.

    tests/ runs in CI only when the ``python`` paths-filter fires, and these
    tests are what holds the script to dc.sh and the sandbox, as the scan in
    test_dind_overlay.py holds every other script under scripts/ and deploy/.
    Without the globs, a change that gave the script a list of its own again,
    or dropped the sandbox, would pass its pull request and fail only after
    the merge.
    """
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    changes = ci["jobs"]["changes"]
    detect = next(step for step in changes["steps"] if step.get("id") == "filter")
    filters = yaml.safe_load(detect["with"]["filters"])

    assert "scripts/**/*.sh" in filters["python"]
    assert "deploy/**/*.sh" in filters["python"]
    assert "needs.changes.outputs.python == 'true'" in ci["jobs"]["lint-and-test"]["if"]
