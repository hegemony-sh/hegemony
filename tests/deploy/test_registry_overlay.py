# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform registry overlay runs zot on bearer tokens the API signs.

zot authenticates every request itself, by a token signed with a key only
the API holds, so what the overlay has to get right is the handshake: zot
takes bearer tokens only and sends clients to the API's token endpoint; it
verifies them with the public key the API writes into a volume the two
share; the signing key reaches the API and nothing else; zot publishes no
host port and has no web page; and the sandbox daemon is told the registry
speaks plain HTTP. These tests hold the files to that, and keep the
launchers, the licence list, the API image and the UI's nginx in step.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

import yaml

from hegemony_registry.services.registry_tokens import REGISTRY_SERVICE

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
OVERLAY = COMPOSE_DIR / "docker-compose.registry.yml"
TOKEN_VOLUME = "registry-token-key"
ZOT_KEY_DIR = "/etc/zot/token"
API_KEY_DIR = "/var/lib/hegemony/registry-token"


def _overlay() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))


def _default(placeholder: str) -> str:
    """The default of a ``${NAME:-default}`` compose placeholder."""
    match = re.fullmatch(r"\$\{[A-Z0-9_]+:-(.+)\}", placeholder)
    assert match, placeholder
    return match.group(1)


def _zot_config() -> dict:
    """The inline zot configuration with every placeholder at its default, parsed."""
    text = _overlay()["configs"]["registry_zot_config"]["content"]
    text = re.sub(r"\$\{[A-Z0-9_]+:-([^}]*)\}", r"\1", text)
    text = re.sub(r"\$\{[A-Z0-9_]+:\?[^}]*\}", "required", text)
    return json.loads(text)


def test_the_overlay_is_zot_the_daemon_the_api_and_the_worker() -> None:
    """No proxy, no console, no private network: zot and the services that use it,
    plus the services the signing key is blanked for."""
    overlay = _overlay()
    assert set(overlay["services"]) == {
        "registry",
        "dind",
        "api",
        "worker",
        "scheduler",
        "migrate",
        "ui",
    }
    assert "networks" not in overlay
    assert set(overlay["volumes"]) == {"registry-meta", TOKEN_VOLUME}
    text = OVERLAY.read_text(encoding="utf-8")
    for gone in ("registry-proxy", "registry-ui", "registry-internal", "Caddyfile", "PROXY_SECRET"):
        assert gone not in text, gone
    assert not (COMPOSE_DIR / "registry").exists(), "the proxy's configuration directory is gone"
    assert not any("profiles" in service for service in overlay["services"].values())


def test_zot_serves_under_the_registry_host_alias_and_publishes_no_port() -> None:
    overlay = _overlay()
    registry = overlay["services"]["registry"]
    assert "ports" not in registry, "the registry is for the sandbox daemon and the worker only"
    assert registry["networks"] == {
        "default": {"aliases": ["${HEGEMONY_REGISTRY_HOST:-registry.hegemony.internal}"]}
    }
    http = _zot_config()["http"]
    assert http["address"] == "0.0.0.0"
    assert http["port"] == "80", "image references carry no port, so zot answers on 80"
    # zot starts after the API, which creates its bucket and writes its key.
    assert registry["depends_on"] == {"api": {"condition": "service_healthy"}}


def test_zot_takes_bearer_tokens_from_the_api_token_endpoint() -> None:
    config = _zot_config()
    assert config["http"]["auth"] == {
        "bearer": {
            "realm": "http://api:8000/registry/token",
            "service": REGISTRY_SERVICE,
            "cert": f"{ZOT_KEY_DIR}/public.pem",
        }
    }
    raw = _overlay()["configs"]["registry_zot_config"]["content"]
    assert '"realm": "${HEGEMONY_REGISTRY_TOKEN_REALM:-http://api:8000/registry/token}"' in raw
    assert "htpasswd" not in raw and "openid" not in raw, "bearer is the only authentication"
    # No web page: it cannot log in with bearer tokens, and the Container
    # Images pages are the way to browse. The search extension stays, as
    # what those pages read.
    assert config["extensions"] == {"search": {"enable": True}}


def test_the_public_key_travels_through_a_volume_the_api_writes_and_zot_reads() -> None:
    overlay = _overlay()
    registry = overlay["services"]["registry"]
    api = overlay["services"]["api"]
    assert f"{TOKEN_VOLUME}:{ZOT_KEY_DIR}:ro" in registry["volumes"]
    assert f"{TOKEN_VOLUME}:{API_KEY_DIR}" in api["volumes"]
    assert f"HEGEMONY_REGISTRY_TOKEN_PUBLIC_KEY_PATH={API_KEY_DIR}/public.pem" in api["environment"]
    cert = _zot_config()["http"]["auth"]["bearer"]["cert"]
    assert Path(cert).name == "public.pem", "the API writes public.pem; zot must read that name"
    # The API runs as a non-root user; the image prepares the directory so the
    # named volume is that user's on first use.
    dockerfile = (COMPOSE_DIR / "Dockerfile.api").read_text(encoding="utf-8")
    assert f"install -d -o appuser -g appuser {API_KEY_DIR}" in dockerfile
    assert dockerfile.index("install -d -o appuser") < dockerfile.index("USER appuser")


def test_the_signing_key_is_the_apis_alone() -> None:
    overlay = _overlay()
    api_env = overlay["services"]["api"]["environment"]
    (key,) = [e for e in api_env if e.startswith("HEGEMONY_REGISTRY_TOKEN_KEY=")]
    assert ":?" in key, "the key must be required, not defaulted"
    assert "openssl rand -hex 32" in key
    worker = overlay["services"]["worker"]
    token_entries = [e for e in worker["environment"] if e.startswith("HEGEMONY_REGISTRY_TOKEN_")]
    assert token_entries == ["HEGEMONY_REGISTRY_TOKEN_KEY="], (
        "the worker gets the key blanked and never the public key path"
    )
    assert "volumes" not in worker
    # zot's image has no shell for a health probe, so the worker waits only
    # for the container to exist.
    assert worker["depends_on"] == {"registry": {"condition": "service_started"}}


def test_every_env_file_reader_but_the_api_gets_the_signing_key_blanked() -> None:
    """The services that load the env file, where operators keep the key with
    the other secrets, get it overridden with an empty value, the api alone
    excepted: whoever holds the key signs tokens for any repository, and the
    worker runs plugin code."""
    overlay = _overlay()["services"]
    for base in ("docker-compose.dev.yml", "docker-compose.prod.yml"):
        services = yaml.safe_load((COMPOSE_DIR / base).read_text(encoding="utf-8"))["services"]
        readers = {name for name, body in services.items() if (body or {}).get("env_file")}
        assert "api" in readers and "worker" in readers, base
        for name in readers - {"api"}:
            environment = (overlay.get(name) or {}).get("environment") or []
            assert "HEGEMONY_REGISTRY_TOKEN_KEY=" in environment, (base, name)


def test_the_api_and_the_worker_learn_the_same_registry() -> None:
    overlay = _overlay()
    api_env = overlay["services"]["api"]["environment"]
    worker_env = overlay["services"]["worker"]["environment"]
    for entry in (
        "HEGEMONY_REGISTRY_HOST=${HEGEMONY_REGISTRY_HOST:-registry.hegemony.internal}",
        "HEGEMONY_REGISTRY_URL=${HEGEMONY_REGISTRY_URL:-http://registry.hegemony.internal}",
    ):
        assert entry in api_env, entry
    # The worker learns the registry and its URL from the API with each step's
    # access; the host name alone names a build kept in the sandbox.
    assert "HEGEMONY_REGISTRY_HOST=${HEGEMONY_REGISTRY_HOST:-registry.hegemony.internal}" in (
        worker_env
    )
    assert not any(
        e.startswith(("HEGEMONY_REGISTRY_ENABLED=", "HEGEMONY_REGISTRY_URL=")) for e in worker_env
    )
    assert "HEGEMONY_REGISTRY_BUCKET=${HEGEMONY_REGISTRY_BUCKET:-hegemony-registry}" in api_env
    # No switch in the environment: a platform admin turns the extension on.
    assert not any(e.startswith("HEGEMONY_REGISTRY_ENABLED=") for e in api_env)
    # The API reaches zot like the worker does, by the alias; no second address.
    assert not any(e.startswith("HEGEMONY_REGISTRY_BACKEND_URL=") for e in api_env)


def test_zot_accepts_the_manifests_the_sandbox_daemon_pushes() -> None:
    """The classic image store (Docker 28, or Docker 29 on data that predates 29)
    pushes Docker-format manifests; zot refuses them with 415 unless its
    docker2s2 compatibility is on, and then no step could store a copy."""
    assert _zot_config()["http"]["compat"] == ["docker2s2"]


def test_the_sandbox_daemon_learns_the_plain_http_registry() -> None:
    overlay = _overlay()
    dind = overlay["services"]["dind"]
    assert dind["configs"] == [
        {"source": "registry_daemon_json", "target": "/etc/docker/daemon.json"}
    ]
    daemon_json = overlay["configs"]["registry_daemon_json"]["content"]
    assert '"insecure-registries"' in daemon_json
    assert "${HEGEMONY_REGISTRY_HOST:-registry.hegemony.internal}" in daemon_json
    # The dind overlay sets the daemon's flags; daemon.json may not repeat one.
    dind_overlay = yaml.safe_load((COMPOSE_DIR / "docker-compose.dind.yml").read_text())
    flags = " ".join(dind_overlay["services"]["dind"]["command"])
    assert "insecure-registry" not in flags


def test_zot_stores_in_the_bucket_the_api_creates_without_dedupe() -> None:
    config = _zot_config()
    storage = config["storage"]
    assert storage["dedupe"] is False
    assert storage["storageDriver"]["name"] == "s3"
    assert storage["storageDriver"]["bucket"] == "hegemony-registry"
    assert storage["storageDriver"]["regionendpoint"] == "http://objectstore:9000"
    assert storage["storageDriver"]["forcepathstyle"] is True
    raw = _overlay()["configs"]["registry_zot_config"]["content"]
    assert '"bucket": "${HEGEMONY_REGISTRY_BUCKET:-hegemony-registry}"' in raw
    assert '"regionendpoint": "${HEGEMONY_S3_ENDPOINT_URL:-http://objectstore:9000}"' in raw
    # zot deletes no tag on its own (the registry extension's cleanup does):
    # no retention policy, so only untagged manifests go, a day after they
    # lost their last tag.
    assert storage["retention"] == {"dryRun": False, "delay": "24h"}
    assert storage["gc"] is True


def test_zot_stores_under_its_own_key_else_the_platforms() -> None:
    """HEGEMONY_REGISTRY_ZOT_S3_* when set (on the bundled gateway an account that
    reaches only the registry's bucket), the platform's HEGEMONY_S3_* key
    otherwise, which a deployment always has."""
    raw = _overlay()["configs"]["registry_zot_config"]["content"]
    assert (
        '"accesskey": "${HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID:-${HEGEMONY_S3_ACCESS_KEY_ID:?'
        in raw
    )
    assert (
        '"secretkey": "${HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY:-'
        "${HEGEMONY_S3_SECRET_ACCESS_KEY:?" in raw
    )


def test_the_pinned_subnets_of_the_overlays_do_not_overlap() -> None:
    """Every overlay that pins a subnet picks its own; two colliding would not start."""
    subnets: dict[str, ipaddress.IPv4Network | ipaddress.IPv6Network] = {}
    for path in sorted(COMPOSE_DIR.glob("docker-compose.*.yml")):
        for network, body in (yaml.safe_load(path.read_text()) or {}).get("networks", {}).items():
            for entry in ((body or {}).get("ipam") or {}).get("config", []):
                if "subnet" in entry:
                    subnets[f"{path.name}:{network}"] = ipaddress.ip_network(
                        _default(entry["subnet"])
                    )
    assert subnets, "the dind and openbao overlays pin subnets"
    names = sorted(subnets)
    for index, left in enumerate(names):
        for right in names[index + 1 :]:
            if subnets[left].version == subnets[right].version:
                assert not subnets[left].overlaps(subnets[right]), (left, right)


def test_the_launchers_know_the_overlay() -> None:
    dc = (COMPOSE_DIR / "dc.sh").read_text(encoding="utf-8")
    assert 'registry) FILES="$FILES -f ./docker-compose.registry.yml" ;;' in dc
    taskfile = (COMPOSE_DIR / "Taskfile.yml").read_text(encoding="utf-8")
    valid = re.search(r'VALID_OVERLAYS="([^"]+)"', taskfile)
    assert valid and "registry" in valid.group(1).split()
    assert "registry-ui" not in taskfile and "registry:ui" not in taskfile, (
        "the console went with the proxy; the Container Images pages browse the registry"
    )


def test_the_ui_hides_the_token_endpoint_from_the_public_path() -> None:
    nginx = (REPO_ROOT / "apps" / "ui" / "nginx.conf").read_text(encoding="utf-8")
    block = re.search(r"location = /api/registry/token \{\s*return 404;\s*\}", nginx)
    assert block, "nginx must answer 404 for the token endpoint"
    assert nginx.index("location = /api/registry/token") < nginx.index("location /api/ {")
    assert "registry/authorize" not in nginx


def test_the_images_are_on_the_licence_list() -> None:
    allowed = (REPO_ROOT / "deploy" / ".images-allowed.txt").read_text(encoding="utf-8")
    images = {
        service["image"].split(":")[0]
        for service in _overlay()["services"].values()
        if "image" in service
    }
    assert images == {"ghcr.io/project-zot/zot"}
    for image in images:
        assert re.search(rf"^{re.escape(image)} \|", allowed, re.M), image
