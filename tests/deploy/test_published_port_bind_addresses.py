# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every published port names the address it binds.

A ports entry written as ``"8080:80"`` -- no host IP -- is published on both
address families: ``0.0.0.0`` and ``[::]``. The IPv6 half only carries traffic
if the daemon and the network agree about IPv6, and where they do not, the v6
listener accepts the connection and immediately resets it.

That failure is much worse than a refusal. A client resolving ``localhost``
tries ``::1`` first; a refusal there costs microseconds and it falls back to
IPv4, which is why every loopback-pinned service in this stack works. A reset
arrives *after* the connection is established, so there is nothing to fall back
from -- the request simply fails, for as long as anyone cares to retry.

The demo UI shipped that way and the end-to-end bring-up waited ten minutes on
`http://localhost:8080/nginx-health` while nginx sat behind the port answering
its own healthcheck with 200s.

So the rule is not "bind loopback" -- the UI is deliberately reachable from off
the host, because it authenticates its own users. The rule is that the address
is *stated*, so that publishing on IPv6 is something a deployment chooses.
"""

from pathlib import Path

import pytest
import yaml

COMPOSE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "compose"

# The platform overlays the demo (the hegemony-demo repository) layers its own
# overlay on, with prod-local for its `task up:local` mode.
DEMO_CHAIN = (
    "docker-compose.prod.yml",
    "docker-compose.auth.yml",
    "docker-compose.s3.yml",
    "docker-compose.openbao-internal.yml",
    "docker-compose.prod-local.yml",
    "docker-compose.dind.yml",
    "docker-compose.registry.yml",
)


def _published_ports(overlay: str) -> list[tuple[str, str]]:
    """Return (service, ports-entry) for every short-form published port."""
    document = yaml.safe_load((COMPOSE_DIR / overlay).read_text(encoding="utf-8")) or {}
    found: list[tuple[str, str]] = []
    for service, spec in (document.get("services") or {}).items():
        for entry in (spec or {}).get("ports") or []:
            if isinstance(entry, str):
                found.append((service, entry))
    return found


@pytest.mark.parametrize("overlay", DEMO_CHAIN)
def test_every_published_port_states_its_bind_address(overlay: str) -> None:
    """A short-form ports entry must carry a host IP, not just ``port:port``.

    Counting colons is enough to tell the two apart: ``"8080:80"`` has one and
    ``"127.0.0.1:8080:80"`` has two. An interpolated address
    (``"${UI_BIND_ADDRESS:-0.0.0.0}:..."``) also has two once its default is
    stripped, which is the point -- the address is named even when it is
    configurable.
    """
    offenders = []
    for service, entry in _published_ports(overlay):
        # Strip ${VAR:-default} so the ':-' inside a default is not counted.
        bare = entry
        while "${" in bare:
            start = bare.index("${")
            end = bare.index("}", start)
            bare = bare[:start] + "VAR" + bare[end + 1 :]
        if bare.count(":") < 2:
            offenders.append(f"{service}: {entry}")

    assert not offenders, (
        f"{overlay} publishes a port without naming its bind address: "
        f"{offenders}. Written that way the port is published on 0.0.0.0 AND "
        "[::]; where IPv6 does not carry, a client that prefers ::1 connects "
        "and is reset with no fallback."
    )


def test_production_still_reaches_the_ui_from_off_the_host() -> None:
    """Failure path for the fix: loopback must NOT become the global default.

    The UI is the one service in this stack that is meant to be reachable from
    outside, because it authenticates its own users. A fix for the demo that
    quietly made production unreachable would be worse than the bug.
    """
    services = yaml.safe_load(
        (COMPOSE_DIR / "docker-compose.prod.yml").read_text(encoding="utf-8")
    )["services"]
    entry = next(p for p in services["ui"]["ports"] if isinstance(p, str))

    assert "${UI_BIND_ADDRESS:-0.0.0.0}" in entry, (
        f"the UI's default bind must stay 0.0.0.0 in the production overlay; got {entry!r}"
    )
