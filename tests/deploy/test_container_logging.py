# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Container logs rotate, carry their service names, and the logs overlay ships them.

Docker's default json-file driver never rotates, so one chatty container could
fill the host's disk. Every container therefore takes its logging from
``deploy/compose/logging/`` through ``extends``: ``json-file.yml`` rotates the
local log, and ``fluentd.yml``, which dc.sh and the compose Taskfile pick for a
stack with the log-shipping overlay (docker-compose.logs.yml), sends each line
to the collector instead. Both add the compose service and project names to
each line, and the collector (otel-collector/logs.yaml) keeps only lines that
carry them.

These tests pin that contract in the raw-YAML pattern of
``test_restart_policies.py``, and hold the collector files to the names they
use: a processor, exporter or environment variable the files name but nothing
defines only fails when the collector starts.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
LOGGING_DIR = COMPOSE_DIR / "logging"
COLLECTOR_DIR = COMPOSE_DIR / "otel-collector"
EXPORT_DIR = COLLECTOR_DIR / "logs-export"
LOGS_OVERLAY = COMPOSE_DIR / "docker-compose.logs.yml"
DC_SH = COMPOSE_DIR / "dc.sh"
COMPOSE_TASKFILE = COMPOSE_DIR / "Taskfile.yml"

LABELS = "com.docker.compose.service,com.docker.compose.project"
SHARED_LOGGING = {
    "file": "./logging/${HEGEMONY_LOG_DRIVER:-json-file}.yml",
    "service": "hegemony-logging",
}
LOCAL_LOGGING = {"file": "./logging/json-file.yml", "service": "hegemony-logging"}

# Services whose log must never leave the host, so they keep json-file under
# the logs overlay too: the collector would read its own debug output back
# forever, and openbao-token prints a live OpenBao token that no redactor sees.
LOCAL_ONLY_SERVICES = frozenset({"otel-collector", "openbao-token"})

# Files that define no container of their own: their stanzas merge onto a base
# file's services (prod-local adds build contexts, perf adds ports and
# replicas, the logs and OpenBao dev files add settings), which bring their
# logging with them.
MERGE_ONLY_FILES = frozenset(
    {
        "docker-compose.prod-local.yml",
        "docker-compose.perf.yml",
        "docker-compose.logs.yml",
        "docker-compose.openbao-internal-dev.yml",
    }
)

# Run by hand, one step at a time, to move an old database across Temporal
# versions; nothing ships or keeps their output (docs/operations/temporal-upgrade.md).
EXEMPT_FILES = frozenset({"docker-compose.temporal-upgrade.yml"})

_ENV_REFERENCE_RE = re.compile(r"\$\{env:([A-Z0-9_]+)\}")


def _compose_files() -> list[Path]:
    return sorted(
        path
        for path in COMPOSE_DIR.glob("docker-compose*.yml")
        if path.name not in MERGE_ONLY_FILES | EXEMPT_FILES
    )


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _logging(name: str) -> dict[str, Any]:
    return _load(LOGGING_DIR / f"{name}.yml")["services"]["hegemony-logging"]["logging"]


def _filter_rules() -> list[str]:
    return _load(COLLECTOR_DIR / "logs.yaml")["processors"]["filter/stack"]["logs"]["log_record"]


@pytest.mark.parametrize("path", _compose_files(), ids=lambda p: p.name)
def test_every_container_takes_the_shared_logging(path: Path) -> None:
    services = _load(path).get("services") or {}
    containers = {
        name: spec
        for name, spec in services.items()
        if (spec or {}).get("image") or (spec or {}).get("build")
    }
    assert containers, f"{path.name} defines no container; list it in MERGE_ONLY_FILES"
    for name, spec in containers.items():
        expected = LOCAL_LOGGING if name in LOCAL_ONLY_SERVICES else SHARED_LOGGING
        assert spec.get("extends") == expected, f"{path.name}: {name} extends {spec.get('extends')}"
        # A service's own `logging:` would win over the one it extends.
        assert "logging" not in spec, f"{path.name}: {name} sets its own logging"


def test_both_logging_files_rotate_and_label() -> None:
    """The local log rotates either way, and either way each line names its service."""
    local = _logging("json-file")
    assert local["driver"] == "json-file"
    assert local["options"] == {
        "max-size": "${HEGEMONY_LOG_MAX_SIZE:-50m}",
        "max-file": "${HEGEMONY_LOG_MAX_FILES:-3}",
        "labels": LABELS,
    }
    shipped = _logging("fluentd")
    assert shipped["driver"] == "fluentd"
    options = shipped["options"]
    assert options["cache-max-size"] == local["options"]["max-size"]
    assert options["cache-max-file"] == local["options"]["max-file"]
    assert options["labels"] == LABELS
    # A container must start, and keep running, while the collector is down.
    assert options["fluentd-async"] == "true"


def test_docker_sends_to_the_port_the_overlay_publishes_on_loopback() -> None:
    """The daemon connects from the host; nothing else should reach the port."""
    address = _logging("fluentd")["options"]["fluentd-address"]
    assert address == "127.0.0.1:${HEGEMONY_LOG_FORWARD_PORT:-24224}"
    collector = _load(LOGS_OVERLAY)["services"]["otel-collector"]
    assert collector["ports"] == ["127.0.0.1:${HEGEMONY_LOG_FORWARD_PORT:-24224}:24224"]
    receiver = _load(COLLECTOR_DIR / "logs.yaml")["receivers"]["fluent_forward/containers"]
    assert receiver["endpoint"].endswith(":24224")


def test_the_collector_needs_no_host_access() -> None:
    """No root, no host folder: Docker hands it the lines and nothing else."""
    collector = _load(LOGS_OVERLAY)["services"]["otel-collector"]
    assert "user" not in collector
    assert all(
        volume.startswith(("./", "${HEGEMONY_LOG_EXPORT_CONFIG")) for volume in collector["volumes"]
    )


def test_merge_only_files_leave_logging_to_the_base_file() -> None:
    """A `logging:` or `extends:` in a merge file would override it for that service."""
    for name in sorted(MERGE_ONLY_FILES):
        services = _load(COMPOSE_DIR / name).get("services") or {}
        overriding = sorted(
            svc for svc, spec in services.items() if {"logging", "extends"} & set(spec or {})
        )
        assert not overriding, f"{name} overrides logging for {overriding}"


def _merged_collector_config(export_file: Path) -> dict[str, Any]:
    """The base, logs and export configs merged as the collector does: maps merge, lists replace."""

    def merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
        out = dict(base)
        for key, value in top.items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = merge(out[key], value)
            else:
                out[key] = value
        return out

    config: dict[str, Any] = {}
    for path in (
        COLLECTOR_DIR / "otel-collector-config.yaml",
        COLLECTOR_DIR / "logs.yaml",
        export_file,
    ):
        config = merge(config, _load(path))
    return config


EXPORT_FILES = sorted(EXPORT_DIR.glob("*.yaml"))


@pytest.mark.parametrize("export_file", EXPORT_FILES, ids=lambda p: p.name)
def test_every_export_file_completes_a_pipeline(export_file: Path) -> None:
    """Each pipeline component is defined, and the stack filter and transform stay in it."""
    config = _merged_collector_config(export_file)
    pipeline = config["service"]["pipelines"]["logs"]
    for kind in ("receivers", "processors", "exporters"):
        undefined = [name for name in pipeline[kind] if name not in (config.get(kind) or {})]
        assert not undefined, f"{export_file.name}: undefined {kind} {undefined}"
    extensions = [
        name for name in config["service"]["extensions"] if name not in config["extensions"]
    ]
    assert not extensions, f"{export_file.name}: undefined extensions {extensions}"
    processors = pipeline["processors"]
    assert processors[0] == "memory_limiter", "memory_limiter must run first"
    for required in ("filter/stack", "transform/stack", "groupbyattrs/service"):
        assert required in processors, f"{export_file.name} drops {required} from the pipeline"
    assert processors[-1].startswith("batch"), "batch must run last"


@pytest.mark.parametrize(
    "export_file", [COLLECTOR_DIR / "logs.yaml", *EXPORT_FILES], ids=lambda p: p.name
)
def test_collector_files_read_only_variables_the_overlay_passes(export_file: Path) -> None:
    passed = set(_load(LOGS_OVERLAY)["services"]["otel-collector"].get("environment") or {})
    read = set(_ENV_REFERENCE_RE.findall(export_file.read_text(encoding="utf-8")))
    assert read <= passed, (
        f"{export_file.name} reads {sorted(read - passed)}, which the overlay does not pass"
    )


@pytest.mark.parametrize("export_file", EXPORT_FILES, ids=lambda p: p.name)
def test_export_files_check_certificates_unless_they_say_otherwise(export_file: Path) -> None:
    """Only syslog-tcp.yaml, whose name and comment say plaintext, turns TLS off."""
    text = export_file.read_text(encoding="utf-8")
    assert "insecure_skip_verify: true" not in text
    if export_file.name != "syslog-tcp.yaml":
        assert "insecure: true" not in text


def test_the_collector_never_ships_its_own_log() -> None:
    """Its debug exporter writes every record to its own log; reading that back loops forever."""
    rules = _filter_rules()
    assert 'log.attributes["com.docker.compose.service"] == "otel-collector"' in rules
    assert 'log.attributes["com.docker.compose.service"] == nil' in rules, (
        "unlabelled lines must be dropped"
    )


def test_a_helper_that_prints_a_token_is_never_shipped() -> None:
    """openbao-token prints a live OpenBao token; no redactor sees that output."""
    assert "client_token" in (REPO_ROOT / "deploy" / "openbao" / "ui-token.sh").read_text(
        encoding="utf-8"
    )
    assert 'log.attributes["com.docker.compose.service"] == "openbao-token"' in _filter_rules()


def test_the_collector_ships_only_its_own_stack() -> None:
    """Dev beside prod on one host label their lines alike; only the project tells them apart."""
    assert (
        'log.attributes["com.docker.compose.project"] != "${env:HEGEMONY_LOG_COMPOSE_PROJECT}"'
    ) in _filter_rules()
    environment = _load(LOGS_OVERLAY)["services"]["otel-collector"]["environment"]
    assert environment["HEGEMONY_LOG_COMPOSE_PROJECT"].startswith("${COMPOSE_PROJECT_NAME:?")


def test_the_default_export_sends_nothing_anywhere() -> None:
    volumes = _load(LOGS_OVERLAY)["services"]["otel-collector"]["volumes"]
    assert [v for v in volumes if v.endswith(":/etc/otelcol/logs-export.yaml:ro")] == [
        "${HEGEMONY_LOG_EXPORT_CONFIG:-./otel-collector/logs-export/debug.yaml}:/etc/otelcol/logs-export.yaml:ro"
    ]


def _run_dc_sh(
    tmp_path: Path, services: str, env_file: str = ""
) -> subprocess.CompletedProcess[str]:
    """dc.sh run from a copy of the compose directory's launchers, with a stub docker.

    The stub prints the logging driver dc.sh exported, then its arguments. The
    copy lets a test give dc.sh an env file without writing to the worktree.
    """
    compose = tmp_path / "compose"
    compose.mkdir(exist_ok=True)
    for name in ("dc.sh", "with-env-file.sh"):
        shutil.copy(COMPOSE_DIR / name, compose / name)
    (compose / ".env.prod").write_text(env_file, encoding="utf-8")
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "docker"
    stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "LOG_DRIVER=$HEGEMONY_LOG_DRIVER" "$@"\n', encoding="utf-8"
    )
    stub.chmod(0o755)
    return subprocess.run(
        ["bash", "./dc.sh", "config"],
        cwd=compose,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin", "ENV": "prod", "SERVICES": services},
    )


def _taskfile_script(var: str, services: str) -> subprocess.CompletedProcess[str]:
    taskfile = yaml.safe_load(COMPOSE_TASKFILE.read_text(encoding="utf-8"))
    script = taskfile["tasks"]["_compose"]["vars"][var]["sh"]
    for name, value in (("SERVICES", services), ("COMPOSE_DIR", str(COMPOSE_DIR)), ("ENV", "prod")):
        script = script.replace("{{." + name + "}}", value)
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )


@pytest.mark.parametrize("launcher", ["dc.sh", "Taskfile"])
def test_launchers_put_logs_after_otel(tmp_path: Path, launcher: str) -> None:
    def run(services: str) -> subprocess.CompletedProcess[str]:
        if launcher == "dc.sh":
            return _run_dc_sh(tmp_path, services)
        return _taskfile_script("OVERLAY_FLAGS", services)

    accepted = run("auth,otel,logs")
    assert accepted.returncode == 0, accepted.stderr
    names = [Path(token).name for token in accepted.stdout.split() if token.endswith(".yml")]
    assert names.index("docker-compose.logs.yml") == names.index("docker-compose.otel.yml") + 1
    for refused in ("logs", "logs,otel", "auth,logs"):
        result = run(refused)
        assert result.returncode != 0, f"{launcher} accepted SERVICES={refused}"
        assert "needs otel before it" in result.stderr


@pytest.mark.parametrize("launcher", ["dc.sh", "Taskfile"])
@pytest.mark.parametrize(
    ("services", "driver"),
    [
        ("auth,s3,otel,logs", "fluentd"),
        # Split as the overlay list is, so a stack that gets the overlay ships.
        ("auth, otel, logs", "fluentd"),
        ("auth,s3,otel", "json-file"),
        ("core", "json-file"),
    ],
)
def test_launchers_ship_through_fluentd_only_with_the_logs_overlay(
    tmp_path: Path, launcher: str, services: str, driver: str
) -> None:
    """Without the overlay nothing listens on the port, so json-file keeps the log local."""
    if launcher == "dc.sh":
        result = _run_dc_sh(tmp_path, services)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[0] == f"LOG_DRIVER={driver}"
    else:
        result = _taskfile_script("LOG_DRIVER", services)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == driver
    assert (LOGGING_DIR / f"{driver}.yml").is_file()


# Every form compose's env-file reader takes as a setting of the name.
_DRIVER_SETTINGS = [
    "HEGEMONY_LOG_DRIVER=json-file\n",
    "export HEGEMONY_LOG_DRIVER=json-file\n",
    "  HEGEMONY_LOG_DRIVER = json-file\n",
    "HEGEMONY_LOG_DRIVER: json-file\n",
    "\ufeffHEGEMONY_LOG_DRIVER=json-file\n",
]


def _run_taskfile_guard(env_file: Path) -> subprocess.CompletedProcess[str]:
    taskfile = yaml.safe_load(COMPOSE_TASKFILE.read_text(encoding="utf-8"))
    [guard] = taskfile["tasks"]["_compose"]["preconditions"]
    script = guard["sh"]
    for name, value in (("COMPOSE_DIR", str(COMPOSE_DIR)), ("ENV_FILE", str(env_file))):
        script = script.replace("{{." + name + "}}", value)
    assert "{{" not in script
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )


@pytest.mark.parametrize("setting", _DRIVER_SETTINGS, ids=repr)
def test_the_env_file_cannot_pick_the_logging_driver(tmp_path: Path, setting: str) -> None:
    """with-env-file.sh lets the env file win; json-file under the overlay would ship nothing."""
    result = _run_dc_sh(tmp_path, "auth,otel,logs", env_file=setting)
    assert result.returncode != 0, result.stdout
    assert "Remove HEGEMONY_LOG_DRIVER" in result.stderr
    env_file = tmp_path / "env"
    env_file.write_text(setting, encoding="utf-8")
    assert _run_taskfile_guard(env_file).returncode != 0


@pytest.mark.parametrize(
    "env_file",
    ["", "# HEGEMONY_LOG_DRIVER=json-file\nOTHER=1\n", "X='\nHEGEMONY_LOG_DRIVER=a\n'\n"],
)
def test_an_env_file_without_the_setting_passes_the_guard(tmp_path: Path, env_file: str) -> None:
    """A comment, or a line inside a quoted value, sets nothing."""
    result = _run_dc_sh(tmp_path, "auth,otel,logs", env_file=env_file)
    assert result.returncode == 0, result.stderr
    path = tmp_path / "env"
    path.write_text(env_file, encoding="utf-8")
    assert _run_taskfile_guard(path).returncode == 0
    assert _run_taskfile_guard(tmp_path / "missing").returncode == 0
