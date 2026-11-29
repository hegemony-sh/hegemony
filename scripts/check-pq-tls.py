#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Check that TLS uses the hybrid post-quantum key exchange.

    python3 scripts/check-pq-tls.py --proxy
    python3 scripts/check-pq-tls.py --client-image hegemony-api:test

``X25519MLKEM768`` combines the classical X25519 with ML-KEM-768 (FIPS 203),
so a recorded session stays secret unless both are broken.

``--proxy`` starts the HTTPS overlay's Caddy, the image
``docker-compose.https.yml`` pins with the real Caddyfile, and connects to both
of its sites twice: offering only ``X25519MLKEM768``, which succeeds only if
Caddy accepts the hybrid group, and offering only ``X25519``, so a client
without it still gets in.

``--client-image`` runs an image's Python against a Caddy that accepts only
``X25519MLKEM768``, so the handshake succeeds only if the image's TLS client
offers it. Every HTTP client the platform uses (httpx, aiohttp, requests,
boto3) goes through Python's ``ssl`` module. The same Caddy refusing a client
that offers only ``X25519`` shows it really is that strict.

The client that can offer a single group is curl from the nginx image the
production UI image is built on (``Dockerfile.ui.prod``), whose OpenSSL is 3.5
or later. Python's ``ssl`` module cannot choose groups before Python 3.15.

Stdlib only, so CI runs it without installing the project. Containers and the
network are named per run: the self-hosted runners share one Docker daemon.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HTTPS_OVERLAY = REPO_ROOT / "deploy" / "compose" / "docker-compose.https.yml"
CADDYFILE = REPO_ROOT / "deploy" / "compose" / "https" / "Caddyfile"
UI_DOCKERFILE = REPO_ROOT / "deploy" / "compose" / "Dockerfile.ui.prod"

HYBRID_GROUP = "X25519MLKEM768"
CLASSICAL_GROUP = "X25519"
SERVER_NAME = "pq-tls-check"
# The ports the HTTPS overlay serves the UI and Keycloak on by default.
PROXY_PORTS = (5443, 5444)
STRICT_PORT = 8443

#: A Caddy that completes a handshake only over the hybrid group.
STRICT_CADDYFILE = f"""{{
	admin off
	auto_https disable_redirects
}}

https://{SERVER_NAME}:{STRICT_PORT} {{
	tls internal {{
		curves {HYBRID_GROUP.lower()}
	}}
	respond "ok"
}}
"""

#: Run with the image's own Python. The certificate is Caddy's internal CA's,
#: and what is checked is the key exchange, so it is not verified.
PYTHON_CLIENT = """
import socket, ssl, sys
host, port = sys.argv[1], int(sys.argv[2])
context = ssl.create_default_context()
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
with socket.create_connection((host, port), timeout=10) as raw:
    with context.wrap_socket(raw, server_hostname=host) as tls:
        print(tls.version(), ssl.OPENSSL_VERSION)
"""


def proxy_image() -> str:
    """The Caddy image the HTTPS overlay runs."""
    match = re.search(
        r"^  https-proxy:\n(?:    .*\n)*?    image: (\S+)$",
        HTTPS_OVERLAY.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        raise SystemExit(f"no https-proxy image in {HTTPS_OVERLAY}")
    return match.group(1)


def curl_image() -> str:
    """The nginx image the production UI image is built on."""
    images = re.findall(r"^FROM (nginx:\S+)", UI_DOCKERFILE.read_text(encoding="utf-8"), re.M)
    if len(images) != 1:
        raise SystemExit(f"expected one nginx stage in {UI_DOCKERFILE}, found {images}")
    return images[0]


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True)


def _curl(image: str, network: str, group: str, port: int) -> bool:
    """Whether a handshake that offers only ``group`` completes."""
    result = _docker(
        "run",
        "--rm",
        "--network",
        network,
        "--entrypoint",
        "curl",
        image,
        "-sS",
        "--insecure",
        "--max-time",
        "10",
        "--curves",
        group,
        "-o",
        "/dev/null",
        f"https://{SERVER_NAME}:{port}/",
        check=False,
    )
    # Any HTTP status means the handshake completed; with no upstream behind
    # it, the proxy answers 502.
    return result.returncode == 0


class _Caddy:
    """A Caddy container on a network of its own, removed on exit."""

    def __init__(self, image: str, caddyfile: Path, env: dict[str, str]) -> None:
        run = uuid.uuid4().hex[:12]
        self.network = f"pq-tls-{run}"
        self.container = f"pq-tls-caddy-{run}"
        self.image = image
        self.caddyfile = caddyfile
        self.env = env

    def __enter__(self) -> _Caddy:
        _docker("network", "create", self.network)
        env_args = [arg for name, value in self.env.items() for arg in ("-e", f"{name}={value}")]
        _docker(
            "run",
            "-d",
            "--name",
            self.container,
            "--network",
            self.network,
            "--network-alias",
            SERVER_NAME,
            "-v",
            f"{self.caddyfile}:/etc/caddy/Caddyfile:ro",
            *env_args,
            self.image,
        )
        return self

    def __exit__(self, *_exc: object) -> None:
        _docker("rm", "-f", self.container, check=False)
        _docker("network", "rm", self.network, check=False)

    def wait_until_serving(self, client_image: str, group: str, port: int) -> None:
        deadline = time.monotonic() + 60
        while not _curl(client_image, self.network, group, port):
            if time.monotonic() > deadline:
                logs = _docker("logs", self.container, check=False)
                raise SystemExit(f"Caddy did not serve on {port}:\n{logs.stdout}{logs.stderr}")
            time.sleep(1)


def check_proxy() -> list[str]:
    """Return what is wrong with the HTTPS overlay's key exchange."""
    image, client = proxy_image(), curl_image()
    print(f"HTTPS overlay: {image}, client curl from {client}")
    env = {
        "HEGEMONY_HTTPS_UI_HOST": SERVER_NAME,
        "HEGEMONY_HTTPS_KEYCLOAK_HOST": SERVER_NAME,
        "HTTPS_UI_PORT": str(PROXY_PORTS[0]),
        "HTTPS_KEYCLOAK_PORT": str(PROXY_PORTS[1]),
        # Nothing listens there; the handshake comes before the proxying.
        "HEGEMONY_HTTPS_UI_UPSTREAM": "127.0.0.1:9",
        "HEGEMONY_HTTPS_KEYCLOAK_UPSTREAM": "127.0.0.1:9",
    }
    problems: list[str] = []
    with _Caddy(image, CADDYFILE, env) as caddy:
        caddy.wait_until_serving(client, CLASSICAL_GROUP, PROXY_PORTS[0])
        for port in PROXY_PORTS:
            for group in (HYBRID_GROUP, CLASSICAL_GROUP):
                if _curl(client, caddy.network, group, port):
                    print(f"✓ port {port} completes a handshake over {group}")
                else:
                    problems.append(f"port {port} refuses a client that offers only {group}")
    return problems


def check_clients(images: list[str]) -> list[str]:
    """Return what is wrong with each image's Python TLS client."""
    client = curl_image()
    problems: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        caddyfile = Path(tmp) / "Caddyfile"
        caddyfile.write_text(STRICT_CADDYFILE, encoding="utf-8")
        caddyfile.chmod(0o644)  # read by the container's user
        Path(tmp).chmod(0o755)
        with _Caddy(proxy_image(), caddyfile, {}) as caddy:
            caddy.wait_until_serving(client, HYBRID_GROUP, STRICT_PORT)
            if _curl(client, caddy.network, CLASSICAL_GROUP, STRICT_PORT):
                return [f"the strict server accepted {CLASSICAL_GROUP}, so it proves nothing"]
            print(f"✓ the strict server refuses {CLASSICAL_GROUP} and accepts {HYBRID_GROUP}")
            for image in images:
                result = _docker(
                    "run",
                    "--rm",
                    "--network",
                    caddy.network,
                    "--entrypoint",
                    "python",
                    image,
                    "-c",
                    PYTHON_CLIENT,
                    SERVER_NAME,
                    str(STRICT_PORT),
                    check=False,
                )
                if result.returncode == 0:
                    print(f"✓ {image}: {HYBRID_GROUP} ({result.stdout.strip()})")
                else:
                    error = (result.stderr.strip().splitlines() or ["no output"])[-1]
                    problems.append(f"{image}: no handshake over {HYBRID_GROUP}: {error}")
    return problems


def main() -> int:
    """Run the requested checks; return the exit status."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--proxy", action="store_true", help="check the HTTPS overlay's Caddy as a server"
    )
    parser.add_argument(
        "--client-image",
        action="append",
        default=[],
        help="an image whose Python TLS client to check (repeatable)",
    )
    args = parser.parse_args()
    if not args.proxy and not args.client_image:
        parser.error("give --proxy, --client-image IMAGE, or both")

    problems: list[str] = []
    if args.proxy:
        problems += check_proxy()
    if args.client_image:
        problems += check_clients(args.client_image)
    for problem in problems:
        print(f"✗ {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
