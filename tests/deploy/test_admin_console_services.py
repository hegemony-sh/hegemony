# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"


@pytest.mark.parametrize(
    ("overlay_name", "service", "port"),
    [
        ("docker-compose.openbao-internal.yml", "openbao", None),
        ("docker-compose.s3.yml", "objectstore", "9001"),
        ("docker-compose.registry.yml", "registry", None),
    ],
)
def test_the_console_port_is_published_by_the_relay_and_not_the_service(
    overlay_name: str, service: str, port: str | None
) -> None:
    """The relays exist so that the services themselves publish nothing.

    ``openbao`` declares ``expose`` and never ``ports``. ``objectstore`` must
    publish the S3 API -- devices need it -- but not 9001, whose login page takes
    the gateway's root credentials. Putting either port back on the service would
    publish it in production too, which is the whole thing these profiles avoid.
    """
    document = yaml.safe_load((COMPOSE_DIR / overlay_name).read_text(encoding="utf-8"))
    published = [str(entry) for entry in (document["services"][service].get("ports") or [])]

    if port is None:
        assert not published, (
            f"{service} now publishes {published}; the relay exists so that it does not"
        )
        return

    assert published, f"{service} should still publish its own API port"
    assert not any(f":{port}" in entry for entry in published), (
        f"{service} publishes {port} directly. That is the admin console, and a port "
        "here is published in every environment that includes this overlay -- which is "
        "what the profiled relay exists to avoid."
    )


@pytest.mark.parametrize("service", ["openbao-ui", "openbao-token"])
def test_on_demand_openbao_services_never_start_on_their_own(service: str) -> None:
    """Profiled and ``restart: "no"``, exactly as temporal-ui is, and for one reason.

    A console or an admin-token minter that the daemon resurrects at the next boot
    is a console nobody closed. The profile keeps ``up`` from starting it in any
    environment, and the restart policy keeps the daemon from bringing it back.
    """
    overlay = COMPOSE_DIR / "docker-compose.openbao-internal.yml"
    definition = yaml.safe_load(overlay.read_text(encoding="utf-8"))["services"][service]

    assert definition.get("profiles"), f"{service} must be profiled so `up` never starts it"
    assert definition.get("restart") == "no", (
        f'{service} must declare restart: "no" -- the daemon must not resurrect it'
    )


def test_the_openbao_token_service_reads_only_the_api_approle_credentials() -> None:
    """The token comes from an AppRole login, and that is not a free choice.

    The obvious design -- mint a root token from the recovery keys -- was built and
    does not work: since OpenBao 2.6.0 ``bao operator generate-root`` calls the
    *authenticated* ``/sys/generate-root-token`` endpoint, so a ceremony holding only
    the recovery keys answers ``403 permission denied``. What is left is the
    ``hegemony-api`` AppRole, whose credentials openbao-init writes to the shared
    creds volume.

    Two things must hold for that to keep working, and neither is self-evident from
    the service definition: it reads those credentials read-only (this container has
    no business rewriting a credential api and worker depend on), and it waits for
    openbao-init rather than openbao, because the files do not exist until bootstrap
    has provisioned them -- gating on the server alone would race a cold start and
    fail with a missing-credentials error that looks like a broken volume.
    """
    overlay = COMPOSE_DIR / "docker-compose.openbao-internal.yml"
    service = yaml.safe_load(overlay.read_text(encoding="utf-8"))["services"]["openbao-token"]

    mounts = [str(volume) for volume in service["volumes"]]
    assert "openbao-creds:/run/secrets:ro" in mounts, (
        "openbao-token must mount the AppRole credentials read-only"
    )
    assert not any("openbao-recovery" in mount for mount in mounts), (
        "openbao-token must not mount the recovery keys: the generate-root ceremony "
        "they exist for cannot work here, and holding them buys nothing"
    )
    assert service["depends_on"]["openbao-init"]["condition"] == "service_healthy", (
        "openbao-token must wait for openbao-init; the credentials it reads do not "
        "exist until bootstrap has written them"
    )


def test_the_openbao_ui_is_enabled_for_dev_but_not_production() -> None:
    """``ui = false`` holds in config.hcl; only the dev and demo overlays override it.

    Enabling the UI by editing config.hcl would turn it on in production too, where
    the file's own comment says it is only attack surface. BAO_UI is OpenBao's
    documented override, which is what lets the environments diverge.

    The dev override lives in docker-compose.openbao-internal-dev.yml, which the
    launchers add to the openbao-internal overlay in dev only. Neither base file
    may carry it: an ``openbao`` entry in docker-compose.dev.yml declared a service
    with no image in every dev stack without the overlay, and none of them rendered.
    The overlay itself must not either, since production loads it unchanged.
    """
    config = (REPO_ROOT / "deploy" / "openbao" / "config.hcl").read_text(encoding="utf-8")
    assert "ui = false" in config, (
        "config.hcl no longer disables the UI; production would now serve it"
    )

    dev_ui = COMPOSE_DIR / "docker-compose.openbao-internal-dev.yml"
    document = yaml.safe_load(dev_ui.read_text(encoding="utf-8"))
    assert document["services"]["openbao"]["environment"].get("BAO_UI") == "true", (
        f"{dev_ui.name} should enable the UI via BAO_UI"
    )

    for name in (
        "docker-compose.dev.yml",
        "docker-compose.prod.yml",
        "docker-compose.openbao-internal.yml",
    ):
        document = yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))
        environment = document["services"].get("openbao", {}).get("environment") or {}
        assert "BAO_UI" not in environment, (
            f"{name} sets BAO_UI; the UI belongs in {dev_ui.name} and nowhere production loads"
        )


def test_the_dev_ui_file_only_sets_the_ui() -> None:
    """The file is dev settings for the overlay's service, never a service of its own.

    It is applied only on top of docker-compose.openbao-internal.yml, which is what
    gives ``openbao`` its image. Anything beyond the one variable would be dev-only
    behaviour of the secret store that nobody reviews as such, and an image here
    would be a second definition of the service.
    """
    dev_ui = COMPOSE_DIR / "docker-compose.openbao-internal-dev.yml"
    document = yaml.safe_load(dev_ui.read_text(encoding="utf-8"))

    assert document == {"services": {"openbao": {"environment": {"BAO_UI": "true"}}}}
