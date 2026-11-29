# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress-policy enforcement on the sandbox daemon (container-sandbox.md#enforcement).

Everything here runs against a faked docker CLI: what is pinned is the
fail-closed decision tree (unset endpoint, missing/mismatched attestation,
digest mismatch, helper failure), the generated DOCKER-USER rule program
(order, ownership comments, backend sanity check), and the janitor's
only-orphans sweep.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import shlex
import shutil
import subprocess
import textwrap
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apps.worker.egress_enforcement import (
    SANDBOX_ATTESTATION,
    EgressEnforcementError,
    SandboxMarkerUnavailableError,
    StepEgress,
    _accounting_failures,
    _accounting_specs,
    _family_specs,
    build_firewall_script,
    cleanup_orphaned_egress_networks,
    collect_container_egress_counters,
    collect_egress_counters,
    container_chain_name,
    container_mac,
    current_step_docker_network,
    daemon_api_ports,
    egress_v6_subnet,
    format_egress_report,
    policy_has_ipv6,
    prepare_step_egress,
    reset_step_docker_network,
    rule_family,
    set_step_docker_network,
    subtract_egress_counters,
    verify_sandbox_marker,
)
from apps.worker.flow_activities import (
    _emit_step_egress_report,
    _prepare_container_egress,
    _read_step_egress_baseline,
)
from packages.core.egress import (
    EffectiveEgressPolicy,
    canonical_egress_policy,
    egress_network_name,
    egress_policy_digest,
)

_TOKEN = "unit-test-token"
# The real one, taken before any fixture replaces ``subprocess.run`` with a
# fake docker CLI: the stub-iptables harness below runs the helper program
# under a real shell and needs to spawn it from inside that fake.
_REAL_SUBPROCESS_RUN = subprocess.run
# A representative step MAC, used where the derivation itself is not the point.
_MAC = "02:42:ac:1f:00:5a"
_NETWORK_ID = "abcdef0123456789abcdef"
_BRIDGE = "br-abcdef012345"
_SUBNET = "10.213.0.0/24"


def _fake_settings(**overrides):
    base = dict(
        docker_bin="docker",
        container_docker_host="tcp://dind:2375",
        container_sandbox_token=_TOKEN,
        container_egress_helper_image="docker:28-dind",
        container_egress_nflog_group=0,
        container_egress_nflog_file="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeDocker:
    """Scripted responses for the docker CLI argv the module drives."""

    def __init__(self, *, marker_token: str | None = _TOKEN, existing_network: dict | None = None):
        self.calls: list[list[str]] = []
        self.marker_token = marker_token
        # Set to make the marker inspect fail with this stderr, the way a
        # daemon that stopped answering does, rather than answer it.
        self.marker_error: str | None = None
        # None = network absent until created; dict = pre-existing labels.
        self.network = existing_network
        self.helper_rc = 0
        self.helper_script: str | None = None
        self.helper_stdout = ""
        # Set to *execute* the helper program instead of answering it with
        # ``helper_stdout``: what the callable returns is what the helper run
        # returns (see :class:`_StubIptables`).
        self.helper_runner: Callable[[str], subprocess.CompletedProcess[str]] | None = None
        # Space-separated subnets the IPAM inspect returns (matches the
        # "{{ range .IPAM.Config }}{{ .Subnet }} {{ end }}" format). Default
        # v4-only; a --ipv6 create adds the requested v6 subnet unless
        # ``daemon_lacks_ipv6`` simulates a daemon that ignored the flag and
        # ``daemon_rejects_ipv6`` one that fails the create outright.
        self.ipam_response = f"{_SUBNET} "
        self.daemon_lacks_ipv6 = False
        self.daemon_rejects_ipv6 = False
        self.bridge_option = ""
        # Hardware addresses the sweep sees attached to the policy network,
        # space-separated as the "{{ range .Containers }}{{ .MacAddress }}"
        # format returns them.
        self.attached_macs = ""
        self.containers_inspect_rc = 0
        self.removed_networks: list[str] = []
        self.create_argv: list[str] | None = None
        self.create_attempts: list[list[str]] = []
        # Helper image already on the sandbox daemon unless a test says
        # otherwise, so only the cold-pull cases drive a `docker pull`.
        self.helper_image_present = True
        self.pull_rc = 0
        self.pull_argv: list[str] | None = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        cmd = argv[1:]
        if cmd[:2] == ["volume", "inspect"]:
            if self.marker_error is not None:
                return SimpleNamespace(returncode=1, stdout="", stderr=self.marker_error)
            if self.marker_token is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="no such volume")
            return SimpleNamespace(returncode=0, stdout=f"{self.marker_token}\n", stderr="")
        if cmd[:2] == ["image", "inspect"]:
            if self.helper_image_present:
                return SimpleNamespace(returncode=0, stdout="[]\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="No such image")
        if cmd[0] == "pull":
            self.pull_argv = list(cmd)
            if self.pull_rc == 0:
                self.helper_image_present = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="manifest unknown")
        if cmd[:2] == ["network", "inspect"]:
            if self.network is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            if "len .Containers" in cmd[-1]:
                # The self-heal's in-use probe. attached_macs is the fake's
                # single source of attachment truth, so the count derives
                # from it rather than being a second knob that can disagree.
                count = len(self.attached_macs.split())
                return SimpleNamespace(returncode=0, stdout=f"{count}\n", stderr="")
            if "Containers" in cmd[-1]:
                # The sweep's liveness signal: what is attached right now.
                if self.containers_inspect_rc != 0:
                    return SimpleNamespace(returncode=1, stdout="", stderr="inspect failed")
                return SimpleNamespace(returncode=0, stdout=f"{self.attached_macs}\n", stderr="")
            if "IPAM" in cmd[-1]:
                return SimpleNamespace(returncode=0, stdout=f"{self.ipam_response}\n", stderr="")
            if "bridge.name" in cmd[-1]:
                # No explicit bridge option: docker derives br-<id[:12]>.
                return SimpleNamespace(
                    returncode=0, stdout=f"{self.bridge_option}\t{_NETWORK_ID}\n", stderr=""
                )
            return SimpleNamespace(
                returncode=0,
                stdout=f"{self.network['digest']}\t{self.network['policy']}\n",
                stderr="",
            )
        if cmd[:2] == ["network", "rm"]:
            self.network = None
            self.removed_networks.append(cmd[2])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["network", "create"]:
            self.create_attempts.append(list(cmd))
            if "--ipv6" in cmd and self.daemon_rejects_ipv6:
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="could not find an available IPv6 subnet"
                )
            self.create_argv = list(cmd)
            digest = next(
                a.split("=", 1)[1] for a in cmd if a.startswith("hegemony.egress.digest=")
            )
            policy = next(
                a.split("=", 1)[1] for a in cmd if a.startswith("hegemony.egress.policy=")
            )
            self.network = {"digest": digest, "policy": policy}
            subnets = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--subnet"]
            v6 = next((s for s in subnets if ":" in s), "")
            if "--ipv6" in cmd and not self.daemon_lacks_ipv6 and v6:
                self.ipam_response = f"{self.ipam_response}{v6} "
            return SimpleNamespace(returncode=0, stdout="net-id\n", stderr="")
        if cmd[0] == "run":
            self.helper_script = cmd[-1]
            if self.helper_runner is not None:
                ran = self.helper_runner(cmd[-1])
                return SimpleNamespace(
                    returncode=ran.returncode, stdout=ran.stdout, stderr=ran.stderr
                )
            return SimpleNamespace(
                returncode=self.helper_rc,
                stdout=self.helper_stdout,
                stderr="helper failed" * (self.helper_rc != 0),
            )
        raise AssertionError(f"unexpected docker argv: {argv}")


class _StubIptables:
    """A stand-in ``iptables``/``ip6tables`` on PATH, so the helper program runs for real.

    :class:`_FakeDocker` answers ``docker run`` with scripted stdout and never
    executes the program. That is right for pinning the program's *text*, and
    blind to the one property that lives in how ``sh`` runs it: an accounting
    group whose first append the backend rejects has to be caught under
    ``set -e``, undone, and reported — not fail the step, and not pass in
    silence. This stub lets a test run the generated script under a real
    shell without a kernel. It keeps chain existence in a directory (one file
    per chain, so ``-N``, ``-E``, ``-X`` and ``-n -L`` agree with each other),
    records every invocation in order, and rejects an append naming
    ``reject_target`` the way a kernel without that target does.
    """

    def __init__(self, root: pathlib.Path, *, reject_target: str = "NFLOG") -> None:
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "calls.log"
        chains = root / "chains"
        stub = textwrap.dedent(f"""\
            #!/bin/sh
            name=$(basename "$0")
            printf '%s %s\\n' "$name" "$*" >> {shlex.quote(str(self.log))}
            chains={shlex.quote(str(chains))}/$name
            mkdir -p "$chains"
            case "$1" in
              -N) [ -e "$chains/$2" ] && {{ echo "$name: Chain already exists." >&2; exit 1; }}
                  : > "$chains/$2";;
              -E) mv "$chains/$2" "$chains/$3";;
              -X) rm -f "$chains/$2";;
              -n) [ "$3" = DOCKER-USER ] || [ "$3" = INPUT ] || [ -e "$chains/$3" ] || exit 1;;
              -C) exit 1;;
              -A) case " $* " in *" -j {reject_target} "*)
                    echo "$name v1.8.10 (nf_tables): Couldn't load target \\`{reject_target}':No such file or directory" >&2
                    exit 2;;
                  esac;;
            esac
            exit 0
            """)
        for name in ("iptables", "ip6tables"):
            path = self.bin / name
            path.write_text(stub)
            path.chmod(0o755)

    def run(self, script: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"}
        return _REAL_SUBPROCESS_RUN(
            ["sh", "-c", script], capture_output=True, text=True, env=env, timeout=60
        )

    @property
    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture(autouse=True)
def _sandbox_attested(mark_sandbox_attested: Callable[[str], None]) -> None:
    """Every test here runs in a worker that attested the sandbox ``_fake_settings`` names.

    ``prepare_step_egress`` refuses a policied step before it touches the daemon
    until this process has attested the endpoint, the way a degraded start leaves
    it. The rest of this module pins what happens on an attested endpoint, so the
    attestation is recorded here the way a startup attestation records it, rather
    than the refusal being switched off. The tests of the refusal itself clear it.
    """
    mark_sandbox_attested(_fake_settings().container_docker_host)


@pytest.fixture
def fake_docker(monkeypatch: pytest.MonkeyPatch) -> _FakeDocker:
    fake = _FakeDocker()
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    return fake


_ALLOW_POLICY = EffectiveEgressPolicy(
    mode="allow-listed", allow=("172.20.30.0/24:22/tcp",), deny=("8.8.8.8",)
)


# ── Decision tree ─────────────────────────────────────────────────────────────


async def test_open_policy_needs_nothing(fake_docker: _FakeDocker) -> None:
    assert await prepare_step_egress(EffectiveEgressPolicy()) == StepEgress()
    assert fake_docker.calls == []


async def test_deny_all_short_circuits_to_none(fake_docker: _FakeDocker) -> None:
    assert (await prepare_step_egress(EffectiveEgressPolicy(mode="deny-all"))).network == "none"
    assert fake_docker.calls == []


async def test_fails_closed_without_sandbox_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_docker_host=""),
    )
    with pytest.raises(EgressEnforcementError, match="Docker-in-Docker sandbox"):
        await prepare_step_egress(_ALLOW_POLICY)


async def test_fails_closed_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_sandbox_token=""),
    )
    with pytest.raises(EgressEnforcementError, match="HEGEMONY_CONTAINER_SANDBOX_TOKEN"):
        await prepare_step_egress(_ALLOW_POLICY)


async def test_fails_closed_on_unmarked_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDocker(marker_token=None)
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    with pytest.raises(EgressEnforcementError, match="no sandbox marker") as refused:
        await prepare_step_egress(_ALLOW_POLICY)
    # The CLI's own words ride along: they tell a missing volume apart from a
    # daemon that stopped answering.
    assert "(docker: no such volume)" in str(refused.value)
    # Refused before any helper container could exist.
    assert not any(call[1] == "run" for call in fake.calls)


async def test_fails_closed_on_token_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDocker(marker_token="some-other-token")
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    with pytest.raises(EgressEnforcementError, match="token mismatch") as refused:
        await prepare_step_egress(_ALLOW_POLICY)
    # Re-running dind-init alone keeps the old label, so the way out is named.
    assert "remove hegemony-sandbox-marker inside the sandbox" in str(refused.value)
    assert not any(call[1] == "run" for call in fake.calls)


# ── A sandbox this process has not attested ──────────────────────────────────
#
# The step dispatch prepares egress before the handler asks for its container
# runtime, which is where an unattested sandbox refuses a container step. The
# refusal has to come first here too: on a degraded start, anything that
# answers at the endpoint would otherwise get a policy network and firewall
# rules, possibly while the background attestation sweeps the same daemon.


@pytest.mark.parametrize("attested", ["", "tcp://another-sandbox:2375"])
async def test_an_unattested_sandbox_is_refused_before_any_docker_call(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch, attested: str
) -> None:
    """Nothing is attested yet, or only another endpoint: no daemon call at all.

    The fake daemon carries the right marker, so the per-step marker check
    alone would pass it; that is the case a degraded start is in once the
    sandbox answers, before the background attestation has recorded it.
    """
    monkeypatch.setattr(SANDBOX_ATTESTATION, "endpoint", attested)

    with pytest.raises(EgressEnforcementError, match="not attested yet") as refused:
        await prepare_step_egress(_ALLOW_POLICY, None, "step-run-1")

    assert fake_docker.calls == []
    assert "tcp://dind:2375" in str(refused.value)
    assert "Last attempt" not in str(refused.value)


async def test_the_unattested_refusal_carries_the_last_attestation_failure(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The background attestation's last failure says why, as container_runtime() does."""
    monkeypatch.setattr(SANDBOX_ATTESTATION, "endpoint", "")
    monkeypatch.setattr(SANDBOX_ATTESTATION, "last_error", "lookup dind: no such host")

    with pytest.raises(EgressEnforcementError) as refused:
        await prepare_step_egress(_ALLOW_POLICY)

    assert str(refused.value).endswith(". Last attempt: lookup dind: no such host")
    assert fake_docker.calls == []


async def test_a_degraded_start_fails_a_policied_step_without_touching_the_daemon(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the step dispatch: a failed step with the refusal, and no daemon call."""
    monkeypatch.setattr(SANDBOX_ATTESTATION, "endpoint", "")

    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
        {"image": "alpine:3.20"},
        None,
        "step-run-1",
    )

    assert egress == StepEgress()
    assert error is not None and "not attested yet" in error
    assert fake_docker.calls == []


# ── Marker verdicts, and a marker that could not be read ─────────────────────
#
# Worker startup and the background attestation act on the difference: a
# verdict refuses the daemon (the worker stops), while a marker that could
# not be read only means the daemon has not answered yet.

_SANDBOX_ENV = {"DOCKER_HOST": "tcp://dind:2375"}


@pytest.mark.parametrize("label", [f"{_TOKEN}  ", f" {_TOKEN}", f"\t{_TOKEN} "])
async def test_marker_token_is_compared_stripped(
    monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    """dind-init stamps the env value verbatim, whitespace included.

    The API's pruning job compares through the same helper
    (``sandbox_token_matches``), so the worker and the job cannot disagree
    about whether one daemon is the sandbox.
    """
    monkeypatch.setattr("subprocess.run", _FakeDocker(marker_token=label))
    await verify_sandbox_marker("docker", _SANDBOX_ENV, _TOKEN)
    await verify_sandbox_marker("docker", _SANDBOX_ENV, f" {_TOKEN}\n")


@pytest.mark.parametrize(
    ("marker", "message"),
    [(None, "no sandbox marker"), ("another-stacks-token", "token mismatch")],
)
async def test_marker_verdicts_are_not_an_unreadable_marker(
    monkeypatch: pytest.MonkeyPatch, marker: str | None, message: str
) -> None:
    monkeypatch.setattr("subprocess.run", _FakeDocker(marker_token=marker))
    with pytest.raises(EgressEnforcementError, match=message) as refused:
        await verify_sandbox_marker("docker", _SANDBOX_ENV, _TOKEN)
    assert not isinstance(refused.value, SandboxMarkerUnavailableError)


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot connect to the Docker daemon at tcp://dind:2375. Is the docker daemon running?",
        'error during connect: Get "http://dind:2375/v1.47/volumes/hegemony-sandbox-marker": '
        + "dial tcp: lookup dind on 127.0.0.11:53: no such host",
        "",
    ],
)
async def test_a_failed_marker_inspect_is_no_verdict(
    monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    """Only "no such volume" says the marker is absent; any other failure is undetermined."""
    fake = _FakeDocker()
    fake.marker_error = stderr
    monkeypatch.setattr("subprocess.run", fake)
    with pytest.raises(
        SandboxMarkerUnavailableError, match="could not read the sandbox marker"
    ) as unread:
        await verify_sandbox_marker("docker", _SANDBOX_ENV, _TOKEN)
    assert "tcp://dind:2375" in str(unread.value)
    assert stderr[:40] in str(unread.value)


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(cmd="docker", timeout=30),
        FileNotFoundError(2, "No such file or directory", "docker"),
    ],
)
async def test_a_docker_cli_that_cannot_answer_is_no_verdict(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr("subprocess.run", fail)
    with pytest.raises(SandboxMarkerUnavailableError) as unread:
        await verify_sandbox_marker("docker", _SANDBOX_ENV, _TOKEN)
    # Worker startup attests through this as well, where no egress is being
    # programmed; the message must not send the operator looking for it.
    assert "egress" not in str(unread.value)


async def test_an_unreadable_marker_still_fails_a_policied_step_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No verdict is not a pass: the step is refused before any helper exists."""
    fake = _FakeDocker()
    fake.marker_error = "Cannot connect to the Docker daemon"
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    with pytest.raises(EgressEnforcementError, match="could not read the sandbox marker"):
        await prepare_step_egress(_ALLOW_POLICY)
    assert not any(call[1] == "run" for call in fake.calls)


async def test_fails_closed_on_reused_name_with_different_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDocker(existing_network={"digest": "f" * 64, "policy": "{}"})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    with pytest.raises(EgressEnforcementError, match="does not match"):
        await prepare_step_egress(_ALLOW_POLICY)


async def test_fails_closed_when_helper_fails(fake_docker: _FakeDocker) -> None:
    fake_docker.helper_rc = 1
    with pytest.raises(EgressEnforcementError, match="failed to program egress rules"):
        await prepare_step_egress(_ALLOW_POLICY)


async def test_happy_path_provisions_and_returns_network(fake_docker: _FakeDocker) -> None:
    name = (await prepare_step_egress(_ALLOW_POLICY)).network
    assert name == egress_network_name(egress_policy_digest(_ALLOW_POLICY, _TOKEN))

    create = next(c for c in fake_docker.calls if c[1:3] == ["network", "create"])
    assert "com.docker.network.bridge.enable_icc=false" in create
    assert f"hegemony.egress.digest={egress_policy_digest(_ALLOW_POLICY, _TOKEN)}" in create
    assert f"hegemony.egress.policy={canonical_egress_policy(_ALLOW_POLICY)}" in create

    helper = next(c for c in fake_docker.calls if c[1] == "run")
    assert "--network" in helper and "host" in helper
    assert "NET_ADMIN" in helper
    assert fake_docker.helper_script is not None


async def test_policy_network_identity_is_keyed_by_the_sandbox_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Name, digest label and IPv6 subnet all come from the token-keyed digest.

    Two stacks with different tokens name the same policy differently, while
    the same token always yields the same network. The unkeyed SHA-256 of the
    canonical policy appears nowhere in what the worker sends the daemon.
    """
    unkeyed = hashlib.sha256(canonical_egress_policy(_ALLOW_POLICY).encode()).hexdigest()
    names: dict[str, str] = {}
    for token in (_TOKEN, "another-sandbox-token", _TOKEN):
        fake = _FakeDocker(marker_token=token)
        monkeypatch.setattr("subprocess.run", fake)
        monkeypatch.setattr(
            "apps.worker.egress_enforcement.get_settings",
            lambda token=token: _fake_settings(container_sandbox_token=token),
        )
        name = (await prepare_step_egress(_ALLOW_POLICY)).network
        digest = egress_policy_digest(_ALLOW_POLICY, token)
        assert name == egress_network_name(digest)
        assert names.setdefault(token, name) == name
        create = fake.create_argv
        assert create is not None
        assert f"hegemony.egress.digest={digest}" in create
        assert egress_v6_subnet(digest) in create
        sent = "\n".join(" ".join(call) for call in fake.calls) + (fake.helper_script or "")
        assert unkeyed[:16] not in sent
        assert egress_v6_subnet(unkeyed) not in sent
        # The key itself is never handed to the daemon.
        assert token not in sent
    assert names[_TOKEN] != names["another-sandbox-token"]


# ── Helper image ──────────────────────────────────────────────────────────────


class _EmitRecorder:
    """Stands in for the step's progress sink."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, message, device_id=None, attrs=None) -> bool:
        self.calls.append((message, dict(attrs or {})))
        return True


async def test_present_helper_image_is_not_pulled(fake_docker: _FakeDocker) -> None:
    """The common case stays silent — no pull, no events after the first step."""
    emit = _EmitRecorder()
    await prepare_step_egress(_ALLOW_POLICY, emit)

    assert fake_docker.pull_argv is None
    assert emit.calls == []


async def test_cold_helper_image_pull_is_reported(fake_docker: _FakeDocker) -> None:
    """A missing helper image is pulled up front and announced as events.

    Left to ``docker run`` the pull is silent, so the step sits between
    "started" and its first progress event for as long as the download takes.
    """
    fake_docker.helper_image_present = False
    emit = _EmitRecorder()

    name = (await prepare_step_egress(_ALLOW_POLICY, emit)).network
    assert name == egress_network_name(egress_policy_digest(_ALLOW_POLICY, _TOKEN))

    assert fake_docker.pull_argv == ["pull", "docker:28-dind"]
    # Pulled before the helper runs, not after it failed to start
    pull_index = next(i for i, c in enumerate(fake_docker.calls) if c[1] == "pull")
    run_index = next(i for i, c in enumerate(fake_docker.calls) if c[1] == "run")
    assert pull_index < run_index

    milestones = [attrs.get("milestone") for _msg, attrs in emit.calls]
    assert milestones == ["egress_image_pull_start", "egress_image_pull_complete"]
    start_msg, start_attrs = emit.calls[0]
    assert "docker:28-dind" in start_msg
    assert start_attrs["image"] == "docker:28-dind"
    _done_msg, done_attrs = emit.calls[1]
    assert "egress_image_pull_duration_seconds" in done_attrs


async def test_helper_image_pull_failure_fails_closed(fake_docker: _FakeDocker) -> None:
    fake_docker.helper_image_present = False
    fake_docker.pull_rc = 1
    with pytest.raises(EgressEnforcementError, match="failed to pull the egress helper image"):
        await prepare_step_egress(_ALLOW_POLICY, _EmitRecorder())


async def test_helper_image_pull_survives_a_failing_emitter(fake_docker: _FakeDocker) -> None:
    """Progress reporting must never be what fails a step."""
    fake_docker.helper_image_present = False

    async def exploding_emit(message, device_id=None, attrs=None):
        raise RuntimeError("event sink down")

    name = (await prepare_step_egress(_ALLOW_POLICY, exploding_emit)).network
    assert name == egress_network_name(egress_policy_digest(_ALLOW_POLICY, _TOKEN))


async def test_reuse_of_matching_network_skips_create(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDocker(
        existing_network={
            "digest": egress_policy_digest(_ALLOW_POLICY, _TOKEN),
            "policy": canonical_egress_policy(_ALLOW_POLICY),
        }
    )
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    name = (await prepare_step_egress(_ALLOW_POLICY)).network
    assert name == egress_network_name(egress_policy_digest(_ALLOW_POLICY, _TOKEN))
    assert not any(c[1:3] == ["network", "create"] for c in fake.calls)
    # Rules are still re-asserted on every policied launch.
    assert any(c[1] == "run" for c in fake.calls)


# ── Rule program ──────────────────────────────────────────────────────────────


def _build_statements(script: str, ipt: str = "iptables") -> list[str]:
    """The statements of the one line that creates and fills this family's chain."""
    line = next(ln for ln in script.splitlines() if ln.startswith(f"if ! {ipt} -n -L HEG-"))
    return [stmt.removeprefix("then ") for stmt in line.split("; ")]


def _chain_rules(script: str, ipt: str = "iptables") -> list[str]:
    """The rule specs the script appends to its policy chain, in order."""
    prefix = f"{ipt} -A "
    return [
        stmt[len(prefix) :].split(" ", 1)[1]
        for stmt in _build_statements(script, ipt)
        if stmt.startswith(prefix)
    ]


def _chain_name(script: str, ipt: str = "iptables") -> str:
    """The published (content-keyed) chain name — the "is it current?" test."""
    # `if ! <ipt> -n -L <chain> >/dev/null 2>&1`
    return _build_statements(script, ipt)[0].split()[5]


def _retire_block(script: str, ipt: str = "iptables") -> str:
    """The capture-then-delete pair that retires this policy's stale jumps."""
    lines = script.splitlines()
    start = next(
        i for i, ln in enumerate(lines) if ln.startswith(f"stale=$({{ {ipt} -S DOCKER-USER")
    )
    return "\n".join(lines[start : start + 2])


def _staging_name(script: str, ipt: str = "iptables") -> str:
    """The scratch chain this launch builds in before publishing."""
    return next(
        stmt.split()[-1] for stmt in _build_statements(script, ipt) if stmt.startswith(f"{ipt} -N ")
    )


class TestIptablesScript:
    def test_order_and_ownership(self) -> None:
        policy = EffectiveEgressPolicy(
            mode="allow-listed",
            allow=("172.20.30.0/24:22/tcp", "10.9.0.1/32"),
            deny=("8.8.8.8",),
        )
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef"
        )
        lines = script.splitlines()

        assert "iptables -n -L DOCKER-USER >/dev/null" in lines
        ordered = _chain_rules(script)
        # 0: return traffic accepted by destination scope (not source).
        assert "ESTABLISHED,RELATED" in ordered[0] and f"-d {_SUBNET}" in ordered[0]
        assert f"-s {_SUBNET} " not in ordered[0]
        # 1: container-to-container isolation drop, before any deny/allow.
        assert f"-s {_SUBNET} -d {_SUBNET} " in ordered[1] and ordered[1].endswith("-j DROP")
        # 2: deny wins over allow.
        assert " -j DROP" in ordered[2] and "8.8.8.8" in ordered[2]
        # 3-4: the allow accepts.
        assert all(" -j ACCEPT" in line for line in ordered[3:5])
        # last: the allow-listed default drop (bare source scope, no -d).
        assert ordered[-1] == f"-s {_SUBNET} -j DROP"
        # Ownership now lives on the DOCKER-USER jumps (the chain itself is the
        # boundary), and both directions reach the same chain.
        chain = _chain_name(script)
        jumps = [ln for ln in lines if "-I DOCKER-USER 1 " in ln]
        assert len(jumps) == 2
        assert all(f"--comment hegemony-egress-abc -j {chain}" in ln for ln in jumps)
        assert any(f"-s {_SUBNET} " in ln for ln in jumps)
        assert any(f"-d {_SUBNET} " in ln for ln in jumps)

    def test_unchanged_rules_reprogram_nothing(self) -> None:
        # The window fix: the chain is named for its content, so a re-assertion
        # of an identical policy finds it published and rewrites no rule at all
        # — where the previous scheme deleted the whole block and reinserted it
        # rule by rule, leaving concurrent steps unenforced in between.
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",))
        first = build_firewall_script(policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="a1b2c3d4")
        again = build_firewall_script(policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="a1b2c3d4")
        assert first == again
        statements = _build_statements(first)
        # The guard is a *listing* of the published chain — read-only, so the
        # already-current path touches nothing.
        assert statements[0] == f"if ! iptables -n -L {_chain_name(first)} >/dev/null 2>&1"
        # Chain creation and population happen only behind that guard: no other
        # line of the script may create or append.
        for line in first.splitlines():
            if line.startswith("if ! iptables -n -L HEG-"):
                continue
            assert "iptables -A " not in line and "iptables -N " not in line

    def test_the_chain_is_published_by_rename_not_filled_in_place(self) -> None:
        # A chain filled under its final name is reachable while incomplete: a
        # helper killed midway leaves one that *exists* — so the next launch
        # reads it as current — but is missing the deny and default-drop rules
        # that come last. Build in a per-launch scratch chain and rename, so
        # the published name never names a partial rule set.
        policy = EffectiveEgressPolicy(
            mode="allow-listed", allow=("10.9.0.1/32",), deny=("8.8.8.8",)
        )
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="a1b2c3d4"
        )
        chain, stage = _chain_name(script), _staging_name(script)
        assert stage == "HEGT-a1b2c3d4-4" and stage != chain
        statements = _build_statements(script)
        assert statements[1] == f"iptables -N {stage}"
        # Every rule goes into the scratch chain, never into the published one.
        appends = [s for s in statements if s.startswith("iptables -A ")]
        assert appends and all(s.startswith(f"iptables -A {stage} ") for s in appends)
        assert f"iptables -A {chain} " not in script
        # The rename comes after the last append, and losing the race is not fatal.
        assert statements.index(f"if ! iptables -E {stage} {chain} 2>/dev/null") > statements.index(
            appends[-1]
        )
        assert f"iptables -X {stage}" in script
        # Whatever happened, a jump is only installed once the chain is there.
        lines = script.splitlines()
        assert lines.index(f"iptables -n -L {chain} >/dev/null") < min(
            i for i, ln in enumerate(lines) if "-I DOCKER-USER 1 " in ln
        )

    def test_a_per_launch_nonce_keeps_concurrent_builds_apart(self) -> None:
        # Two steps programming the same policy at the same time must not
        # append into one another's half-built chain.
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",))
        one = build_firewall_script(policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="aaaaaaaa")
        two = build_firewall_script(policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="bbbbbbbb")
        assert _staging_name(one) != _staging_name(two)
        # They still converge on the same published chain — same content, same
        # name — so the loser's rename fails and it simply uses the winner's.
        assert _chain_name(one) == _chain_name(two)

    def test_dual_stack_staging_chains_are_per_family(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",))
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET, 6: "fd00:1::/64"}, nonce="a1b2c3d4"
        )
        assert _staging_name(script, "iptables") == "HEGT-a1b2c3d4-4"
        assert _staging_name(script, "ip6tables") == "HEGT-a1b2c3d4-6"

    def test_changed_rules_get_a_new_chain(self) -> None:
        # Content-keyed naming: a policy whose *resolved* rules differ lands on
        # a different chain, so the jump swap points at a fully built rule set
        # rather than mutating the live one.
        base = EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",))
        other = EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.2/32",))
        a = _chain_name(
            build_firewall_script(base, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef")
        )
        b = _chain_name(
            build_firewall_script(other, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef")
        )
        assert a != b
        # v4 and v6 halves never share a chain either.
        dual = build_firewall_script(
            base, "hegemony-egress-abc", {4: _SUBNET, 6: "fd00:1::/64"}, nonce="deadbeef"
        )
        assert _chain_name(dual, "iptables") != _chain_name(dual, "ip6tables")

    def test_new_jumps_are_installed_before_old_ones_are_retired(self) -> None:
        # Ordering is the whole point: retiring the previous jump before the
        # new one exists would reopen the very window this scheme removes.
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        lines = script.splitlines()
        last_install = max(i for i, ln in enumerate(lines) if "-I DOCKER-USER 1 " in ln)
        retire = next(i for i, ln in enumerate(lines) if ln.startswith("stale=$("))
        assert last_install < retire

    def test_isolation_drop_present_in_both_modes(self) -> None:
        # The container-to-container drop guards the isolation guarantee
        # independently of enable_icc=false, so it appears whenever a policy
        # network is provisioned — open-with-deny as well as allow-listed.
        isolation = f"-s {_SUBNET} -d {_SUBNET} -j DROP"
        allow_listed = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        open_with_deny = build_firewall_script(
            EffectiveEgressPolicy(mode="open", deny=("169.254.169.254",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        assert isolation in _chain_rules(allow_listed)
        assert isolation in _chain_rules(open_with_deny)

    def test_retire_loop_deletes_by_bare_spec(self) -> None:
        # Regression: the retire loop must turn `iptables -S` output ("-A
        # <chain> <spec>") into a valid `iptables -D <chain> <spec>` — reading
        # only "-A" into the throwaway var would leave the chain name in $rest
        # and delete-target "DOCKER-USER", which errors and reaps nothing
        # (stale jumps then accumulate on every re-assert).
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        retire = _retire_block(script)
        # Feed one representative `iptables -S` line through the exact shell the
        # script runs, echoing what would be deleted instead of calling iptables.
        sample = (
            "-A DOCKER-USER -s 10.213.0.0/24 -m comment --comment hegemony-egress-abc -j HEG-dead"
        )
        harness = retire.replace(
            "{ iptables -S DOCKER-USER; iptables -S INPUT; }",
            f"printf '%s\\n' {shlex.quote(sample)}",
        ).replace('iptables -D "$hook" $rest || true', 'echo "DEL:$hook $rest"')
        out = subprocess.run(
            ["sh", "-c", harness], capture_output=True, text=True, check=True
        ).stdout.strip()
        # The chain appears exactly once (as the -D target), never duplicated
        # into the spec, and the full comment-scoped spec is preserved.
        assert out == (
            "DEL:DOCKER-USER -s 10.213.0.0/24 -m comment --comment hegemony-egress-abc -j HEG-dead"
        )

    def test_retire_loop_keeps_the_current_jump(self) -> None:
        # The same loop must NOT delete the jump it just installed.
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        chain = _chain_name(script)
        retire = _retire_block(script)
        current = f"-A DOCKER-USER -s {_SUBNET} -m comment --comment hegemony-egress-abc -j {chain}"
        stale = (
            "-A DOCKER-USER -s 10.213.0.0/24 -m comment --comment hegemony-egress-abc -j HEG-old"
        )
        harness = retire.replace(
            "{ iptables -S DOCKER-USER; iptables -S INPUT; }",
            f"printf '%s\\n%s\\n' {shlex.quote(current)} {shlex.quote(stale)}",
        ).replace('iptables -D "$hook" $rest || true', 'echo "DEL:$rest"')
        out = subprocess.run(
            ["sh", "-c", harness], capture_output=True, text=True, check=True
        ).stdout.strip()
        assert "HEG-old" in out
        assert chain not in out

    def test_portless_and_protoless_rules(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:53",))
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef"
        )
        # No proto with a port → one rule per protocol.
        assert script.count("--dport 53") == 2
        assert "-p tcp --dport 53" in script and "-p udp --dport 53" in script

    def test_open_with_deny_has_no_default_drop(self) -> None:
        policy = EffectiveEgressPolicy(mode="open", deny=("169.254.169.254",))
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef"
        )
        # The bare "-s {subnet} -j DROP" default drop is allow-listed-only;
        # open mode has the isolation drop and the deny drop, but no catch-all.
        assert f"-s {_SUBNET} -j DROP" not in _chain_rules(script)
        assert "169.254.169.254" in script

    def test_port_range_renders_as_colon_range(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:1000-2000/udp",))
        script = build_firewall_script(
            policy, "hegemony-egress-abc", {4: _SUBNET}, nonce="deadbeef"
        )
        assert "-p udp --dport 1000:2000" in script


# ── Service-shorthand resolution ──────────────────────────────────────────────


async def test_unresolvable_service_fails_closed(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_gaierror(*args, **kwargs):
        raise OSError("Name or service not known")

    monkeypatch.setattr("socket.getaddrinfo", raise_gaierror)
    policy = EffectiveEgressPolicy(mode="allow-listed", allow=("dind:3000",))
    with pytest.raises(EgressEnforcementError, match="cannot resolve service 'dind'"):
        await prepare_step_egress(policy)


async def test_service_rules_resolve_to_host_routes(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("172.28.100.10", 0))],
    )
    policy = EffectiveEgressPolicy(mode="allow-listed", allow=("dind:3000",))
    await prepare_step_egress(policy)
    assert fake_docker.helper_script is not None
    assert "-d 172.28.100.10/32" in fake_docker.helper_script
    assert "--dport 3000" in fake_docker.helper_script


# ── Dual-stack (IPv6) enforcement ─────────────────────────────────────────────

_V6_POLICY = EffectiveEgressPolicy(
    mode="allow-listed",
    allow=("172.20.30.0/24:22/tcp", "[2001:db8::/32]:443/tcp"),
    deny=("[fe80::/10]",),
)
_NETWORK6 = egress_network_name(egress_policy_digest(_V6_POLICY, _TOKEN))
_V6_NET = egress_v6_subnet(egress_policy_digest(_V6_POLICY, _TOKEN))


def test_policy_has_ipv6_and_rule_family() -> None:
    assert policy_has_ipv6(_V6_POLICY) is True
    assert policy_has_ipv6(_ALLOW_POLICY) is False
    assert rule_family("[2001:db8::/32]:443/tcp") == 6
    assert rule_family("172.20.30.0/24:22/tcp") == 4
    # A service shorthand resolves to IPv4 /32s.
    assert rule_family("dind:3000") == 4


async def test_v4_only_policy_still_gets_dual_stack_network(fake_docker: _FakeDocker) -> None:
    # Regression: a v4-only policy must NOT strip the container's IPv6 — the
    # network is created dual-stack and v6 is governed by its own family
    # rules (here allow-listed: closed by the v6 default drop).
    await prepare_step_egress(_ALLOW_POLICY)
    assert fake_docker.create_argv is not None
    assert "--ipv6" in fake_docker.create_argv
    script = fake_docker.helper_script
    assert script is not None
    v6_net = egress_v6_subnet(egress_policy_digest(_ALLOW_POLICY, _TOKEN))
    v6_rules = _chain_rules(script, "ip6tables")
    assert any("ESTABLISHED,RELATED" in rule for rule in v6_rules)
    assert f"-s {v6_net} -j DROP" in v6_rules


async def test_v4_only_open_policy_leaves_v6_reachable(fake_docker: _FakeDocker) -> None:
    # The user-visible shape of the regression: "allow all except 1.1.1.1"
    # must keep IPv6 fully working — open mode adds no v6 drop beyond the
    # container-to-container isolation.
    policy = EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",))
    await prepare_step_egress(policy)
    script = fake_docker.helper_script
    assert script is not None
    v6_net = egress_v6_subnet(egress_policy_digest(policy, _TOKEN))
    v6_drops = [rule for rule in _chain_rules(script, "ip6tables") if rule.endswith("-j DROP")]
    # Two v6 drops and no more: the anti-spoof guard and the isolation rule.
    # No default drop, no stray deny — open mode leaves v6 reachable.
    assert v6_drops == [
        f"-i {_BRIDGE} ! -s {v6_net} -j DROP",
        f"-s {v6_net} -d {v6_net} -j DROP",
    ]


async def test_daemon_without_ipv6_falls_back_to_v4_only_for_v4_policy(
    fake_docker: _FakeDocker,
) -> None:
    fake_docker.daemon_rejects_ipv6 = True
    name = (await prepare_step_egress(_ALLOW_POLICY)).network
    assert name == _NETWORK
    # Dual-stack first, then the v4-only fallback. Nothing re-creates the
    # network any more: a fixed MAC needs no named subnet.
    assert len(fake_docker.create_attempts) == 2
    assert fake_docker.removed_networks == []
    assert "--ipv6" in fake_docker.create_attempts[0]
    assert "--ipv6" not in fake_docker.create_attempts[1]
    # ...and it names no subnet either: docker's IPAM picks the v4 range.
    assert "--subnet" not in fake_docker.create_attempts[1]
    # And the programmed script is v4-only.
    assert fake_docker.helper_script is not None
    assert "ip6tables -N" not in fake_docker.helper_script


async def test_v6_policy_fails_closed_when_daemon_rejects_ipv6(
    fake_docker: _FakeDocker,
) -> None:
    # No v4-only fallback when the policy names v6 destinations.
    fake_docker.daemon_rejects_ipv6 = True
    with pytest.raises(EgressEnforcementError, match="ip6tables enabled"):
        await prepare_step_egress(_V6_POLICY)
    assert len(fake_docker.create_attempts) == 1


async def test_v6_policy_creates_dual_stack_and_programs_both_tables(
    fake_docker: _FakeDocker,
) -> None:
    await prepare_step_egress(_V6_POLICY)
    assert fake_docker.create_argv is not None
    assert "--ipv6" in fake_docker.create_argv
    script = fake_docker.helper_script
    assert script is not None
    v6_rules = _chain_rules(script, "ip6tables")
    v4_rules = _chain_rules(script, "iptables")
    # Both tables are programmed.
    assert v4_rules and v6_rules
    # v6 allow lands in ip6tables, v4 allow in iptables — never crossed.
    assert any("2001:db8::/32" in r and "--dport 443" in r for r in v6_rules)
    assert any("172.20.30.0/24" in r and "--dport 22" in r for r in v4_rules)
    assert not any("2001:db8" in r for r in v4_rules)
    assert not any("172.20.30.0" in r for r in v6_rules)
    # Each family closes with its own default drop (allow-listed), scoped to
    # that family's subnet.
    assert f"-s {_SUBNET} -j DROP" in v4_rules
    assert f"-s {_V6_NET} -j DROP" in v6_rules


async def test_v6_policy_fails_closed_when_daemon_lacks_ipv6(fake_docker: _FakeDocker) -> None:
    # Daemon accepted the create but assigned no v6 subnet (no ip6tables): a
    # policy that names v6 destinations must not run half-enforced.
    fake_docker.daemon_lacks_ipv6 = True
    with pytest.raises(EgressEnforcementError, match="no IPv6 subnet"):
        await prepare_step_egress(_V6_POLICY)


async def test_fails_closed_on_multiple_v4_subnets(fake_docker: _FakeDocker) -> None:
    fake_docker.ipam_response = f"{_SUBNET} 10.99.0.0/24 "
    with pytest.raises(EgressEnforcementError, match="multiple IPv4 subnets"):
        await prepare_step_egress(_ALLOW_POLICY)


# ── Counter observability ─────────────────────────────────────────────────────

_NETWORK = egress_network_name(egress_policy_digest(_ALLOW_POLICY, _TOKEN))
_LISTING = (
    "FAMILY 4\n"
    f"     120     8000 ACCEPT     all  --  *      *       0.0.0.0/0            {_SUBNET}"
    f"        ctstate ESTABLISHED,RELATED\n"
    f"       0        0 DROP       all  --  *      *       {_SUBNET}        {_SUBNET}\n"
    f"      45     3000 ACCEPT     tcp  --  *      *       {_SUBNET}        172.20.30.0/24"
    f"       tcp dpt:22\n"
    f"      14      900 DROP       all  --  *      *       {_SUBNET}        0.0.0.0/0\n"
    "FAMILY 6\n"
    "       9      600 DROP       all  --  *      *       fd00:1::/64        ::/0\n"
)


async def test_collect_counters_none_without_a_sandbox_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_docker_host=""),
    )
    assert await collect_egress_counters(_NETWORK) is None


async def test_collect_counters_parses_listing(fake_docker: _FakeDocker) -> None:
    fake_docker.helper_stdout = _LISTING
    counters = await collect_egress_counters(_NETWORK)
    assert counters is not None
    assert [pkts for pkts, _ in counters] == [120, 0, 45, 14, 9]
    # Descriptions carry family, action/proto/src->dst, and qualifiers.
    assert counters[0][1].startswith(f"IPv4 ACCEPT all 0.0.0.0/0->{_SUBNET}")
    assert "ESTABLISHED,RELATED" in counters[0][1]
    assert counters[2][1] == f"IPv4 ACCEPT tcp {_SUBNET}->172.20.30.0/24 tcp dpt:22"
    # The v6 half is labelled as such: without the family the two halves of a
    # dual-stack policy render identically.
    assert counters[4][1].startswith("IPv6 DROP")


async def test_collect_counters_none_on_helper_failure(fake_docker: _FakeDocker) -> None:
    fake_docker.helper_rc = 1
    assert await collect_egress_counters(_NETWORK) is None


def test_format_egress_report_totals_drops_and_accepts() -> None:
    message, attrs = format_egress_report(
        _NETWORK,
        [
            (120, f"IPv4 ACCEPT all 0.0.0.0/0->{_SUBNET} ctstate ESTABLISHED,RELATED"),
            (0, f"IPv4 DROP all {_SUBNET}->{_SUBNET}"),
            (3, f"IPv4 DROP all {_SUBNET}->1.1.1.1"),
            (45, f"IPv4 ACCEPT tcp {_SUBNET}->172.20.30.0/24 tcp dpt:22"),
            (14, f"IPv4 DROP all {_SUBNET}->0.0.0.0/0"),
        ],
    )
    assert "17 packet(s) dropped" in message
    assert "165 accepted" in message
    # Human labels instead of raw iptables output.
    assert "3x IPv4 dropped to denied 1.1.1.1" in message
    assert "14x IPv4 dropped by default (destination not in allow list)" in message
    assert "45x IPv4 allowed to 172.20.30.0/24 tcp dpt:22" in message
    assert "120x IPv4 return traffic" in message
    # Zero-count rules are omitted from the detail.
    assert "isolation" not in message

    # ...and the same numbers, queryable rather than parsed back out of prose.
    assert attrs["egress_scope"] == "policy"
    assert attrs["egress_direction"] == "both"
    assert attrs["egress_packets_dropped"] == 17
    assert attrs["egress_packets_accepted"] == 165
    # Every rule, zero counts included: "the allow rule matched nothing" is
    # frequently the whole diagnosis and is invisible in the prose summary.
    assert len(attrs["egress_rules"]) == 5
    allow = next(r for r in attrs["egress_rules"] if r["role"] == "allow")
    assert allow == {
        "packets": 45,
        "family": 4,
        "action": "ACCEPT",
        "role": "allow",
        "destination": "172.20.30.0/24",
        "qualifier": "tcp dpt:22",
        "label": "IPv4 allowed to 172.20.30.0/24 tcp dpt:22",
    }
    isolation = next(r for r in attrs["egress_rules"] if r["role"] == "isolation")
    assert isolation["packets"] == 0


def test_format_egress_report_all_zero_explains_itself() -> None:
    # "0 dropped, 0 accepted — 0x …; 0x …" reads as noise; the all-zero case
    # names the two real explanations instead of dumping the rule table.
    message, attrs = format_egress_report(
        _NETWORK,
        [
            (0, f"IPv4 ACCEPT all 0.0.0.0/0->{_SUBNET} ctstate ESTABLISHED,RELATED"),
            (0, f"IPv4 DROP all {_SUBNET}->1.1.1.1"),
        ],
    )
    assert "no traffic matched" in message
    assert "1.1.1.1" not in message
    # The prose says "nothing happened"; the data still says which rules were
    # in force, which is what tells you the policy was the one you expected.
    assert attrs["egress_packets_dropped"] == 0
    assert [r["destination"] for r in attrs["egress_rules"]] == [_SUBNET, "1.1.1.1"]


def test_format_egress_report_flags_missing_rules() -> None:
    message, attrs = format_egress_report(_NETWORK, [])
    assert "no policy rules found" in message
    assert attrs["egress_rules"] == []


def test_format_egress_report_names_forged_source_drops() -> None:
    """The anti-spoof drop must not read as an ordinary default drop.

    `-i <bridge> ! -s <subnet> -j DROP` renders with the negation on the
    source and a wildcard destination — verified against real iptables — which
    is the same shape as the allow-listed default drop. Reporting it as one
    would hide a source-forgery attempt, and in `open` mode it would name a
    default drop that does not exist: the anti-spoof rule is the only DROP
    there with that shape.
    """
    message, attrs = format_egress_report(
        _NETWORK,
        [
            (7, f"IPv4 DROP all !{_SUBNET}->0.0.0.0/0"),
            (14, f"IPv4 DROP all {_SUBNET}->0.0.0.0/0"),
        ],
    )
    assert "7x IPv4 dropped forged source (not in the policy subnet)" in message
    # ...and the genuine default drop still reads as itself.
    assert "14x IPv4 dropped by default (destination not in allow list)" in message
    # A forged source is its own role in the data too, not a default drop:
    # querying for it is how you would ever notice one.
    assert [r["role"] for r in attrs["egress_rules"]] == ["spoof", "default"]


async def test_emit_report_skips_open_and_deny_all(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("counters must not be read without a policy network")

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", explode)
    emitted: list[str] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append(message)

    await _emit_step_egress_report(StepEgress(), emit)
    await _emit_step_egress_report(StepEgress(network="none"), emit)
    assert emitted == []


async def test_emit_report_surfaces_counters_as_run_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_collect(network):
        return [(7, f"IPv4 DROP all {_SUBNET}->0.0.0.0/0")]

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", fake_collect)
    emitted: list[str] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append(message)

    await _emit_step_egress_report(StepEgress(network=_NETWORK), emit)
    assert len(emitted) == 1
    assert "7 packet(s) dropped" in emitted[0]


async def test_emit_report_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken_collect(network):
        raise RuntimeError("daemon went away")

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", broken_collect)

    async def emit(message, device_id=None, attrs=None):
        raise AssertionError("nothing should be emitted")

    await _emit_step_egress_report(StepEgress(network=_NETWORK), emit)  # must not raise


# ── Dispatch gate (flow_activities) ───────────────────────────────────────────


async def test_dispatch_open_policy_skips_enforcement() -> None:
    egress, _, error = await _prepare_container_egress(None, {"image": "alpine:3.20"})
    assert (egress, error) == (StepEgress(), None)


async def test_dispatch_unresolvable_policy_fails_the_step_not_the_activity() -> None:
    """An unknown mode must come back as an error string, never as a raise.

    resolve_effective_egress refuses an unrecognised mode rather than resolving
    it to something permissive. A stored definition carrying one can never
    become valid, so raising here would fail the activity with a raw exception
    that Temporal retries forever, where every other enforcement failure on
    this path reports itself as a failed step.
    """
    egress, _, error = await _prepare_container_egress({"egress": {"mode": "allowlisted"}}, {})

    assert egress.network == ""
    assert error is not None and "unknown mode" in error


async def test_dispatch_network_disabled_needs_no_enforcement() -> None:
    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
        {"image": "alpine:3.20", "network_disabled": True},
    )
    assert (egress, error) == (StepEgress(), None)


@pytest.mark.parametrize(
    "option",
    [
        {"network_mode": "host"},
        {"attach_docker_socket": True},
        {"privileged": True},
        {"pid_mode": "host"},
        {"extra_mounts": ["/var/run/docker.sock:/var/run/docker.sock"]},
    ],
    ids=["network_mode", "attach_docker_socket", "privileged", "pid_mode", "extra_mounts"],
)
async def test_dispatch_fails_host_access_with_restrictive_policy(option: dict) -> None:
    # Every field of the denylist, not just one: for a flow-level-only policy
    # this dispatch check is the *sole* backstop (the API gate only inspects
    # nodes that declare step-level egress params), so shrinking the tuple is
    # an unguarded fail-open.
    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "deny-all"}},
        {"image": "alpine:3.20", **option},
    )
    assert egress.network == ""
    assert error is not None and "host-access" in error


@pytest.mark.parametrize(
    "option",
    [
        {"attach_docker_socket": True},
        {"extra_mounts": ["/var/run/docker.sock:/var/run/docker.sock"]},
    ],
    ids=["attach_docker_socket", "extra_mounts"],
)
async def test_dispatch_checks_host_access_before_network_disabled(option: dict) -> None:
    # Regression: `network_disabled` used to short-circuit ahead of the
    # host-access check, so a policied step holding the sandbox daemon's
    # socket launched with no error and no enforcement — and could start a
    # sibling container with any networking it liked. Disabling networking
    # narrows what the container may dial; it says nothing about a mounted
    # daemon socket.
    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
        {"image": "alpine:3.20", "network_disabled": True, **option},
    )
    assert egress.network == ""
    assert error is not None and "host-access" in error


def test_dispatch_and_admission_host_access_denylists_agree() -> None:
    # Two copies of one security decision (worker dispatch, API admission).
    # They must not drift.
    from apps.api.routers.flows.lifecycle import _RUN_CONTAINER_HOST_ACCESS_FIELDS
    from apps.worker.flow_activities import _CONTAINER_HOST_ACCESS_FIELDS

    assert set(_CONTAINER_HOST_ACCESS_FIELDS) == set(_RUN_CONTAINER_HOST_ACCESS_FIELDS)


async def test_dispatch_deny_all_yields_none_network() -> None:
    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "deny-all"}}, {"image": "alpine:3.20"}
    )
    assert (egress, error) == (StepEgress(network="none"), None)


async def test_dispatch_reports_enforcement_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_docker_host=""),
    )
    egress, _, error = await _prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
        {"image": "alpine:3.20"},
    )
    assert egress.network == ""
    assert error is not None and "Docker-in-Docker sandbox" in error


# ── Dispatch evidence: the policy the step ran under ──────────────────


async def test_dispatch_records_the_rules_it_programmed(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is the policy enforcement ran with, not a second resolution.

    Captured where the rules are written: what ``build_firewall_script``
    programs must be what the record calls enforced, a service rule as the
    address it resolved to. The record does not name the network the
    container launches on.
    """
    monkeypatch.setattr(
        "socket.getaddrinfo", lambda host, *a, **k: [(2, 1, 6, "", ("172.20.0.7", 0))]
    )
    programmed: list[EffectiveEgressPolicy] = []

    def capture(policy: EffectiveEgressPolicy, *args, **kwargs) -> str:
        programmed.append(policy)
        return build_firewall_script(policy, *args, **kwargs)

    monkeypatch.setattr("apps.worker.egress_enforcement.build_firewall_script", capture)

    egress, record, error = await _prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": ["gitea:3000"], "deny": ["8.8.8.8"]}},
        {"image": "alpine:3.20", "egress_mode": "allow-listed", "egress_allow": ["gitea:3000"]},
        None,
        "step-run-1#1",
    )

    assert error is None and record is not None
    content = record.artifact()
    assert content is not None
    [rules] = programmed
    assert content == {
        "mode": "allow-listed",
        "allow": ["gitea:3000"],
        "deny": ["8.8.8.8"],
        "sources": ["flow", "step"],
        "enforcement": "sandbox_firewall",
        "enforced_allow": list(rules.allow),
        "enforced_deny": list(rules.deny),
    }
    assert content["enforced_allow"] == ["172.20.0.7/32:3000"]
    # The network is the one named for this policy.
    assert egress.network == egress_network_name(
        egress_policy_digest(
            EffectiveEgressPolicy("allow-listed", ("gitea:3000",), ("8.8.8.8",)), _TOKEN
        )
    )


async def test_dispatch_records_a_deny_all_container_as_having_no_network() -> None:
    egress, record, error = await _prepare_container_egress(
        {"egress": {"mode": "deny-all"}}, {"image": "alpine:3.20"}
    )

    assert error is None and record is not None
    assert egress.network == "none"
    assert record.artifact() == {
        "mode": "deny-all",
        "allow": [],
        "deny": [],
        "sources": ["flow"],
        "enforcement": "no_network",
    }


@pytest.mark.parametrize(
    ("network_policy", "config", "enforcement", "mode"),
    [
        # Declared open with no deny rules: nothing to enforce, and the record says so.
        ({"egress": {"mode": "open"}}, {}, "none", "open"),
        (None, {"egress_mode": "open"}, "none", "open"),
        (
            {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
            {"network_disabled": True},
            "network_disabled",
            "allow-listed",
        ),
    ],
    ids=["flow-open", "step-open", "network-disabled"],
)
async def test_dispatch_records_a_step_with_nothing_to_program(
    network_policy: dict | None, config: dict, enforcement: str, mode: str
) -> None:
    egress, record, error = await _prepare_container_egress(
        network_policy, {"image": "alpine:3.20", **config}
    )

    assert (egress, error) == (StepEgress(), None)
    content = record.artifact() if record is not None else None
    assert content is not None
    assert (content["enforcement"], content["mode"]) == (enforcement, mode)
    assert "network" not in content and "enforced_allow" not in content


async def test_dispatch_records_nothing_without_a_declared_policy() -> None:
    _, record, error = await _prepare_container_egress(None, {"image": "alpine:3.20"})

    assert error is None and record is not None
    assert record.artifact() is None


@pytest.mark.parametrize(
    ("network_policy", "config"),
    [
        ({"egress": {"mode": "allowlisted"}}, {}),
        ({"egress": {"mode": "deny-all"}}, {"privileged": True}),
    ],
    ids=["unresolvable", "host-access"],
)
async def test_dispatch_records_nothing_for_a_refused_step(
    network_policy: dict, config: dict
) -> None:
    """A refused step never launches, so there is no policy it ran under."""
    _, record, error = await _prepare_container_egress(
        network_policy, {"image": "alpine:3.20", **config}
    )

    assert error is not None
    assert record is None


# ── Contextvar channel ────────────────────────────────────────────────────────


def test_step_docker_network_contextvar_roundtrip() -> None:
    assert current_step_docker_network() == ""
    token = set_step_docker_network("hegemony-egress-abc")
    try:
        assert current_step_docker_network() == "hegemony-egress-abc"
    finally:
        reset_step_docker_network(token)
    assert current_step_docker_network() == ""


# ── Janitor ───────────────────────────────────────────────────────────────────


class _FakeJanitorDocker:
    def __init__(self, networks: dict[str, int]):
        self.networks = networks  # name -> attached container count
        self.removed: list[str] = []
        self.retire_scripts: list[str] = []

    def __call__(self, argv, **kwargs):
        cmd = argv[1:]
        if cmd[0] == "run":
            self.retire_scripts.append(cmd[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["network", "ls"]:
            return SimpleNamespace(returncode=0, stdout="\n".join(self.networks) + "\n", stderr="")
        if cmd[:2] == ["network", "inspect"]:
            # A removed network answers like the real daemon: not found. The
            # retirement's pre-flight re-check depends on exactly this.
            if cmd[2] not in self.networks:
                return SimpleNamespace(returncode=1, stdout="", stderr="No such network")
            return SimpleNamespace(returncode=0, stdout=f"{self.networks[cmd[2]]}\n", stderr="")
        if cmd[:2] == ["network", "rm"]:
            self.removed.append(cmd[2])
            del self.networks[cmd[2]]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker argv: {argv}")


async def test_janitor_removes_only_unused_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeJanitorDocker({"hegemony-egress-aaa": 0, "hegemony-egress-bbb": 2})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    await cleanup_orphaned_egress_networks()

    assert fake.removed == ["hegemony-egress-aaa"]


async def test_janitor_is_a_noop_without_a_sandbox_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("docker must not be invoked")

    monkeypatch.setattr("subprocess.run", explode)
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_docker_host=""),
    )

    await cleanup_orphaned_egress_networks()


# ── Per-step counter attribution ──────────────────────────────────────────────


class TestCounterDeltas:
    """Chain counters are cumulative and shared by every step under a policy,
    so what a step is shown must be the difference across its own execution."""

    def test_delta_is_per_step(self) -> None:
        before = [(100, "IPv4 DROP all a->b"), (5, "IPv4 ACCEPT all c->d")]
        after = [(107, "IPv4 DROP all a->b"), (5, "IPv4 ACCEPT all c->d")]
        assert subtract_egress_counters(before, after) == [
            (7, "IPv4 DROP all a->b"),
            (0, "IPv4 ACCEPT all c->d"),
        ]

    def test_missing_baseline_reports_absolute_counters(self) -> None:
        # No baseline (read failed, or the chain was created for this step):
        # the counters are already step-local.
        after = [(7, "IPv4 DROP all a->b")]
        assert subtract_egress_counters(None, after) == after

    def test_rule_absent_from_baseline_counts_in_full(self) -> None:
        # The chain was rebuilt during the step, so this rule's counter started
        # at zero when it appeared.
        before = [(100, "IPv4 DROP all a->b")]
        after = [(4, "IPv4 DROP all NEW->x")]
        assert subtract_egress_counters(before, after) == [(4, "IPv4 DROP all NEW->x")]

    def test_counter_reset_under_us_uses_the_current_value(self) -> None:
        # A negative delta means the chain was replaced mid-step; the post
        # value is then already step-local. Never report a negative count.
        before = [(100, "IPv4 DROP all a->b")]
        after = [(3, "IPv4 DROP all a->b")]
        assert subtract_egress_counters(before, after) == [(3, "IPv4 DROP all a->b")]

    def test_failed_read_propagates_as_none(self) -> None:
        assert subtract_egress_counters([(1, "IPv4 DROP all a->b")], None) is None

    def test_duplicate_descriptions_are_matched_positionally(self) -> None:
        # A chain really does hold rules that render identically: a ported rule
        # with no protocol emits a tcp and a udp rule whose -L lines differ only
        # in a column the description drops. Summing their baselines would
        # charge the first occurrence with both histories (100+200 vs 105 -> the
        # floor kicks in and reports 105) and leave the second with no baseline
        # at all, reporting its whole cumulative 210 as this step's traffic.
        before = [(100, "IPv4 DROP all a->b"), (200, "IPv4 DROP all a->b")]
        after = [(105, "IPv4 DROP all a->b"), (210, "IPv4 DROP all a->b")]
        assert subtract_egress_counters(before, after) == [
            (5, "IPv4 DROP all a->b"),
            (10, "IPv4 DROP all a->b"),
        ]

    def test_a_new_duplicate_beyond_the_baseline_counts_in_full(self) -> None:
        # The chain grew a third identical rule mid-step: the two baselined
        # occurrences net out, and the one with no baseline counts whole.
        before = [(10, "IPv4 DROP all a->b"), (20, "IPv4 DROP all a->b")]
        after = [
            (11, "IPv4 DROP all a->b"),
            (22, "IPv4 DROP all a->b"),
            (3, "IPv4 DROP all a->b"),
        ]
        assert subtract_egress_counters(before, after) == [
            (1, "IPv4 DROP all a->b"),
            (2, "IPv4 DROP all a->b"),
            (3, "IPv4 DROP all a->b"),
        ]


async def test_emit_report_shows_only_this_steps_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through the dispatch helper: a policy that already dropped
    100 packets for other steps reports only the 7 that this step caused."""

    async def fake_collect(network):
        return [(107, f"IPv4 DROP all {_SUBNET}->1.1.1.1")]

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", fake_collect)
    emitted: list[str] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append(message)

    baseline = [(100, f"IPv4 DROP all {_SUBNET}->1.1.1.1")]
    await _emit_step_egress_report(StepEgress(network=_NETWORK), emit, baseline)

    assert len(emitted) == 1
    assert "7 packet(s) dropped" in emitted[0]
    assert "107" not in emitted[0]
    # ...and says out loud that it is the whole policy network's chain being
    # differenced, because a step running concurrently under the same policy
    # contributed to both reads.
    assert "policy-wide" in emitted[0]
    assert "every step sharing this policy network" in emitted[0]


async def test_janitor_retires_firewall_state_of_removed_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Docker recycles subnets: leaving a dead policy's DOCKER-USER jumps and
    # chains behind means a later network on the same range inherits them and
    # is silently governed by the wrong policy.
    fake = _FakeJanitorDocker({"hegemony-egress-aaa": 0, "hegemony-egress-bbb": 2})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    await cleanup_orphaned_egress_networks()

    assert fake.removed == ["hegemony-egress-aaa"]
    # Exactly one retirement, for the network actually removed.
    assert len(fake.retire_scripts) == 1
    script = fake.retire_scripts[0]
    assert "hegemony-egress-aaa" in script
    assert "hegemony-egress-bbb" not in script
    # Both tables and both hooks: the policy owns jumps in DOCKER-USER
    # (forwarded traffic) and in INPUT (traffic addressed to the daemon host),
    # so a sweep of only the first would leave the daemon-side rules behind.
    for ipt in ("iptables", "ip6tables"):
        assert f"{ipt} -S DOCKER-USER" in script
        assert f"{ipt} -S INPUT" in script
    assert '-D "$hook" $rest' in script
    # ...and orphaned chains reaped.
    assert "-X" in script


async def test_janitor_leaves_firewall_state_when_nothing_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeJanitorDocker({"hegemony-egress-bbb": 2})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    await cleanup_orphaned_egress_networks()

    assert fake.removed == []
    assert fake.retire_scripts == []


# ── Anti-spoof scoping ────────────────────────────────────────────────────────


class TestAntiSpoof:
    """Source-scoped rules alone are forgeable: containers keep CAP_NET_RAW by
    default, so a policied workload can emit packets sourced outside the
    policy subnet and match none of them. The bridge-scoped guard closes that
    without ever weakening the source-scoped rules it sits above."""

    def test_guard_is_first_and_drops_foreign_sources(self) -> None:
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            "br-deadbeef",
            nonce="deadbeef",
        )
        rules = _chain_rules(script)
        assert rules[0] == f"-i br-deadbeef ! -s {_SUBNET} -j DROP"

    def test_an_interface_jump_makes_the_guard_reachable(self) -> None:
        # The guard only bites if the spoofed packet reaches the chain, and a
        # forged source matches neither the "-s subnet" nor the "-d subnet"
        # jump — that is precisely what spoofing evades. Without a third,
        # interface-scoped jump the rule is dead code.
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            "br-deadbeef",
            nonce="a1b2c3d4",
        )
        chain = _chain_name(script)
        jumps = [ln for ln in script.splitlines() if "-I DOCKER-USER 1 " in ln]
        assert len(jumps) == 3
        assert all(f"--comment hegemony-egress-abc -j {chain}" in ln for ln in jumps)
        assert any("-I DOCKER-USER 1 -i br-deadbeef " in ln for ln in jumps)
        # Every jump is idempotent, so a re-assert adds nothing.
        assert all(ln.startswith("iptables -C DOCKER-USER ") for ln in jumps)

    def test_omitted_when_the_bridge_is_unknown(self) -> None:
        # Fail-safe: an unresolved bridge costs the guard, never the policy.
        # Scoping the other rules by a wrong interface would silently disable
        # enforcement outright, which is far worse than the spoofing it fixes.
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            nonce="deadbeef",
        )
        rules = _chain_rules(script)
        assert not any(rule.startswith("-i ") for rule in rules)
        # No dangling interface jump either — the guard and its jump come and
        # go together.
        jumps = [ln for ln in script.splitlines() if "-I DOCKER-USER 1 " in ln]
        assert len(jumps) == 2 and not any(" -i " in ln for ln in jumps)
        # The source-scoped block is intact and still terminated by the drop.
        assert "ESTABLISHED,RELATED" in rules[0]
        assert rules[-1] == f"-s {_SUBNET} -j DROP"

    async def test_the_interface_jump_reaches_the_daemon(self, fake_docker: _FakeDocker) -> None:
        await prepare_step_egress(_ALLOW_POLICY)
        assert fake_docker.helper_script is not None
        assert f"-I DOCKER-USER 1 -i {_BRIDGE} " in fake_docker.helper_script


# ── The daemon's own API is not an egress destination ─────────────────────────


class TestDaemonApiGuard:
    """DOCKER-USER hangs off FORWARD, so it only sees traffic routed *through*
    the daemon host. A packet addressed to the host itself — the policy
    bridge's gateway, or any address the dind container holds — goes to INPUT
    instead. The sandbox daemon's API listens there, and reaching it is a
    complete escape: the container creates an unpoliced or privileged
    sibling."""

    @pytest.mark.parametrize(
        ("endpoint", "expected"),
        [
            ("tcp://dind:2375", (2375,)),
            ("tcp://dind:2376", (2376,)),
            ("https://dind:2376", (2376,)),
            # No port named: guard dockerd's two conventional ones.
            ("tcp://dind", (2375, 2376)),
            # A unix socket has no TCP listener to reach from a policy network.
            ("unix:///var/run/docker.sock", ()),
            ("", ()),
        ],
    )
    def test_ports_are_read_from_the_daemon_endpoint(
        self, endpoint: str, expected: tuple[int, ...]
    ) -> None:
        assert daemon_api_ports(endpoint) == expected

    def test_input_is_governed_by_the_same_policy_chain(self) -> None:
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.9.0.1/32",)),
            "hegemony-egress-abc",
            {4: _SUBNET},
            "br-deadbeef",
            nonce="a1b2c3d4",
            api_ports=(2375,),
        )
        chain = _chain_name(script)
        jumps = [ln for ln in script.splitlines() if "-I INPUT 1 " in ln and f"-j {chain}" in ln]
        # Source- and interface-scoped. `-d subnet` is meaningless in INPUT:
        # the packet is addressed to the host, never to the policy subnet.
        assert len(jumps) == 2
        assert any("-i br-deadbeef " in ln for ln in jumps)
        assert any(f"-s {_SUBNET} " in ln for ln in jumps)
        assert not any(f"-I INPUT 1 -d {_SUBNET} " in ln for ln in script.splitlines())

    def test_the_api_guard_sits_above_the_policy_jump(self) -> None:
        # An `open` policy's chain has no default drop, and an allow rule could
        # even name the daemon's port. Neither may make the API reachable, so
        # the guard is inserted last and therefore evaluated first.
        script = build_firewall_script(
            EffectiveEgressPolicy(mode="open"),
            "hegemony-egress-abc",
            {4: _SUBNET},
            "br-deadbeef",
            nonce="a1b2c3d4",
            api_ports=(2375,),
        )
        lines = script.splitlines()
        guards = [i for i, ln in enumerate(lines) if "--dport 2375" in ln and "-j DROP" in ln]
        jumps = [i for i, ln in enumerate(lines) if "-I INPUT 1 " in ln and "-j HEG-" in ln]
        assert guards and jumps
        # Later in the script = inserted later = higher in the chain.
        assert min(guards) > max(jumps)

    def test_the_guard_covers_both_families(self) -> None:
        script = build_firewall_script(
            _ALLOW_POLICY,
            "hegemony-egress-abc",
            {4: _SUBNET, 6: "fd00:1::/64"},
            "br-deadbeef",
            nonce="a1b2c3d4",
            api_ports=(2375,),
        )
        for ipt in ("iptables", "ip6tables"):
            assert any(
                ln.startswith(f"{ipt} -C INPUT ") and "--dport 2375" in ln
                for ln in script.splitlines()
            )

    def test_no_guard_without_a_tcp_endpoint(self) -> None:
        script = build_firewall_script(
            _ALLOW_POLICY, "hegemony-egress-abc", {4: _SUBNET}, nonce="a1b2c3d4", api_ports=()
        )
        # Assert the guard's absence directly. The earlier `A or B` form was
        # satisfied by either half, and B ("-j DROP" absent) can never hold for
        # an allow-listed policy — so the whole assertion rode on where the
        # last "INPUT" substring happened to fall in the script.
        assert not any(
            " INPUT " in ln and "--dport" in ln and "-j DROP" in ln for ln in script.splitlines()
        )
        # The chain jumps into INPUT are unconditional, though: the policy must
        # govern host-addressed traffic whether or not the API is on TCP.
        assert any("-I INPUT 1 " in ln and "-j HEG-" in ln for ln in script.splitlines())

    def test_reasserting_the_guard_changes_nothing(self) -> None:
        # The retire sweep must recognise the guard as current, or every launch
        # would delete and reinsert it — reopening the very window the chain
        # scheme closes.
        script = build_firewall_script(
            _ALLOW_POLICY,
            "hegemony-egress-abc",
            {4: _SUBNET},
            "br-deadbeef",
            nonce="a1b2c3d4",
            api_ports=(2375,),
        )
        stale = next(ln for ln in script.splitlines() if ln.startswith("stale=$("))
        assert "--dport 2375 " in stale and "grep -v" in stale

    async def test_the_guard_reaches_the_daemon(self, fake_docker: _FakeDocker) -> None:
        await prepare_step_egress(_ALLOW_POLICY)
        assert fake_docker.helper_script is not None
        # _fake_settings points container_docker_host at tcp://dind:2375.
        assert "-I INPUT 1 -s 10.213.0.0/24 -p tcp --dport 2375" in fake_docker.helper_script

    async def test_bridge_is_derived_from_the_network_id(self, fake_docker: _FakeDocker) -> None:
        await prepare_step_egress(_ALLOW_POLICY)
        assert fake_docker.helper_script is not None
        assert f"-i {_BRIDGE} ! -s " in fake_docker.helper_script

    async def test_explicit_bridge_option_wins(self, fake_docker: _FakeDocker) -> None:
        fake_docker.bridge_option = "heg-custom0"
        await prepare_step_egress(_ALLOW_POLICY)
        assert fake_docker.helper_script is not None
        assert "-i heg-custom0 ! -s " in fake_docker.helper_script


# ── Service shorthands resolve in both families ───────────────────────────────


async def test_service_rules_resolve_both_families(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service name has no family in its text but usually has both records.

    Resolving v4-only left the v6 half of the rule unenforceable — and
    unfixable by the policy author, since the grammar has no v6 form for a
    service. A deny then leaked over v6; an allow was silently dropped by the
    v6 default drop.
    """
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, *a, **k: [
            (2, 1, 6, "", ("203.0.113.10", 0)),
            (10, 1, 6, "", ("2001:db8:cafe::10", 0, 0, 0)),
        ],
    )
    policy = EffectiveEgressPolicy(mode="open", deny=("gitea:3000",))
    await prepare_step_egress(policy)
    script = fake_docker.helper_script
    assert script is not None
    v4_rules = _chain_rules(script, "iptables")
    assert any("-d 203.0.113.10/32" in rule and "--dport 3000" in rule for rule in v4_rules)
    v6_rules = _chain_rules(script, "ip6tables")
    assert any("2001:db8:cafe::10/128" in rule and "--dport 3000" in rule for rule in v6_rules)


async def test_v6_resolving_service_forces_a_dual_stack_network(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # need_v6 must be decided on the *resolved* policy: the rule text carries
    # no family, so a v4-only decision would leave the AAAA ungoverned.
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, *a, **k: [(10, 1, 6, "", ("2001:db8:cafe::10", 0, 0, 0))],
    )
    fake_docker.daemon_rejects_ipv6 = True
    with pytest.raises(EgressEnforcementError, match="IPv6"):
        await prepare_step_egress(EffectiveEgressPolicy(mode="allow-listed", allow=("gitea:3000",)))


# ── Process-level docker failures fail closed, not raw ────────────────────────


class TestSubprocessFailuresAreEnforcementErrors:
    """`_prepare_container_egress` catches EgressEnforcementError and nothing
    else, so a docker CLI that cannot run at all must arrive as one — otherwise
    the step fails with a traceback that names none of the cause."""

    async def test_a_hung_docker_becomes_an_enforcement_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def raise_timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="docker", timeout=30)

        monkeypatch.setattr("subprocess.run", raise_timeout)
        monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
        with pytest.raises(EgressEnforcementError, match="timed out"):
            await prepare_step_egress(_ALLOW_POLICY)

    async def test_a_missing_docker_binary_becomes_an_enforcement_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def raise_missing(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "docker")

        monkeypatch.setattr("subprocess.run", raise_missing)
        monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
        with pytest.raises(EgressEnforcementError, match="could not run the docker CLI"):
            await prepare_step_egress(_ALLOW_POLICY)

    async def test_the_janitor_stays_quiet_when_docker_is_absent(
        self, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        # A sweep is best-effort startup work: a host without docker must not
        # produce a warning, which is what the pre-existing bare
        # `except FileNotFoundError` guaranteed before _run started wrapping.
        def raise_missing(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "docker")

        monkeypatch.setattr("subprocess.run", raise_missing)
        monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
        with caplog.at_level("WARNING"):
            await cleanup_orphaned_egress_networks()
        assert caplog.records == []


# ── Per-container accounting ──────────────────────────────────────────────────
#
# The enforcement rules are scoped to the policy subnet, so their counters are
# the whole network's: every step under one policy reads the same totals, and
# concurrent steps (a parallel loop's iterations) cannot difference their way
# out of that because their windows overlap. Attribution therefore needs a
# per-container identity, known before the container starts.

_STEP_RUN = "0f3a1c2e-1111-4b6d-9a55-aaaaaaaaaaaa"


async def test_prepare_derives_a_mac_and_programs_its_chain(
    fake_docker: _FakeDocker,
) -> None:
    egress = await prepare_step_egress(_ALLOW_POLICY, None, _STEP_RUN)

    assert egress.network == _NETWORK
    assert egress.mac == container_mac(_STEP_RUN)

    script = fake_docker.helper_script or ""
    chain = container_chain_name(_NETWORK, egress.mac, 4)
    assert f"iptables -N {chain}" in script
    # Reached from both of the policy's hooks, scoped to this container alone.
    assert f"-I DOCKER-USER 1 -m mac --mac-source {egress.mac}" in script
    assert f"-I INPUT 1 -m mac --mac-source {egress.mac}" in script


def test_the_mac_is_locally_administered_unicast_and_step_scoped() -> None:
    """A globally-unique or multicast address would be a lie about the frame.

    The locally-administered bit says nobody registered this address with the
    IEEE, and clearing the multicast bit is what makes it a station address at
    all — a MAC with that bit set is not one a switch will treat as a source.
    """
    mac = container_mac(_STEP_RUN)
    first = int(mac.split(":")[0], 16)
    assert first & 0b10, "locally-administered bit must be set"
    assert not first & 0b01, "multicast bit must be clear"
    assert mac == mac.lower(), "iptables prints MACs lower-cased; match it"
    assert len(mac.split(":")) == 6


def test_two_steps_get_different_macs_without_coordinating() -> None:
    """The whole reason the key is a MAC.

    An address had to be *chosen* from a pool, which needed a record of what
    was already handed out — and that record was per process, while two worker
    replicas share one sandbox daemon. Deriving the identity from the step run
    id removes the question: there is nothing to hand out and nothing to agree
    on, so a second worker computing this cannot collide with the first.
    """
    other = "0f3a1c2e-2222-4b6d-9a55-bbbbbbbbbbbb"
    assert container_mac(_STEP_RUN) != container_mac(other)
    # Stable, so an activity retry rebuilds the same chain rather than leaving
    # the first attempt's behind.
    assert container_mac(_STEP_RUN) == container_mac(_STEP_RUN)


async def test_a_step_without_a_run_id_falls_back_to_the_shared_chain(
    fake_docker: _FakeDocker,
) -> None:
    """Attribution is observability; enforcement is not. Losing the first must
    never cost the second, so the step still launches fully enforced."""
    egress = await prepare_step_egress(_ALLOW_POLICY, None, "")

    assert egress.network == _NETWORK
    assert egress.mac == ""
    assert "HEGC-" not in (fake_docker.helper_script or "")


async def test_dual_stack_programs_one_chain_per_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One identity, two tables: v4 and v6 rules live in separate chains, so
    the same container needs a counting chain in each."""
    fake = _FakeDocker()
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    egress = await prepare_step_egress(_V6_POLICY, None, _STEP_RUN)

    script = fake.helper_script or ""
    assert f"iptables -N {container_chain_name(_NETWORK6, egress.mac, 4)}" in script
    assert f"ip6tables -N {container_chain_name(_NETWORK6, egress.mac, 6)}" in script
    assert f"ip6tables -I DOCKER-USER 1 -m mac --mac-source {egress.mac}" in script


_CONTAINER_LISTING = (
    "FAMILY 4\n"
    "     120     8000 RETURN     all  --  *      *       0.0.0.0/0            10.213.0.7"
    "        ctstate ESTABLISHED,RELATED /* hegc:ACCEPT:reply */\n"
    f"       4      300 RETURN     all  --  *      *       10.213.0.7        {_SUBNET}"
    "        /* hegc:DROP:isolation */\n"
    "      14      900 RETURN     all  --  *      *       10.213.0.7        0.0.0.0/0"
    "        /* hegc:DROP:default */\n"
)

# What `iptables -L -v -x -n` actually prints for a MAC-scoped accounting
# chain, captured verbatim off a real kernel. Two details here are the whole
# reason the role is carried in the comment rather than inferred: the source
# column reads `0.0.0.0/0` for every rule (a MAC match says nothing about the
# address, so the isolation drop and a deny rule naming the policy subnet are
# indistinguishable by rendering), and the `MAC <addr>` pair sits between the
# address columns and the port qualifiers a label wants to quote.
_MAC_LISTING = (
    "FAMILY 4\n"
    f"       9      540 RETURN     0    --  *      *       0.0.0.0/0            {_SUBNET}"
    "        MAC 02:42:ac:1f:00:5a /* hegc:DROP:isolation */\n"
    "      45     2700 RETURN     6    --  *      *       0.0.0.0/0            172.20.30.0/24"
    "        MAC 02:42:ac:1f:00:5a tcp dpt:22 /* hegc:ACCEPT:allow */\n"
    "      14      840 RETURN     0    --  *      *       0.0.0.0/0            0.0.0.0/0"
    "        MAC 02:42:ac:1f:00:5a /* hegc:DROP:default */\n"
    # The sweep's birth marker, which every real chain carries below its
    # default drop. It is not a policy rule and must not be reported as one.
    "       0        0 RETURN     0    --  *      *       0.0.0.0/0            0.0.0.0/0"
    "        /* hegts:1800000000 */\n"
    # An NFLOG sampler as real iptables renders it (target column NFLOG, no
    # accounting comment). Plumbing, not a policy rule: the RETURN behind it
    # carries the count, and reporting both would double every drop.
    "      11      660 NFLOG      0    --  *      *       0.0.0.0/0            0.0.0.0/0"
    "        MAC 02:42:ac:1f:00:5a limit: avg 10/sec burst 20 "
    'nflog-prefix "8bc8f691:02:42:ac:1f:00:5a" nflog-group 32 nflog-size 96\n'
)

#: An open-mode mirror as real iptables renders it: no allow rules, no
#: default drop — just the isolation drop, the deny, and the catch-all that
#: counts what open mode accepts by fall-through.
_OPEN_MAC_LISTING = (
    "FAMILY 4\n"
    f"       0        0 RETURN     0    --  *      *       0.0.0.0/0            {_SUBNET}"
    "        MAC 02:42:ac:1f:00:5a /* hegc:DROP:isolation */\n"
    "       2      120 RETURN     0    --  *      *       0.0.0.0/0            169.254.169.254"
    "      MAC 02:42:ac:1f:00:5a /* hegc:DROP:deny */\n"
    "    5764   402480 RETURN     0    --  *      *       0.0.0.0/0            0.0.0.0/0"
    "            MAC 02:42:ac:1f:00:5a /* hegc:ACCEPT:open */\n"
    "       0        0 RETURN     0    --  *      *       0.0.0.0/0            0.0.0.0/0"
    "        /* hegts:1800000000 */\n"
)


async def test_container_counters_read_the_verdict_out_of_the_tag(
    fake_docker: _FakeDocker,
) -> None:
    """Every mirrored rule targets RETURN, so the target column cannot say what
    the policy would have done — the comment is where that survives."""
    fake_docker.helper_stdout = _CONTAINER_LISTING

    counters = await collect_container_egress_counters(_NETWORK, _MAC)

    assert counters is not None
    assert [pkts for pkts, _ in counters] == [120, 4, 14]
    assert counters[0][1].startswith("IPv4 ACCEPT")
    assert counters[1][1].startswith("IPv4 DROP")
    # The bookkeeping comment is not something a reader needs to see.
    assert "hegc" not in counters[0][1]


async def test_container_counter_read_also_retires_the_chain(
    fake_docker: _FakeDocker,
) -> None:
    """Read and cleanup share one helper run: per-container accounting must not
    cost a policied step more sandbox round-trips than the baseline read it
    replaces."""
    fake_docker.helper_stdout = _CONTAINER_LISTING
    await collect_container_egress_counters(_NETWORK, _MAC)

    script = fake_docker.helper_script or ""
    chain = container_chain_name(_NETWORK, _MAC, 4)
    # Listed before it is torn down, or the report would read an empty chain.
    assert script.index(f"-L {chain}") < script.index(f"-X {chain}")
    assert f"grep -F -- {_NETWORK}-hegc:{_MAC}" in script
    assert len([c for c in fake_docker.calls if c[1] == "run"]) == 1


async def test_container_counters_absent_without_an_identity(
    fake_docker: _FakeDocker,
) -> None:
    assert await collect_container_egress_counters(_NETWORK, "") is None
    assert fake_docker.calls == []


def test_per_container_report_says_whose_traffic_it_is() -> None:
    message, attrs = format_egress_report(
        _NETWORK,
        [(7, "IPv4 DROP all 10.213.0.7->1.1.1.1")],
        per_container=True,
    )
    assert "this step" in message
    assert "7 packet(s) dropped" in message
    assert attrs["egress_scope"] == "step"
    # Outbound only: a MAC match has no destination form, so replies were
    # never in these numbers and the data must not imply they were.
    assert attrs["egress_direction"] == "sent"
    # ...and does not carry the shared-chain caveat, which would be false here.
    assert "every step sharing" not in message


def test_the_mirrored_isolation_drop_still_reads_as_isolation() -> None:
    """In the shared chain the isolation rule is ``-s subnet -d subnet``; in a
    container's mirror the source has narrowed to one address, so identity is
    no longer what identifies it."""
    message, _ = format_egress_report(
        _NETWORK,
        [
            (5, f"IPv4 DROP all 10.213.0.7->{_SUBNET}"),
            (14, "IPv4 DROP all 10.213.0.7->0.0.0.0/0"),
        ],
        per_container=True,
    )
    assert "5x IPv4 blocked container-to-container (isolation)" in message
    # The default drop is a subnet-wide destination too, and must not be
    # swallowed by the containment test.
    assert "14x IPv4 dropped by default (destination not in allow list)" in message


async def test_a_mac_scoped_chain_is_labelled_from_its_own_comments(
    fake_docker: _FakeDocker,
) -> None:
    """The rendering of a MAC-scoped chain defeats every address-based guess.

    Both halves are load-bearing. The isolation drop renders with a wildcard
    source, so containment cannot separate it from a deny rule that names the
    policy subnet — inferred, it would read "dropped to denied <subnet>". And
    the allow rule's qualifiers begin `MAC …` rather than `tcp …`, so a label
    that quotes them positionally loses the port it exists to show.
    """
    fake_docker.helper_stdout = _MAC_LISTING

    counters = await collect_container_egress_counters(_NETWORK, _MAC)
    assert counters is not None
    message, attrs = format_egress_report(_NETWORK, counters, per_container=True)

    assert "9x IPv4 blocked container-to-container (isolation)" in message
    assert "45x IPv4 allowed to 172.20.30.0/24 tcp dpt:22" in message
    assert "14x IPv4 dropped by default (destination not in allow list)" in message
    # Neither the marker nor the step's own hardware address belongs in prose.
    assert "role=" not in message
    assert "MAC" not in message
    # The verdicts still come out of the comment, not the RETURN target column.
    assert "23 packet(s) dropped" in message
    assert "45 accepted" in message
    # And the roles reach the data as roles, not as prose to be re-parsed.
    # The birth marker is absent: it is the sweep's clock, not a rule.
    assert [r["role"] for r in attrs["egress_rules"]] == ["isolation", "allow", "default"]
    assert all(r["family"] == 4 for r in attrs["egress_rules"])
    assert "hegts" not in str(attrs)


def test_accounting_rules_carry_the_role_they_mirror() -> None:
    """Each mirrored rule names its purpose, so the report never has to guess.

    Only the accounting chain carries these: the enforcement chain's rules are
    the ownership boundary itself and stay byte-identical.
    """
    specs = _accounting_specs(_ALLOW_POLICY, _SUBNET, _MAC, 4)
    roles = [spec.split("--comment hegc:")[1].split()[0] for spec in specs]
    # No reply rule: a hardware address identifies the sender of a frame and
    # has no destination form, so return traffic is the shared chain's to
    # count and the report says the per-step figures are what was sent.
    assert roles == [
        "DROP:isolation",
        "DROP:deny",
        "ACCEPT:allow",
        "DROP:default",
    ]
    assert not any("hegc:" in spec for spec in _family_specs(_ALLOW_POLICY, _SUBNET, 4))


def test_open_mode_mirror_ends_in_a_catch_all() -> None:
    """Open mode accepts by fall-through, which no rule counts.

    The mirror closes that gap with a trailing sender-scoped row — without it
    every open-mode report reads "0 accepted" no matter what the step sent.
    The enforcement chain stays untouched: its fall-through *is* the accept.
    """
    policy = EffectiveEgressPolicy(mode="open", deny=("169.254.169.254",))
    specs = _accounting_specs(policy, _SUBNET, _MAC, 4)
    roles = [spec.split("--comment hegc:")[1].split()[0] for spec in specs]
    assert roles == ["DROP:isolation", "DROP:deny", "ACCEPT:open"]
    # Scoped to this container's frames and nothing else: an unscoped row
    # would count every sibling the chain's jumps happen to miss.
    assert specs[-1].startswith(f"-m mac --mac-source {_MAC} ")
    # Mirror-only: the enforcement chain gains no counterpart row.
    assert not any(spec.endswith("-j RETURN") for spec in _family_specs(policy, _SUBNET, 4))
    # Allow-listed mode keeps its default drop as the terminal row instead.
    allow_roles = [
        spec.split("--comment hegc:")[1].split()[0]
        for spec in _accounting_specs(_ALLOW_POLICY, _SUBNET, _MAC, 4)
    ]
    assert "ACCEPT:open" not in allow_roles


async def test_open_mode_report_counts_the_accepted_traffic(
    fake_docker: _FakeDocker,
) -> None:
    """The catch-all reaches the report as an accepted total and a labelled
    row, not as a fake allow-list entry naming 0.0.0.0/0."""
    fake_docker.helper_stdout = _OPEN_MAC_LISTING

    counters = await collect_container_egress_counters(_NETWORK, _MAC)
    assert counters is not None
    message, attrs = format_egress_report(_NETWORK, counters, per_container=True)

    assert attrs["egress_packets_accepted"] == 5764
    assert attrs["egress_packets_dropped"] == 2
    assert "5764 accepted" in message
    assert "5764x IPv4 allowed by open mode" in message
    assert "2x IPv4 dropped to denied 169.254.169.254" in message
    # The label names the mode, not a destination: "allowed to 0.0.0.0/0"
    # would read as an allow rule the policy does not have.
    assert "allowed to 0.0.0.0/0" not in message
    assert [r["role"] for r in attrs["egress_rules"]] == ["isolation", "deny", "open"]
    assert "hegts" not in str(attrs)


async def test_the_report_prefers_this_step_s_own_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("the shared chain must not be read when the step has its own")

    async def fake_container_collect(network, mac):
        assert mac == _MAC
        return [(7, "IPv4 DROP all 0.0.0.0/0->1.1.1.1")]

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", explode)
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.collect_container_egress_counters",
        fake_container_collect,
    )
    emitted: list[tuple[str, dict | None]] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append((message, attrs))

    returned = await _emit_step_egress_report(StepEgress(network=_NETWORK, mac=_MAC), emit)
    assert len(emitted) == 1
    message, attrs = emitted[0]
    assert "this step" in message
    # The event carries the structure, not just the sentence — and the same
    # object comes back for the caller to persist beyond the event stream.
    assert attrs is not None and attrs["egress_scope"] == "step"
    assert attrs["egress_packets_dropped"] == 7
    assert returned == attrs


def _step_input():
    """The four fields the artifact path reads, on the real type."""
    from apps.worker.flow_activities import StepInput

    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-1",
        step_id="s1",
        name="step",
        tags={"phase": "execute", "kind": "action"},
        handler="container.run",
        config={},
        params={},
        timeout_seconds=60,
        target_devices_by_role={},
    )


async def test_the_step_s_egress_totals_reach_metrics_and_an_artifact() -> None:
    """A report nobody can query afterwards is a log line, not data.

    ``metrics`` is duplicated into the "Step completed" event *and* into
    `StepRun.result_json`, so it carries totals only; the per-rule detail goes
    to the artifact, which is written once.
    """
    from apps.worker.flow_activities import _save_egress_artifacts, _with_egress_metrics

    step_attrs = {
        "egress_scope": "step",
        "egress_packets_dropped": 7,
        "egress_packets_accepted": 12,
        "egress_rules": [{"packets": 7, "role": "default", "destination": "0.0.0.0/0"}],
    }
    worker_attrs = {"egress_scope": "worker", "egress_connections_refused": 2}

    metrics = _with_egress_metrics({"handler": "own"}, step_attrs, worker_attrs)
    assert metrics == {
        "handler": "own",
        "egress": {"scope": "step", "dropped": 7, "accepted": 12, "refused": 2, "allowed": 0},
    }
    # Small on purpose: no per-rule detail here, it is written twice per step.
    assert "egress_rules" not in str(metrics)
    # ...and the handler's own dict is left alone.
    assert _with_egress_metrics({}, None, None) == {}

    saved: list[dict] = []

    async def fake_save(*, run_id, step_run_id, step_id, phase, artifact):
        saved.append(artifact)
        return True

    with patch("apps.worker.flow_activities._save_artifact", new=fake_save):
        await _save_egress_artifacts(_step_input(), step_attrs, worker_attrs)

    assert [a["name"] for a in saved] == ["egress-report", "egress-report-worker"]
    assert all(a["kind"] == "egress_report" for a in saved)
    # The full detail the metrics block deliberately leaves out.
    assert saved[0]["content_json"]["egress_rules"][0]["destination"] == "0.0.0.0/0"


async def test_egress_artifacts_are_redacted_like_evidence() -> None:
    """A refusal names the destination it refused, and a destination can come
    from a resolved secret. The report event is redacted on its way out, so an
    artifact of the same data must not be the one copy that is not."""
    from apps.worker.flow_activities import _save_egress_artifacts

    saved: list[dict] = []

    async def fake_save(*, run_id, step_run_id, step_id, phase, artifact):
        saved.append(artifact)
        return True

    attrs = {"egress_refusals": [{"count": 1, "reason": "refused dial to hunter2"}]}
    with patch("apps.worker.flow_activities._save_artifact", new=fake_save):
        await _save_egress_artifacts(_step_input(), attrs, None, {"hunter2"})

    assert "hunter2" not in str(saved[0]["content_json"])


async def test_no_baseline_is_read_when_the_step_has_its_own_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain is flushed as it is installed, so there is nothing to subtract
    — and one fewer helper container per step."""

    def explode(*args, **kwargs):
        raise AssertionError("a per-container chain needs no baseline")

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", explode)
    baseline = await _read_step_egress_baseline(StepEgress(network=_NETWORK, mac=_MAC))
    assert baseline is None


def test_the_runtime_hands_the_mac_to_the_container(
    monkeypatch: pytest.MonkeyPatch, mark_sandbox_attested: Callable[[str], None]
) -> None:
    """The derivation is worthless unless the container actually takes it."""
    from apps.worker.step_handlers.services import WorkerHandlerServices

    # container_runtime() refuses to describe a runtime with no sandbox daemon,
    # or one this process has not attested.
    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: SimpleNamespace(
            docker_bin="docker",
            shared_workspaces_enabled=False,
            shared_workspace_root="/data/shared",
            shared_workspace_volume="",
            container_docker_host="tcp://dind:2375",
            run_artifact_max_file_size_bytes=52_428_800,
        ),
    )
    token = set_step_docker_network(_NETWORK, _MAC)
    try:
        runtime = WorkerHandlerServices().container_runtime()
    finally:
        reset_step_docker_network(token)

    assert runtime.docker_network == _NETWORK
    assert runtime.docker_mac == _MAC
    # ...and a step with no identity is unchanged from before the feature.
    assert current_step_docker_network() == ""
    assert WorkerHandlerServices().container_runtime().docker_mac == ""


async def test_janitor_retires_a_removed_network_s_accounting_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-container chains and jumps go with the network that owned them.

    A step killed or cancelled before its report runs leaves its accounting
    chain installed — no `finally` covers a SIGKILL either. Their jumps carry
    the policy network's name for exactly this reason: the janitor's
    by-network sweep deletes them, which un-references the `HEGC-` chains, and
    its `HEG*` reap then collects the chains themselves.
    """
    fake = _FakeJanitorDocker({"hegemony-egress-aaa": 0})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    await cleanup_orphaned_egress_networks()

    script = fake.retire_scripts[0]
    # Deletes every DOCKER-USER/INPUT rule wearing the network's name, which is
    # what an accounting jump's comment ("<network>-hegc:<mac>") is.
    assert "grep -F -- hegemony-egress-aaa" in script
    # ...then reaps any HEG chain nothing jumps to any more, HEGC- included.
    assert "HEG[A-Za-z0-9-]*" in script


# ── NFLOG samplers (per-destination denial detail) ────────────────────────────


def test_the_mirror_gains_a_sampler_ahead_of_each_drop_rule() -> None:
    """Same match as the drop it precedes, non-terminal, per-step prefix.

    The sampler must sit *before* its RETURN — a RETURN is terminal within
    the chain, so a sampler behind it would never see a packet — and must
    match exactly what the counting rule matches, or the log would name
    destinations the counters never dropped.
    """
    specs = _accounting_specs(
        _ALLOW_POLICY, _SUBNET, _MAC, 4, "hegemony-egress-8bc8f691deadbeef", 32
    )
    drops = [i for i, spec in enumerate(specs) if "hegc:DROP" in spec]
    samplers = [i for i, spec in enumerate(specs) if "-j NFLOG" in spec]
    assert samplers, "no samplers emitted with a group set"
    assert len(samplers) == len(drops)
    for sampler_index, drop_index in zip(samplers, drops, strict=True):
        assert sampler_index == drop_index - 1, (specs[sampler_index], specs[drop_index])
        sampler_match = specs[sampler_index].split(" -m limit ")[0]
        drop_match = specs[drop_index].split(" -m comment ")[0]
        assert sampler_match == drop_match
        assert f"--nflog-prefix 8bc8f691:{_MAC}" in specs[sampler_index]
        assert "--nflog-group 32" in specs[sampler_index]
    # ...and accepted rules are never logged: this is denial detail, not a tap.
    for spec in specs:
        if "-j NFLOG" in spec:
            assert "ACCEPT" not in spec


def test_no_samplers_without_a_group() -> None:
    """group=0 is the rollback: byte-identical mirror to before the feature."""
    specs = _accounting_specs(_ALLOW_POLICY, _SUBNET, _MAC, 4, "hegemony-egress-x", 0)
    assert not any("NFLOG" in spec for spec in specs)


def test_a_failed_accounting_group_is_reported_and_undone_in_every_family() -> None:
    """The program's one tolerated failure must be named and undone, not just absorbed.

    Everything that builds a family's mirror sits inside its guarded group;
    the branch taken on failure flags it and prints the line
    ``prepare_step_egress`` reads. The undo comes once, after the last
    family, and covers both: the fallback is step-wide, so a mirror the
    other family did install would count a container nobody reads. Jumps
    are deleted before their chain (a referenced chain refuses ``-X``).
    Pinned as text here; the kernel tests prove the shell does what the
    text says.
    """
    script = build_firewall_script(
        _ALLOW_POLICY,
        _NETWORK6,
        {4: _SUBNET, 6: egress_v6_subnet(egress_policy_digest(_V6_POLICY, _TOKEN))},
        nonce="n0",
        container_mac=_MAC,
        now=1_800_000_000,
        nflog_group=32,
    )
    lines = script.splitlines()
    groups = [i for i, ln in enumerate(lines) if ln.startswith("if ! hegacct=$(")]
    assert len(groups) == 2, "one guarded group per family"
    assert lines.index("hegacct_failed=") < groups[0]
    for index, (family, ipt) in zip(groups, ((4, "iptables"), (6, "ip6tables")), strict=True):
        chain = container_chain_name(_NETWORK6, _MAC, family)
        group, _, failure = lines[index].partition("); then ")
        assert f"{ipt} -N {chain}" in group
        assert "-j NFLOG" in group
        assert f"{ipt} -I DOCKER-USER 1 -m mac --mac-source {_MAC}" in group
        assert f"{ipt} -I INPUT 1 -m mac --mac-source {_MAC}" in group
        assert group.endswith("2>&1 >/dev/null"), "the reason is the group's own stderr"
        assert failure.startswith("hegacct_failed=1; ")
        assert f"hegacct-failed:{family}" in failure
        assert "-X" not in failure, "the undo is step-wide, not per family"
    [undo_index] = [i for i, ln in enumerate(lines) if ln.startswith('if [ -n "$hegacct_failed" ]')]
    assert undo_index > groups[1], "after the last family, so it can cover both"
    undo = lines[undo_index]
    owner = shlex.quote(f"{_NETWORK6}-hegc:{_MAC}")
    for family, ipt in ((4, "iptables"), (6, "ip6tables")):
        chain = container_chain_name(_NETWORK6, _MAC, family)
        assert f"{ipt} -F {chain} 2>/dev/null || true; {ipt} -X {chain} 2>/dev/null || true" in undo
        pipeline = f"{{ {ipt} -S DOCKER-USER 2>/dev/null; {ipt} -S INPUT 2>/dev/null; }} | grep -F -- {owner}"
        assert undo.index(pipeline) < undo.index(f"{ipt} -X {chain}")
    assert undo.endswith("; fi")
    # Without an identity there is no group, no flag and no undo at all.
    bare = build_firewall_script(_ALLOW_POLICY, _NETWORK, {4: _SUBNET}, nonce="n0")
    assert "hegacct" not in bare


def test_accounting_failures_are_read_off_the_helper_s_stdout() -> None:
    stdout = (
        "APPLIED\n"
        "hegacct-failed:4 iptables v1.8.10 (nf_tables): Couldn't load target `NFLOG'\n"
        "hegacct-failed:6 \n"
        "hegacct-failed:x not a family\n"
    )
    assert _accounting_failures(stdout) == {
        4: "iptables v1.8.10 (nf_tables): Couldn't load target `NFLOG'",
        6: "",
    }
    assert _accounting_failures("") == {}


async def test_a_rejected_sampler_leaves_the_step_enforced_and_counted_policy_wide(
    fake_docker: _FakeDocker, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A mirror the backend rejects costs the report its per-step figures — and
    the report has to say so, never claim per-step zeros.

    Run for real: the generated program executes under ``sh -c`` against a
    stub iptables that rejects the NFLOG sampler, as a kernel without the
    target does. With sampling on that sampler is the first rule appended
    to the mirror (the isolation drop leads the policy and every drop gets
    one), so the chain is created and nothing else lands in it. Before
    this, the group's failure was absorbed and that was the end of it: the
    step launched with its MAC, the post-step read listed the empty chain
    successfully, and the operator was told the daemon had perhaps
    restarted and that nothing was dropped.
    """
    if shutil.which("sh") is None:
        pytest.skip("needs a POSIX sh to run the helper program")
    monkeypatch.setattr(
        "apps.worker.egress_enforcement.get_settings",
        lambda: _fake_settings(container_egress_nflog_group=32),
    )
    stub = _StubIptables(tmp_path)
    fake_docker.helper_runner = stub.run

    egress = await prepare_step_egress(_ALLOW_POLICY, None, _STEP_RUN)

    # Enforced: the helper exited 0 with the policy chain published and jumped to.
    assert egress.network == _NETWORK
    assert any(c.startswith("iptables -E HEGT-") and " HEG-" in c for c in stub.calls)
    assert any(
        c.startswith(f"iptables -I DOCKER-USER 1 -s {_SUBNET} ") and "-j HEG-" in c
        for c in stub.calls
    )
    # The mirror was attempted — chain created, first append rejected, nothing
    # after it — and then undone, so no read ever lists an empty chain.
    mac = container_mac(_STEP_RUN)
    chain = container_chain_name(_NETWORK, mac, 4)
    appends = [c for c in stub.calls if c.startswith(f"iptables -A {chain} ")]
    assert len(appends) == 1 and "-j NFLOG" in appends[0], appends
    assert f"iptables -N {chain}" in stub.calls
    assert not any(f"-I DOCKER-USER 1 -m mac --mac-source {mac}" in c for c in stub.calls)
    assert f"iptables -X {chain}" in stub.calls
    # The step launches the way one without an identity does, carrying the
    # backend's words for why.
    assert egress.mac == ""
    assert "IPv4: iptables" in egress.accounting_error
    assert "Couldn't load target `NFLOG'" in egress.accounting_error
    assert "IPv6: ip6tables" in egress.accounting_error

    # The report path: a baseline is taken, the shared chain is read and
    # differenced, and the result is labelled policy-wide with the reason.
    desc = f"IPv4 DROP all {_SUBNET}->0.0.0.0/0"
    reads = iter([[(10, desc)], [(17, desc)]])

    async def fake_collect(network):
        assert network == _NETWORK
        return next(reads)

    def explode(*args, **kwargs):
        raise AssertionError("there is no per-step chain to read")

    monkeypatch.setattr("apps.worker.egress_enforcement.collect_egress_counters", fake_collect)
    monkeypatch.setattr("apps.worker.egress_enforcement.collect_container_egress_counters", explode)
    baseline = await _read_step_egress_baseline(egress)
    assert baseline == [(10, desc)]
    emitted: list[tuple[str, dict | None]] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append((message, attrs))

    returned = await _emit_step_egress_report(egress, emit, baseline)
    [(message, attrs)] = emitted
    assert returned == attrs and attrs is not None
    assert "policy-wide" in message and "7 packet(s) dropped" in message
    assert "rejected this step's accounting mirror" in message
    assert "restarted since assertion" not in message
    assert "this step, sent" not in message
    assert attrs["egress_scope"] == "policy"
    assert attrs["egress_packets_dropped"] == 7
    assert attrs["egress_accounting_error"] == egress.accounting_error


def test_a_report_without_per_step_figures_says_so_and_why() -> None:
    counters = [(7, f"IPv4 DROP all {_SUBNET}->0.0.0.0/0")]
    reason = "IPv4: iptables v1.8.10 (nf_tables): Couldn't load target `NFLOG'"
    message, attrs = format_egress_report(_NETWORK, counters, accounting_error=reason)
    assert message.startswith(f"Egress report [{_NETWORK}, policy-wide]: 7 packet(s) dropped")
    assert message.endswith(
        "; per-step figures are unavailable because the sandbox daemon rejected this "
        f"step's accounting mirror ({reason})."
    )
    assert attrs["egress_scope"] == "policy"
    assert attrs["egress_accounting_error"] == reason
    # Every branch carries it, the "no rules" one included: there the daemon
    # really may have restarted, and both facts are worth knowing.
    for other in ([], [(0, f"IPv4 DROP all {_SUBNET}->0.0.0.0/0")]):
        message, attrs = format_egress_report(_NETWORK, other, accounting_error=reason)
        assert "rejected this step's accounting mirror" in message
        assert attrs["egress_accounting_error"] == reason
    # ...and without it the report is what it always was, byte for byte.
    plain = format_egress_report(_NETWORK, counters)
    assert plain == format_egress_report(_NETWORK, counters, accounting_error="")
    assert "egress_accounting_error" not in plain[1]
    assert "accounting mirror" not in plain[0]


def test_nflog_prefix_is_digest8_and_mac() -> None:
    from apps.worker.egress_enforcement import nflog_prefix

    prefix = nflog_prefix("hegemony-egress-8bc8f691deadbeef", _MAC)
    assert prefix == f"8bc8f691:{_MAC}"
    # Under the 64-byte cap with room to spare; the sidecar's JSON carries it
    # verbatim as oob.prefix, which is the whole correlation story.
    assert len(prefix) <= 30


async def test_sampler_rows_never_reach_the_report(fake_docker: _FakeDocker) -> None:
    fake_docker.helper_stdout = _MAC_LISTING
    counters = await collect_container_egress_counters(_NETWORK, _MAC)
    assert counters is not None
    assert not any("NFLOG" in desc for _, desc in counters)
    # The counts still come from the RETURN rules alone — the sampler's 11
    # packets must not inflate the totals.
    message, attrs = format_egress_report(_NETWORK, counters, per_container=True)
    assert attrs["egress_packets_dropped"] == 23


async def test_the_report_names_sampled_denied_destinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counters say how many; the NFLOG stream says where. Both must surface,
    and the sampled numbers must be labelled as sampled — the rate limit
    means they legitimately disagree with the exact counters."""

    async def fake_container_collect(network, mac):
        return [(7, "IPv4 DROP all 0.0.0.0/0->0.0.0.0/0 role=default MAC " + _MAC)]

    monkeypatch.setattr(
        "apps.worker.egress_enforcement.collect_container_egress_counters",
        fake_container_collect,
    )
    monkeypatch.setattr(
        "apps.worker.egress_nflog.read_step_denied_destinations",
        lambda prefix, since: [
            {"destination": "192.0.2.99", "port": 4443, "proto": "tcp", "packets": 3}
        ],
    )
    emitted: list[tuple[str, dict | None]] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append((message, attrs))

    await _emit_step_egress_report(
        StepEgress(network=_NETWORK, mac=_MAC, enforced_at=1_786_700_000), emit
    )
    message, attrs = emitted[0]
    assert "denied destinations (sampled): 192.0.2.99:4443/tcp x3" in message
    assert attrs is not None
    assert attrs["egress_denied_destinations"] == [
        {"destination": "192.0.2.99", "port": 4443, "proto": "tcp", "packets": 3}
    ]
    assert attrs["egress_denied_log"] == "sampled"


async def test_an_unavailable_stream_leaves_the_report_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No sidecar deployed = the pre-E report, byte for byte."""

    async def fake_container_collect(network, mac):
        return [(7, "IPv4 DROP all 0.0.0.0/0->1.1.1.1")]

    monkeypatch.setattr(
        "apps.worker.egress_enforcement.collect_container_egress_counters",
        fake_container_collect,
    )
    monkeypatch.setattr(
        "apps.worker.egress_nflog.read_step_denied_destinations",
        lambda prefix, since: None,
    )
    emitted: list[tuple[str, dict | None]] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append((message, attrs))

    await _emit_step_egress_report(StepEgress(network=_NETWORK, mac=_MAC), emit)
    message, attrs = emitted[0]
    assert "denied destinations" not in message
    assert attrs is not None and "egress_denied_destinations" not in attrs


async def test_janitor_skips_retirement_when_the_network_was_recreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rm→retire window is where a sibling replica can re-create the
    policy network (same policy ⇒ same digest ⇒ same name) and program fresh
    rules — retiring then would strip a just-enforced policy and the step
    would run wide open. The pre-flight re-check must catch the re-creation
    and leave the tables alone."""

    class _RecreatingJanitorDocker(_FakeJanitorDocker):
        def __call__(self, argv, **kwargs):
            cmd = argv[1:]
            if cmd[:2] == ["network", "rm"]:
                result = super().__call__(argv, **kwargs)
                # A concurrent launch wins the window and re-creates it.
                self.networks[cmd[2]] = 1
                return result
            return super().__call__(argv, **kwargs)

    fake = _RecreatingJanitorDocker({"hegemony-egress-aaa": 0})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)

    await cleanup_orphaned_egress_networks()

    assert fake.removed == ["hegemony-egress-aaa"]
    assert fake.retire_scripts == [], "retirement must not touch a re-created network's rules"


async def test_a_failed_liveness_read_holds_the_sweep(fake_docker: _FakeDocker) -> None:
    """Liveness-unknown must mean "do not sweep", never "nothing is attached".

    With the read failed and the sweep run anyway, any chain older than the
    grace period would be reclaimed while its container is still attached —
    a long-running step would lose its attribution mid-run to a transient
    inspect failure."""
    fake_docker.containers_inspect_rc = 1

    egress = await prepare_step_egress(_ALLOW_POLICY, None, _STEP_RUN)

    assert egress.mac, "enforcement itself must be unaffected"
    script = fake_docker.helper_script or ""
    assert "stale_acct" not in script, "the sweep must be held when liveness is unknown"


async def test_the_program_takes_the_per_network_lock(fake_docker: _FakeDocker) -> None:
    """Concurrent launches of one policy must serialize inside the sandbox.

    Two halves, both load-bearing: the script itself takes an flock keyed to
    the network (so two helper containers contend on one file), and the
    helper run mounts the marker volume at the lock directory (a lock on the
    helper's own private filesystem would serialize nothing). Without this,
    two launches whose resolved content diverged sweep each other's jumps
    and both steps run with no policy rules at all — reproduced on a real
    kernel before the lock existed.
    """
    await prepare_step_egress(_ALLOW_POLICY, None, _STEP_RUN)

    script = fake_docker.helper_script or ""
    # Plain `flock -x` on purpose: the helper image's BusyBox flock has no
    # timeout flag (a `-w` here aborts the whole program under set -e), and
    # the helper run's 120s timeout is the wait bound that fails the step
    # closed instead.
    assert f"exec 9>/hegemony-lock/{_NETWORK}.lock && flock -x 9" in script
    # The lock must be taken before anything mutates a table.
    assert script.index("flock") < script.index("DOCKER-USER")

    helper_run = next(c for c in fake_docker.calls if c[1] == "run")
    mount_index = helper_run.index("-v")
    assert helper_run[mount_index + 1] == "hegemony-sandbox-marker:/hegemony-lock"


async def test_a_v4_only_network_heals_once_the_daemon_has_ipv6(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A network created v4-only during a no-IPv6 window must not be a
    permanent outage for a v6 policy once the daemon is fixed.

    Nothing else ever replaces an existing policy network, so without the
    self-heal every later launch failed forever with a hint blaming a daemon
    configuration that was no longer wrong. Only an *empty* network is
    replaced — yanking a bridge from under live steps would be worse than
    the outage.
    """
    fake = _FakeDocker(existing_network={"digest": "", "policy": ""})
    monkeypatch.setattr("subprocess.run", fake)
    monkeypatch.setattr("apps.worker.egress_enforcement.get_settings", _fake_settings)
    fake.network = {
        "digest": egress_policy_digest(_V6_POLICY, _TOKEN),
        "policy": canonical_egress_policy(_V6_POLICY),
    }
    # The stale v4-only shape: no v6 subnet on the existing network...
    fake.ipam_response = f"{_SUBNET} "
    fake.attached_macs = ""

    egress = await prepare_step_egress(_V6_POLICY, None, _STEP_RUN)

    # ...the network was removed and re-created dual-stack, and the step ran.
    assert fake.removed_networks == [_NETWORK6]
    assert any("--ipv6" in argv for argv in fake.create_attempts)
    assert egress.network == _NETWORK6
