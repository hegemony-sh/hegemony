# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Each compose service gets the settings it reads.

The services that run Hegemony's Python code load the operator's env file
whole: one settings model reads it, and splitting it per process is a change of
its own. Every other service names what it reads in ``environment:``, and
compose fills the values in from the same ``--env-file`` the launchers pass:
the databases their ``POSTGRES_*`` login, Temporal its database login, and the
production UI the settings its start-up script turns into response headers.

The dev UI is the exception that stays: it is the Vite dev server, and Vite
and npm read settings from the environment by prefix, so it keeps the env file.
tests/deploy/test_compose_renders.py holds every launcher stack, overlays
included, to the same rule after compose has merged the files.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
HEADERS_SCRIPT = REPO_ROOT / "apps" / "ui" / "security-headers.sh"

PYTHON_SERVICES = {"api", "worker", "scheduler", "migrate"}
ENV_FILE_LOADERS = {"dev": PYTHON_SERVICES | {"ui"}, "prod": PYTHON_SERVICES}
# Third-party images, plus the production UI's nginx: none of them loads the
# env file, each names what it reads.
NAMED_SETTINGS_ONLY = {
    "dev": {"postgres-app", "postgres-temporal", "temporal", "temporal-ui"},
    "prod": {"postgres-app", "postgres-temporal", "temporal", "temporal-ui", "ui"},
}
DATABASE_LOGINS = {
    "postgres-app": ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"),
    "postgres-temporal": ("TEMPORAL_DB_USER", "TEMPORAL_DB_PASSWORD", "TEMPORAL_DB_NAME"),
}


def _services(name: str) -> dict[str, Any]:
    document = yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))
    return {service: body or {} for service, body in (document.get("services") or {}).items()}


def _names(environment: list[str] | dict[str, str]) -> set[str]:
    if isinstance(environment, dict):
        return set(environment)
    return {entry.split("=", 1)[0] for entry in environment}


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_only_the_services_that_need_the_env_file_load_it(env: str) -> None:
    services = _services(f"docker-compose.{env}.yml")
    loaders = {name for name, body in services.items() if "env_file" in body}

    assert loaders == ENV_FILE_LOADERS[env]
    assert NAMED_SETTINGS_ONLY[env] <= set(services), "a listed service was renamed"
    for name in NAMED_SETTINGS_ONLY[env]:
        assert "env_file" not in services[name], name


def test_no_overlay_hands_a_service_the_env_file() -> None:
    """The overlays' services are third-party images that name their settings,
    and an overlay entry for a base service must not add the file back."""
    overlays = sorted(
        path.name
        for path in COMPOSE_DIR.glob("docker-compose.*.yml")
        if path.name not in ("docker-compose.dev.yml", "docker-compose.prod.yml")
    )
    assert overlays, "no overlay found next to the base files"
    for overlay in overlays:
        for name, body in _services(overlay).items():
            assert "env_file" not in body, (overlay, name)


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_the_databases_get_their_login_from_the_env_file(env: str) -> None:
    """The postgres image reads its login from POSTGRES_USER, POSTGRES_PASSWORD
    and POSTGRES_DB; the env files set nothing else it reads."""
    services = _services(f"docker-compose.{env}.yml")
    for name, (user, password, database) in DATABASE_LOGINS.items():
        assert services[name]["environment"] == {
            "POSTGRES_USER": f"${{{user}}}",
            "POSTGRES_PASSWORD": f"${{{password}}}",
            "POSTGRES_DB": f"${{{database}}}",
        }, name


def test_the_production_ui_gets_every_setting_its_start_script_reads() -> None:
    """security-headers.sh runs from the nginx image's entrypoint at every start
    and reads its settings from the environment. Each one is passed through by
    name, empty when the env file leaves it out, which the script reads as
    unset. HEGEMONY_SECURITY_HEADERS_FILE is left out: it is where the script
    writes, and the image fixes that to the path nginx.conf includes."""
    script = HEADERS_SCRIPT.read_text(encoding="utf-8")
    read = set(re.findall(r"\$\{(HEGEMONY_[A-Z0-9_]+)", script)) - {
        "HEGEMONY_SECURITY_HEADERS_FILE"
    }
    assert read >= {"HEGEMONY_KEYCLOAK_PUBLIC_ISSUER", "HEGEMONY_UI_CSP_ENFORCE"}, read

    environment = _services("docker-compose.prod.yml")["ui"]["environment"]

    assert _names(environment) == read
    for entry in environment:
        name, value = entry.split("=", 1)
        assert value == f"${{{name}:-}}", entry


#: The Keycloak client secret each service may keep from the shared env file.
OWN_CLIENT_SECRET = {
    "worker": "HEGEMONY_WORKER_CLIENT_SECRET",
    "scheduler": "HEGEMONY_SCHEDULER_CLIENT_SECRET",
}
CLIENT_SECRETS = set(OWN_CLIENT_SECRET.values())


def _values(environment: list[str] | dict[str, str]) -> dict[str, str | None]:
    if isinstance(environment, dict):
        return {name: value for name, value in environment.items()}
    return {
        entry.split("=", 1)[0]: (entry.split("=", 1)[1] if "=" in entry else None)
        for entry in environment
    }


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_each_service_keeps_only_its_own_client_secret(env: str) -> None:
    """The env file holds both secrets; every other service blanks what is not its own.

    So the worker cannot log in as the scheduler, and the other way around,
    even though both load the same file on one host.
    """
    services = _services(f"docker-compose.{env}.yml")
    for name in ENV_FILE_LOADERS[env]:
        values = _values(services[name].get("environment") or [])
        for secret in CLIENT_SECRETS - {OWN_CLIENT_SECRET.get(name)}:
            assert values.get(secret) == "", f"{env} {name} must set {secret}= (empty)"
        own = OWN_CLIENT_SECRET.get(name)
        if own:
            assert own not in values, f"{env} {name} must keep {own} from the env file"
