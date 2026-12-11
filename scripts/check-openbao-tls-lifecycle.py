#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Watch the bundled OpenBao's certificate renew and reload, live, with Docker.

    python3 scripts/check-openbao-tls-lifecycle.py

Starts ``openbao-prep``, ``openbao`` and ``openbao-certs`` from the real
``docker-compose.openbao-internal.yml`` with the lifetimes shortened: a one-day
certificate, a two-day renewal window and a 20-second check interval, so the
renewer finds the certificate due on every check. ``config.hcl`` is unchanged,
so OpenBao reloads exactly as in production: by polling, once a minute.

It then checks, from a client on OpenBao's network that trusts only ``ca.crt``:

* the served certificate verifies against the CA, for the name ``openbao``;
* the served certificate changes, twice, while the CA stays the same, so a
  renewal reaches the running server and clients keep trusting it;
* ``openbao`` was never restarted to get there;
* the CA key is in its own volume and not in the TLS volume;
* ``openbao-certs`` warns, in its log and through its healthcheck command, about
  a certificate that expires within the warning window.

Stdlib only, so CI runs it without installing the project. The compose project,
and so every container, volume and network, is named per run, and the network
gets a random subnet: the self-hosted runners share one Docker daemon.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
OVERLAY = COMPOSE_DIR / "docker-compose.openbao-internal.yml"

#: The overlay also adds settings to api and worker, which the base files define.
#: Stand-ins under a profile nobody enables keep the overlay valid without them.
STUB_BASE = """services:
  api:
    image: busybox
    profiles: [never]
  worker:
    image: busybox
    profiles: [never]
"""

SHORT_LIFETIMES = {
    "OPENBAO_TLS_CERT_DAYS": "1",
    # Longer than the certificate lives, so every check finds it due.
    "OPENBAO_TLS_RENEW_WITHIN_SECONDS": str(2 * 86400),
    "OPENBAO_TLS_CHECK_INTERVAL_SECONDS": "20",
}

#: OpenBao polls once a minute (config.hcl), the renewer every 20 seconds.
RELOAD_TIMEOUT = 240
START_TIMEOUT = 180
RENEWALS_TO_SEE = 2

#: Prints what a client that trusts only ca.crt sees, or fails if it cannot verify.
PROBE = r"""
set -eu
served=$(openssl s_client -connect openbao:8200 -servername openbao \
    -CAfile /openbao/tls/ca.crt -verify_hostname openbao -verify_return_error \
    </dev/null 2>/dev/null | openssl x509)
printf '%s\n' "$served" > /tmp/served.crt
# Belt and braces: s_client must have refused an untrusted chain, but check again.
openssl verify -CAfile /openbao/tls/ca.crt /tmp/served.crt >/dev/null
openssl x509 -noout -checkhost openbao -in /tmp/served.crt | grep -q "does match"
echo "served $(openssl x509 -noout -serial -in /tmp/served.crt)"
echo "ca $(openssl x509 -noout -fingerprint -sha256 -in /openbao/tls/ca.crt)"
if [ -e /openbao/tls/ca.key ]; then echo "tls-has-ca-key yes"; else echo "tls-has-ca-key no"; fi
if [ -s /openbao/ca/ca.key ]; then echo "ca-volume-has-key yes"; else echo "ca-volume-has-key no"; fi
"""


def _run(*args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(list(args), capture_output=True, text=True, check=False, env=env)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return result.stdout


def _image(name: str) -> str:
    match = re.search(rf"image: ({re.escape(name)}:\S+)", OVERLAY.read_text(encoding="utf-8"))
    if not match:
        raise RuntimeError(f"{name} is not pinned in {OVERLAY}")
    return match.group(1)


class Stack:
    """One compose project with the real OpenBao overlay, named for this run."""

    def __init__(self) -> None:
        self.project = f"obtls{uuid.uuid4().hex[:10]}"
        self._tmp = tempfile.TemporaryDirectory()
        self.stub = Path(self._tmp.name) / "base.yml"
        self.stub.write_text(STUB_BASE, encoding="utf-8")
        self.env: dict[str, str] = {}

    def compose(self, *args: str, check: bool = True) -> str:
        """Run docker compose against this project."""
        return _run(
            "docker",
            "compose",
            "-p",
            self.project,
            "--project-directory",
            str(COMPOSE_DIR),
            "-f",
            str(self.stub),
            "-f",
            str(OVERLAY),
            *args,
            check=check,
            env={**os.environ, **self.env},
        )

    def up(self) -> None:
        """Start openbao and openbao-certs, retrying on a subnet already in use."""
        for _attempt in range(5):
            subnet = f"10.{random.randint(64, 127)}.{random.randint(0, 255)}.0/24"
            self.env = {
                **SHORT_LIFETIMES,
                "OPENBAO_NETWORK_SUBNET": subnet,
                "OPENBAO_BOUND_CIDRS": subnet,
            }
            try:
                self.compose("up", "-d", "openbao", "openbao-certs")
                return
            except RuntimeError as err:
                if "overlap" not in str(err).lower():
                    raise
                self.compose("down", "-v", "--remove-orphans", check=False)
        raise RuntimeError("no free subnet found for the openbao network")

    def container(self, service: str) -> str:
        """Return the id of a running service's container."""
        cid = self.compose("ps", "-q", service).strip()
        if not cid:
            raise RuntimeError(f"{service} is not running")
        return cid

    def probe(self) -> dict[str, str] | None:
        """What a client trusting only ca.crt sees; None until it verifies."""
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                f"{self.project}_openbao",
                "-v",
                f"{self.project}_openbao-tls:/openbao/tls:ro",
                "-v",
                f"{self.project}_openbao-ca:/openbao/ca:ro",
                "--entrypoint",
                "sh",
                _image("alpine/openssl"),
                "-c",
                PROBE,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        return dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)

    def logs(self) -> str:
        """The logs worth reading when a check fails."""
        return self.compose(
            "logs", "--no-color", "openbao-prep", "openbao-certs", "openbao", check=False
        )

    def down(self) -> None:
        """Remove the project, volumes included."""
        self.compose("down", "-v", "--remove-orphans", check=False)
        self._tmp.cleanup()


def _wait_for(
    stack: Stack, what: str, timeout: int, accept: Callable[[dict[str, str]], bool]
) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        seen = stack.probe()
        if seen is not None and accept(seen):
            return seen
        time.sleep(5)
    raise RuntimeError(f"timed out after {timeout}s waiting for {what}")


def _restarts(stack: Stack, service: str) -> tuple[str, int]:
    state = json.loads(_run("docker", "inspect", stack.container(service)))[0]
    return state["State"]["StartedAt"], int(state["RestartCount"])


def check(stack: Stack) -> list[str]:
    """Watch the lifecycle; return what went wrong."""
    problems: list[str] = []
    first = _wait_for(
        stack, "openbao to serve a verifiable certificate", START_TIMEOUT, lambda s: True
    )
    print(f"serving {first['served']}; CA {first['ca']}")
    started = _restarts(stack, "openbao")

    if first.get("tls-has-ca-key") != "no":
        problems.append(
            "ca.key is in the TLS volume, where openbao-init and openbao-token can read it"
        )
    if first.get("ca-volume-has-key") != "yes":
        problems.append("ca.key is not in the openbao-ca volume")

    previous = first["served"]
    for n in range(1, RENEWALS_TO_SEE + 1):
        seen = _wait_for(
            stack,
            f"renewal {n} to reach the running server",
            RELOAD_TIMEOUT,
            lambda s, prev=previous: s["served"] != prev,
        )
        print(f"renewal {n}: now serving {seen['served']}")
        if seen["ca"] != first["ca"]:
            problems.append(f"renewal {n} changed the CA: {first['ca']} -> {seen['ca']}")
        previous = seen["served"]

    if _restarts(stack, "openbao") != started:
        problems.append("openbao was restarted; the renewed certificate must load without one")

    certs = json.loads(_run("docker", "inspect", stack.container("openbao-certs")))[0]
    test = certs["Config"]["Healthcheck"]["Test"]
    if test[0] != "CMD-SHELL":
        problems.append(f"unexpected openbao-certs healthcheck form: {test}")
    else:
        health = subprocess.run(
            ["docker", "exec", stack.container("openbao-certs"), "sh", "-c", test[1]],
            capture_output=True,
            check=False,
        )
        if health.returncode == 0:
            problems.append(
                "openbao-certs' healthcheck passed for a certificate inside the warning window"
            )
    if "WARNING" not in stack.compose("logs", "--no-color", "openbao-certs", check=False):
        problems.append(
            "openbao-certs logged no warning for a certificate inside the warning window"
        )
    return problems


def main() -> int:
    """Run the check and clean up whatever happens."""
    stack = Stack()
    try:
        stack.up()
        problems = check(stack)
    except RuntimeError as err:
        problems = [str(err)]
    if problems:
        print(stack.logs(), file=sys.stderr)
    stack.down()
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if not problems:
        print(
            f"OpenBao TLS lifecycle: {RENEWALS_TO_SEE} renewals served with the same CA, no restart"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
