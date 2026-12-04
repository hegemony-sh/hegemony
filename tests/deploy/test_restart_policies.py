# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Compose-level assertions for reboot survival.

A host reboot used to leave the stack half-dead: only ``temporal`` and ``dind``
carried a restart policy, so the Docker daemon started only those two at boot.
Everything else sat ``Exited (0)`` until someone re-ran ``compose up`` by hand.

The contract these tests pin, in the raw-YAML house pattern of
``test_dind_overlay.py``:

* every long-running service declares ``restart: unless-stopped``, so the daemon
  brings it back at boot;
* every one-shot declares ``restart: "no"`` *explicitly*, so a future blanket
  sweep can never turn a container that exits 0 into an infinite restart loop;
* one init container is long-lived instead: ``openbao-init``, because it
  rotates AppRole secret IDs on a timer;
* on-demand services declare ``restart: "no"`` *and* a profile, so a reboot
  re-closes them rather than resurrecting them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"

# Every compose file whose services take part in a long-running stack.
COMPOSE_FILES = (
    "docker-compose.prod.yml",
    "docker-compose.dev.yml",
    "docker-compose.auth.yml",
    "docker-compose.s3.yml",
    "docker-compose.openbao-internal.yml",
    "docker-compose.dind.yml",
    "docker-compose.otel.yml",
    "docker-compose.https.yml",
)

# Files whose every stanza is a merge-overlay onto a base file (the demo overlay
# layers onto prod; prod-local adds build: contexts to prod services). They own
# no restart policies: a `restart:` key here would silently override — and could
# silently demote — the base's policy, so the contract is that they never carry
# one. (prod-local's stanzas DO carry build:, which is why these files get this
# file-level rule instead of the per-stanza _defines_a_container heuristic.)
OVERLAY_ONLY_FILES = ("docker-compose.prod-local.yml",)

# Services that run to completion and must never be restarted. openbao-init is
# NOT in this set — see the tests below that say why it has to stay alive.
ONE_SHOTS = frozenset(
    {
        "migrate",
        "keycloak-init",
        "dind-init",
        "openbao-prep",
        "temporal-schema",
        "temporal-namespace",
    }
)

# Services that are long-running but must NOT come back on their own. These are
# not one-shots — they run until someone closes them — so they need their own
# category rather than a seat in ONE_SHOTS, whose docstring above would stop
# being true. The pairing of `restart: "no"` with a profile is the whole point:
# a Docker restart policy is per-container and the daemon knows nothing about
# Compose profiles, so `unless-stopped` on a profiled service would have the
# daemon start it at every boot and turn "opened on demand" into "permanently
# open". temporal-ui is the Temporal admin console, which authenticates nobody
# — see docs/operations/temporal-admin-access.md. objectstore-ui is the bucket
# browser, whose login takes the gateway's root credentials; openbao-ui and
# openbao-token are the bundled secret store's UI relay and the AppRole login
# that prints a token for it — see docs/features/openbao-internal.md. Every one
# of them hands out access that must last exactly as long as the terminal that
# asked for it.
ON_DEMAND = frozenset({"temporal-ui", "objectstore-ui", "openbao-ui", "openbao-token"})


def _load(name: str) -> dict:
    """Parse a compose file from deploy/compose as raw (unmerged) YAML."""
    return yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))


def _services(name: str) -> dict:
    """Return the services mapping of a compose file, {} if it has none."""
    return _load(name).get("services", {})


def _defines_a_container(service: dict) -> bool:
    """True for a real service definition, False for a merge-overlay stanza.

    Overlays such as docker-compose.demo.yml or the api/worker stanzas in
    docker-compose.otel.yml only add environment or depends_on to a service the
    base file defines; they inherit the base's restart policy and must not
    repeat it.
    """
    return "image" in service or "build" in service


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_long_running_services_restart_unless_stopped(compose_file: str) -> None:
    """Every service the daemon must bring back at boot declares a policy."""
    missing = [
        name
        for name, service in _services(compose_file).items()
        if _defines_a_container(service)
        and name not in ONE_SHOTS
        and name not in ON_DEMAND
        and service.get("restart") != "unless-stopped"
    ]
    assert not missing, (
        f"{compose_file}: {missing} would not come back after a host reboot — "
        "add `restart: unless-stopped`, or add the service to ONE_SHOTS with an "
        'explicit `restart: "no"` if it is meant to run once.'
    )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_on_demand_services_stay_closed_across_a_reboot(compose_file: str) -> None:
    """An on-demand service must declare both halves, or it re-opens itself.

    A profile alone is not enough: the profile decides what ``compose up``
    creates, while the restart policy decides what the daemon starts at boot,
    and the daemon has never heard of profiles. So a profiled service left at
    ``unless-stopped`` is brought back at every reboot once someone opens it —
    silently, and for good. Conversely ``restart: "no"`` alone would leave the
    service in a plain ``up``, which is the exposure being closed.
    """
    for name, service in _services(compose_file).items():
        if name not in ON_DEMAND or not _defines_a_container(service):
            continue
        assert service.get("restart") == "no", (
            f'{compose_file}: on-demand {name!r} must declare `restart: "no"` so a '
            "host reboot does not re-open it"
        )
        assert service.get("profiles"), (
            f"{compose_file}: on-demand {name!r} must declare a profile so a plain "
            "`up` never creates it"
        )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_one_shots_declare_restart_no(compose_file: str) -> None:
    """Containers that exit 0 must never be handed a restarting policy."""
    for name, service in _services(compose_file).items():
        if name not in ONE_SHOTS or not _defines_a_container(service):
            continue
        # Explicit, not merely absent: "no" is already Docker's default, but
        # spelling it out is what stops a later sweep from looping a container
        # whose command exits 0. It must also be *quoted* — YAML 1.1 loaders
        # (including this test's yaml.safe_load) resolve a bare `no` to the
        # boolean False, so an unquoted value means different things to
        # different tools; quoting makes the file say the string it means.
        assert service.get("restart") == "no", (
            f'{compose_file}: one-shot {name!r} must declare `restart: "no"` '
            "explicitly, with the quotes"
        )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_restart_no_is_quoted_in_the_raw_yaml(compose_file: str) -> None:
    """YAML 1.1 loaders parse a bare ``no`` as the boolean False, not a string.

    Compose itself happens to coerce the boolean back, but every other YAML 1.1
    consumer of these files (this test suite included) sees False — quoting
    keeps the file unambiguous across tools.
    """
    raw = (COMPOSE_DIR / compose_file).read_text(encoding="utf-8")
    assert "restart: no\n" not in raw, (
        f"{compose_file}: bare `restart: no` is the YAML boolean False — quote it"
    )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES + OVERLAY_ONLY_FILES)
def test_overlay_stanzas_never_carry_a_restart_policy(compose_file: str) -> None:
    """A merge-overlay stanza must inherit the base's policy, never restate it.

    Compose merge is last-file-wins per key, so a ``restart:`` on a fragment
    stanza (or anywhere in an overlay-only file) would silently override the
    base — including silently demoting ``unless-stopped``. The contract the
    other tests rely on is that policies live only where the container is
    defined.
    """
    overlay_only = compose_file in OVERLAY_ONLY_FILES
    offenders = [
        name
        for name, service in _services(compose_file).items()
        if (overlay_only or not _defines_a_container(service)) and "restart" in service
    ]
    assert not offenders, (
        f"{compose_file}: {offenders} restate `restart:` on a merge-overlay "
        "stanza — the base file owns the policy"
    )


def test_openbao_init_is_long_lived_so_credentials_rotate() -> None:
    """openbao-init stays alive to rotate AppRole secret IDs, not to unseal.

    OpenBao auto-unseals from its static seal key, so — unlike the Vault this
    replaced — nothing has to re-unseal it after a restart. What does need to
    keep happening is credential rotation: ``bootstrap.sh`` mints a fresh secret
    ID, writes it to the shared creds volume, and destroys the superseded one.
    The daemon never auto-starts a ``restart: "no"`` container, so that only
    happens if this is a restarting, long-lived service.
    """
    services = _services("docker-compose.openbao-internal.yml")
    vault_init = services["openbao-init"]

    assert vault_init["restart"] == "unless-stopped"

    entrypoint = "".join(vault_init["entrypoint"])
    assert "/openbao/bootstrap.sh" in entrypoint
    assert "while sleep" in entrypoint, (
        "openbao-init must stay alive after bootstrapping so dependents can gate on its health"
    )
    # This image is Alpine: BusyBox sleep parses its argument as an integer, so
    # the GNU-only "infinity" spelling exits 1 and crash-loops the container.
    assert "sleep infinity" not in entrypoint
    # tini, so the watch loop is not PID 1 ignoring SIGTERM and stalling every
    # stop and reboot for the full grace period.
    assert vault_init["init"] is True

    # The readiness marker must not outlive a single container start. A
    # persisted volume would keep it across a reboot, and a restarted container
    # keeps its writable layer, so /tmp is no good either — only a tmpfs is
    # recreated on every start.
    marker_dir = "/run/bootstrap-state"
    assert marker_dir in vault_init["tmpfs"]
    # bootstrap.sh writes the marker, not this entrypoint: only the script knows the
    # moment the credential files exist, which is well before it finishes. See
    # test_openbao_init_reports_ready_before_it_waits_out_the_revoke_grace.
    assert vault_init["environment"]["OPENBAO_READY_MARKER"] == f"{marker_dir}/ready"
    assert marker_dir in " ".join(vault_init["healthcheck"]["test"])
    assert not any(str(volume).endswith(f":{marker_dir}") for volume in vault_init["volumes"]), (
        "the readiness marker must not live on a persisted volume"
    )


def test_api_and_worker_gate_on_openbao_init_health_not_its_exit() -> None:
    """Gating on completion would never be satisfied by a service that parks."""
    services = _services("docker-compose.openbao-internal.yml")
    for dependent in ("api", "worker"):
        condition = services[dependent]["depends_on"]["openbao-init"]["condition"]
        assert condition == "service_healthy", (
            f"{dependent} must gate on openbao-init's health, not its exit"
        )


def test_openbao_init_does_not_wait_for_a_health_only_it_can_produce() -> None:
    """The two would otherwise deadlock on each other on every first boot.

    openbao's healthcheck is `bao status`, which fails while the server is
    uninitialized, and openbao-init is the only thing that initializes it. Gating
    openbao-init on `service_healthy` means it never starts, so the server never
    gets initialized, so it never becomes healthy. bootstrap.sh does its own
    waiting and treats the sealed exit code as "the server answered".
    """
    services = _services("docker-compose.openbao-internal.yml")
    condition = services["openbao-init"]["depends_on"]["openbao"]["condition"]
    assert condition == "service_started", (
        "openbao-init must not gate on a health state only it can bring about"
    )


def test_openbao_prep_is_a_true_one_shot() -> None:
    """Unlike the two init containers, nothing about openbao-prep needs to recur.

    It generates the seal key and the TLS material if they are absent, then exits.
    Making it long-lived would keep a container that has just handled the seal key
    and the CA private key running for no reason.
    """
    prep = _services("docker-compose.openbao-internal.yml")["openbao-prep"]
    assert prep["restart"] == "no"
    assert "while" not in "".join(prep["entrypoint"])


def test_openbao_server_gates_on_prep_completing() -> None:
    """OpenBao cannot start before its seal key and certificate exist.

    This one really is a completion gate, not a health gate: openbao-prep exits,
    so waiting for it to become healthy would hang forever.
    """
    services = _services("docker-compose.openbao-internal.yml")
    condition = services["openbao"]["depends_on"]["openbao-prep"]["condition"]
    assert condition == "service_completed_successfully"


def test_openbao_init_rotation_loop_is_guarded_and_compose_safe() -> None:
    """The rotation loop must not be able to mark an unprovisioned OpenBao ready.

    The loop calls the bootstrap function under ``if !``, and POSIX suspends
    ``set -e`` for the whole function body in that position. Without an explicit
    ``|| return 1`` a failed bootstrap.sh would fall through to the marker.
    """
    services = _services("docker-compose.openbao-internal.yml")
    init = services["openbao-init"]
    entrypoint = "".join(init["entrypoint"])

    assert "bootstrap()" in entrypoint, (
        "the rotation path must reuse the same provisioning function"
    )
    # The marker is created and never removed. Clearing it on a rotation run would
    # take it away for the length of the revoke grace, far past the healthcheck's 60s
    # of retries -- so openbao-init would report unhealthy on every rotation, and
    # anything gating on its health (api and worker do) would block. The tmpfs already
    # stops the marker outliving a start.
    assert "rm -f /run/bootstrap-state/ready" not in entrypoint, (
        "clearing the marker on rotation makes openbao-init flap unhealthy; the "
        "tmpfs already guarantees it cannot survive a container start"
    )
    assert "/openbao/bootstrap.sh || return 1" in entrypoint, (
        "bootstrap.sh must be guarded explicitly - set -e does not protect a "
        "function called under `if !`"
    )

    # The address must be a compose env var, not a shell variable in the entrypoint:
    # a single-$ variable would be interpolated by compose itself rather than
    # reaching the container. `$$` is compose's documented escape and arrives as a
    # literal `$`, so only a lone `$` is banned.
    assert init["environment"]["BAO_ADDR"] == "https://openbao:8200"
    assert "$" not in entrypoint.replace("$$", ""), (
        "a single-$ variable would be interpolated by compose, not the shell - "
        "write it as $$ or move the value to environment:"
    )


def test_openbao_server_restarts_with_its_initializer() -> None:
    """The OpenBao server itself must come back at boot alongside its bootstrap."""
    services = _services("docker-compose.openbao-internal.yml")
    assert services["openbao"]["restart"] == "unless-stopped"
    assert services["openbao-init"]["restart"] == "unless-stopped"


def test_openbao_init_reports_ready_before_it_waits_out_the_revoke_grace() -> None:
    """Readiness must not be gated on the revoke grace, or every restart goes unhealthy.

    bootstrap.sh mints a replacement secret ID on every run and revokes the superseded
    one only after a grace period, so a process that has not re-read its credential
    file yet is not cut off mid-flight. On the first boot ever there is nothing to
    supersede and the wait does not happen -- but on every later start there is, and
    the wait is ``OPENBAO_REVOKE_GRACE_SECONDS`` long.

    The marker therefore has to be written *before* that wait. When it was written
    after, a restart took two 120s waits (one per component role) to reach readiness,
    while the healthcheck gave up at ``start_period`` + ``retries`` x ``interval`` =
    150s. openbao-init went unhealthy on every restart with an existing secret ID, and
    ``docker compose up -d`` aborts on an unhealthy dependency -- so api and worker,
    which gate on ``service_healthy``, were never started.
    """
    init = _services("docker-compose.openbao-internal.yml")["openbao-init"]

    marker = init["environment"]["OPENBAO_READY_MARKER"]
    assert marker in " ".join(str(part) for part in init["healthcheck"]["test"]), (
        "bootstrap.sh must write the very path the healthcheck watches"
    )
    # The entrypoint no longer touches it: bootstrap.sh knows when credentials exist.
    assert "touch" not in "".join(init["entrypoint"])

    script = (REPO_ROOT / "deploy" / "openbao" / "bootstrap.sh").read_text(encoding="utf-8")
    ready = re.search(r"^mark_ready$", script, re.MULTILINE)
    revoke = re.search(
        r'^destroy_queued_secret_ids "\$REVOKE_GRACE_SECONDS"$', script, re.MULTILINE
    )
    assert ready is not None, "bootstrap.sh must announce readiness itself"
    assert revoke is not None, "the graced revocation must be its own step"
    assert ready.start() < revoke.start(), (
        "marking ready after the revoke grace makes openbao-init unhealthy on every "
        "restart, which stops api and worker from starting at all"
    )

    # One wait for the whole run, not one per role: every credential file is written
    # before the wait starts, so waiting again per role only doubles the delay.
    assert script.count('destroy_queued_secret_ids "$REVOKE_GRACE_SECONDS"') == 1
    assert "destroy_stale_secret_ids" not in script, (
        "the per-role revoke helper waited once per role; use the queued form"
    )
