# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""No platform service is handed the host's Docker daemon.

Access to ``/var/run/docker.sock`` is root on the host. The worker used to
mount it to work out its own id; it now asks DNS (``tests/worker/test_worker_id.py``).
Flow containers run on the Docker-in-Docker sandbox, reached over TCP, so
nothing in the stack needs the host socket, or the host's docker group that
went with it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

COMPOSE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "compose"
COMPOSE_FILES = sorted(COMPOSE_DIR.glob("docker-compose*.yml"))
HOST_SOCKET = "/var/run/docker.sock"


def _source(volume: str | dict[str, Any]) -> str:
    """The host side of a compose volume entry, short or long form."""
    if isinstance(volume, dict):
        return str(volume.get("source", ""))
    return volume.split(":", 1)[0]


def test_compose_files_are_found() -> None:
    assert COMPOSE_DIR / "docker-compose.prod.yml" in COMPOSE_FILES
    assert COMPOSE_DIR / "docker-compose.dev.yml" in COMPOSE_FILES


@pytest.mark.parametrize("compose_file", COMPOSE_FILES, ids=lambda path: path.name)
def test_no_service_mounts_the_host_docker_socket(compose_file: Path) -> None:
    compose = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    mounting = [
        name
        for name, service in (compose.get("services") or {}).items()
        if any(_source(volume) == HOST_SOCKET for volume in service.get("volumes") or [])
    ]
    assert mounting == []


@pytest.mark.parametrize("compose_file", COMPOSE_FILES, ids=lambda path: path.name)
def test_no_service_joins_the_host_docker_group(compose_file: Path) -> None:
    """``group_add: DOCKER_GID`` existed only to read the host socket."""
    compose = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    joining = [
        name
        for name, service in (compose.get("services") or {}).items()
        if service.get("group_add")
    ]
    assert joining == []
    assert "DOCKER_GID" not in compose_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("env_example", [".env.prod.example", ".env.dev.example"])
def test_env_examples_no_longer_ask_for_the_docker_group(env_example: str) -> None:
    assert "DOCKER_GID" not in (COMPOSE_DIR / env_example).read_text(encoding="utf-8")
