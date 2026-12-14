# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Keycloak gets a hostname in production, and only there.

Keycloak in production mode (``start``) refuses to start with
``KC_HOSTNAME_STRICT=true`` and no ``KC_HOSTNAME``. The production example sets
the first, and the auth overlay used to pass no hostname, so the production
stack's Keycloak never came up. keycloak-start.sh now takes the hostname from
``HEGEMONY_KEYCLOAK_PUBLIC_ISSUER`` when the check is strict. With it off (the
dev stack) Keycloak keeps resolving its address from each request.

The CI job ``prod-auth-stack`` starts the real image with the example
(deploy/compose/check-prod-auth.sh); these tests hold the script's choices.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
START_SCRIPT = COMPOSE_DIR / "keycloak" / "keycloak-start.sh"
AUTH_OVERLAY = COMPOSE_DIR / "docker-compose.auth.yml"

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not installed")


def _run(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the script with a stand-in kc.sh that prints what it was given."""
    stub = tmp_path / "kc.sh"
    stub.write_text(
        '#!/bin/bash\necho "ARGS=$*"\necho "KC_HOSTNAME=${KC_HOSTNAME-<unset>}"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "KEYCLOAK_KC_SH": str(stub)}
    return subprocess.run(
        [str(BASH), str(START_SCRIPT), "start", "--import-realm"],
        env={**base, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _hostname(result: subprocess.CompletedProcess[str]) -> str:
    match = re.search(r"^KC_HOSTNAME=(.*)$", result.stdout, re.MULTILINE)
    assert match, result.stdout + result.stderr
    return match.group(1)


@pytest.mark.parametrize(
    ("issuer", "hostname"),
    [
        # The https overlay on its own port.
        ("https://auth.example.com:5444/realms/hegemony", "https://auth.example.com:5444"),
        # A reverse proxy on 443, and a trailing slash.
        ("https://auth.example.com/realms/hegemony/", "https://auth.example.com"),
        # An SSH tunnel to the browser's localhost.
        ("http://localhost:8081/realms/hegemony", "http://localhost:8081"),
        # A proxy that serves Keycloak under a path.
        ("https://example.com/auth/realms/other", "https://example.com/auth"),
    ],
)
def test_strict_takes_the_hostname_from_the_public_issuer(
    tmp_path: Path, issuer: str, hostname: str
) -> None:
    result = _run(
        tmp_path,
        {
            "KC_HOSTNAME_STRICT": "true",
            "KC_HOSTNAME": "",
            "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER": issuer,
        },
    )

    assert result.returncode == 0, result.stderr
    assert _hostname(result) == hostname
    assert "ARGS=start --import-realm" in result.stdout


def test_an_operator_hostname_wins(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {
            "KC_HOSTNAME_STRICT": "true",
            "KC_HOSTNAME": "https://sso.example.com",
            "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER": "https://auth.example.com/realms/hegemony",
        },
    )

    assert result.returncode == 0, result.stderr
    assert _hostname(result) == "https://sso.example.com"


@pytest.mark.parametrize("strict", ["false", ""])
def test_without_strict_keycloak_gets_no_hostname(tmp_path: Path, strict: str) -> None:
    # The dev stack (start-dev, KC_HOSTNAME_STRICT=false): Keycloak keeps taking
    # its address from each request, and never sees an empty hostname.
    result = _run(
        tmp_path,
        {
            "KC_HOSTNAME_STRICT": strict,
            "KC_HOSTNAME": "",
            "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER": "http://localhost:8081/realms/hegemony",
        },
    )

    assert result.returncode == 0, result.stderr
    assert _hostname(result) == "<unset>"


@pytest.mark.parametrize("issuer", ["", "auth.example.com", "https://auth.example.com/"])
def test_strict_without_a_usable_issuer_stops_with_a_reason(tmp_path: Path, issuer: str) -> None:
    result = _run(
        tmp_path,
        {"KC_HOSTNAME_STRICT": "TRUE", "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER": issuer},
    )

    assert result.returncode == 1
    assert "ARGS=" not in result.stdout
    assert "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER" in result.stderr


def test_the_auth_overlay_starts_keycloak_through_the_script() -> None:
    keycloak = yaml.safe_load(AUTH_OVERLAY.read_text(encoding="utf-8"))["services"]["keycloak"]

    assert keycloak["entrypoint"] == ["/bin/bash", "/scripts/keycloak-start.sh"]
    assert "./keycloak/keycloak-start.sh:/scripts/keycloak-start.sh:ro" in keycloak["volumes"]
    env = keycloak["environment"]
    for name in ("KC_HOSTNAME", "KC_HOSTNAME_STRICT", "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"):
        assert name in env, name
