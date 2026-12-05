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
*" run "*"temporal-schema"*)
  echo "temporal-schema: history=${HISTORY} visibility=${VISIBILITY} pending=${PENDING:-none}"
  ;;
esac
"""


def _run(
    tmp_path: Path,
    history: str,
    visibility: str,
    *options: str,
    fail: str = "",
    pending: str = "none",
) -> tuple[int, str, list]:
    stub = tmp_path / "compose"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = dict(
        os.environ,
        CALLS=str(calls),
        HISTORY=history,
        VISIBILITY=visibility,
        FAIL=fail,
        PENDING=pending,
    )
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
    assert "stopped during Temporal 1.27" in output
    assert "it resumes there" in output
    assert started == (["1.25", "1.26", "1.27"] if fail.startswith("up ") else ["1.25", "1.26"])
    # The release stays recorded, so the next run and temporal-schema know.
    assert _marks(lines)[-1] == "mark 1.27", lines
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


def _marks(lines: list[str]) -> list[str]:
    """The release records, in order: "mark <release>" or "unmark"."""
    marks = []
    for line in lines:
        if "TEMPORAL_SCHEMA_MODE=mark" in line:
            marks.append("mark " + line.split("TEMPORAL_SCHEMA_PENDING=")[1].split()[0])
        elif "TEMPORAL_SCHEMA_MODE=unmark" in line:
            marks.append("unmark")
    return marks


def test_each_release_is_recorded_until_its_server_has_run(tmp_path: Path) -> None:
    code, output, (started, lines) = _run(tmp_path, "1.18", "1.13")
    assert code == 0, output
    assert started == ["1.30", "1.31"]
    assert _marks(lines) == ["mark 1.30", "mark 1.31", "unmark"]
    # Each record comes before that release's schema job, and the last one is
    # cleared only after the last server has run.

    def at(*, contains: str = "", ends: str = "") -> int:
        found = [
            i
            for i, line in enumerate(lines)
            if (contains and contains in line) or (ends and line.endswith(ends))
        ]
        assert len(found) == 1, lines
        return found[0]

    server = -1
    for release in ("1.30", "1.31"):
        step = release.replace(".", "-")
        mark = at(contains=f"TEMPORAL_SCHEMA_PENDING={release}")
        schema = at(ends=f" run --rm --no-deps -T temporal-upgrade-{step}-schema")
        assert server < mark < schema, lines
        server = at(ends=f" rm -s -f temporal-upgrade-{step}-server")
        assert schema < server, lines
    assert at(contains="TEMPORAL_SCHEMA_MODE=unmark") > server, lines


@pytest.mark.parametrize(
    ("history", "visibility", "pending", "first"),
    [
        # The 1.31 schema finished, its server did not: the schema looks done.
        ("1.19", "1.14", "1.31", "1.31"),
        ("1.16", "1.9", "1.27", "1.27"),
        # The 1.27 schema update stopped part way: the databases hold 1.26.
        ("1.15", "1.8", "1.27", "1.27"),
        # Databases older than the record (replaced since): where they point.
        ("1.12", "1.6", "1.31", "1.25"),
        # Older than the first release too: 1.25 is not skipped.
        ("1.12", "1.6", "1.26", "1.25"),
        # Exactly at 1.25's schema with 1.26 recorded: a restore of a backup
        # taken before 1.25's server ran looks the same, so 1.25 runs again.
        ("1.14", "1.6", "1.26", "1.25"),
    ],
)
def test_a_recorded_release_is_resumed(
    tmp_path: Path, history: str, visibility: str, pending: str, first: str
) -> None:
    code, output, (started, lines) = _run(tmp_path, history, visibility, pending=pending)
    assert code == 0, output
    steps = _script_array("STEPS")
    assert started == steps[steps.index(first) :]
    assert _marks(lines)[-1] == "unmark"


def test_a_record_over_new_databases_is_cleared(tmp_path: Path) -> None:
    code, output, (started, lines) = _run(tmp_path, "none", "none", pending="1.27")
    assert code == 0, output
    assert started == []
    assert _marks(lines) == ["unmark"]
    assert not any(" stop " in f" {line} " for line in lines)


@pytest.mark.parametrize(
    ("history", "visibility", "pending", "option", "limit"),
    [
        ("1.12", "1.6", "none", "1.31", "1.25"),  # temporalio/auto-setup:1.24
        ("1.16", "1.9", "1.27", "1.28", "1.27"),  # past the unfinished release
    ],
)
def test_from_cannot_skip_a_release_the_databases_need(
    tmp_path: Path, history: str, visibility: str, pending: str, option: str, limit: str
) -> None:
    code, output, (started, lines) = _run(
        tmp_path, history, visibility, "--from", option, pending=pending
    )
    assert code != 0
    assert f"would skip Temporal {limit}" in output
    assert started == []
    assert not any(" stop " in f" {line} " for line in lines)


def test_from_may_name_a_release_whose_schema_update_stopped(tmp_path: Path) -> None:
    # The appliance resumes with --from and the release it recorded.
    code, output, (started, _) = _run(tmp_path, "1.15", "1.8", "--from", "1.27", pending="1.27")
    assert code == 0, output
    assert started == ["1.27", "1.28", "1.29", "1.30", "1.31"]


def test_from_may_name_the_recorded_release_over_its_predecessors_schema(
    tmp_path: Path,
) -> None:
    code, output, (started, _) = _run(tmp_path, "1.14", "1.7", "--from", "1.27", pending="1.27")
    assert code == 0, output
    assert started == ["1.27", "1.28", "1.29", "1.30", "1.31"]


def test_from_may_go_back(tmp_path: Path) -> None:
    code, output, (started, _) = _run(tmp_path, "1.16", "1.9", "--from", "1.26", pending="1.27")
    assert code == 0, output
    assert started == ["1.26", "1.27", "1.28", "1.29", "1.30", "1.31"]


def test_from_refuses_new_databases(tmp_path: Path) -> None:
    code, output, (started, _) = _run(tmp_path, "none", "none", "--from", "1.25")
    assert code != 0
    assert "nothing to step through" in output
    assert started == []


def test_from_refuses_a_release_it_does_not_step(tmp_path: Path) -> None:
    code, output, (started, _) = _run(tmp_path, "1.12", "1.6", "--from", "1.24")
    assert code != 0
    assert started == []
    assert "--from must be one of" in output


# --- the schema job's guard ------------------------------------------------------

SQL_TOOL = r"""#!/bin/sh
# Stand-in temporal-sql-tool: --db <name> <command> ...; versions from the env:
# "none" has no schema_version table, "error" fails to read it.
db="$2"
cmd="$3"
shift 3
echo "$db $cmd $*" >>"$CALLS"
case "$db" in
temporal) version="$HISTORY" ;;
*) version="$VISIBILITY" ;;
esac
case "$cmd $*" in
"update-schema "*"-v 0.0"*)
  case "$version" in
  none)
    echo 'ERROR Unable to update SQL schema. {"error": "error reading current schema version:pq: relation \"schema_version\" does not exist at column 26 (42P01)"}'
    exit 1
    ;;
  error)
    echo 'ERROR Unable to update SQL schema. {"error": "error reading current schema version:no usable database connection found"}'
    exit 1
    ;;
  0.0) exit 0 ;;
  *)
    echo "ERROR Unable to update SQL schema. {\"error\": \"error listing schema dir:start version '$version' must be less than end version '0.0'\"}"
    exit 1
    ;;
  esac
  ;;
esac
"""


def _guard(
    tmp_path: Path,
    compose_file: str,
    history: str,
    visibility: str,
    pending: str = "",
    mode: str = "",
) -> tuple[int, str, list[str]]:
    """Run temporal-schema's script; returns its exit code, its output, and the
    temporal-sql-tool calls that write (the read-only version probes left out)."""
    service = _services(COMPOSE_DIR / compose_file)["temporal-schema"]
    script = service["command"][0].replace("$$", "$")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    tool = bin_dir / "temporal-sql-tool"
    tool.write_text(SQL_TOOL, encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    if pending:
        (state / "pending").write_text(pending + "\n", encoding="utf-8")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        CALLS=str(calls),
        HISTORY=history,
        VISIBILITY=visibility,
        **_env(service),
    )
    env["TEMPORAL_UPGRADE_STATE"] = str(state)
    if mode:
        env["TEMPORAL_SCHEMA_MODE"] = mode
        env["TEMPORAL_SCHEMA_PENDING"] = "1.27"
    result = subprocess.run(
        ["/bin/sh", "-euc", script], capture_output=True, text=True, env=env, check=False
    )
    writes = [
        line
        for line in calls.read_text(encoding="utf-8").splitlines()
        if ("update-schema" in line and "-v 0.0" not in line) or "setup-schema" in line
    ]
    return result.returncode, result.stdout + result.stderr, writes


@pytest.mark.parametrize("compose_file", BASE_FILES)
@pytest.mark.parametrize(
    ("history", "visibility", "setup"),
    [
        ("none", "none", ["temporal", "temporal_visibility"]),  # a fresh volume
        ("1.19", "1.14", []),  # the previous minor release
        ("1.10", "none", ["temporal_visibility"]),  # a first run stopped while updating history
        ("1.19", "1.3", []),  # ... or visibility
        ("0.0", "0.0", ["temporal", "temporal_visibility"]),  # ... or right after setting up
    ],
)
def test_guard_lets_a_first_run_finish(
    tmp_path: Path, compose_file: str, history: str, visibility: str, setup: list[str]
) -> None:
    code, output, writes = _guard(tmp_path, compose_file, history, visibility)
    assert code == 0, output
    # Only a database without a schema is set up: setup-schema writes 0.0 over
    # a version it fails to read.
    assert [line.split()[0] for line in writes if "setup-schema" in line] == setup
    assert [line.split()[0] for line in writes if "update-schema" in line] == [
        "temporal",
        "temporal_visibility",
    ]


@pytest.mark.parametrize("compose_file", BASE_FILES)
@pytest.mark.parametrize(
    ("history", "visibility"), [("1.12", "1.6"), ("1.18", "1.13")]
)  # temporalio/auto-setup:1.24, and 1.30
def test_guard_refuses_an_older_release(
    tmp_path: Path, compose_file: str, history: str, visibility: str
) -> None:
    code, output, writes = _guard(tmp_path, compose_file, history, visibility)
    assert code == 1, output
    assert "temporal:upgrade" in output
    assert writes == []


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_guard_refuses_while_a_release_is_recorded(tmp_path: Path, compose_file: str) -> None:
    # The schema looks done; the 1.31 server has not run.
    code, output, writes = _guard(tmp_path, compose_file, "1.19", "1.14", pending="1.31")
    assert code == 1, output
    assert "stopped during Temporal 1.31" in output
    assert "temporal:upgrade" in output
    assert writes == []


@pytest.mark.parametrize("compose_file", BASE_FILES)
@pytest.mark.parametrize(("history", "visibility"), [("error", "1.14"), ("1.19", "error")])
def test_guard_stops_when_a_version_cannot_be_read(
    tmp_path: Path, compose_file: str, history: str, visibility: str
) -> None:
    code, output, writes = _guard(tmp_path, compose_file, history, visibility)
    assert code != 0
    assert "no usable database connection" in output
    assert writes == []


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_probe_reads_and_writes_nothing(tmp_path: Path, compose_file: str) -> None:
    code, output, writes = _guard(
        tmp_path, compose_file, "1.12", "1.6", pending="1.27", mode="probe"
    )
    assert code == 0, output
    assert "temporal-schema: history=1.12 visibility=1.6 pending=1.27" in output
    assert writes == []


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_mark_and_unmark_touch_only_the_record(tmp_path: Path, compose_file: str) -> None:
    code, output, _ = _guard(tmp_path, compose_file, "error", "error", mode="mark")
    assert code == 0, output
    assert (tmp_path / "state" / "pending").read_text(encoding="utf-8") == "1.27\n"
    assert (tmp_path / "calls").read_text(encoding="utf-8") == ""
    code, output, _ = _guard(tmp_path, compose_file, "error", "error", mode="unmark")
    assert code == 0, output
    assert not (tmp_path / "state" / "pending").exists()
    assert (tmp_path / "calls").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_the_stack_shares_the_record_with_the_upgrade(compose_file: str) -> None:
    data = yaml.safe_load((COMPOSE_DIR / compose_file).read_text(encoding="utf-8"))
    service = data["services"]["temporal-schema"]
    assert "temporal-upgrade-state" in data["volumes"]
    mounts = [m for m in service["volumes"] if m.startswith("temporal-upgrade-state:")]
    assert mounts == [f"temporal-upgrade-state:{_env(service)['TEMPORAL_UPGRADE_STATE']}"]


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_temporal_database_is_ready_over_tcp(compose_file: str) -> None:
    """On a new volume the image first runs a socket-only server, which a socket
    check would report ready before temporal-schema can connect."""
    test = " ".join(
        _services(COMPOSE_DIR / compose_file)["postgres-temporal"]["healthcheck"]["test"]
    )
    assert "pg_isready -h 127.0.0.1 " in test


def test_step_servers_wait_on_temporal_not_the_application_namespace() -> None:
    test = " ".join(_services(STEP_FILE)["temporal-upgrade-1-25-server"]["healthcheck"]["test"])
    assert "/api/v1/namespaces/temporal-system" in test
    assert "HEGEMONY_TEMPORAL_NAMESPACE" not in test


# --- the address the server binds and the healthcheck probes -------------------

# On the dind overlay's dual-stack network the container's hostname has an IPv4
# and an IPv6 address. The image's entrypoint binds the first one `getent hosts`
# gives, which is the IPv6 one, while busybox wget connects over IPv4: the
# server then never turned healthy, and the stack never started. These stand-ins
# answer the way that network does.
DUAL_STACK_GETENT = """#!/bin/sh
case "$1" in
hosts) echo "fd00:28:100::1:2  temporalhost  temporalhost" ;;
ahostsv4) printf '172.28.100.130  STREAM temporalhost\\n172.28.100.130  DGRAM  temporalhost\\n' ;;
*) exit 2 ;;
esac
"""


def _temporal_servers() -> list[tuple[str, dict]]:
    servers = [(name, _services(COMPOSE_DIR / name)["temporal"]) for name in BASE_FILES]
    servers += [
        (name, service)
        for name, service in _services(STEP_FILE).items()
        if name.endswith("-server")
    ]
    return servers


def _shell(command: str) -> str:
    """A compose command as the container's shell runs it: $$ is a literal $."""
    command = command.replace("${HEGEMONY_TEMPORAL_NAMESPACE:-default}", "default")
    return command.replace("$$", "$")


def _dual_stack_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "getent": DUAL_STACK_GETENT,
        "hostname": "#!/bin/sh\necho temporalhost\n",
        "wget": f'#!/bin/sh\nfor arg; do last="$arg"; done\necho "$last" >"{tmp_path}/probed"\n',
        "entrypoint.sh": f'#!/bin/sh\necho "$BIND_ON_IP" >"{tmp_path}/bound"\n',
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir


@pytest.mark.parametrize("name", [name for name, _ in _temporal_servers()])
def test_server_binds_the_ipv4_address_the_healthcheck_probes(tmp_path: Path, name: str) -> None:
    service = dict(_temporal_servers())[name]
    entrypoint = service.get("entrypoint")
    assert entrypoint, f"{name} leaves the image to bind whatever address resolves first"
    assert entrypoint[:2] == ["/bin/sh", "-c"]
    script = _shell(entrypoint[2])
    assert "exec /etc/temporal/entrypoint.sh" in script
    bin_dir = _dual_stack_bin(tmp_path)
    env = {key: value for key, value in os.environ.items() if key != "BIND_ON_IP"} | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    }

    script = script.replace("/etc/temporal/entrypoint.sh", str(bin_dir / "entrypoint.sh"))
    subprocess.run(["/bin/sh", "-c", script], env=env, check=True)
    check = service["healthcheck"]["test"]
    assert check[0] == "CMD-SHELL"
    subprocess.run(["/bin/sh", "-c", _shell(check[1])], env=env, check=True)

    bound = (tmp_path / "bound").read_text(encoding="utf-8").strip()
    probed = (tmp_path / "probed").read_text(encoding="utf-8").strip()
    assert bound == "172.28.100.130"
    assert probed.startswith(f"http://{bound}:7243/api/v1/namespaces/")


def test_an_operator_bind_address_is_kept(tmp_path: Path) -> None:
    script = _shell(_services(COMPOSE_DIR / "docker-compose.prod.yml")["temporal"]["entrypoint"][2])
    bin_dir = _dual_stack_bin(tmp_path)
    script = script.replace("/etc/temporal/entrypoint.sh", str(bin_dir / "entrypoint.sh"))
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "BIND_ON_IP": "0.0.0.0",
    }
    subprocess.run(["/bin/sh", "-c", script], env=env, check=True)
    assert (tmp_path / "bound").read_text(encoding="utf-8").strip() == "0.0.0.0"
