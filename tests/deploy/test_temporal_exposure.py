# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static assertions that the Temporal console stays closed.

The Temporal Web UI is a full admin console with no authentication and no
per-organization scoping: the platform runs a single namespace and
``temporalio/auto-setup`` ships no authorizer plugin, so whoever reaches it
reads every organization's workflow payloads and can terminate, signal or reset
their runs.

It used to start with every stack and publish a host port, and the ``https``
overlay proxied it on ``0.0.0.0:5445`` through a Caddy vhost with no
``basic_auth``, no ``forward_auth`` and no allow-list — silently defeating the
``127.0.0.1`` default the base compose files set. It is now profile-gated,
loopback-pinned, and not proxied at all.

None of that lives in code a unit test would reach: it lives in compose files, a
Caddyfile and env templates, where one later edit can quietly undo it. So these
tests read those files and assert the posture directly, in the style of
``test_openbao_hardening.py``.

They cannot check that a running stack behaves this way; see
docs/operations/temporal-admin-access.md for the operator pre-flight.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"

SERVICE = "temporal-ui"
PROFILE = "temporal-ui"

# The two files that define the service; every other compose file is an overlay.
BASE_FILES = ("docker-compose.dev.yml", "docker-compose.prod.yml")

# Everything a deployer copies from. A knob deleted from the compose files but
# left here would read as supported configuration.
SHIPPED_ENV_FILES = (".env.dev.example", ".env.prod.example")

# The bind-address indirection that used to widen these publishes. Deleting the
# variables is the fix — a default of 127.0.0.1 is only a default.
BIND_ADDRESS_KNOBS = (
    "TEMPORAL_UI_BIND_ADDRESS",
    "TEMPORAL_BIND_ADDRESS",
    "POSTGRES_TEMPORAL_BIND_ADDRESS",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _services(name: str) -> dict:
    return yaml.safe_load(_read(COMPOSE_DIR / name)).get("services", {})


def _compose_files() -> list[Path]:
    return sorted(COMPOSE_DIR.glob("docker-compose.*.yml"))


# --- the console itself -------------------------------------------------------------


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_console_is_profile_gated(compose_file: str) -> None:
    """A plain `up` must not create the console.

    Naming the service explicitly (``run --rm --service-ports temporal-ui``)
    auto-enables its profile, so the gate costs an admin nothing and costs a
    routine deployment the whole exposure.
    """
    service = _services(compose_file)[SERVICE]
    assert service.get("profiles") == [PROFILE], (
        f"{compose_file}: {SERVICE} must sit behind the {PROFILE!r} profile"
    )


@pytest.mark.parametrize("compose_file", BASE_FILES)
def test_console_binds_loopback_with_no_indirection(compose_file: str) -> None:
    """The literal, not a variable: a widening knob is the thing being removed."""
    for mapping in _services(compose_file)[SERVICE].get("ports", []):
        assert str(mapping).startswith("127.0.0.1:"), (
            f"{compose_file}: {SERVICE} publishes {mapping!r}; it must bind the literal "
            "127.0.0.1 so no environment variable can widen it"
        )


def test_no_compose_file_reintroduces_a_bind_address_knob() -> None:
    """Swept across every compose file, not just the two that define the service.

    An overlay can add a `ports:` entry to a service the base file defines, so
    checking only the base files would miss a knob reintroduced in an overlay --
    which is exactly how the https overlay came to publish the console on every
    interface while the base files looked correct.
    """
    offenders = {
        path.name: knob
        for path in _compose_files()
        for knob in BIND_ADDRESS_KNOBS
        if knob in _read(path)
    }
    assert not offenders, (
        f"compose files reference removed bind-address knobs: {offenders}. "
        "Temporal's host publishes are pinned to 127.0.0.1 on purpose."
    )


@pytest.mark.parametrize("env_file", SHIPPED_ENV_FILES)
def test_shipped_env_files_offer_no_bind_address_knob(env_file: str) -> None:
    """A deployer's .env starts as a copy of one of these.

    The compose files ignore these variables now, so an entry left here would be
    a documented-looking way to widen a bind that silently does nothing -- or,
    worse, an invitation to wire it back up.
    """
    text = _read(COMPOSE_DIR / env_file)
    for knob in BIND_ADDRESS_KNOBS:
        assert knob not in text, (
            f"{env_file} still offers {knob}; the compose files ignore it, so leaving it "
            "here reads as a supported way to widen the bind"
        )


@pytest.mark.parametrize("env_file", SHIPPED_ENV_FILES)
def test_shipped_env_files_never_preset_compose_profiles(env_file: str) -> None:
    """The one line that would undo the profile gate everywhere, silently.

    Compose honours ``COMPOSE_*`` variables read from ``--env-file``, so a single
    ``COMPOSE_PROFILES=temporal-ui`` in someone's ``.env.prod`` re-enables the
    console on every ``up`` — permanently, and with no other signal. Shipping a
    template that contains it is how that would spread.
    """
    assert "COMPOSE_PROFILES" not in _read(COMPOSE_DIR / env_file), (
        f"{env_file} must not preset COMPOSE_PROFILES; it would re-enable profiled "
        "services on every `up`"
    )


@pytest.mark.parametrize("env_file", SHIPPED_ENV_FILES)
def test_shipped_env_files_offer_no_console_link_settings(env_file: str) -> None:
    """The settings behind the removed run-detail deep link are gone for good."""
    text = _read(COMPOSE_DIR / env_file)
    for setting in ("HEGEMONY_TEMPORAL_UI_PUBLIC_URL", "HEGEMONY_TEMPORAL_UI_PATH_PREFIX"):
        assert setting not in text, (
            f"{env_file} still sets {setting}; the setting no longer exists and the app "
            "does not link to the console"
        )


# --- the HTTPS overlay --------------------------------------------------------------


def test_https_overlay_does_not_proxy_the_console() -> None:
    """The vhost that put an unauthenticated console on every interface.

    The surviving UI and Keycloak vhosts front services that authenticate their
    own users, which is why they keep the ``0.0.0.0`` bind default that this one
    must never regain.
    """
    caddyfile = _read(COMPOSE_DIR / "https" / "Caddyfile")
    assert "temporal" not in caddyfile.lower(), (
        "https/Caddyfile must not proxy the Temporal console; it authenticates nobody"
    )

    overlay = _read(COMPOSE_DIR / "docker-compose.https.yml")
    assert "HTTPS_TEMPORAL" not in overlay
    assert "temporal-ui" not in overlay

    published = _services("docker-compose.https.yml")["https-proxy"]["ports"]
    assert not [p for p in published if "5445" in str(p)], (
        f"the https overlay still publishes the Temporal vhost port: {published}"
    )


# --- the Temporal server and its database -------------------------------------------


@pytest.mark.parametrize("service", ("temporal", "postgres-temporal"))
def test_prod_keeps_temporal_internal(service: str) -> None:
    """In prod these reach only the Docker network, as they always have."""
    definition = _services("docker-compose.prod.yml")[service]
    assert "ports" not in definition, (
        f"prod {service!r} must be `expose`d, never published to the host"
    )
    assert definition["expose"]


# --- the operator path --------------------------------------------------------------


def test_taskfile_offers_the_documented_admin_path() -> None:
    """The runbook's commands must exist, and teardown must reach the console.

    ``prod:exec`` is what makes the in-container ``tctl`` recipes runnable
    outside dev (the demo has its own ``compose.sh``), and ``--profile`` on the teardown paths is what
    removes a console someone started by hand. No ``up`` path passes it: a
    routine ``up -d`` must not kill an admin's session.
    """
    taskfile = _read(COMPOSE_DIR / "Taskfile.yml")
    document = yaml.safe_load(taskfile)
    tasks_yaml = document["tasks"]
    for task in (
        "temporal:ui:dev",
        "temporal:ui:prod",
        "prod:exec",
    ):
        assert task in tasks_yaml, f"Taskfile.yml is missing the {task!r} task"

    # One task per stack, and no defaulting variant: a task that fell back to
    # dev would open the wrong stack's console on a production host.
    assert "temporal:ui" not in tasks_yaml, (
        "an ENV-defaulting temporal:ui task is a footgun; keep one task per stack"
    )

    # The teardown tasks pass one shared variable rather than a literal flag, so
    # that a newly added console cannot be picked up by some of them and missed by
    # others. Check both halves: the variable names this profile, and every
    # teardown path actually uses the variable.
    on_demand = document["vars"]["ON_DEMAND_PROFILES"]
    assert f"--profile {PROFILE}" in on_demand, (
        f"ON_DEMAND_PROFILES must name {PROFILE}, or teardown stops removing the console"
    )

    for name in ("dev:down", "dev:reset", "prod:down", "prod:reset"):
        rendered = yaml.safe_dump(tasks_yaml[name])
        assert "ON_DEMAND_PROFILES" in rendered or f"--profile {PROFILE}" in rendered, (
            f"{name} must pass the on-demand profiles so teardown also removes the console"
        )


def test_console_tasks_read_the_port_from_the_env_file() -> None:
    """The advertised address must match what Compose actually publishes.

    `${TEMPORAL_UI_PORT}` inside a task's echo expands from the Task process
    environment, while Compose reads the value from the env file it was handed.
    A stack that moved the port would then be advertised at an address nothing
    is listening on, which is worse than printing no port at all.
    """
    tasks_yaml = yaml.safe_load(_read(COMPOSE_DIR / "Taskfile.yml"))["tasks"]
    helper = yaml.safe_dump(tasks_yaml["_temporal_ui"])
    assert "PORT_ENV_FILE" in helper and "TEMPORAL_UI_PORT" in helper, (
        "_temporal_ui must derive the advertised port from the selected env file"
    )
    assert "${TEMPORAL_UI_PORT" not in helper, (
        "shell-expanding TEMPORAL_UI_PORT reads the Task environment, not the env file"
    )
    for name in ("temporal:ui:dev", "temporal:ui:prod"):
        assert "PORT_ENV_FILE" in yaml.safe_dump(tasks_yaml[name]), (
            f"{name} must tell _temporal_ui which env file holds its port"
        )
