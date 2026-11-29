# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The data mount of every Postgres service has to match its image major version.

The ``postgres`` images changed where they keep PGDATA. Through 17 it is
``/var/lib/postgresql/data``, so that is where the volume goes. From 18 it is a
version-named subdirectory (``/var/lib/postgresql/18/docker``), so that
``pg_upgrade --link`` can run without crossing a mount-point boundary, and the
entrypoint *refuses to start* when it finds a volume on the old ``.../data``
path instead -- it exits with "there appears to be PostgreSQL data in
/var/lib/postgresql/data (unused mount/volume)".

The mistake is easy to make and fails hard: a database added on 18 while
copying the mount line from a 15-based service crash-loops before the database
is ever created. Every Postgres service here is on 15 today; the rule is there
for the day one of them moves.

The two conventions cannot be unified -- 15 rejects the 18 layout as surely as
18 rejects the 15 one -- so this pins each service against its own image tag,
and keeps a future version bump from silently reintroducing the mismatch.

See https://github.com/docker-library/postgres/pull/1259.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"

# The version at which the images moved PGDATA into a version-named subdirectory.
VERSIONED_LAYOUT_FROM = 18

LEGACY_PATH = "/var/lib/postgresql/data"
VERSIONED_PATH = "/var/lib/postgresql"

_IMAGE = re.compile(r"^(?:docker\.io/)?(?:library/)?postgres:(\d+)(?:[.-]|$)")


def _postgres_services() -> list[tuple[str, str, dict]]:
    """Every (compose file, service name, definition) running a postgres image."""
    found: list[tuple[str, str, dict]] = []
    for path in sorted(COMPOSE_DIR.glob("docker-compose*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for name, service in (document.get("services") or {}).items():
            if not isinstance(service, dict):
                continue
            image = service.get("image")
            if isinstance(image, str) and _IMAGE.match(image):
                found.append((path.name, name, service))
    return found


def _data_mounts(service: dict) -> list[str]:
    """Container-side paths this service mounts under /var/lib/postgresql."""
    mounts: list[str] = []
    for entry in service.get("volumes") or []:
        if isinstance(entry, str):
            parts = entry.split(":")
            target = parts[1] if len(parts) > 1 else ""
        elif isinstance(entry, dict):
            target = str(entry.get("target", ""))
        else:  # pragma: no cover - compose has no third spelling
            continue
        target = target.rstrip("/")
        if target == VERSIONED_PATH or target.startswith(VERSIONED_PATH + "/"):
            mounts.append(target)
    return mounts


SERVICES = _postgres_services()


def test_postgres_services_are_discovered() -> None:
    """Guard the discovery itself, so a rename cannot make this file vacuous."""
    assert SERVICES, "no postgres services found under deploy/compose"
    names = {name for _, name, _ in SERVICES}
    assert {"postgres-app", "postgres-keycloak", "postgres-temporal"} <= names


@pytest.mark.parametrize(
    ("compose_file", "service_name", "service"),
    [pytest.param(f, n, s, id=f"{f}::{n}") for f, n, s in SERVICES],
)
def test_data_mount_matches_image_major(
    compose_file: str, service_name: str, service: dict
) -> None:
    match = _IMAGE.match(service["image"])
    assert match is not None
    major = int(match.group(1))

    mounts = _data_mounts(service)
    assert mounts, (
        f"{compose_file}: {service_name} keeps no volume under {VERSIONED_PATH}, "
        "so its database is lost whenever the container is recreated"
    )
    assert len(mounts) == 1, (
        f"{compose_file}: {service_name} mounts {mounts} -- one data mount only, "
        "since nesting a second one inside PGDATA corrupts it"
    )

    expected = VERSIONED_PATH if major >= VERSIONED_LAYOUT_FROM else LEGACY_PATH
    assert mounts[0] == expected, (
        f"{compose_file}: {service_name} runs postgres:{major} but mounts its data "
        f"at {mounts[0]}. Postgres {VERSIONED_LAYOUT_FROM}+ puts PGDATA in a "
        f"version-named subdirectory and refuses to start with a volume on "
        f"{LEGACY_PATH}; earlier versions want exactly that path. Expected "
        f"{expected}."
    )
