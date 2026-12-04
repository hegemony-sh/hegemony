# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress enforcement against a real Docker daemon.

Every other enforcement test mocks the daemon away. ``_FakeDocker``
(``test_egress_enforcement.py``) intercepts ``subprocess.run`` and answers
whatever argv it is handed, and the kernel tests run real iptables in a
netns but never create a container. Both prove the worker *asks* correctly.
Neither proves a foreign authority *accepts* the ask — and that gap shipped a
break: Docker refuses a fixed address on a network whose subnet it assigned
itself, so every policied step failed at ``docker create`` while the test
suite stayed green.

This module closes it. It runs the real ``prepare_step_egress`` against a real
dockerd, launches real containers on the network it returns, sends real
packets, and reads the counters back. The daemon is a throwaway ``docker:dind``
this module starts itself: enforcement needs a ``DOCKER-USER`` chain and
programs it with ``--network host --cap-add NET_ADMIN``, so pointing it at the
runner's own daemon would rewrite the runner's firewall.

Assertions are about *outcomes* — a container launched, its traffic is
attributed to it alone — so they survive the accounting key changing. The one
deliberate exception is the regression above, held under its own name.

The last section starts a second dind the way the compose service does, with
the entrypoint that serves the daemon API on the stack network only, and
checks which containers reach the API there.

One test at the end is not about egress: it checks that the engine's DNS
names a container for its own address, which is how the worker learns its id
without the host Docker socket.

Skipped where no usable Docker is reachable, which keeps it harmless on a
laptop; CI asserts it did not skip — see the "Egress against a real Docker
daemon" job in ci.yml.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import apps.worker.egress_enforcement as enforcement
from apps.worker.egress_enforcement import (
    collect_container_egress_counters,
    container_mac,
    format_egress_report,
    prepare_step_egress,
)
from packages.core.egress import (
    SANDBOX_MARKER_VOLUME,
    SANDBOX_TOKEN_LABEL,
    EffectiveEgressPolicy,
)

# The sandbox daemon image, which doubles as the enforcement helper (it carries
# the same iptables build as the dockerd whose tables it edits — the reason the
# production default names the dind image too). Overridable because the
# canonical ref is only reachable where Docker Hub is: a mirror works equally
# well and CI-less environments often only have one.
_DIND_IMAGE = os.environ.get("HEGEMONY_TEST_DIND_IMAGE", "docker:29-dind")
_HELPER_IMAGE = "hegemony-egress-itest-helper:local"
_TOKEN = "itest-sandbox-token"
_DAEMON_READY_TIMEOUT = 90.0


def _docker_usable() -> bool:
    """True when a daemon that can host a privileged container is reachable."""
    if not shutil.which("docker"):
        return False
    # capture_output: this runs during collection, so a daemon-less host would
    # otherwise print docker's connection error on every unrelated test run.
    probe = subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return probe.returncode == 0


# Deliberately kept out of the coverage run in ci.yml, which is where every
# other test file lives: this one pulls a ~400MB image and stands up a
# privileged daemon, and a dind that fails to start should fail its own job
# rather than the suite everything else is reported through.
#
# func_only: the suite's per-test limit times the test bodies here, not the
# sandbox fixture. A cold image pull and the helper image's hand-over each get
# fifteen minutes of their own below, and timing the fixture would cut them
# short at five on the first test that sets it up.
pytestmark = [
    pytest.mark.skipif(not _docker_usable(), reason="needs a reachable Docker daemon"),
    pytest.mark.timeout(func_only=True),
]


def _host(*argv: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
    """A docker command against the daemon running *this* test."""
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


class _Sandbox:
    """A throwaway dind daemon, addressed the way the worker addresses one."""

    def __init__(self, name: str, docker_host: str) -> None:
        self.name = name
        self.docker_host = docker_host

    def docker(self, *argv: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", *argv],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "DOCKER_HOST": self.docker_host},
        )

    def settings(self) -> SimpleNamespace:
        """The settings shape ``egress_enforcement`` reads off ``get_settings``."""
        return SimpleNamespace(
            docker_bin="docker",
            container_docker_host=self.docker_host,
            container_sandbox_token=_TOKEN,
            container_egress_helper_image=_HELPER_IMAGE,
            # The NFLOG group the dind overlay defaults to, so this suite
            # proves the sampler rules are accepted by the real daemon's
            # iptables — with no listener bound, which is exactly the
            # degraded-not-broken mode the sidecar's absence produces.
            container_egress_nflog_group=32,
            container_egress_nflog_file="",
        )


def _ensure_dind_image() -> None:
    """Pull the dind image unless this host already has it."""
    if _host("image", "inspect", _DIND_IMAGE).returncode != 0:
        pulled = _host("pull", _DIND_IMAGE, timeout=900)
        if pulled.returncode != 0:
            pytest.skip(f"cannot obtain {_DIND_IMAGE}: {pulled.stderr.strip()[:200]}")


def _wait_until_ready(box: _Sandbox) -> None:
    deadline = time.monotonic() + _DAEMON_READY_TIMEOUT
    while box.docker("info", timeout=30).returncode != 0:
        if time.monotonic() > deadline:
            logs = _host("logs", "--tail", "20", box.name)
            pytest.fail(f"dind never became ready:\n{logs.stdout}{logs.stderr}")
        time.sleep(1)


def _seed_helper_image(box: _Sandbox) -> None:
    # Hand the helper image over from the host rather than have the nested
    # daemon fetch it: the pull already happened once, dind has no registry
    # credentials, and Hub rate limits apply per daemon.
    _host("tag", _DIND_IMAGE, _HELPER_IMAGE)
    seeded = subprocess.run(
        # DOCKER_HOST belongs to the receiving half only; exporting it for
        # the pipeline would point `save` at the daemon that has no copy.
        f"docker save {_HELPER_IMAGE} | DOCKER_HOST={box.docker_host} docker load",
        shell=True,
        capture_output=True,
        text=True,
        timeout=900,
    )
    if seeded.returncode != 0:
        pytest.fail(f"could not seed the helper image into dind: {seeded.stderr[:300]}")


@pytest.fixture(scope="module")
def sandbox() -> Iterator[_Sandbox]:
    """A dind daemon provisioned like the real one: marker volume and helper.

    Module-scoped because standing one up costs ~15s and seeding the helper
    image another ~10s, and nothing a test does to it leaks into another —
    every test keys its own policy, and the whole daemon is discarded at the
    end.
    """
    _ensure_dind_image()

    name = f"hegemony-egress-itest-{uuid.uuid4().hex[:8]}"
    started = _host(
        "run",
        "-d",
        "--privileged",
        "--name",
        name,
        # The stock entrypoint would generate TLS material and listen on 2376;
        # an empty CERTDIR is dind's documented switch to plain tcp, which is
        # what the worker's container_docker_host speaks in the dev overlay.
        "-e",
        "DOCKER_TLS_CERTDIR=",
        _DIND_IMAGE,
        "--host=tcp://0.0.0.0:2375",
    )
    if started.returncode != 0:
        pytest.skip(f"cannot start a privileged dind: {started.stderr.strip()[:200]}")

    try:
        address = _host(
            "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name
        ).stdout.strip()
        if not address:
            pytest.skip("the host daemon assigns no container address (bridge networking off?)")
        box = _Sandbox(name, f"tcp://{address}:2375")

        _wait_until_ready(box)

        # dind-init's job in production; the worker refuses to program an
        # unattested daemon, and it is right to.
        box.docker(
            "volume", "create", "--label", f"{SANDBOX_TOKEN_LABEL}={_TOKEN}", SANDBOX_MARKER_VOLUME
        )

        _seed_helper_image(box)

        yield box
    finally:
        # -v, not just -f. The dind image declares VOLUME /var/lib/docker, so every
        # container started above owns an anonymous volume, and `docker rm` leaves
        # those behind unless asked to take them. Each one holds the helper image
        # this fixture loads into the nested daemon -- about 400MB -- so without
        # the flag a CI host accumulates one per run forever. It had reached 74
        # volumes and 29GB on the shared runner host before anyone noticed, because
        # nothing about a leaked volume is visible from a passing test.
        _host("rm", "-f", "-v", name)


@pytest.fixture
def enforced(
    sandbox: _Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    mark_sandbox_attested: Callable[[str], None],
) -> _Sandbox:
    """``sandbox``, with the enforcement module pointed at it and its endpoint attested.

    A worker programs no policy network on an endpoint it has not attested, so
    the endpoint is recorded the way worker startup records it once the marker
    this fixture's daemon carries has passed.
    """
    monkeypatch.setattr(enforcement, "get_settings", sandbox.settings)
    mark_sandbox_attested(sandbox.docker_host)
    return sandbox


def _policy(*allow: str) -> EffectiveEgressPolicy:
    return EffectiveEgressPolicy(mode="allow-listed", allow=allow, deny=())


def _launch_argv(network: str, mac: str, shell: str) -> list[str]:
    """The argv a step handler builds for a policied container."""
    argv = ["run", "--rm", "--network", network]
    if mac:
        argv += ["--mac-address", mac]
    return [*argv, "--entrypoint", "sh", _HELPER_IMAGE, "-c", shell]


def _knock(*destinations: str) -> str:
    """A shell that sends TCP to each ``host:port`` and does not care if it lands.

    Nothing listens on any of them: an allowed destination answers with
    nothing and a denied one is swallowed, so both are measured by their
    counters rather than by what ``nc`` reports.
    """
    knocks = (f"nc -w 1 {d.replace(':', ' ')} </dev/null" for d in destinations)
    return "; ".join(knocks) + "; true"


def _packets_to(counters: list[tuple[int, str]], destination: str) -> int:
    return sum(pkts for pkts, desc in counters if destination in desc)


_STEP_A = "aaaaaaaa-1111-4b6d-9a55-000000000001"
_STEP_B = "bbbbbbbb-2222-4b6d-9a55-000000000002"


# ── The regression that shipped ───────────────────────────────────────────────


def test_docker_pins_a_fixed_address_only_inside_the_subnet_it_assigned(
    sandbox: _Sandbox,
) -> None:
    """The constraint behind the design, held under a name so a change shows.

    Nothing in the worker is exercised here — this is a statement about
    Docker, and it is why the accounting key is not an address. Docker 28
    refused any fixed address on a network whose subnet it assigned itself.
    Docker 29 accepts one inside that subnet and refuses one outside it. Either
    way an address has to be chosen from a subnet the worker learns only after
    the network exists, and kept from colliding with other steps; the MAC key
    needs neither. Nothing in the product depends on Docker's answer, but the
    answer is the reason for the design, so it stays recorded.
    """
    network = f"itest-auto-{uuid.uuid4().hex[:8]}"
    assert sandbox.docker("network", "create", network).returncode == 0
    try:
        inspected = sandbox.docker(
            "network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", network
        )
        assert inspected.returncode == 0, inspected.stderr
        subnet = ipaddress.ip_network(inspected.stdout.strip())
        outside = (
            "10.244.244.9"
            if not subnet.overlaps(ipaddress.ip_network("10.244.244.0/24"))
            else "10.245.245.9"
        )

        refused = sandbox.docker(
            "create", "--network", network, "--ip", outside, _HELPER_IMAGE, "true"
        )
        assert refused.returncode != 0
        assert "no configured subnet contains IP address" in refused.stderr

        inside = str(subnet.network_address + 200)
        accepted = sandbox.docker(
            "create", "--network", network, "--ip", inside, _HELPER_IMAGE, "true"
        )
        assert accepted.returncode == 0, accepted.stderr
        sandbox.docker("rm", "-f", accepted.stdout.strip())
    finally:
        sandbox.docker("network", "rm", network)


def test_a_fixed_mac_is_accepted_on_an_auto_subnet_network(sandbox: _Sandbox) -> None:
    """The property the accounting key is being moved onto.

    A MAC needs no subnet pinning, no allocation and no cross-process
    reservation, and unlike an address it is readable between ``create`` and
    ``start``. Everything the per-step report claims now rests on this, and
    against a real daemon, because the last design that assumed a Docker
    behavior without checking is the one this file exists to catch.
    """
    network = f"itest-auto-{uuid.uuid4().hex[:8]}"
    assert sandbox.docker("network", "create", network).returncode == 0
    try:
        mac = "02:42:ac:1f:00:5a"
        created = sandbox.docker(
            "create", "--network", network, "--mac-address", mac, _HELPER_IMAGE, "true"
        )
        assert created.returncode == 0, created.stderr
        container = created.stdout.strip()
        try:
            # Read the raw document rather than a Go template: an unset address
            # renders as the literal "invalid IP" through `-f`, which is a
            # formatting artifact and not a value worth asserting against.
            attached = json.loads(
                sandbox.docker(
                    "inspect", "-f", "{{json .NetworkSettings.Networks}}", container
                ).stdout
            )[network]
            assert attached["MacAddress"] == mac
            # The half that rules out reading an address back at create time.
            assert not attached["IPAddress"]
        finally:
            sandbox.docker("rm", "-f", container)
    finally:
        sandbox.docker("network", "rm", network)


# ── The worker's own path ─────────────────────────────────────────────────────


async def test_a_policied_step_launches_on_the_network_it_is_given(enforced: _Sandbox) -> None:
    """``prepare_step_egress`` returns a plan the daemon actually accepts.

    The end-to-end shape of the production break: every piece passed its unit
    test and the combination could not start a container.
    """
    plan = await prepare_step_egress(_policy("10.99.0.1/32:80/tcp"), None, _STEP_A)
    assert plan.network
    assert plan.mac == container_mac(_STEP_A)

    launched = enforced.docker(*_launch_argv(plan.network, plan.mac, "true"))
    assert launched.returncode == 0, launched.stderr

    # The network's subnets are Docker's own, which is the point: the fixed
    # address this replaced required naming them, and naming them is what the
    # delete-and-recreate dance existed to do.
    subnets = enforced.docker(
        "network",
        "inspect",
        plan.network,
        "--format",
        "{{ range .IPAM.Config }}{{ .Subnet }} {{ end }}",
    ).stdout.split()
    assert subnets, "the policy network has no subnet at all"


async def test_each_step_is_counted_separately_on_a_shared_policy(enforced: _Sandbox) -> None:
    """Two steps, one policy network — the parallel-loop case, which regressed.

    Before per-container accounting every iteration of a parallel loop read
    the policy chain's counters and so reported every sibling's traffic as its
    own. The assertion is cross-attribution: each step's chain must see its
    own destination and *zero* of the other's. Absolute packet counts are not
    asserted — TCP decides how many SYNs a refused connection is worth.
    """
    policy = _policy("10.99.0.1/32:80/tcp", "10.99.0.2/32:80/tcp")
    first = await prepare_step_egress(policy, None, _STEP_A)
    second = await prepare_step_egress(policy, None, _STEP_B)
    assert first.network == second.network, "same policy must share one network"
    assert first.mac and second.mac, "attribution unavailable"
    assert first.mac != second.mac

    for plan, destination in ((first, "10.99.0.1:80"), (second, "10.99.0.2:80")):
        ran = enforced.docker(*_launch_argv(plan.network, plan.mac, _knock(destination)))
        assert ran.returncode == 0, ran.stderr

    mine = await collect_container_egress_counters(first.network, first.mac)
    theirs = await collect_container_egress_counters(second.network, second.mac)
    assert mine is not None and theirs is not None

    assert _packets_to(mine, "10.99.0.1") > 0
    assert _packets_to(mine, "10.99.0.2") == 0
    assert _packets_to(theirs, "10.99.0.2") > 0
    assert _packets_to(theirs, "10.99.0.1") == 0

    report, attrs = format_egress_report(first.network, mine, per_container=True)
    assert "this step" in report
    assert "10.99.0.1" in report
    assert "10.99.0.2" not in report
    # ...and the structured form carries the same attribution, which is what
    # anything querying a run afterwards actually reads. Asserted as a property
    # of the two destinations under test rather than as the exhaustive set of
    # what moved: on a daemon with IPv6 the policy network is dual-stack, and a
    # container's own neighbour discovery reaches the v6 default drop without
    # any step having asked for IPv6. Those are real dropped packets and the
    # report is right to carry them.
    assert attrs["egress_scope"] == "step"
    hit = {r["destination"] for r in attrs["egress_rules"] if r["packets"]}
    assert "10.99.0.1" in hit
    assert "10.99.0.2" not in hit


async def test_a_reported_step_leaves_no_rules_behind(enforced: _Sandbox) -> None:
    """Running steps must not cost the daemon a rule each, forever.

    The accounting jumps sit at position 1 of ``DOCKER-USER`` and ``INPUT``,
    where every packet on the daemon walks past them, and cleanup retires them
    by feeding a line of ``iptables -S`` back to ``iptables -D``. That did not
    work: ``-S`` quotes a comment containing "." or ":", every accounting
    comment names an address, and the quotes came back as literal characters
    that matched nothing. Counting the rules is the only way to see it — the
    cleanup swallows its own failures by design, and the step it belongs to has
    already succeeded.
    """

    def rules() -> tuple[int, int, int]:
        out = enforced.docker(
            "run",
            "--rm",
            "--network",
            "host",
            "--cap-add",
            "NET_ADMIN",
            "--entrypoint",
            "sh",
            _HELPER_IMAGE,
            "-c",
            "iptables -S DOCKER-USER | grep -c HEGC- || true; "
            "iptables -S INPUT | grep -c HEGC- || true; "
            "iptables -S | grep -c '^-N HEGC-' || true",
        ).stdout.split()
        return int(out[0]), int(out[1]), int(out[2])

    policy = _policy("10.99.0.1/32:80/tcp")
    # Establish the network and settle any leftovers before measuring.
    first = await prepare_step_egress(policy, None, _STEP_A)
    await collect_container_egress_counters(first.network, first.mac)
    before = rules()

    for index in range(3):
        plan = await prepare_step_egress(policy, None, f"leak-check-{index}")
        assert plan.mac, "attribution unavailable"
        ran = enforced.docker(*_launch_argv(plan.network, plan.mac, _knock("10.99.0.1:80")))
        assert ran.returncode == 0, ran.stderr
        assert await collect_container_egress_counters(plan.network, plan.mac) is not None

    assert rules() == before, "a reported step left its accounting rules behind"


async def test_nflog_samplers_land_on_the_real_daemon(enforced: _Sandbox) -> None:
    """The samplers install on a real dockerd and change no outcome.

    No listener is bound to the group here, which is the sidecar-less
    deployment: NFLOG targets with nobody reading them must cost nothing —
    the packet still falls through to the counting RETURN and the shared
    policy chain still drops it, which the drop assertions elsewhere in this
    file keep proving under the same settings.
    """
    plan = await prepare_step_egress(_policy("10.99.0.1/32:80/tcp"), None, _STEP_A)
    assert plan.mac
    listing = enforced.docker(
        "run",
        "--rm",
        "--network",
        "host",
        "--cap-add",
        "NET_ADMIN",
        "--entrypoint",
        "sh",
        _HELPER_IMAGE,
        "-c",
        "iptables -S | grep -c NFLOG || true; iptables -S | grep NFLOG | head -1",
    )
    assert listing.returncode == 0, listing.stderr
    count_line, _, sample = listing.stdout.partition("\n")
    assert int(count_line) > 0, "no NFLOG samplers reached the daemon"
    assert "--nflog-prefix" in sample and plan.mac in sample
    # Retire this step's chain so the leak test's baseline stays clean.
    assert await collect_container_egress_counters(plan.network, plan.mac) is not None


async def test_a_destination_outside_the_allow_list_is_dropped(enforced: _Sandbox) -> None:
    """The control itself, measured rather than inferred from the ruleset."""
    plan = await prepare_step_egress(_policy("10.99.0.1/32:80/tcp"), None, _STEP_A)
    ran = enforced.docker(
        *_launch_argv(plan.network, plan.mac, _knock("10.99.0.1:80", "10.88.0.7:80"))
    )
    assert ran.returncode == 0, ran.stderr

    counters = await collect_container_egress_counters(plan.network, plan.mac)
    assert counters is not None
    dropped = sum(pkts for pkts, desc in counters if " DROP " in f" {desc} ")
    accepted = sum(pkts for pkts, desc in counters if " ACCEPT " in f" {desc} ")
    assert dropped > 0, f"nothing was dropped: {counters}"
    assert accepted > 0, f"nothing was allowed through: {counters}"
    assert _packets_to(counters, "10.88.0.7") == 0, (
        "a denied destination must not appear on an allow rule"
    )


async def test_an_unattested_daemon_is_refused(
    sandbox: _Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    mark_sandbox_attested: Callable[[str], None],
) -> None:
    """A real daemon carrying the wrong marker token gets no rules written.

    The mocked version of this asserts we send ``volume inspect``. This one
    asserts a genuine daemon's genuine label is what decides. The endpoint is
    marked attested, so what refuses the step is the marker check each step
    repeats, the one that catches a daemon replaced behind an endpoint the
    worker attested at startup.
    """
    wrong = sandbox.settings()
    wrong.container_sandbox_token = "not-the-token-this-daemon-was-built-with"
    monkeypatch.setattr(enforcement, "get_settings", lambda: wrong)
    mark_sandbox_attested(sandbox.docker_host)

    with pytest.raises(enforcement.EgressEnforcementError, match="token mismatch"):
        await prepare_step_egress(_policy("10.99.0.1/32:80/tcp"), None, _STEP_A)


async def test_the_sandbox_daemon_api_is_unreachable_from_a_policy_network(
    enforced: _Sandbox,
) -> None:
    """A step must not be able to call the daemon that sandboxes it.

    The kernel tests prove the rule is written. This proves the packet does
    not arrive: reaching the API from inside a policy network would let a step
    start an unpoliced container and step around its own egress policy.
    """
    gateway = enforced.docker_host.removeprefix("tcp://").split(":")[0]
    plan = await prepare_step_egress(_policy("10.99.0.1/32:80/tcp"), None, _STEP_A)
    probe = enforced.docker(
        *_launch_argv(
            plan.network,
            plan.mac,
            f"nc -w 3 -z {gateway} 2375 </dev/null && echo REACHED || echo BLOCKED",
        )
    )
    assert probe.returncode == 0, probe.stderr
    assert "BLOCKED" in probe.stdout, probe.stdout


# ── The daemon API on the stack network only ──────────────────────────────────
#
# Every daemon above runs the image's stock entrypoint, so what those tests
# observe is the worker's own rules. The compose service wraps that entrypoint
# (deploy/compose/docker-compose.dind.yml) to serve the API on the stack
# network only, for every flow container, with or without a policy. The tests
# below start dind with that wrapper, read from the compose file itself, on a
# network shaped like the stack's: an explicit subnet and a fixed dind address.
# This host reaches the daemon over that network, as the worker does.

_DIND_COMPOSE_PATH = (
    Path(__file__).resolve().parents[2] / "deploy" / "compose" / "docker-compose.dind.yml"
)
_DIND_ADDRESS_EXPR = "${HEGEMONY_DIND_IPV4:-172.28.100.10}"

# Prints "<host:port> REACHED" or "<host:port> BLOCKED" per argument.
_PROBE = (
    'for t in "$@"; do nc -w 3 -z "${t%:*}" "${t#*:}" </dev/null '
    '&& echo "$t REACHED" || echo "$t BLOCKED"; done'
)


class _StackSandbox(_Sandbox):
    """A dind started the way the compose service starts it, at a fixed address."""

    def __init__(self, name: str, network: str, address: str) -> None:
        super().__init__(name, f"tcp://{address}:2375")
        self.network = network
        self.address = address


def _compose_entrypoint(address: str) -> list[str]:
    """The dind service's entrypoint as compose hands it to Docker.

    Substitutes ``address`` for the one variable it names and unescapes
    ``$$``, which is all compose does to it. Any other variable fails here
    rather than reaching the shell as literal text.
    """
    dind = yaml.safe_load(_DIND_COMPOSE_PATH.read_text(encoding="utf-8"))["services"]["dind"]
    rendered = [part.replace(_DIND_ADDRESS_EXPR, address) for part in dind["entrypoint"]]
    assert not any(re.search(r"(?<!\$)\$\{", part) for part in rendered), rendered
    return [part.replace("$$", "$") for part in rendered]


def _compose_dind_argv(network: str, address: str) -> list[str]:
    """``docker run`` arguments for dind as compose runs it, naming ``address``.

    ``address`` is the stack address the entrypoint looks for; where the
    container actually sits is the caller's ``--ip``.
    """
    entrypoint = _compose_entrypoint(address)
    return [
        "--privileged",
        "--init",
        "--network",
        network,
        "-e",
        "DOCKER_TLS_CERTDIR=",
        "--entrypoint",
        entrypoint[0],
        _DIND_IMAGE,
        *entrypoint[1:],
    ]


def _pinned_network(name: str) -> str:
    """Create network ``name`` on an explicit subnet; return the subnet.

    The host daemon may be older than Docker 29, which gives a container a
    fixed address only on a network created with an explicit subnet
    (test_docker_pins_a_fixed_address_only_inside_the_subnet_it_assigned), as
    the stack's is. The subnet is the one the daemon picks for itself, so it
    cannot overlap anything already on this host.
    """
    created = _host("network", "create", name)
    if created.returncode != 0:
        pytest.fail(f"cannot create network {name}: {created.stderr.strip()[:200]}")
    subnet = _host(
        "network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", name
    ).stdout.strip()
    removed = _host("network", "rm", name)
    if removed.returncode != 0:
        pytest.fail(f"cannot remove network {name}: {removed.stderr.strip()[:200]}")
    pinned = _host("network", "create", "--subnet", subnet, name)
    if pinned.returncode != 0:
        pytest.fail(f"cannot create network {name} on {subnet}: {pinned.stderr.strip()[:200]}")
    return subnet


@pytest.fixture(scope="module")
def stack_sandbox() -> Iterator[_StackSandbox]:
    """dind as the compose service starts it, seeded with the helper image.

    The helper image doubles as the flow container that dials the daemon
    from inside the sandbox.
    """
    _ensure_dind_image()
    suffix = uuid.uuid4().hex[:8]
    name = network = f"hegemony-stack-itest-{suffix}"
    subnet = _pinned_network(network)
    address = str(ipaddress.ip_network(subnet).network_address + 10)
    try:
        started = _host(
            "run", "-d", "--name", name, "--ip", address, *_compose_dind_argv(network, address)
        )
        if started.returncode != 0:
            pytest.skip(f"cannot start a privileged dind: {started.stderr.strip()[:200]}")
        box = _StackSandbox(name, network, address)
        _wait_until_ready(box)
        _seed_helper_image(box)
        yield box
    finally:
        # -v for the same reason as the sandbox fixture's teardown.
        _host("rm", "-f", "-v", name)
        _host("network", "rm", network)


def _probe(box: _Sandbox, *targets: str, network: str = "") -> dict[str, str]:
    """REACHED or BLOCKED for each ``host:port``, from a container on ``box``."""
    on_network = ["--network", network] if network else []
    result = box.docker(
        "run",
        "--rm",
        *on_network,
        "--entrypoint",
        "sh",
        _HELPER_IMAGE,
        "-c",
        _PROBE,
        "probe",
        *targets,
    )
    assert result.returncode == 0, result.stderr
    return {
        target: verdict
        for target, verdict in (ln.rsplit(" ", 1) for ln in result.stdout.splitlines())
    }


def _bridge_gateway(box: _Sandbox) -> str:
    return box.docker(
        "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}"
    ).stdout.strip()


def test_flow_containers_reach_the_daemon_only_through_the_socket_bind(
    stack_sandbox: _StackSandbox,
) -> None:
    """A container with no egress policy reaches the API on no address.

    Not on its bridge's gateway, not on dind's stack address, and not over
    loopback from the sandbox's own namespace (``network_mode: host``).
    Another port on the same addresses answers, so it is the rule that
    decides and not the route. A bind of the unix socket, which is what
    ``attach_docker_socket`` hands a step, still reaches the daemon.
    """
    box = stack_sandbox
    gateway = _bridge_gateway(box)
    listener = box.docker(
        "run",
        "-d",
        "--network",
        "host",
        "--entrypoint",
        "sh",
        _HELPER_IMAGE,
        "-c",
        "nc -lk -p 2400 -e true",
    )
    assert listener.returncode == 0, listener.stderr
    try:
        assert _probe(box, f"{gateway}:2400", f"{gateway}:2375", f"{box.address}:2375") == {
            f"{gateway}:2400": "REACHED",
            f"{gateway}:2375": "BLOCKED",
            f"{box.address}:2375": "BLOCKED",
        }
        assert _probe(box, "127.0.0.1:2400", "127.0.0.1:2375", network="host") == {
            "127.0.0.1:2400": "REACHED",
            "127.0.0.1:2375": "BLOCKED",
        }
    finally:
        box.docker("rm", "-f", listener.stdout.strip())

    attached = box.docker(
        "run",
        "--rm",
        "-v",
        "/var/run/docker.sock:/var/run/docker.sock",
        "--entrypoint",
        "docker",
        _HELPER_IMAGE,
        "version",
        "--format",
        "{{.Server.Version}}",
    )
    assert attached.returncode == 0, attached.stderr
    assert attached.stdout.strip()


def test_the_api_rules_come_back_with_every_start(stack_sandbox: _StackSandbox) -> None:
    """A restart gets a fresh network namespace, and the entrypoint fills it again.

    Exactly one rule per API port and family, on the interface holding dind's
    stack address, and the daemon answers on that address once more.
    """
    box = stack_sandbox
    assert _host("restart", box.name).returncode == 0
    _wait_until_ready(box)

    stack_if = _host(
        "exec", box.name, "sh", "-c", f"ip -o -4 addr show to {box.address}/32 | awk '{{print $2}}'"
    ).stdout.strip()
    assert stack_if
    expected = sorted(
        f"-A INPUT ! -i {stack_if} -p tcp -m tcp --dport {port} -j DROP" for port in (2375, 2376)
    )
    for ipt in ("iptables", "ip6tables"):
        rules = _host("exec", box.name, ipt, "-S", "INPUT").stdout.splitlines()
        assert sorted(rule for rule in rules if rule.endswith("-j DROP")) == expected, rules
    gateway = _bridge_gateway(box)
    assert _probe(box, f"{gateway}:2375") == {f"{gateway}:2375": "BLOCKED"}


def test_dind_does_not_start_without_its_stack_address(stack_sandbox: _StackSandbox) -> None:
    """No interface holding the address the entrypoint names: no daemon at all."""
    named = str(ipaddress.ip_address(stack_sandbox.address) + 1)
    elsewhere = str(ipaddress.ip_address(stack_sandbox.address) + 2)
    refused = _host(
        "run",
        "--rm",
        "--ip",
        elsewhere,
        *_compose_dind_argv(stack_sandbox.network, named),
        timeout=120,
    )
    assert refused.returncode != 0
    assert f"no interface holds {named}" in refused.stderr


# ---------------------------------------------------------------------------
# The worker's own name, from the engine's DNS
# ---------------------------------------------------------------------------
#
# Not egress, but the same kind of gap: the worker derives its id from a
# reverse lookup of its own address (``_derive_worker_id_from_container_name``
# in apps/worker/run.py) so that it needs no host Docker socket. The unit
# tests in test_worker_id.py mock the resolver, so they prove the worker reads
# an answer correctly, not that the engine gives that answer. If it stopped,
# every worker would fall back to its container ID and a recreated worker
# would strand the runs pinned to it.


def _own_names(name: str, network: str) -> tuple[str, bool]:
    """What a container named ``name`` on ``network`` learns from the engine's DNS.

    The name its own address is called, and whether ``name`` resolves back to
    that address.
    """
    looked_up = _host(
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        network,
        "--entrypoint",
        "sh",
        _DIND_IMAGE,
        "-c",
        # The trailing dot makes the name absolute, as the worker asks it: a
        # runner's search domain would otherwise be appended to it. The forward
        # lookup may fail without failing the command; the caller checks it.
        'ip="$(hostname -i)"; echo "own=$ip"; nslookup "$ip"; echo "---forward---"; '
        f'nslookup "{name}." || true',
        timeout=600,
    )
    assert looked_up.returncode == 0, looked_up.stderr or looked_up.stdout
    reverse, _, forward = looked_up.stdout.partition("---forward---")
    own = re.search(r"own=(\S+)", reverse)
    names = re.findall(r"name = (\S+)", reverse)
    assert own and names, looked_up.stdout
    resolved = re.findall(r"Address(?: \d+)?:\s*(\S+)", forward.split("Name:", 1)[-1])
    return names[0].rstrip("."), own.group(1) in resolved


def test_the_engine_names_a_container_for_its_own_address() -> None:
    """``<container name>.<network name>``, and the same after the container is recreated."""
    suffix = uuid.uuid4().hex[:8]
    network = f"hegemony-itest-id-{suffix}"
    name = f"hegemony-itest-worker-{suffix}-1"
    assert _host("network", "create", network).returncode == 0
    try:
        first, _ = _own_names(name, network)
        # --rm removed that container; this one is a new container, with a new
        # ID, under the same name: what `docker compose up` does on recreation.
        second, _ = _own_names(name, network)
    finally:
        _host("rm", "-f", name)
        _host("network", "rm", network)

    assert first == f"{name}.{network}"
    assert second == first
    # One dot: the worker keeps the part before it.
    assert first.split(".", 1)[0] == name


def test_the_engine_resolves_a_dotted_container_name_back_to_it() -> None:
    """Dots in both names leave no one place to cut the reverse answer.

    The worker then asks which leading part resolves to its own address, so
    the engine has to answer that for the container's own, dotted, name.
    """
    suffix = uuid.uuid4().hex[:8]
    network = f"hegemony-itest-id-{suffix}.net"
    name = f"hegemony-itest-worker.{suffix}-1"
    assert _host("network", "create", network).returncode == 0
    try:
        reverse, name_resolves_to_own_address = _own_names(name, network)
    finally:
        _host("rm", "-f", name)
        _host("network", "rm", network)

    assert reverse == f"{name}.{network}"
    assert name_resolves_to_own_address
