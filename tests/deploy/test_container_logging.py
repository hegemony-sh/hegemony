# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Container logs rotate, carry their service names, and the logs overlay ships them.

Docker's default json-file driver never rotates, so one chatty container could
fill the host's disk. Each compose file now declares the same ``x-logging``
block (YAML anchors do not reach across files) and every container in it uses
the block. The block also adds the compose service and project names to each
log line, and the log-shipping overlay (docker-compose.logs.yml with
otel-collector/logs.yaml) keeps only lines that carry them.

These tests pin that contract in the raw-YAML pattern of
``test_restart_policies.py``, and hold the collector files to the names they
use: a processor, exporter or environment variable the files name but nothing
defines only fails when the collector starts.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
COLLECTOR_DIR = COMPOSE_DIR / "otel-collector"
EXPORT_DIR = COLLECTOR_DIR / "logs-export"
LOGS_OVERLAY = COMPOSE_DIR / "docker-compose.logs.yml"
DC_SH = COMPOSE_DIR / "dc.sh"
COMPOSE_TASKFILE = COMPOSE_DIR / "Taskfile.yml"

# What every container's `logging:` resolves to.
EXPECTED_LOGGING = {
    "driver": "json-file",
    "options": {
        "max-size": "${HEGEMONY_LOG_MAX_SIZE:-50m}",
        "max-file": "${HEGEMONY_LOG_MAX_FILES:-3}",
        "labels": "com.docker.compose.service,com.docker.compose.project",
    },
}

# Files that define no container of their own: their stanzas merge onto a base
# file's services (prod-local adds build contexts, perf adds ports and
# replicas, the logs and OpenBao dev files add settings), which bring the
# logging block with them.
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


def _x_logging_block(path: Path) -> str:
    """The text of the file's x-logging block, from the comment above it to its last option."""
    text = path.read_text(encoding="utf-8")
    match = re.search(r"(?:^#.*\n)*^x-logging: &hegemony-logging\n(?:^ .*\n)+", text, re.MULTILINE)
    assert match, f"{path.name} has no x-logging: &hegemony-logging block"
    return match.group(0)


@pytest.mark.parametrize("path", _compose_files(), ids=lambda p: p.name)
def test_every_container_rotates_and_labels_its_log(path: Path) -> None:
    services = _load(path).get("services") or {}
    containers = {
        name: spec
        for name, spec in services.items()
        if (spec or {}).get("image") or (spec or {}).get("build")
    }
    assert containers, f"{path.name} defines no container; list it in MERGE_ONLY_FILES"
    wrong = sorted(
        name for name, spec in containers.items() if spec.get("logging") != EXPECTED_LOGGING
    )
    assert not wrong, f"{path.name}: these services do not use *hegemony-logging: {wrong}"


def test_the_x_logging_copies_are_identical() -> None:
    """The block is repeated per file; a change to one copy must reach all of them."""
    blocks = {path.name: _x_logging_block(path) for path in _compose_files()}
    first_name, first = next(iter(blocks.items()))
    differing = sorted(name for name, block in blocks.items() if block != first)
    assert not differing, f"x-logging differs from {first_name} in: {differing}"


def test_merge_only_files_leave_logging_to_the_base_file() -> None:
    """A `logging:` key in a merge file would override the rotation for that service."""
    for name in sorted(MERGE_ONLY_FILES):
        services = _load(COMPOSE_DIR / name).get("services") or {}
        overriding = sorted(svc for svc, spec in services.items() if "logging" in (spec or {}))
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
    rules = _load(COLLECTOR_DIR / "logs.yaml")["processors"]["filter/stack"]["logs"]["log_record"]
    assert any('"otel-collector"' in rule for rule in rules)
    assert any(rule.endswith('["attrs"] == nil') for rule in rules), (
        "unlabelled lines must be dropped"
    )


def test_a_helper_that_prints_a_token_is_never_shipped() -> None:
    """openbao-token prints a live OpenBao token; no redactor sees that output."""
    assert "client_token" in (REPO_ROOT / "deploy" / "openbao" / "ui-token.sh").read_text(
        encoding="utf-8"
    )
    rules = _load(COLLECTOR_DIR / "logs.yaml")["processors"]["filter/stack"]["logs"]["log_record"]
    assert 'log.attributes["attrs"]["com.docker.compose.service"] == "openbao-token"' in rules


def test_the_collector_ships_only_its_own_stack() -> None:
    """Dev beside prod on one host label their lines alike; only the project tells them apart."""
    rules = _load(COLLECTOR_DIR / "logs.yaml")["processors"]["filter/stack"]["logs"]["log_record"]
    assert (
        'log.attributes["attrs"]["com.docker.compose.project"]'
        ' != "${env:HEGEMONY_LOG_COMPOSE_PROJECT}"'
    ) in rules
    environment = _load(LOGS_OVERLAY)["services"]["otel-collector"]["environment"]
    assert environment["HEGEMONY_LOG_COMPOSE_PROJECT"].startswith("${COMPOSE_PROJECT_NAME:?")


def test_the_receiver_survives_rotation_and_backpressure() -> None:
    """Rotated files stay in reach after a restart, and a refused batch is resent, not dropped."""
    receiver = _load(COLLECTOR_DIR / "logs.yaml")["receivers"]["file_log/containers"]
    assert receiver["include"] == ["/var/lib/docker/containers/*/*-json.log*"]
    assert receiver["storage"] == "file_storage/logs"
    assert receiver["retry_on_failure"] == {"enabled": True, "max_elapsed_time": 0}


def test_the_default_export_sends_nothing_anywhere() -> None:
    command = _load(LOGS_OVERLAY)["services"]["otel-collector"]
    volumes = [
        v
        for v in command["volumes"]
        if isinstance(v, str) and v.endswith(":/etc/otelcol/logs-export.yaml:ro")
    ]
    assert volumes == [
        "${HEGEMONY_LOG_EXPORT_CONFIG:-./otel-collector/logs-export/debug.yaml}:/etc/otelcol/logs-export.yaml:ro"
    ]
    assert "/var/lib/docker/containers:/var/lib/docker/containers:ro" in command["volumes"]


def _run_dc_sh(tmp_path: Path, services: str) -> subprocess.CompletedProcess[str]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "docker"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    return subprocess.run(
        ["bash", str(DC_SH), "config"],
        cwd=COMPOSE_DIR,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin", "ENV": "prod", "SERVICES": services},
    )


def _run_overlay_flags(services: str) -> subprocess.CompletedProcess[str]:
    taskfile = yaml.safe_load(COMPOSE_TASKFILE.read_text(encoding="utf-8"))
    script = taskfile["tasks"]["_compose"]["vars"]["OVERLAY_FLAGS"]["sh"]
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
    run = (lambda s: _run_dc_sh(tmp_path, s)) if launcher == "dc.sh" else _run_overlay_flags
    accepted = run("auth,otel,logs")
    assert accepted.returncode == 0, accepted.stderr
    names = [Path(token).name for token in accepted.stdout.split() if token.endswith(".yml")]
    assert names.index("docker-compose.logs.yml") == names.index("docker-compose.otel.yml") + 1
    for refused in ("logs", "logs,otel", "auth,logs"):
        result = run(refused)
        assert result.returncode != 0, f"{launcher} accepted SERVICES={refused}"
        assert "needs otel before it" in result.stderr
