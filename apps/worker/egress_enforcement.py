# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress-policy enforcement on the Docker-in-Docker sandbox daemon.

Implements docs/architecture/container-sandbox.md#enforcement: per distinct effective policy the
worker ensures, on the sandbox daemon, a dedicated ICC-off bridge network
(``hegemony-egress-<digest16>``, named from a keyed digest of the policy) plus
comment-owned ``DOCKER-USER`` rules in the dind netns, then hands the network
name to the container handler via :func:`current_step_docker_network`.
Everything here fails closed: a policied step never launches unenforced.

Rules are re-asserted before every policied step launch (dind-netns rules
evaporate on a dind restart). Each family's rules live in their own chain,
named for the rules it contains, reached from two comment-owned
``DOCKER-USER`` jumps. Because the name follows the content, a re-assertion
that would produce identical rules finds the chain already there and does
nothing; when the content changes, the replacement chain is fully built
before a single atomic rule replacement repoints the jump at it. So a packet
is always evaluated against one complete rule set — never a partial one, and
never none — which the earlier flush-then-reinsert form could not promise to
containers already running under the policy.

Enforcement is dual-stack. Policy networks are created dual-stack whenever
the sandbox daemon supports IPv6 (``--ipv6`` + a deterministic ULA /64),
regardless of whether the policy itself names an IPv6 destination — so a
v4-only policy never strips a container's IPv6 connectivity. Each address
family is then governed independently by its own table: v4 rules with
``iptables``, v6 rules with ``ip6tables``. In ``open`` mode a family with no
deny rules stays open (a v4-only "allow all except X" leaves IPv6 fully
reachable); in ``allow-listed`` mode every family is default-dropped, so a
family the policy never names is closed rather than an escape hatch. A policy
that names IPv6 destinations requires a dual-stack network: if the daemon
cannot provide one the step fails closed (half-enforcing a policy is not
enforcing it).

A policied step is also reported on: a blocked connection should show up as
"N packets dropped" rather than as a silent timeout. Attribution is what makes
that number worth reading, and the enforcement rules cannot supply it — they
are scoped to the policy *subnet*, so their counters are the whole network's
and every step under one policy reads the same totals. Serialized steps hid
this behind a before/after difference (:func:`subtract_egress_counters`);
concurrent ones — the iterations of a parallel loop, say — cannot, because
their windows overlap and each would report the others' traffic as its own.
So each step's container launches with a hardware address derived from its own
step run id (:func:`container_mac`), and a counting-only mirror of the policy
rules scoped to that MAC (:func:`_accounting_specs`) is installed above them.
It only ever RETURNs, so enforcement is untouched and a wrong mirror costs
accuracy rather than containment. A step that gets no MAC falls back to the
shared chain and to a report that says the numbers are policy-wide — and so
does a step whose mirror the sandbox daemon rejected (a kernel without the
NFLOG target, say), whose report also says why (:func:`_accounting_lines`).

The identity is a MAC and not an address because an address would have to be
*chosen*: Docker refuses a fixed one on a network whose subnet it assigned
itself, so the subnet had to be pinned first, and two worker replicas sharing
a sandbox had to agree on who held what. Deriving the identity from the step
run id removes all of it — nothing to pin, nothing to allocate, nothing to
coordinate — and Docker accepts a fixed MAC on any network. It is also the
harder of the two to forge from inside the container: rewriting an interface's
MAC needs CAP_NET_ADMIN, which Docker withholds, while forging a source
address needs only CAP_NET_RAW, which it grants.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import shlex
import socket
import subprocess
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeAlias

from packages.core.egress import (
    EGRESS_NETWORK_DIGEST_LABEL,
    EGRESS_NETWORK_POLICY_LABEL,
    EGRESS_NETWORK_PREFIX,
    SANDBOX_MARKER_VOLUME,
    SANDBOX_TOKEN_LABEL,
    EffectiveEgressPolicy,
    canonical_egress_policy,
    egress_network_name,
    egress_policy_digest,
    parse_egress_rule,
    sandbox_token_matches,
)
from packages.core.settings import get_settings

logger = logging.getLogger(__name__)

JsonDict: TypeAlias = dict[str, Any]

# The step's progress sink: ``(message, device_id, attrs) -> emitted``, the
# same shape the handler contract uses.
EgressProgressEmitter = Callable[..., Awaitable[Any]]

# A cold helper image is a multi-hundred-MB download; the helper container's
# own 120s budget is for running the firewall script, not for fetching it.
_HELPER_IMAGE_PULL_TIMEOUT = 600.0


async def _emit_egress_progress(
    emit: EgressProgressEmitter | None, message: str, attrs: dict[str, Any]
) -> None:
    """Report enforcement progress; never let the reporting fail the step."""
    if emit is None:
        return
    try:
        await emit(message, None, attrs)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(
            "Egress progress emission failed",
            extra={"action": "egress_progress_emit_failed", "error": str(exc)},
        )


@dataclass(frozen=True)
class StepEgress:
    """What one policied step launches with: a network, and its own identity.

    ``network`` is the ``--network`` value ("" for an open policy, "none" for
    deny-all). ``mac`` is the hardware address the container must take on that
    network, and is empty whenever attribution is unavailable — an open or
    deny-all policy, or a step with no run id to derive one from. An empty
    ``mac`` is a supported state, not an error: the step launches with a
    Docker-assigned address and is reported against the policy network as a
    whole.
    """

    network: str = ""
    mac: str = ""
    # Epoch second the policy (and this step's accounting mirror, which is
    # flushed as it installs) was asserted. The NFLOG reader's since-filter:
    # an activity retry reuses the MAC, and a previous attempt's sampled
    # denials must not resurface in this attempt's report.
    enforced_at: int = 0
    # The rules programmed for the policy network, service names resolved to
    # the addresses they had then; the step's egress evidence records them.
    # None when nothing was programmed (an open or deny-all policy).
    rules: EffectiveEgressPolicy | None = None
    # Why ``mac`` is empty although the step had an identity to derive one
    # from: the sandbox daemon rejected its accounting mirror at launch, in
    # the kernel's own words (see :func:`_accounting_lines`). The policy is
    # enforced regardless; the report is read from the shared chain and says
    # the per-step figures are missing and why. Empty when the mirror was
    # programmed, or was never attempted.
    accounting_error: str = ""


# Channel from the step dispatch (which knows the run's flow policy and the
# step's params) to WorkerHandlerServices.container_runtime() (which the
# handler calls with no arguments). "" = no policy network; "none" = deny-all.
_step_docker_network: ContextVar[str] = ContextVar("hegemony_step_docker_network", default="")
# The hardware address that step must launch with, alongside the network. Empty
# when the step is not being counted separately.
_step_container_mac: ContextVar[str] = ContextVar("hegemony_step_container_mac", default="")


def current_step_docker_network() -> str:
    """The policy network prepared for the step currently executing, if any."""
    return _step_docker_network.get()


def current_step_container_mac() -> str:
    """The hardware address the step currently executing must launch with."""
    return _step_container_mac.get()


def set_step_docker_network(name: str, mac: str = ""):
    """Bind the prepared network and MAC; returns the tokens to reset."""
    return (_step_docker_network.set(name), _step_container_mac.set(mac))


def reset_step_docker_network(token) -> None:
    """Clear the binding set by :func:`set_step_docker_network`."""
    network_token, mac_token = token
    _step_docker_network.reset(network_token)
    _step_container_mac.reset(mac_token)


class EgressEnforcementError(Exception):
    """Enforcement could not be guaranteed; the step must not launch."""


async def _run(
    argv: list[str], *, env: dict[str, str] | None, timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    """Run a docker CLI command, mapping process-level failures onto our error.

    A non-zero exit is data every caller already inspects. A CLI that *cannot
    run at all* is not: ``subprocess.run`` raises ``TimeoutExpired`` when the
    daemon hangs and ``FileNotFoundError`` when ``docker_bin`` does not exist,
    and neither is an :class:`EgressEnforcementError`. ``_prepare_container_egress``
    catches only that type, so those escaped as a raw traceback rather than the
    fail-closed "enforcement could not be guaranteed" path — the step still
    failed, but with an error that named none of the cause.

    The messages do not name what the command was for: worker startup
    attests the sandbox through this too (:func:`verify_sandbox_marker`), and
    an operator reading "while programming egress" there would look for an
    egress problem that does not exist. A failed step already reports itself
    as an egress enforcement failure.
    """

    def _invoke() -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)

    try:
        return await asyncio.to_thread(_invoke)
    except subprocess.TimeoutExpired as exc:
        raise EgressEnforcementError(
            f"docker command timed out after {timeout}s "
            f"({argv[0]} {argv[1] if len(argv) > 1 else ''}); the sandbox daemon "
            "may be unreachable"
        ) from exc
    except (FileNotFoundError, PermissionError, OSError) as exc:
        raise EgressEnforcementError(f"could not run the docker CLI ({argv[0]}): {exc}") from exc


class SandboxMarkerUnavailableError(EgressEnforcementError):
    """The sandbox marker could not be read, so there is no verdict yet.

    :func:`verify_sandbox_marker` has two verdicts: the daemon carries no
    marker volume, or its token differs. This is everything else — the CLI
    timed out or could not run, or the daemon failed the inspect for any
    other reason — and it says nothing about *which* daemon is behind the
    endpoint. It subclasses :class:`EgressEnforcementError` so a policied step
    still fails closed on it. Worker startup and the background attestation
    treat it as a daemon that has not answered yet rather than as one proven
    not to be the sandbox: stopping the worker, or pointing the operator at
    the marker and its token, would be the wrong diagnosis for a slow daemon.
    """


async def verify_sandbox_marker(docker_bin: str, env: dict[str, str], token: str) -> None:
    """Fail unless the daemon carries the marker volume with our exact token.

    The worker runs this once through :func:`attest_sandbox` — at startup, or
    in the background once a sandbox that was late at startup answers — and
    stops on a failure, so flow containers never land on a daemon that merely
    answers at the configured endpoint. Egress enforcement runs it again
    before every policied step: the daemon behind the endpoint can change
    while the worker runs, and a firewall rule programmed on the wrong one is
    worse than a failed step.

    Only two outcomes are verdicts, and both raise
    :class:`EgressEnforcementError`: no marker volume, and a token that
    differs. A marker that could not be read at all raises
    :class:`SandboxMarkerUnavailableError` instead (see there).
    """
    if not token:
        raise EgressEnforcementError(
            "attesting the sandbox daemon requires HEGEMONY_CONTAINER_SANDBOX_TOKEN "
            "(compose sets it from HEGEMONY_SANDBOX_TOKEN; docs/architecture/container-sandbox.md)"
        )
    unreadable = (
        f"could not read the sandbox marker ({SANDBOX_MARKER_VOLUME}) from the "
        f"container daemon at {env.get('DOCKER_HOST') or '(unset)'}"
    )
    try:
        result = await _run(
            [
                docker_bin,
                "volume",
                "inspect",
                SANDBOX_MARKER_VOLUME,
                "--format",
                f'{{{{ index .Labels "{SANDBOX_TOKEN_LABEL}" }}}}',
            ],
            env=env,
        )
    except EgressEnforcementError as exc:
        # _run raises only when the CLI timed out or could not run: no answer
        # from the daemon, so no verdict about it.
        raise SandboxMarkerUnavailableError(f"{unreadable}: {exc}") from exc
    if result.returncode != 0:
        # The CLI's own words are the only way to tell "no such volume" from a
        # daemon that stopped answering between the caller's probe and this
        # one. Only the former is a verdict; anything unrecognised stays
        # undetermined, which still refuses the step but stops no worker.
        detail = result.stderr.strip()[:200]
        if "no such volume" not in result.stderr.lower():
            raise SandboxMarkerUnavailableError(
                f"{unreadable}: docker exited {result.returncode}"
                + (f" ({detail})" if detail else "")
            )
        raise EgressEnforcementError(
            "the configured container daemon carries no sandbox marker volume "
            f"({SANDBOX_MARKER_VOLUME}); refusing to use an unattested daemon"
            + (f" (docker: {detail})" if detail else "")
        )
    if not sandbox_token_matches(result.stdout, token):
        # dind-init's `docker volume create` keeps an existing volume's labels,
        # so a deliberately changed token is only picked up once the old
        # marker is gone; the message says so because nothing else will.
        raise EgressEnforcementError(
            "sandbox marker token mismatch: the configured container daemon was "
            "provisioned with a different token than HEGEMONY_CONTAINER_SANDBOX_TOKEN "
            "(compose sets both from HEGEMONY_SANDBOX_TOKEN); refusing to use it. "
            f"After changing the token on purpose, remove {SANDBOX_MARKER_VOLUME} "
            "inside the sandbox and re-run dind-init"
        )


@dataclass
class SandboxAttestation:
    """The daemon endpoint this worker process has attested as the sandbox.

    One per process (:data:`SANDBOX_ATTESTATION`). ``endpoint`` stays empty
    until :func:`attest_sandbox` — the only writer — has verified the marker
    at the configured endpoint with the configured token. Container steps read
    it through ``WorkerHandlerServices.container_runtime()`` and are refused
    until it covers the endpoint they would run on. That covers a degraded
    start, where the sandbox did not answer at startup: the endpoint may
    answer later, and an answer alone proves nothing.

    ``last_error`` is diagnostic only: why the background attestation of a
    degraded start has not succeeded yet, so the refusal a container step
    gets can say why instead of only that it was refused.
    """

    endpoint: str = ""
    last_error: str = ""

    def covers(self, docker_host: str) -> bool:
        """Whether ``docker_host`` is the endpoint this process attested."""
        return bool(docker_host) and docker_host == self.endpoint


#: Process-wide attestation state; see :class:`SandboxAttestation`.
SANDBOX_ATTESTATION = SandboxAttestation()


async def attest_sandbox(
    docker_bin: str,
    docker_host: str,
    token: str,
    before_enabling: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Verify the sandbox marker at ``docker_host`` and record the endpoint.

    Raises :class:`EgressEnforcementError`, recording nothing, when the daemon
    lacks the marker volume or carries a different token, and its subclass
    :class:`SandboxMarkerUnavailableError` when the marker could not be read.

    ``before_enabling`` runs once the marker has passed and before the
    endpoint is recorded, that is before any container step may run on it.
    The background attestation of a degraded start sweeps the daemon there:
    only a daemon proven to be the sandbox may be swept, and the egress
    sweep's chain reap is meant for a daemon no step of this worker is using.
    """
    await verify_sandbox_marker(docker_bin, {**os.environ, "DOCKER_HOST": docker_host}, token)  # noqa: TID251 - passes the env on to docker, reads no setting
    if before_enabling is not None:
        await before_enabling()
    SANDBOX_ATTESTATION.endpoint = docker_host
    SANDBOX_ATTESTATION.last_error = ""


def _resolve_service_rules(policy: EffectiveEgressPolicy) -> EffectiveEgressPolicy:
    """Replace service-shorthand rules with the addresses they resolve to.

    Resolution happens at enforcement time against the worker's own resolver
    (the compose stack's DNS). An unresolvable service fails the step —
    silently dropping a rule would either widen (deny) or break (allow) the
    policy.

    Both families are resolved, matching the worker-side gate
    (``egress_gate._resolve_policy_services``) exactly — the two enforcement
    paths are required to share one semantics. Resolving IPv4-only would make
    a ``service:port`` rule unenforceable over IPv6 in a way the policy author
    cannot work around: the grammar has no v6 form for a service name, and on
    a dual-stack stack every compose service has a AAAA. A deny would leak
    (the container reaches the denied service over v6) and an allow would
    break (the container's resolver prefers the AAAA, which the allow-listed
    default drop then blocks).
    """

    def resolve(rules: tuple[str, ...], kind: str) -> tuple[str, ...]:
        resolved: list[str] = []
        for rule in rules:
            parsed = parse_egress_rule(rule)
            if parsed.service is None:
                resolved.append(rule)
                continue
            try:
                infos = socket.getaddrinfo(parsed.service, None, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise EgressEnforcementError(
                    f"cannot resolve service {parsed.service!r} from {kind} rule {rule!r}: {exc}"
                ) from exc
            addresses = sorted(
                {ipaddress.ip_address(info[4][0]) for info in infos},
                key=lambda address: (address.version, address.packed),
            )
            if not addresses:
                raise EgressEnforcementError(
                    f"service {parsed.service!r} from {kind} rule {rule!r} resolved to no address"
                )
            port = parsed.ports[0] if parsed.ports else None
            for address in addresses:
                if address.version == 6:
                    resolved.append(f"[{address}]:{port}" if port else f"[{address}]")
                else:
                    resolved.append(f"{address}/32:{port}" if port else f"{address}/32")
        return tuple(resolved)

    return EffectiveEgressPolicy(
        mode=policy.mode,
        allow=resolve(policy.allow, "allow"),
        deny=resolve(policy.deny, "deny"),
    )


# iptables binary per address family; the rule text is identical, only the
# command differs (ip6tables owns the ip6tables DOCKER-USER chain Docker
# creates when the daemon runs with ip6tables enabled).
_IPTABLES_BIN = {4: "iptables", 6: "ip6tables"}

# Marks a rule in a per-container accounting chain and carries the verdict the
# enforcement chain would have reached, which the accounting rule itself can
# no longer show (it always targets RETURN). Also the token that keeps
# per-container jumps out of the policy's own stale sweep, so it must not
# appear in any rule the policy owns.
_ACCOUNTING_TAG = "hegc:"

# Rules are deleted by feeding a line of `iptables -S` back to `iptables -D`,
# and `-S` quotes any comment holding a character outside a narrow safe set —
# which "." and ":" both are, so every comment naming an address comes back
# quoted. Word-splitting then passes the quotes through as literal characters
# and the delete fails to match: verified against a real kernel, where the
# per-container jumps survived their own cleanup and accumulated at position 1
# of DOCKER-USER for the daemon's lifetime. Our comments never contain a quote
# of their own, so stripping them all is exact.
_UNQUOTE = "tr -d '\"'"


def _retirement_pipeline(ipt: str, owner: str) -> str:
    """The shell fragment that deletes every hook jump wearing ``owner``.

    Shared between :func:`collect_container_egress_counters` and the kernel
    test that proves the delete survives iptables quoting its own output
    back (`tr -d '"'`): the test must exercise this exact text, not a copy
    that can drift into testing nothing.
    """
    return (
        f"{{ {ipt} -S DOCKER-USER 2>/dev/null; {ipt} -S INPUT 2>/dev/null; }} | "
        f"grep -F -- {owner} | {_UNQUOTE} | "
        f'while read -r _append hook rest; do {ipt} -D "$hook" $rest || true; done'
    )


# Marks the trailing rule that records when an accounting chain was built. The
# chain is the only place this can live: putting it in the jump's comment would
# make an activity retry insert a second jump instead of matching the existing
# one, because ``-C`` compares the comment too.
_ACCOUNTING_BORN_TAG = "hegts:"

# Prefix of the one stdout line the accounting group's failure branch prints
# (``hegacct-failed:<family> <stderr>``), which is how a helper run that
# exited 0 tells :func:`prepare_step_egress` that the step has no mirror.
_ACCOUNTING_FAILED_TAG = "hegacct-failed:"

# How long an accounting chain is protected purely by its age. It has to
# outlast the gap between programming the policy and the container attaching to
# the network — which contains the step image's pull, so it is minutes, not
# seconds. Past it, a chain is kept only while its container is actually
# attached, which is the signal that holds for however long the step runs.
_ACCOUNTING_GRACE_SECONDS = 1800

# The NFLOG sampler ahead of each drop-role mirror rule. Rate-limited because
# its job is naming denied destinations, not recording every packet of a
# misbehaving loop — the counters on the rules stay exact, so the two sets of
# numbers disagree by design and the report says the log is sampled. The copy
# size covers an IPv6 header plus a transport header; ulogd needs no payload.
_NFLOG_LIMIT = "10/sec"
_NFLOG_BURST = 20
_NFLOG_SIZE = 96


def nflog_prefix(network_name: str, mac: str) -> str:
    """The per-step tag NFLOG stamps on every sampled denial.

    This is the correlation key: the sidecar's JSON carries the prefix
    verbatim (``oob.prefix``), so one string identifies both the policy (its
    network digest's first 8 hex) and the step (its MAC). Carried in the rule
    rather than read off the packet because the obvious alternative — ulogd's
    HWHDR interpreter emitting the frame's source MAC — has a heap overflow
    in ulogd 2.0.8 that kills the process on the first packet (reproduced;
    fortify abort in parse_mac2str), and the prefix needs no interpreter at
    all. Well under the 64-byte prefix cap at 26 characters.
    """
    digest8 = network_name.removeprefix(EGRESS_NETWORK_PREFIX)[:8]
    return f"{digest8}:{mac}"


def rule_family(rule: str) -> int:
    """Address family (4 or 6) a rule governs; resolved services are IPv4."""
    network = parse_egress_rule(rule).network
    return network.version if network is not None else 4


def policy_has_ipv6(policy: EffectiveEgressPolicy) -> bool:
    """True when any allow/deny rule is an IPv6 rule (needs a dual-stack net)."""
    return any(rule_family(rule) == 6 for rule in (*policy.allow, *policy.deny))


def egress_v6_subnet(digest: str) -> str:
    """Deterministic ULA /64 for a policy's IPv6 subnet, from its digest.

    fd00::/8 is the ULA space; deriving the /64 from the digest keeps distinct
    policies on distinct subnets without a daemon-side v6 address pool. The
    digest is the keyed one the network is named from (see
    :func:`egress_policy_digest`), since the subnet shows up wherever a rule
    is reported.
    """
    return f"fd00:{digest[0:4]}:{digest[4:8]}:{digest[8:12]}::/64"


@dataclass(frozen=True)
class _Scope:
    """How one rule list is narrowed to the traffic it is meant to govern.

    Both fields are iptables *match clauses*, not addresses — the caller
    decides what identifies the scope, and the rule builders below only
    concatenate. That indirection is the point: an address scopes both
    directions symmetrically, and other identities do not.

    ``sender`` selects packets coming *from* the scope and is always
    available. ``receiver`` selects packets going *to* it and is empty
    whenever the identity cannot express one — a MAC match reads the source
    hardware address of a frame and has no destination counterpart, so a
    scope keyed on one can count what a container sent and nothing about what
    came back. Rules that need a destination are skipped rather than
    approximated; the shared policy chain still sees that traffic, and the
    report says which figures are the step's own and which are the policy's.
    """

    sender: str
    receiver: str = ""


def _iptables_rule_matches(rule: str, scope: _Scope) -> list[str]:
    """Match clauses (no target) for one policy rule, narrowed to ``scope``.

    A rule with a port range but no protocol needs one clause per protocol —
    iptables cannot match ports protocol-agnostically. The text is the same
    for iptables and ip6tables; the caller picks the binary by family.
    """
    parsed = parse_egress_rule(rule)
    if parsed.network is None:  # pragma: no cover - services resolved earlier
        raise EgressEnforcementError(f"unresolved service rule {rule!r}")
    base = f"{scope.sender} -d {parsed.network.with_prefixlen}"
    if parsed.ports is None:
        return [base]
    start, end = parsed.ports
    port_expr = f"{start}" if start == end else f"{start}:{end}"
    protos = [parsed.proto] if parsed.proto else ["tcp", "udp"]
    return [f"{base} -p {proto} --dport {port_expr}" for proto in protos]


def _policy_matches(
    policy: EffectiveEgressPolicy, scope: _Scope, subnet: str, family: int
) -> list[tuple[str, str, str]]:
    """The policy's ordered ``(match, action, role)`` triples for one family.

    ``role`` names what the rule is *for* — see :data:`_ROLE_LABELS`. The
    enforcement chain discards it; the accounting mirror writes it into each
    rule's comment so the report can say what a counter means instead of
    inferring it from how iptables happened to render the rule. That inference
    is not reliably possible: a scope that identifies the sender by anything
    other than its address leaves the source column wildcarded, and then the
    isolation drop and a deny rule naming the policy's own subnet are the same
    line of text.

    ``scope`` narrows the rules to the traffic they govern: the whole policy
    subnet for the shared enforcement chain, one container for its accounting
    mirror (:func:`_accounting_specs`). ``subnet`` stays the network's in both
    cases, because two of these rules are about the *network* rather than
    about the sender — replies arrive addressed to it, and
    container-to-container isolation is defined across it.

    Splitting match from target is what lets one rule list serve both the
    chain that enforces the policy and the per-container chain that only
    counts: the accounting mirror must match exactly what enforcement would
    have matched, or its numbers describe a policy nobody is running.
    """
    matches: list[tuple[str, str, str]] = []
    if scope.receiver:
        # Return traffic for permitted outbound connections arrives with the
        # container as *destination*; scope to the receiver clause so this rule
        # matches replies and can never accept a NEW outbound flow a conntrack
        # helper marked RELATED.
        matches.append(
            (f"{scope.receiver} -m conntrack --ctstate ESTABLISHED,RELATED", "ACCEPT", "reply")
        )
    # Container-to-container isolation. ``enable_icc=false`` on the bridge is
    # not sufficient: a broad allow ACCEPT below is terminal in the FORWARD
    # hook and would shadow Docker's own intra-bridge drop, so a step whose
    # allow list covers the policy subnet could otherwise reach peer containers
    # on the same policy network. Own the isolation here so it holds regardless
    # of the allow rules.
    matches.append((f"{scope.sender} -d {subnet}", "DROP", "isolation"))
    for rule in policy.deny:
        if rule_family(rule) != family:
            continue
        matches += [(match, "DROP", "deny") for match in _iptables_rule_matches(rule, scope)]
    if policy.mode == "allow-listed":
        for rule in policy.allow:
            if rule_family(rule) != family:
                continue
            matches += [(match, "ACCEPT", "allow") for match in _iptables_rule_matches(rule, scope)]
        # Default drop closes the family whether or not it carried allow rules,
        # so a dual-stack network's other family is never an escape hatch.
        matches.append((scope.sender, "DROP", "default"))
    return matches


def _family_specs(
    policy: EffectiveEgressPolicy, subnet: str, family: int, bridge: str = ""
) -> list[str]:
    """The ordered rule specs for one address family's subnet.

    These populate the policy's own chain (see :func:`policy_chain_name`), so
    they carry no ownership comment: the chain *is* the ownership boundary.

    Every policy rule (see :func:`_policy_matches`) is scoped by *source
    address*, which a container can
    forge: Docker grants ``CAP_NET_RAW`` by default, so code in a policied
    container can emit packets whose source sits outside the policy subnet
    and match none of these rules, falling through to Docker's bridge accept.
    (The flow is blind — masquerade is source-scoped too, so no replies come
    back — but it is enough for one-way exfiltration.) When the caller could
    determine the policy bridge, an anti-spoof rule closes that: anything
    arriving on this policy's bridge whose source is *not* in the subnet is
    dropped outright. It is deliberately additive — the source-scoped rules
    below stand on their own, so a bridge name we failed to resolve (or
    resolved wrongly) costs the anti-spoof guard and nothing else, rather
    than silently un-scoping the entire policy.

    The anti-spoof rule only bites if the spoofed packet reaches this chain,
    and a spoofed packet matches neither the ``-s subnet`` nor the ``-d
    subnet`` jump by construction — that is the whole point of spoofing the
    source. :func:`build_firewall_script` therefore adds a third, interface-
    scoped jump whenever the bridge is known; without it this rule would be
    dead code.
    """
    specs: list[str] = []
    if bridge:
        specs.append(f"-i {bridge} ! -s {subnet} -j DROP")
    scope = _Scope(sender=f"-s {subnet}", receiver=f"-d {subnet}")
    specs += [
        f"{match} -j {action}"
        for match, action, _role in _policy_matches(policy, scope, subnet, family)
    ]
    return specs


def container_mac(step_identity: str) -> str:
    """The hardware address one step attempt's container launches with.

    Derived from the step attempt's identity (the step run id plus the
    Temporal attempt number), which makes it unique without anyone handing it
    out: no pool to allocate from, no reservation to hold, and nothing for
    two worker replicas sharing a sandbox to race over. That is the whole
    reason the accounting key is a MAC — an address had to be *chosen*, and
    choosing needs coordination that does not exist here.

    The attempt is in the key deliberately. A timed-out attempt can outlive
    the timeout on a partitioned worker, and with a per-*run* key its late
    report would read the retry's counters as its own and then retire the
    retry's chain out from under it. Per-attempt keys make the zombie read
    its own chain and nobody else's; the abandoned chain is the sweep's to
    reclaim, like any other crash leftover.

    Docker accepts a fixed MAC on a network whose subnet it assigned itself.
    A fixed address it refused there outright before Docker 29, and since
    accepts only from inside that subnet, which would still have to be chosen
    and kept free; a MAC needs no pinning. And unlike an address, a MAC is
    readable between ``create`` and ``start``.

    The first octet is forced to locally-administered (bit 1) and unicast (bit
    0 cleared), which is what ``02:`` means; the remaining 46 bits come from
    the digest. Lower-cased because iptables normalises MACs that way when it
    prints a rule back, and the sweep matches on that text.
    """
    digest = hashlib.sha256(f"hegemony-step-mac\n{step_identity}".encode()).digest()
    octets = [(digest[0] | 0b10) & ~0b01, *digest[1:6]]
    return ":".join(f"{octet:02x}" for octet in octets)


def container_scope(mac: str) -> _Scope:
    """One container's frames, matched by the hardware address they carry.

    Sender-only: ``-m mac`` reads the source hardware address of an incoming
    frame and has no destination counterpart, so the mirror counts what a step
    sent and nothing about what came back (see :class:`_Scope`).

    Harder to forge than the source address this replaced, not easier —
    rewriting an interface's MAC needs ``CAP_NET_ADMIN``, which Docker does
    not grant, while forging a source address needs only ``CAP_NET_RAW``,
    which it does. A step deliberately given ``NET_ADMIN`` can still claim
    another step's counters, but that step can already do worse.
    """
    return _Scope(sender=f"-m mac --mac-source {mac}")


def container_chain_name(network_name: str, mac: str, family: int) -> str:
    """Accounting-chain name for one container on one policy network.

    Keyed by the container's MAC rather than by rule content (which is what
    :func:`policy_chain_name` does), because this chain's job is to belong to
    exactly one container for exactly one step: the name has to be
    recomputable at report and teardown time from what the step still holds.

    A MAC derived from a step run id is never reused, so unlike the address it
    replaced this name cannot be inherited by a later step — which is what
    made the chains' lifecycle a matter of sweeping them (see
    :func:`_accounting_sweep_lines`) rather than of letting recycling bound
    their number.
    """
    payload = f"{network_name}\n{mac}\n{family}"
    return f"HEGC-{hashlib.sha256(payload.encode()).hexdigest()[:12]}"


def _accounting_specs(
    policy: EffectiveEgressPolicy,
    subnet: str,
    mac: str,
    family: int,
    network_name: str = "",
    nflog_group: int = 0,
) -> list[str]:
    """The per-container mirror of :func:`_family_specs`, counting only.

    Same matches in the same order as the enforcement chain, scoped to one
    container's frames and terminating in ``RETURN`` instead of
    ``ACCEPT``/``DROP``. RETURN is terminal within the chain exactly as those
    two are within the enforcement chain, so the first rule that would have
    decided the packet is the one that counts it — and because it *returns*
    rather than deciding, the packet then falls through to the policy jump
    below and is enforced by the shared chain as it always was. A wrong or
    stale accounting chain can therefore only mis-count; it can never permit
    something the policy denies, which is why attribution lives in a mirror
    rather than in per-container enforcement chains.

    Each rule carries its mirrored verdict in a comment, since every target
    here reads ``RETURN``; :func:`_counter_action` reads it back out so the
    report can still say "dropped" and "accepted".

    The anti-spoof rule is deliberately absent: it is scoped to the bridge and
    to everything *outside* the subnet, so it belongs to no container. So is
    the reply rule, for a different reason — the scope has no destination form
    (:func:`container_scope`), so replies are the shared chain's to count and
    the report says which figures are the step's own.

    One row exists here and nowhere in the enforcement chain: open mode's
    trailing catch-all, which counts the traffic that mode accepts by
    fall-through and would otherwise never itemize.

    With ``nflog_group`` set, every drop-role rule gains a rate-limited NFLOG
    sampler ahead of it — same match, so it sees exactly the packets the
    mirror is about to count as dropped, and non-terminal, so the packet
    falls through to the counting RETURN and then to the shared policy chain
    unchanged. This is what turns "14 packets dropped by default" into named
    destinations: the sampled packet's own header says where it was going,
    and the prefix (:func:`nflog_prefix`) says whose it was. In the mirror
    rather than the policy chain deliberately — the policy chains stay
    byte-identical whether or not logging is on, and the per-step prefix can
    only exist where the rules are per-step.
    """
    specs: list[str] = []
    scope = container_scope(mac)
    prefix = shlex.quote(nflog_prefix(network_name, mac))
    for match, action, role in _policy_matches(policy, scope, subnet, family):
        if nflog_group and action == "DROP":
            specs.append(
                f"{match} -m limit --limit {_NFLOG_LIMIT} --limit-burst {_NFLOG_BURST} "
                f"-j NFLOG --nflog-group {nflog_group} --nflog-prefix {prefix} "
                f"--nflog-size {_NFLOG_SIZE}"
            )
        specs.append(f"{match} -m comment --comment {_ACCOUNTING_TAG}{action}:{role} -j RETURN")
    if policy.mode != "allow-listed":
        # Open mode's permitted traffic matches no policy rule at all — it is
        # accepted by falling through the enforcement chain — so without this
        # the mirror itemizes only denials and every open-mode report reads
        # "0 accepted" regardless of what the step sent. The mirror can count
        # what enforcement never had to name: everything of this container's
        # that no row above claimed. Mirror-only deliberately — the
        # enforcement chain's fall-through *is* its accept, and policy-wide
        # reports derive roles from its rendering, where a sender-scoped
        # accept-anything row would read back as an allow-list entry.
        specs.append(f"{scope.sender} -m comment --comment {_ACCOUNTING_TAG}ACCEPT:open -j RETURN")
    return specs


def _accounting_lines(
    policy: EffectiveEgressPolicy,
    network_name: str,
    subnet: str,
    mac: str,
    family: int,
    ipt: str,
    born_expr: str,
    nflog_group: int = 0,
) -> list[str]:
    """Script lines installing one container's counting chain — or none at all.

    Guarded as a whole, because the enforcement script runs under ``set -e``
    and a step whose *accounting* could not be programmed must still launch
    under a fully enforced policy. Chaining with ``&&`` inside a group whose
    failure is absorbed gives exactly that: the first command to fail stops
    the rest, so a half-built chain never acquires a jump pointing at it, and
    enforcement — the shared policy chain, which decides every packet whether
    or not a mirror sits above it — is untouched.

    What the failure costs is the *report*, and absorbing it silently was not
    enough. A kernel without the NFLOG target (or without ``xt_limit``)
    rejects the very first append when sampling is on — the sampler ahead of
    the isolation drop — and used to leave the chain created but empty: the
    post-step read then listed it successfully, found no rules, and told the
    operator the daemon had perhaps restarted and that nothing was denied,
    while the shared chain had been enforcing and counting the step all
    along. So the group's failure branch flags the failure and prints one
    ``hegacct-failed:<family> <stderr>`` line, and once every family has run
    the script removes the mirror in *every* family — the one that failed
    and any that succeeded (:func:`_accounting_undo_lines`).
    :func:`prepare_step_egress` reads the line and launches the step without
    an identity, which is the pre-feature path in full — a Docker-assigned
    address, a baseline read, and a report from the shared chain that is
    labelled policy-wide and carries the kernel's own words for why.

    The reason is the group's stderr, captured from the subshell it runs in.
    Every command in it that is *expected* to fail on the normal path (``-N``
    on a retry, ``-C`` before the first insert) already discards its own, so
    what remains is the rejection itself.
    """
    if not mac:
        return []
    scope = container_scope(mac)
    chain = container_chain_name(network_name, mac, family)
    # Carries the network name, so the janitor's by-network sweep reaps these
    # along with the rest of the policy's rules, and the accounting tag, so the
    # policy's own per-launch stale sweep walks past other steps' jumps instead
    # of deleting them as leftovers.
    comment = f"-m comment --comment {network_name}-{_ACCOUNTING_TAG}{mac}"
    # Create it, or flush whatever an earlier attempt at this same step left
    # behind — Temporal retries an activity, and the retry rebuilds the chain
    # under the same name. Either way the rules below start from zero, which is
    # what lets the report read this chain once instead of differencing two
    # reads of a chain shared with every other step under the policy.
    steps = [f"{{ {ipt} -N {chain} 2>/dev/null || {ipt} -F {chain}; }}"]
    steps += [
        f"{ipt} -A {chain} {spec}"
        for spec in _accounting_specs(policy, subnet, mac, family, network_name, nflog_group)
    ]
    # When this chain was built, so the sweep can tell a leaked chain from one
    # whose container has not attached yet. Last, and unreachable: the mirror
    # above it always ends in a row matching everything the container sends —
    # allow-listed mode's default-drop, open mode's catch-all — so this rule
    # never counts a packet and never shows up in a report. Re-flushed with
    # the rest of the chain on a retry, so the clock restarts with the work.
    steps.append(f"{ipt} -A {chain} -m comment --comment {born_expr} -j RETURN")
    # Both hooks the policy uses, so the mirror sees the same packets it does.
    # One jump each, not two: the address scope this replaced also had a
    # ``-d`` form for replies, and a hardware address has none.
    for hook in ("DOCKER-USER", "INPUT"):
        jump = f"{scope.sender} {comment} -j {chain}"
        steps.append(f"{{ {ipt} -C {hook} {jump} 2>/dev/null || {ipt} -I {hook} 1 {jump}; }}")
    group = "{ " + " && ".join(steps) + "; }"
    # One line, newlines squashed and bounded: it rides the helper's stdout
    # into a log line and a run event, not into a file.
    report = (
        f"printf '%s %s\\n' {_ACCOUNTING_FAILED_TAG}{family} "
        "\"$(printf '%s' \"$hegacct\" | tr '\\n' ' ' | head -c 300)\""
    )
    # `2>&1 >/dev/null` inside the substitution: stderr is what gets captured,
    # stdout (nothing, for these commands) is discarded. The assignment's
    # status is the group's, and an `if` condition is exempt from set -e.
    # The undo is deliberately not here: it has to cover every family's
    # mirror, not just this one's, so it runs once after the last family.
    return [f"if ! hegacct=$({group} 2>&1 >/dev/null); then hegacct_failed=1; {report}; fi"]


def _accounting_undo_lines(network_name: str, mac: str, families: list[int]) -> list[str]:
    """Script lines removing every family's mirror once any family's failed.

    After the last family's block, because the fallback a failure triggers
    is step-wide: :func:`prepare_step_egress` launches the step with no
    identity, so a mirror the *other* family did install would count a
    container nobody reads. Nothing of the step's own would retire it — the
    report never reads a chain the step has no identity for, and this
    launch's sweep spares the MAC — so it would sit at position 1 of both
    hooks until a later launch's sweep found it past its grace period. The
    same block covers the failed family's own half-built chain, which has
    no jump and is therefore invisible to the sweep altogether.

    Jumps go first, or ``-X`` is refused on a referenced chain (the insert
    into the second hook can be the command that failed). Every command is
    best-effort: nothing here is enforcement.
    """
    if not mac or not families:
        return []
    owner = shlex.quote(f"{network_name}-{_ACCOUNTING_TAG}{mac}")
    undo: list[str] = []
    for family in families:
        ipt = _IPTABLES_BIN[family]
        chain = container_chain_name(network_name, mac, family)
        undo.append(
            f"{_retirement_pipeline(ipt, owner)} || true; "
            f"{ipt} -F {chain} 2>/dev/null || true; {ipt} -X {chain} 2>/dev/null || true"
        )
    return ['if [ -n "$hegacct_failed" ]; then ' + "; ".join(undo) + "; fi"]


def _accounting_failures(helper_stdout: str) -> dict[int, str]:
    """``family -> reason`` for every accounting group the helper reported failed.

    The lines are the ones :func:`_accounting_lines` prints from its failure
    branch; anything else on the helper's stdout is ignored. The reason is
    the rejecting command's stderr and may be empty.
    """
    failures: dict[int, str] = {}
    for line in helper_stdout.splitlines():
        if not line.startswith(_ACCOUNTING_FAILED_TAG):
            continue
        family_text, _, reason = line[len(_ACCOUNTING_FAILED_TAG) :].partition(" ")
        if family_text in ("4", "6"):
            failures[int(family_text)] = reason.strip()
    return failures


def _accounting_sweep_lines(
    network_name: str, live: set[str], cutoff_expr: str, ipt: str
) -> list[str]:
    """Script lines retiring accounting chains whose step is gone.

    Without this the per-container chains only ever go away on the happy path,
    where :func:`collect_container_egress_counters` retires the one it just
    read. Every other ending — a worker killed, an activity timed out, a
    container that never started — leaves the chain and its three jumps behind,
    and the jumps sit at position 1 of ``DOCKER-USER`` and ``INPUT`` where
    every packet on the daemon walks past them. Measured against a real
    daemon, four unreported steps left eight rules in ``DOCKER-USER``; nothing
    took them out again, because the policy network stays in use and
    :func:`_retire_policy_firewall_state` only runs once it is removed. The
    janitor's blanket reap cannot help either: it skips chains that still have
    a jump, and the leaked jump is exactly that reference.

    Two things save a chain, and it needs only one of them:

    * **Its container is attached to the policy network**, which the daemon
      reports by hardware address. This is the signal that holds for as long
      as the step runs, however long that is, and it comes from the daemon
      rather than from any worker's memory — so a replica sweeping does not
      disturb steps belonging to its sibling.
    * **It is younger than the grace period.** Between programming the policy
      and the container attaching, the step owns a chain and nothing is
      attached yet — and that gap contains the step image's pull. Age is what
      covers it.

    Deleting a chain that is still wanted costs attribution and nothing else:
    the mirror only ever ``RETURN``s, so enforcement is the shared policy
    chain's job either way. That asymmetry is why this sweep can run on every
    launch while the policy chains' reap stays the janitor's — deleting one of
    *those* mid-launch fails a step closed.
    """
    if not network_name:  # pragma: no cover - callers always name the network
        return []
    owner = shlex.quote(f"{network_name}-{_ACCOUNTING_TAG}")
    # The comment prints back quoted, so the closing quote is what bounds one
    # identity against another that merely begins the same way.
    spare = "".join(
        f' | grep -v -- {shlex.quote(f"{_ACCOUNTING_TAG}{identity}")}\\"'
        for identity in sorted(live)
    )
    # ${rest##*-j } is the chain the jump points at: the target is last on the
    # line, so this needs no field counting.
    return [
        "{ "
        f"stale_acct=$({{ {ipt} -S DOCKER-USER 2>/dev/null; {ipt} -S INPUT 2>/dev/null; }} | "
        f"grep -F -- {owner}{spare} | {_UNQUOTE} || true); "
        'printf "%s\\n" "$stale_acct" | while read -r _append hook rest; do '
        '[ -n "$rest" ] || continue; '
        "chain=${rest##*-j }; "
        f'born=$({ipt} -S "$chain" 2>/dev/null | '
        f"sed -n 's/.*{_ACCOUNTING_BORN_TAG}\\([0-9][0-9]*\\).*/\\1/p' | head -n 1); "
        f'if [ -n "$born" ] && [ "$born" -ge {cutoff_expr} ]; then continue; fi; '
        f'{ipt} -D "$hook" $rest || true; '
        f'{ipt} -F "$chain" 2>/dev/null || true; {ipt} -X "$chain" 2>/dev/null || true; '
        "done; } || true"
    ]


def policy_chain_name(specs: list[str], family: int) -> str:
    """Deterministic chain name for one family's *resolved* rule content.

    Keyed by the rules themselves, not by the policy digest, because the two
    can differ: ``service:port`` shorthands resolve to addresses at
    enforcement time, so one policy digest can legitimately produce different
    rules on different launches. Content-keying makes "are the programmed
    rules already the ones this step needs?" answerable by name, which is what
    lets re-assertion be a no-op in the common case (see
    :func:`build_firewall_script`).
    """
    payload = f"{family}\n" + "\n".join(specs)
    return f"HEG-{hashlib.sha256(payload.encode()).hexdigest()[:12]}"


def daemon_api_ports(docker_host: str) -> tuple[int, ...]:
    """TCP port(s) the sandbox daemon's API listens on, from its endpoint URL.

    A policied container must never reach these: the API is a complete escape
    from its own policy (create a sibling container with no policy, or a
    privileged one). A ``unix://`` endpoint has no TCP listener and so needs
    no guard — the socket is not reachable from a policy network at all.
    """
    endpoint = (docker_host or "").strip()
    if not endpoint.startswith(("tcp://", "http://", "https://")):
        return ()
    authority = endpoint.split("://", 1)[1].split("/", 1)[0]
    _host, _, port_text = authority.rpartition(":")
    try:
        port = int(port_text)
    except ValueError:
        # No explicit port: dockerd's conventional plain-TCP and TLS ports.
        return (2375, 2376)
    return (port,) if 1 <= port <= 65535 else ()


def staging_chain_name(nonce: str, family: int) -> str:
    """Scratch chain one launch builds in before publishing it under its
    content name.

    Unique per launch (the nonce comes from the caller), so two steps
    programming the same policy at the same time never append into each
    other's half-built chain. Shares the ``HEG`` prefix so the janitor's reap
    recognises one abandoned by a killed helper, but is *not* of the
    content-chain shape, so nothing ever mistakes it for a published one.
    """
    return f"HEGT-{nonce}-{family}"


def build_firewall_script(
    policy: EffectiveEgressPolicy,
    network_name: str,
    subnets: dict[int, str],
    bridge: str = "",
    *,
    nonce: str,
    api_ports: tuple[int, ...] = (),
    container_mac: str = "",
    live_macs: set[str] | None = None,
    now: int | None = None,
    nflog_group: int = 0,
) -> str:
    """The sh script the helper container runs inside the dind netns.

    ``subnets`` maps address family (4 and/or 6) to the network's subnet in
    that family. Each family's rules live in their own chain — ESTABLISHED,
    RELATED accept, the container-to-container isolation drop, deny drops
    (deny always wins over allow), allow accepts, then the default drop for
    ``allow-listed`` mode — reached from two comment-owned DOCKER-USER jumps
    (``-s subnet`` for outbound, ``-d subnet`` for replies). Traffic matching
    nothing in the chain returns and continues down DOCKER-USER exactly as it
    did when these rules were inline.

    Two properties come from the chain indirection, both of which the earlier
    flush-and-reinsert-into-DOCKER-USER form could not provide:

    * **No unenforced window.** The chain is named for its rule content, so a
      re-assertion that would produce identical rules finds the chain already
      present and does nothing at all. When the content *does* change, the new
      chain is fully populated *before* the jump is repointed at it, and the
      jump swap is a single atomic rule replacement — so at every instant a
      packet is evaluated against one complete rule set, never a partial one.
      Previously every launch deleted the whole block and reinserted it rule
      by rule, leaving concurrent steps under the same policy briefly
      unenforced.
    * **Counters that survive.** Packet counters live on the chain's rules and
      are no longer zeroed by each launch, which is what makes a per-step
      delta (see :func:`collect_egress_counters`) meaningful.

    Publication is via rename, not create-then-fill. Filling a chain that
    already bears its final name means the name can be reached while the rules
    behind it are incomplete: a helper killed midway (or an ``-A`` that fails)
    leaves a chain that *exists* — so the next launch reads it as "already
    current" — while missing the deny and default-drop rules that come last.
    Two concurrent launches would likewise interleave their appends into one
    chain. Building in a per-launch scratch chain and renaming it into place
    makes the content chain exist only once it is complete, and makes the
    losing racer's rename fail harmlessly instead of corrupting the winner's.

    ``container_mac`` is the hardware address this step's container will hold
    (see :func:`container_mac`). Given one, the script also installs that
    container's accounting chain — a counting-only mirror of the policy rules,
    jumped to above them, which is what makes a report attributable to one step
    rather than to every step sharing the policy network. Omitting it is the
    pre-feature behavior in full. The mirror is the one part of the program
    whose failure does not fail the script: it is reported as a
    ``hegacct-failed:<family> <reason>`` line on stdout — the script's only
    output — and undone in every family once the last one has run, so the
    caller can launch the step the pre-feature way (see
    :func:`_accounting_lines` and :func:`_accounting_undo_lines`).

    ``live_macs`` are the containers attached to this network right now, which
    the script needs in order to sweep the accounting chains of steps that are
    over without touching one whose step is still running (see
    :func:`_accounting_sweep_lines`). None means the liveness read failed —
    the sweep is held for this launch rather than run against a blind guess.

    One known imprecision: the accounting jumps go in at position 1 *after*
    the policy jumps in the same script, so they sit above them. A concurrent
    launch that publishes a *new* policy chain (which only happens when the
    resolved rules themselves change) inserts its jump above everything,
    including accounting jumps already in place, and packets from those
    containers are then decided by the policy chain before their mirror sees
    them. The cost is an undercount in a report, never a packet enforced
    differently.

    A missing DOCKER-USER chain aborts — its absence means the daemon is not
    managing that table and nothing here would be enforced.
    """
    quoted_network = shlex.quote(network_name)
    # One clock for the whole grace computation: the sandbox host's, read
    # inside the script. The stamp used to be sampled on the *programming*
    # replica at script-build time and compared against a cutoff computed by
    # whichever replica swept next — two different hosts in the shared-dind
    # topology, with a cold helper-image pull (up to 600s) sitting between
    # build and execution. Skew plus that delay silently ate into the 1800s
    # the grace exists to guarantee. A pinned ``now`` (tests) keeps both
    # sides literal, on one clock by construction.
    if now is None:
        born_expr = '"hegts:$(date +%s)"'
        cutoff_expr = "$hegcut"
        clock_lines = [f"hegcut=$(( $(date +%s) - {_ACCOUNTING_GRACE_SECONDS} ))"]
    else:
        born_expr = f"hegts:{now}"
        cutoff_expr = str(now - _ACCOUNTING_GRACE_SECONDS)
        clock_lines = []
    # One launch programs this network's rules at a time. Without the lock,
    # two near-simultaneous launches of the same policy whose *resolved*
    # content diverges (a service rule re-resolving mid-flap, a transient
    # bridge-inspect failure dropping the anti-spoof rule) publish two
    # different content-chains, and then each launch's stale sweep reads the
    # other's jumps as leftovers of a superseded policy: L1 deletes L2's
    # jumps and reaps its chain, L2 returns the favor, both helpers exit 0,
    # and both steps run with no policy rules at all — reproduced against a
    # real kernel. Serialized, the sweep's premise is actually true: at sweep
    # time any other-chain jump genuinely is stale, and the later launch
    # legitimately supersedes the earlier. The lock lives on the sandbox
    # marker volume, which attestation has already proven present, mounted by
    # prepare_step_egress at /hegemony-lock; the directory check keeps the
    # script runnable in environments that execute it without the mount
    # (the netns test harness), where runs are sequential anyway. The wait is
    # unbounded here because the helper image's flock is BusyBox's, which has
    # no timeout flag — the bound is the helper run's own 120s timeout, after
    # which the step fails closed: waiting out a wedged sibling beats
    # programming against it.
    lock = [
        f"if [ -d /hegemony-lock ]; then exec 9>/hegemony-lock/{network_name}.lock && flock -x 9; fi"
    ]
    # None means the liveness read failed, and a sweep without liveness would
    # reclaim the chain of any step older than the grace period while its
    # container is still attached. Hold the sweep for this launch; the next
    # one sweeps. An empty set is different — genuinely nothing attached —
    # and sweeps by age alone.
    sweep = live_macs is not None
    # This step's own MAC is not attached yet — its container does not exist —
    # so it has to be spared explicitly rather than by age alone.
    live = set(live_macs or ()) | ({container_mac} if container_mac else set())
    lines = ["set -e", *lock, *clock_lines]
    if container_mac:
        # Set by any family's accounting group that fails; read once, below.
        lines.append("hegacct_failed=")
    for family in (4, 6):
        subnet = subnets.get(family)
        if not subnet:
            continue
        ipt = _IPTABLES_BIN[family]
        specs = _family_specs(policy, subnet, family, bridge)
        chain = policy_chain_name(specs, family)
        stage = staging_chain_name(nonce, family)
        comment = f"-m comment --comment {network_name}"
        # The chain must already exist: dockerd creates it (per table) when it
        # manages that family's iptables. Creating it ourselves would silently
        # enforce nothing.
        lines.append(f"{ipt} -n -L DOCKER-USER >/dev/null")
        # Build the rule set only when that exact content is not already
        # published — the listing is the "already current" test, and on the
        # common path it is the only thing this block does.
        body = "; ".join(f"{ipt} -A {stage} {spec}" for spec in specs)
        lines.append(
            f"if ! {ipt} -n -L {chain} >/dev/null 2>&1; then "
            f"{ipt} -N {stage}; {body}; "
            # Publish. A concurrent launch that got there first owns the name;
            # its chain has the identical content, so drop ours and use theirs.
            f"if ! {ipt} -E {stage} {chain} 2>/dev/null; then "
            f"{ipt} -F {stage} 2>/dev/null || true; {ipt} -X {stage} 2>/dev/null || true; fi; fi"
        )
        # Whichever way we got here the chain must now exist; if it does not,
        # fail the step rather than install a jump to nothing.
        lines.append(f"{ipt} -n -L {chain} >/dev/null")
        # Point DOCKER-USER at it (idempotent). Both directions jump to the
        # same chain, so their relative order does not matter — the evaluation
        # order that matters is the one inside the chain. The interface-scoped
        # jump is what makes the anti-spoof rule reachable: a packet with a
        # forged source matches neither address-scoped jump.
        directions = [f"-s {subnet}", f"-d {subnet}"]
        if bridge:
            directions.append(f"-i {bridge}")
        for direction in directions:
            jump = f"{direction} {comment} -j {chain}"
            lines.append(
                f"{ipt} -C DOCKER-USER {jump} 2>/dev/null || {ipt} -I DOCKER-USER 1 {jump}"
            )
        # DOCKER-USER hangs off FORWARD, so it only ever sees traffic *routed
        # through* the daemon host. A packet addressed to the host itself — the
        # policy bridge's own gateway address, or any address the dind
        # container holds — is delivered locally and traverses INPUT instead,
        # where none of the above applies. That is not a corner case: the
        # sandbox daemon's API listens on those addresses, so an allow-listed
        # container could dial the daemon straight past its own default drop
        # and create an unpoliced (or privileged) container. Point INPUT at the
        # same chain so one rule set governs both paths. `-d subnet` is
        # meaningless here — an INPUT packet is addressed to the host, never to
        # the policy subnet.
        input_directions = [f"-s {subnet}"] + ([f"-i {bridge}"] if bridge else [])
        for direction in input_directions:
            jump = f"{direction} {comment} -j {chain}"
            lines.append(f"{ipt} -C INPUT {jump} 2>/dev/null || {ipt} -I INPUT 1 {jump}")
        # This step's own counting chain, above the policy jumps just installed
        # (both hooks insert at position 1, and this block runs last). It only
        # ever RETURNs, so what it changes is attribution, not enforcement.
        lines += _accounting_lines(
            policy, network_name, subnet, container_mac, family, ipt, born_expr, nflog_group
        )
        # Retire the accounting chains of steps that are over, before the
        # policy's own stale sweep below — which skips them, since it cannot
        # tell a live one from a leaked one.
        if sweep:
            lines += _accounting_sweep_lines(network_name, live, cutoff_expr, ipt)
        # Above those, an unconditional guard on the daemon's own API port.
        # The chain governs by policy, and an `open` policy has no default drop
        # — but reaching the daemon is privilege escalation, not egress, and no
        # policy of any mode may permit it. Inserted after the jumps so it ends
        # up above them, where no allow rule can shadow it.
        for port in api_ports:
            for direction in input_directions:
                guard = f"{direction} -p tcp --dport {port} {comment} -j DROP"
                lines.append(f"{ipt} -C INPUT {guard} 2>/dev/null || {ipt} -I INPUT 1 {guard}")
        # Retire anything else this policy owns in DOCKER-USER and INPUT: the
        # jumps to a previous content-chain, and (on upgrade) the inline rule
        # block this scheme replaces. Deleting these *after* the new rules are
        # in place is what keeps the swap gap-free.
        # `<ipt> -S` prints each rule as "-A <chain> <spec>"; drop the "-A" and
        # the chain token so $rest is the bare spec that -D expects — and keep
        # the chain token, since the two hooks are swept together.
        # "Current" is anything jumping to this launch's chain, plus the API
        # guards (which carry no chain name). Everything else wearing our
        # comment is a leftover. Discriminating on these tokens rather than on
        # the literal specs keeps the match immune to iptables' own
        # normalisation of the rules it prints back.
        keep = " | ".join(
            [f"grep -v -- '-j {chain}'", f"grep -v -- '{_ACCOUNTING_TAG}'"]
            + [f"grep -v -- '--dport {port} '" for port in api_ports]
        )
        lines.append(
            f"stale=$({{ {ipt} -S DOCKER-USER; {ipt} -S INPUT; }} | "
            f"grep -F -- {quoted_network} | {keep} | {_UNQUOTE} || true)"
        )
        lines.append(
            'printf "%s\\n" "$stale" | while read -r _append hook rest; do '
            f'[ -n "$rest" ] || continue; {ipt} -D "$hook" $rest || true; done'
        )
        # Reap the chains those retired jumps pointed at — and only those.
        # A blanket sweep of every unreferenced HEG chain would also delete the
        # chain a *concurrent* launch has just published but not yet jumped to,
        # failing that step for no reason. Chains are keyed by content that
        # includes this policy's own subnet, so they are never shared with
        # another policy; the reference re-check is a belt-and-braces guard.
        # Chains orphaned by a launch that died before reaching this point are
        # the janitor's problem (see cleanup_orphaned_egress_networks).
        lines.append(
            'for c in $(printf "%s\\n" "$stale" | '
            "sed -n 's/.*-j \\(HEG[A-Za-z0-9-]*\\)$/\\1/p' | sort -u); do "
            # Both hooks, or a chain still reached from INPUT would be flushed
            # while the jump to it survives — the -X would fail on the in-use
            # chain, leaving an empty one that enforces nothing.
            f'if {{ {ipt} -S DOCKER-USER; {ipt} -S INPUT; }} | grep -q -- "-j $c"; '
            "then continue; fi; "
            f'{ipt} -F "$c" 2>/dev/null || true; {ipt} -X "$c" 2>/dev/null || true; done'
        )
    # Last, after every family: a mirror that failed in one family takes the
    # other family's with it, since the step falls back as a whole.
    lines += _accounting_undo_lines(
        network_name, container_mac, [family for family in (4, 6) if subnets.get(family)]
    )
    return "\n".join(lines)


async def _network_subnets(
    docker_bin: str, env: dict[str, str], name: str
) -> dict[int, str] | None:
    """The network's subnets by family, or None if it could not be read."""
    result = await _run(
        [
            docker_bin,
            "network",
            "inspect",
            name,
            "--format",
            "{{ range .IPAM.Config }}{{ .Subnet }} {{ end }}",
        ],
        env=env,
    )
    if result.returncode != 0:
        return None
    found: dict[int, str] = {}
    for candidate in result.stdout.split():
        try:
            network = ipaddress.ip_network(candidate)
        except ValueError:
            return None
        found[network.version] = str(network)
    return found


async def _network_container_macs(
    docker_bin: str, env: dict[str, str], name: str
) -> set[str] | None:
    """Hardware addresses of the containers attached to a policy network.

    The sweep's liveness signal, taken from the daemon rather than from any
    worker's memory: two replicas share one sandbox, so a step's own process is
    not the authority on whether its sibling's step is still running.

    None on any failure — which the caller must treat as "liveness unknown"
    and skip the sweep for this launch entirely. An empty *set* would read as
    "nothing is attached", and under that reading a failed inspect plus the
    age check would reclaim the chain of a long-running step that is very
    much attached. Holding the sweep for one launch costs nothing: the next
    launch sweeps.
    """
    result = await _run(
        [
            docker_bin,
            "network",
            "inspect",
            name,
            "--format",
            "{{ range .Containers }}{{ .MacAddress }} {{ end }}",
        ],
        env=env,
    )
    if result.returncode != 0:
        return None
    # Lower-cased to match how iptables prints a MAC back, which is the text
    # the sweep compares against.
    return {entry.lower() for entry in result.stdout.split() if entry}


async def _ensure_policy_network(
    docker_bin: str,
    env: dict[str, str],
    policy: EffectiveEgressPolicy,
    *,
    key: str,
    need_v6: bool,
    _healing: bool = False,
) -> tuple[str, dict[int, str]]:
    """Create-or-verify the policy network.

    Returns ``(name, {family: subnet})``. Subnets are Docker's own to choose:
    a fixed container address would have required naming them up front, and
    inventing a range that overlaps something the operator routes would
    blackhole traffic silently. Keying accounting to a MAC removed that
    requirement along with the delete-and-recreate dance it used to need.

    Networks are created dual-stack (``--ipv6`` plus a deterministic ULA /64)
    whenever the daemon accepts it, so attaching to a policy network never
    strips a container's IPv6 — each family is governed by its own table
    rules instead. On a daemon without IPv6 support the create falls back to
    v4-only, which is fine for a v4-only policy; a policy that names IPv6
    destinations then fails closed (its v6 rules would enforce nothing).

    ``need_v6`` is decided by the caller from the *resolved* policy, not this
    one: a ``service:port`` shorthand carries no family in its text but can
    resolve to a AAAA, and that v6 destination needs a table to be governed
    in. Identity (digest, name, stored canonical policy) stays keyed to the
    unresolved policy so a service's address changing does not fork the
    network.

    ``key`` keys the digest (see :func:`egress_policy_digest`); the caller
    passes the sandbox token it has just attested the daemon with.
    """
    canonical = canonical_egress_policy(policy)
    digest = egress_policy_digest(policy, key)
    name = egress_network_name(digest)
    label_format = (
        f'{{{{ index .Labels "{EGRESS_NETWORK_DIGEST_LABEL}" }}}}\t'
        f'{{{{ index .Labels "{EGRESS_NETWORK_POLICY_LABEL}" }}}}'
    )

    inspect = await _run(
        [docker_bin, "network", "inspect", name, "--format", label_format], env=env
    )
    if inspect.returncode != 0:
        base_argv = [
            docker_bin,
            "network",
            "create",
            "--driver",
            "bridge",
            "-o",
            "com.docker.network.bridge.enable_icc=false",
            "--label",
            f"{EGRESS_NETWORK_DIGEST_LABEL}={digest}",
            "--label",
            f"{EGRESS_NETWORK_POLICY_LABEL}={canonical}",
        ]
        # Dual-stack first: explicit ULA subnet so creation does not depend on
        # a daemon-side v6 address pool — only on ip6tables being enabled. v4
        # is still auto-assigned from the default pool.
        create = await _run(
            base_argv + ["--ipv6", "--subnet", egress_v6_subnet(digest), name], env=env
        )
        if create.returncode != 0 and not need_v6:
            # Daemon without IPv6 support (or v6 subnet trouble): a v4-only
            # network still fully enforces a v4-only policy, so fall back.
            create = await _run(base_argv + [name], env=env)
        if create.returncode != 0:
            # Lost a creation race, or a real failure — re-inspect to tell.
            inspect = await _run(
                [docker_bin, "network", "inspect", name, "--format", label_format], env=env
            )
            if inspect.returncode != 0:
                hint = " (does the sandbox daemon have IPv6/ip6tables enabled?)" if need_v6 else ""
                raise EgressEnforcementError(
                    f"failed to create policy network {name}: {create.stderr.strip()[:300]}{hint}"
                )

    if inspect.returncode != 0:
        inspect = await _run(
            [docker_bin, "network", "inspect", name, "--format", label_format], env=env
        )
    if inspect.returncode == 0:
        stored_digest, _, stored_policy = inspect.stdout.strip().partition("\t")
        if stored_digest != digest or stored_policy != canonical:
            # Name-prefix collision or manual tampering: never merge
            # isolation domains — fail the step instead.
            raise EgressEnforcementError(
                f"policy network {name} exists but its stored policy does not "
                "match this step's canonical policy; refusing to attach"
            )

    subnet_inspect = await _run(
        [
            docker_bin,
            "network",
            "inspect",
            name,
            "--format",
            "{{ range .IPAM.Config }}{{ .Subnet }} {{ end }}",
        ],
        env=env,
    )
    if subnet_inspect.returncode != 0:
        raise EgressEnforcementError(
            f"failed to inspect policy network {name}: {subnet_inspect.stderr.strip()[:300]}"
        )
    subnets: dict[int, str] = {}
    for candidate in subnet_inspect.stdout.split():
        try:
            network = ipaddress.ip_network(candidate)
        except ValueError as exc:
            raise EgressEnforcementError(
                f"policy network {name} carries an unparsable subnet ({candidate!r})"
            ) from exc
        if network.version in subnets:
            raise EgressEnforcementError(
                f"policy network {name} carries multiple IPv{network.version} subnets"
            )
        subnets[network.version] = str(network)
    if 4 not in subnets:
        raise EgressEnforcementError(f"policy network {name} has no IPv4 subnet")
    if need_v6 and 6 not in subnets:
        # Enforcing only the v4 half of a policy that names v6 destinations is
        # not enforcing it. (A v4-only network under a v4-only policy is fine;
        # the reverse — a dual-stack network under a v4-only policy — is the
        # normal case, with v6 governed per-mode by the family rules.)
        #
        # Before failing, try to heal the one durable way this arises: the
        # network was created v4-only during a window when the daemon lacked
        # IPv6 (the create fallback above), the operator has since fixed the
        # daemon, and nothing else ever replaces an existing policy network —
        # so without this, every later launch of the policy fails forever
        # with a hint blaming a configuration that is no longer wrong. Only a
        # network with zero attached containers is replaced; one in use fails
        # as before rather than yanking a bridge out from under live steps.
        in_use = await _run(
            [docker_bin, "network", "inspect", name, "--format", "{{ len .Containers }}"],
            env=env,
        )
        if not _healing and in_use.returncode == 0 and in_use.stdout.strip() == "0":
            removed = await _run([docker_bin, "network", "rm", name], env=env)
            if removed.returncode == 0:
                logger.info(
                    "Re-creating v4-only policy network %s dual-stack "
                    "(the daemon has IPv6 now and the policy needs it)",
                    name,
                )
                # Single-shot: a daemon that accepts --ipv6 yet reports no v6
                # subnet would otherwise loop rm/create forever.
                return await _ensure_policy_network(
                    docker_bin, env, policy, key=key, need_v6=need_v6, _healing=True
                )
        raise EgressEnforcementError(
            f"policy network {name} has no IPv6 subnet but the policy has IPv6 "
            "rules; the sandbox daemon must run with IPv6 (ip6tables) enabled"
        )
    return name, subnets


async def _policy_bridge_name(docker_bin: str, env: dict[str, str], network_name: str) -> str:
    """The kernel interface backing a policy network, or "" if undetermined.

    Docker names a bridge ``br-<network id truncated to 12>`` unless the
    network sets ``com.docker.network.bridge.name``; prefer the explicit
    option and fall back to the convention. Returning "" is safe by
    construction — it only omits the anti-spoof rule (see
    :func:`_family_specs`), never widens anything — so every failure here is
    logged and swallowed rather than failing the step.
    """
    result = await _run(
        [
            docker_bin,
            "network",
            "inspect",
            network_name,
            "--format",
            '{{ index .Options "com.docker.network.bridge.name" }}\t{{ .Id }}',
        ],
        env=env,
    )
    if result.returncode != 0:
        logger.warning(
            "Could not resolve the bridge for %s; anti-spoof rule omitted: %s",
            network_name,
            result.stderr.strip()[:200],
        )
        return ""
    # Split before stripping: the option is usually unset, so the first field
    # is empty and a leading strip() would shift the network id into it.
    raw_option, _, raw_id = result.stdout.rstrip("\n").partition("\t")
    configured = raw_option.strip()
    if configured and configured != "<no value>":
        return configured
    network_id = raw_id.strip()
    if len(network_id) < 12:
        logger.warning("Could not resolve the bridge for %s; anti-spoof rule omitted", network_name)
        return ""
    return f"br-{network_id[:12]}"


async def _ensure_helper_image(
    docker_bin: str,
    env: dict[str, str],
    image: str,
    emit: EgressProgressEmitter | None,
) -> None:
    """Make sure the policy helper image is on the sandbox daemon, visibly.

    ``docker run`` would pull a missing image on its own, but silently and
    inside the helper's own timeout: on a fresh sandbox that is tens of
    seconds of a step that has emitted "started" and nothing since, with no
    event, no log line and no hint of what it is waiting for. Pull it here
    instead so the wait is named in the run's events. The image is only
    absent once per sandbox lifetime, so steps after the first emit nothing.
    """
    present = await _run([docker_bin, "image", "inspect", image], env=env, timeout=30)
    if present.returncode == 0:
        return

    await _emit_egress_progress(
        emit,
        f"Pulling network policy image {image}...",
        {"milestone": "egress_image_pull_start", "image": image},
    )
    started = time.monotonic()
    # Far longer than the helper's own 120s: this is a cold multi-hundred-MB
    # download, and failing it turns a slow link into a failed step.
    pull = await _run([docker_bin, "pull", image], env=env, timeout=_HELPER_IMAGE_PULL_TIMEOUT)
    if pull.returncode != 0:
        raise EgressEnforcementError(
            f"failed to pull the egress helper image {image}: {pull.stderr.strip()[:500]}"
        )
    duration = time.monotonic() - started
    await _emit_egress_progress(
        emit,
        f"Network policy image pulled in {duration:.1f}s",
        {
            "milestone": "egress_image_pull_complete",
            "image": image,
            "egress_image_pull_duration_seconds": round(duration, 1),
        },
    )
    logger.info(
        "Egress helper image pulled",
        extra={
            "action": "egress_helper_image_pulled",
            "image": image,
            "duration_seconds": round(duration, 1),
        },
    )


async def prepare_step_egress(
    policy: EffectiveEgressPolicy,
    emit: EgressProgressEmitter | None = None,
    step_identity: str = "",
) -> StepEgress:
    """Enforce ``policy`` on the sandbox daemon; return the step's launch plan.

    The network is "" for an open policy (nothing to enforce) and "none" for
    deny-all (no daemon interaction needed — the container simply gets no
    network). For everything else the sandbox daemon must be configured,
    attested by this process and still carrying its marker, the policy network
    provisioned, and the DOCKER-USER rules asserted; any failure raises
    :class:`EgressEnforcementError` so the step fails closed.

    The returned MAC is the container's to take, and the counting chains
    programmed alongside the policy are keyed to it. Its absence degrades the
    report, never the enforcement — a step with no ``step_identity`` to
    derive one from is simply counted with the rest of its policy network,
    and so is a step whose counting chain the daemon rejected (the policy
    chains are programmed under ``set -e``; the mirror alone is allowed to
    fail, see :func:`_accounting_lines`). That step comes back with an empty
    MAC and the rejection in ``accounting_error``, for the report to carry.

    ``emit`` is the step's progress sink; when given, a cold helper-image pull
    reports itself as run events instead of stalling the step in silence.
    """
    if policy.is_open:
        return StepEgress()
    if policy.mode == "deny-all":
        return StepEgress(network="none")

    settings = get_settings()
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        # Never taken in a worker that started normally: startup refuses an
        # empty endpoint. Kept so a bypassed startup still fails the step
        # closed instead of launching it unenforced.
        raise EgressEnforcementError(
            "this step declares an egress policy but HEGEMONY_CONTAINER_DOCKER_HOST "
            "is empty; egress enforcement requires the Docker-in-Docker sandbox"
        )
    if not SANDBOX_ATTESTATION.covers(docker_host):
        # The step dispatch prepares egress before the handler asks for its
        # container runtime, and that is where an unattested sandbox refuses a
        # container step. Without this, a policied step on a degraded start
        # would create its policy network and program firewall rules on
        # whatever answers at the endpoint before being refused, and could do
        # so while the background attestation, past the marker but not yet
        # recorded, sweeps the same daemon. So nothing here touches the daemon
        # until this process has attested it.
        last_error = SANDBOX_ATTESTATION.last_error
        raise EgressEnforcementError(
            f"the Docker-in-Docker sandbox at {docker_host} is not attested yet, so this "
            "step's egress policy cannot be enforced and the step is refused: the worker "
            "attests the sandbox (its marker volume must carry HEGEMONY_SANDBOX_TOKEN) as "
            "soon as the daemon answers, and programs no policy network on a daemon it "
            "has not attested" + (f". Last attempt: {last_error}" if last_error else "")
        )
    docker_bin = settings.docker_bin
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting

    # Checked again although the process attested this endpoint: the daemon
    # behind it can be replaced while the worker runs, and a firewall rule
    # programmed on the wrong one is worse than a failed step.
    token = settings.container_sandbox_token.strip()
    await verify_sandbox_marker(docker_bin, env, token)

    resolved = _resolve_service_rules(policy)
    # Decided on the resolved policy: a service shorthand has no family in its
    # text but may resolve to a AAAA that then needs ip6tables to govern it.
    # Keyed with the token just attested: every replica that programs this
    # daemon holds the same one, so they all agree on the policy's network.
    name, subnets = await _ensure_policy_network(
        docker_bin, env, policy, key=token, need_v6=policy_has_ipv6(resolved)
    )
    bridge = await _policy_bridge_name(docker_bin, env, name)
    mac = container_mac(step_identity) if step_identity else ""
    enforced_at = int(time.time())
    # Read before the script is built: it spares the accounting chains of steps
    # that are still running from the sweep the script carries.
    live = await _network_container_macs(docker_bin, env, name)
    # Fresh per launch: it names the scratch chain this run builds in, and two
    # steps programming the same policy concurrently must not share one.
    script = build_firewall_script(
        resolved,
        name,
        subnets,
        bridge,
        nonce=secrets.token_hex(4),
        api_ports=daemon_api_ports(docker_host),
        container_mac=mac,
        live_macs=live,
        nflog_group=settings.container_egress_nflog_group,
    )
    await _ensure_helper_image(docker_bin, env, settings.container_egress_helper_image, emit)
    helper = await _run(
        [
            docker_bin,
            "run",
            "--rm",
            "--network",
            "host",
            "--cap-add",
            "NET_ADMIN",
            # The per-network program lock (see build_firewall_script). The
            # marker volume doubles as the lock directory because attestation
            # has already proven it exists on this daemon, and a lock two
            # replicas cannot both see would serialize nothing.
            "-v",
            f"{SANDBOX_MARKER_VOLUME}:/hegemony-lock",
            "--entrypoint",
            "sh",
            settings.container_egress_helper_image,
            "-c",
            script,
        ],
        env=env,
        timeout=120,
    )
    if helper.returncode != 0:
        raise EgressEnforcementError(
            f"failed to program egress rules for {name}: {helper.stderr.strip()[:500]}"
        )
    accounting_error = ""
    failed = _accounting_failures(helper.stdout)
    if failed:
        # The policy is enforced — only the mirror failed, and it never
        # decided a packet — but there is no chain of this step's to read, so
        # it launches the way a step without an identity does: Docker-assigned
        # address, baseline read, shared-chain report labelled policy-wide.
        # The kernel's words travel with it so that report can say why.
        accounting_error = "; ".join(
            f"IPv{family}: {reason or 'rejected without a message'}"
            for family, reason in sorted(failed.items())
        )
        logger.warning(
            "Per-step egress accounting unavailable for %s; the step is counted policy-wide: %s",
            name,
            accounting_error,
            extra={
                "action": "egress_accounting_unavailable",
                "network": name,
                "container_mac": mac,
            },
        )
        mac = ""
    logger.info(
        "Egress policy enforced",
        extra={
            "action": "egress_enforced",
            "network": name,
            "subnets": " ".join(f"v{family}={cidr}" for family, cidr in sorted(subnets.items())),
            "mode": policy.mode,
            "container_mac": mac,
        },
    )
    return StepEgress(
        network=name,
        mac=mac,
        enforced_at=enforced_at,
        rules=resolved,
        accounting_error=accounting_error,
    )


async def collect_egress_counters(network_name: str) -> list[tuple[int, str]] | None:
    """Read the policy's packet counters off the sandbox daemon.

    Returns ``(packets, rule_description)`` per rule of the policy's chains in
    evaluation order, or None when no sandbox daemon is configured (which
    worker startup refuses) or the helper cannot run. Best-effort by design:
    callers log and move on, never fail the step over a report.

    Counters are cumulative over the chain's life (the chain is only rebuilt
    when the rules themselves change), so a single read is a running total for
    the *policy*, shared by every step using it. Per-step attribution comes
    from differencing two reads — see :func:`subtract_egress_counters`.
    """
    settings = get_settings()
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        return None
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting
    # Find this policy's chain per table from its comment-owned DOCKER-USER
    # jumps, then list that chain. Both jumps (-s and -d) target the same
    # chain, so dedupe. The `2>/dev/null || true` keeps the read working on a
    # daemon that never enabled ip6tables (no v6 chain to list).
    grep = f"grep -F -- {shlex.quote(network_name)}"
    per_table = (
        "for c in $({ipt} -S DOCKER-USER 2>/dev/null | {grep} | "
        "sed -n 's/.*-j \\(HEG-[0-9a-f]*\\)$/\\1/p' | sort -u); do "
        'echo "FAMILY {family}"; {ipt} -L "$c" -v -x -n 2>/dev/null || true; done'
    )
    script = "; ".join(
        per_table.format(ipt=_IPTABLES_BIN[family], grep=grep, family=family)
        + " 2>/dev/null || true"
        for family in (4, 6)
    )
    result = await _run(
        [
            settings.docker_bin,
            "run",
            "--rm",
            "--network",
            "host",
            "--cap-add",
            "NET_ADMIN",
            "--entrypoint",
            "sh",
            settings.container_egress_helper_image,
            "-c",
            script,
        ],
        env=env,
        timeout=60,
    )
    if result.returncode != 0:
        logger.warning(
            "Egress counter read failed for %s: %s", network_name, result.stderr.strip()[:200]
        )
        return None
    return _parse_counter_listing(result.stdout)


async def collect_container_egress_counters(
    network_name: str, mac: str
) -> list[tuple[int, str]] | None:
    """Read — and then retire — this step's own accounting chains.

    Returns ``(packets, rule_description)`` per rule, in the same shape
    :func:`collect_egress_counters` returns for the shared policy chain, or
    None when there is nothing to read. Unlike that one these numbers need no
    baseline subtracted: the chain was flushed when it was installed and no
    other container's packets can reach it, so a single read *is* the step's
    traffic even while a dozen sibling iterations run under the same policy.

    Reading and cleanup share one helper invocation, so per-container
    accounting costs a policied step no more sandbox round-trips than the
    baseline read it replaces. Cleanup failing is survivable — the janitor
    reaps unreferenced ``HEG`` chains at worker startup — so every stage here
    is best-effort and the counters are returned regardless.
    """
    if not mac:
        return None
    settings = get_settings()
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        return None
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting
    blocks: list[str] = []
    for family, ipt in sorted(_IPTABLES_BIN.items()):
        chain = container_chain_name(network_name, mac, family)
        owner = shlex.quote(f"{network_name}-{_ACCOUNTING_TAG}{mac}")
        blocks.append(
            # Read first: a cleanup that fails must not cost the report, and a
            # cleanup that succeeds must not empty the chain before it is read.
            f'echo "FAMILY {family}"; {ipt} -L {chain} -v -x -n 2>/dev/null || true; '
            f"{_retirement_pipeline(ipt, owner)}; "
            f"{ipt} -F {chain} 2>/dev/null || true; {ipt} -X {chain} 2>/dev/null || true"
        )
    script = "; ".join(f"{{ {block} ; }} 2>/dev/null || true" for block in blocks)
    result = await _run(
        [
            settings.docker_bin,
            "run",
            "--rm",
            "--network",
            "host",
            "--cap-add",
            "NET_ADMIN",
            "--entrypoint",
            "sh",
            settings.container_egress_helper_image,
            "-c",
            script,
        ],
        env=env,
        timeout=60,
    )
    if result.returncode != 0:
        logger.warning(
            "Per-container egress counter read failed for %s: %s",
            network_name,
            result.stderr.strip()[:200],
        )
        return None
    return _parse_counter_listing(result.stdout)


_COMMENT_RE = re.compile(r"/\*\s*(.*?)\s*\*/")


def _parse_counter_listing(stdout: str) -> list[tuple[int, str]]:
    """``iptables -L -v -x -n`` output → ``(packets, description)`` per rule.

    Every rule in an accounting chain targets ``RETURN`` and carries the
    verdict the policy would have reached in a ``hegc:`` comment (see
    :func:`_accounting_specs`); reading that back into the target column is
    what lets one report format serve both chains. Rules without the tag keep
    the target iptables printed.
    """
    counters: list[tuple[int, str]] = []
    family = 4
    for line in stdout.splitlines():
        if line.startswith("FAMILY "):
            # Emitted by the script before each chain listing so the two
            # halves of a dual-stack policy stay distinguishable (their rules
            # otherwise render with identical text).
            family = 6 if line.split()[1] == "6" else 4
            continue
        # `iptables -L -v -x -n` columns: pkts bytes target prot opt in out
        # source destination [match extras]. ip6tables prints the same shape.
        parts = line.split()
        if len(parts) < 9 or not parts[0].isdigit():
            continue
        raw_extras = " ".join(parts[9:])
        target = parts[2]
        role = ""
        # The NFLOG samplers are observability plumbing, not policy rules: the
        # RETURN behind each one carries the count that matters, and a report
        # listing the sampler would double-count every drop it precedes.
        if target == "NFLOG":
            continue
        # The birth marker is the sweep's clock, not a rule the policy has an
        # opinion about. It is unreachable by construction (the default-drop
        # or open-mode catch-all above it matches everything), so it always
        # reads zero — but a report listing it would still be claiming the
        # policy has a rule it does not.
        if _ACCOUNTING_BORN_TAG in raw_extras:
            continue
        for tag in _COMMENT_RE.findall(raw_extras):
            if tag.startswith(_ACCOUNTING_TAG):
                target, _, role = tag[len(_ACCOUNTING_TAG) :].partition(":")
        # Ownership comments are bookkeeping, not something a reader of the
        # report needs to see.
        extras = _COMMENT_RE.sub("", raw_extras).strip()
        description = f"IPv{family} {target} {parts[3]} {parts[7]}->{parts[8]}"
        # Ahead of the iptables extras, so peeling it back off is positional
        # rather than a search through text a match module chose. The shared
        # policy chain carries no accounting comment and so no marker, which
        # keeps its descriptions byte-identical to what they have always been —
        # `subtract_egress_counters` pairs its two reads on this exact string.
        if role:
            description = f"{description} {_ROLE_MARKER}{role}"
        if extras:
            description = f"{description} {extras}"
        counters.append((int(parts[0]), description))
    return counters


def subtract_egress_counters(
    before: list[tuple[int, str]] | None, after: list[tuple[int, str]] | None
) -> list[tuple[int, str]] | None:
    """Per-step deltas from two cumulative reads of the same policy chains.

    Chain counters are cumulative and shared by every step under the policy,
    so the numbers a step should be shown are the ones that accrued *while it
    ran*. Rules are matched by description (their identity within a chain) and,
    among rules sharing one description, by position: a chain can hold several
    rules that render identically — a ported rule with no protocol emits a tcp
    rule and a udp rule whose ``-L`` lines differ only in a column this
    description drops — and summing their baselines would charge the first
    occurrence with everyone's history while every later one reported its full
    cumulative count as step-local. A rule absent from ``before`` counts in
    full — the chain was rebuilt or first created during the step. A negative
    delta means the chain was replaced under us, so the "after" value is
    already step-local and is used as-is. ``after`` of None (read failed)
    propagates.
    """
    if after is None:
        return None
    if before is None:
        return after
    baseline: dict[str, list[int]] = {}
    for packets, description in before:
        baseline.setdefault(description, []).append(packets)
    deltas: list[tuple[int, str]] = []
    for packets, description in after:
        queue = baseline.get(description)
        previous = queue.pop(0) if queue else 0
        delta = packets - previous
        deltas.append((delta if delta >= 0 else packets, description))
    return deltas


def _counter_action(desc: str) -> str:
    """The iptables target of a counter description ("ACCEPT"/"DROP"/...)."""
    fields = desc.split()
    # "IPv4 DROP all 10.0.0.0/24->1.1.1.1" — family prefix, then the target.
    return fields[1] if len(fields) > 1 and fields[0].startswith("IPv") else ""


# Prefixes the role token inside a counter description. Not valid iptables
# output, so it can never collide with something a match module printed.
_ROLE_MARKER = "role="

_ROLE_LABELS = {
    "reply": "return traffic for permitted connections",
    "isolation": "blocked container-to-container (isolation)",
    "default": "dropped by default (destination not in allow list)",
    "spoof": "dropped forged source (not in the policy subnet)",
    "open": "allowed by open mode",
}


def _peel_role(fields: list[str]) -> tuple[str, str]:
    """Split a counter's trailing fields into ``(role, iptables qualifiers)``.

    Two things sit between the address columns and the port qualifiers a label
    wants to quote. The role marker this module prepends, and — when the scope
    is a MAC — the ``MAC aa:bb:cc:dd:ee:ff`` pair iptables prints for the match
    module. Both are dropped: the role is consumed by the caller's branching
    and the MAC is the step's own identity, which the report already names.

    Peeling is positional rather than a search, so a destination or comment
    that happens to contain the word "MAC" cannot shift what is read as a
    qualifier.
    """
    role = ""
    if fields and fields[0].startswith(_ROLE_MARKER):
        role = fields[0][len(_ROLE_MARKER) :]
        fields = fields[1:]
    if len(fields) >= 2 and fields[0] == "MAC":
        fields = fields[2:]
    return role, " ".join(fields)


def _is_isolation_drop(src: str, dst: str) -> bool:
    """Is this the container-to-container isolation rule?

    In the shared policy chain it reads ``-s <subnet> -d <subnet>``, so the two
    render identically. In a per-container accounting chain the source has
    narrowed to one address while the destination is still the whole policy
    subnet, so identity is no longer the test — containment is. A wildcard
    destination is excluded before that: the allow-listed default drop is
    ``-s <source> -d 0.0.0.0/0``, and every source is "contained" in the
    wildcard.
    """
    if dst in ("0.0.0.0/0", "::/0"):
        return False
    if src == dst:
        return True
    try:
        return ipaddress.ip_network(src).subnet_of(ipaddress.ip_network(dst))
    except (ValueError, TypeError):
        # Unparsable (the anti-spoof rule's "!10.0.0.0/24") or mixed families.
        return False


def _counter_detail(packets: int, desc: str) -> JsonDict:
    """One rule counter as structured data, label included.

    ``desc`` comes from :func:`collect_egress_counters` as
    ``"IPv<n> <action> <proto> <src>-><dst> [qualifiers]"``. Anything that does
    not parse keeps its raw text as the label and is marked ``role:
    "unparsed"`` rather than being hidden or guessed at — a report that
    silently drops a counter it could not read is worse than one that says so.

    Prose and structure are produced here together on purpose. They were going
    to be read against each other during an incident, and two parsers of the
    same iptables text would eventually disagree about what a rule meant.
    """
    detail: JsonDict = {
        "packets": packets,
        "family": 0,
        "action": "",
        "role": "unparsed",
        "destination": "",
        "qualifier": "",
        "label": desc,
    }

    family, _, rest = desc.partition(" ")
    if not family.startswith("IPv"):
        return detail
    detail["family"] = 6 if family == "IPv6" else 4
    action, _, rest = rest.partition(" ")
    detail["action"] = action
    fields = rest.split()
    if len(fields) < 2 or "->" not in fields[1]:
        return detail
    src, _, dst = fields[1].partition("->")
    role, qualifiers = _peel_role(fields[2:])
    port = f" {qualifiers}" if qualifiers.startswith(("tcp", "udp")) else ""
    detail["destination"] = dst
    detail["qualifier"] = port.strip()

    if not role:
        # The shared policy chain carries no role comment, so its counters are
        # still read back out of the rendering. Deriving the role once here —
        # rather than branching straight to a label — is what lets both chains
        # produce the same structure.
        if action == "ACCEPT" and "ESTABLISHED" in qualifiers:
            role = "reply"
        elif action == "DROP" and _is_isolation_drop(src, dst):
            role = "isolation"
        # Before the default-drop test: the anti-spoof rule is
        # ``-i <bridge> ! -s <subnet> -j DROP``, which iptables renders with
        # the negation kept on the source ("!10.0.0.0/24") and a wildcard
        # destination — the same shape as a default drop. Reading it as one
        # would be wrong twice: it hides a source-forgery attempt, and in
        # ``open`` mode there is no default drop for it to be confused with.
        elif action == "DROP" and src.startswith("!"):
            role = "spoof"
        elif action == "DROP" and dst in ("0.0.0.0/0", "::/0"):
            role = "default"
        elif action == "DROP":
            role = "deny"
        elif action == "ACCEPT":
            role = "allow"

    detail["role"] = role or "unparsed"
    if role in _ROLE_LABELS:
        detail["label"] = f"{family} {_ROLE_LABELS[role]}"
    elif role == "deny":
        detail["label"] = f"{family} dropped to denied {dst}{port}"
    elif role == "allow":
        detail["label"] = f"{family} allowed to {dst}{port}"
    return detail


def _describe_counter(desc: str) -> str:
    """Human label for one rule counter's raw iptables description."""
    return str(_counter_detail(0, desc)["label"])


def format_egress_report(
    network_name: str,
    counters: list[tuple[int, str]],
    *,
    per_container: bool = False,
    accounting_error: str = "",
) -> tuple[str, JsonDict]:
    """A policy block's packet counters as one line of prose *and* as data.

    Returns ``(message, attrs)``. The message is what a reader sees in the
    step's event stream; the attrs are the same numbers in a shape something
    can query — which rule, which destination, which port, how many packets —
    so diagnosing a blocked connection does not mean parsing a sentence.

    Only rules that actually matched traffic are listed in the prose, but
    *every* rule is in the attrs including the zero counts: "the allow rule for
    this destination matched nothing" is frequently the whole diagnosis, and it
    is invisible in a summary that omits it.

    The all-zero case gets its own message — "0 dropped, 0 accepted" with a
    rule dump reads like noise while hiding the two real explanations (no
    policied traffic sent, or a concurrent launch under the same policy
    re-asserted and thereby zeroed the block).

    ``per_container`` says these numbers came from this step's own accounting
    chain and describe this step's container alone. Without it they come from
    the chain the whole policy network shares, and the report says so rather
    than implying an attribution it cannot make: steps running concurrently
    under one policy — every iteration of a parallel loop, for instance — each
    read counters that include all the others' traffic.

    A per-step block covers what the step *sent*. Replies are not in it: the
    mirror is scoped by hardware address, which identifies the sender of a
    frame and has no destination form, so return traffic stays with the shared
    chain. Both the scope label and ``egress_direction`` say so rather than
    leaving a reader to assume the totals cover both directions.

    ``accounting_error`` is why a step that should have had its own chain is
    being reported from the shared one: the sandbox daemon rejected its
    accounting mirror at launch (see :func:`_accounting_lines`), typically a
    kernel without the NFLOG target while sampling is on. The report then
    says the per-step figures are missing and carries the kernel's words,
    in the prose and as ``egress_accounting_error`` — a policy-wide report
    indistinguishable from one for a step that never had an identity would
    give the operator no reason to look at the sandbox kernel.
    """
    scope = f"{network_name}, this step, sent" if per_container else f"{network_name}, policy-wide"
    details = [_counter_detail(pkts, desc) for pkts, desc in counters]
    attrs: JsonDict = {
        "milestone": "egress_report",
        "egress_network": network_name,
        "egress_scope": "step" if per_container else "policy",
        "egress_direction": "sent" if per_container else "both",
        "egress_packets_dropped": sum(int(d["packets"]) for d in details if d["action"] == "DROP"),
        "egress_packets_accepted": sum(
            int(d["packets"]) for d in details if d["action"] == "ACCEPT"
        ),
        "egress_rules": details,
    }

    if not counters:
        message = (
            f"Egress report [{scope}]: no policy rules found on the "
            "sandbox daemon (restarted since assertion?)"
        )
    elif all(pkts == 0 for pkts, _ in counters):
        message = (
            f"Egress report [{scope}]: no traffic matched the policy rules while this step ran."
        )
    else:
        detail = "; ".join(f"{d['packets']}x {d['label']}" for d in details if d["packets"])
        shared = (
            ""
            if per_container
            else " (counted across every step sharing this policy network, not just this one)"
        )
        message = (
            f"Egress report [{scope}]: {attrs['egress_packets_dropped']} packet(s) dropped, "
            f"{attrs['egress_packets_accepted']} accepted{shared} — {detail}."
        )
    if accounting_error:
        attrs["egress_accounting_error"] = accounting_error
        message = (
            f"{message.removesuffix('.')}; per-step figures are unavailable because the "
            f"sandbox daemon rejected this step's accounting mirror ({accounting_error})."
        )
    return message, attrs


async def _retire_policy_firewall_state(
    docker_bin: str, env: dict[str, str], network_name: str, settings
) -> None:
    """Delete a removed policy's DOCKER-USER jumps and its now-unused chains.

    Best-effort and silent on failure: the network is already gone, and a
    stale rule set is a correctness risk to warn about, not a reason to fail
    worker startup.

    Re-checks that the network is still absent immediately before touching
    the tables. Between the janitor's zero-containers check and this retire,
    a sibling replica can re-create the same policy network (same policy ⇒
    same digest ⇒ same name) and program fresh rules — retiring then would
    strip a just-enforced policy and the step would run wide open. The
    re-check shrinks that window from the whole retire to the instant before
    it; the remaining sliver is closed by the next launch of that policy
    re-asserting its rules idempotently.
    """
    still_gone = await _run(
        [docker_bin, "network", "inspect", network_name, "--format", "{{ .Id }}"], env=env
    )
    if still_gone.returncode == 0:
        logger.warning(
            "Skipping firewall retirement for %s: the network was re-created "
            "(concurrent launch on another replica)",
            network_name,
        )
        return
    quoted = shlex.quote(network_name)
    parts = []
    for ipt in _IPTABLES_BIN.values():
        # Both hooks: the policy owns jumps in DOCKER-USER (forwarded traffic)
        # and in INPUT (traffic addressed to the daemon host itself).
        parts.append(
            f"{{ {ipt} -S DOCKER-USER 2>/dev/null; {ipt} -S INPUT 2>/dev/null; }} | "
            f"grep -F -- {quoted} | {_UNQUOTE} | "
            f'while read -r _append hook rest; do {ipt} -D "$hook" $rest || true; done'
        )
        # Then reap any policy chain nothing jumps to any more: this policy's,
        # any left by an earlier sweep that could not complete, and the scratch
        # chains (see :func:`staging_chain_name`) of helpers killed mid-build —
        # hence the prefix match rather than the content-chain shape.
        #
        # This is the one blanket sweep left, and it is the janitor's rather
        # than every step launch's on purpose: it can delete a chain a
        # concurrent launch has published but not yet jumped to, which fails
        # that step closed. At worker startup, against an idle sandbox daemon,
        # that is a far smaller exposure than running the same sweep on every
        # container step — and the alternative, leaking chains until restart,
        # lets a recycled subnet inherit a dead policy's rules.
        parts.append(
            f"for c in $({ipt} -S 2>/dev/null | "
            "sed -n 's/^-N \\(HEG[A-Za-z0-9-]*\\)$/\\1/p'); do "
            f'if {ipt} -S 2>/dev/null | grep -q -- "-j $c"; then continue; fi; '
            f'{ipt} -F "$c" 2>/dev/null || true; {ipt} -X "$c" 2>/dev/null || true; done'
        )
    script = "; ".join(f"{{ {part} ; }} 2>/dev/null || true" for part in parts)
    result = await _run(
        [
            docker_bin,
            "run",
            "--rm",
            "--network",
            "host",
            "--cap-add",
            "NET_ADMIN",
            "--entrypoint",
            "sh",
            settings.container_egress_helper_image,
            "-c",
            script,
        ],
        env=env,
        timeout=60,
    )
    if result.returncode != 0:
        logger.warning(
            "Could not retire firewall state for removed policy network %s: %s",
            network_name,
            result.stderr.strip()[:200],
        )


async def cleanup_orphaned_egress_networks() -> None:
    """Startup janitor: remove policy networks with no attached containers.

    Only digest-labeled networks are candidates, and only on the sandbox
    daemon (a no-op without a configured one, which worker startup refuses).
    The label is matched by presence, not value, so a policy network named
    under another key or an earlier naming scheme is swept the same way.
    The worker calls this only once that daemon has passed the sandbox marker
    check, and before it enables container steps on it (see
    ``_sweep_sandbox_daemon`` in ``apps/worker/run.py``).
    A network in use by any container is left alone; it will be swept on a
    later startup once its containers are gone. Best-effort by design.

    Removing a network also retires the firewall state it owns: its
    ``DOCKER-USER`` jumps and, once nothing references them, its policy
    chains. Leaving those behind is not merely untidy — Docker recycles
    subnets, so a later network can land on the freed range and inherit a
    dead policy's rules, silently enforcing the wrong policy (an ``open``
    policy blackholed by an ``allow-listed`` predecessor's default drop).
    """
    settings = get_settings()
    docker_host = (settings.container_docker_host or "").strip()
    if not docker_host:
        return
    docker_bin = settings.docker_bin
    env = {**os.environ, "DOCKER_HOST": docker_host}  # noqa: TID251 - passes the env on to docker, reads no setting

    try:
        listing = await _run(
            [
                docker_bin,
                "network",
                "ls",
                "--filter",
                f"label={EGRESS_NETWORK_DIGEST_LABEL}",
                "--format",
                "{{.Name}}",
            ],
            env=env,
        )
        if listing.returncode != 0:
            logger.warning("Egress network sweep failed to list networks: %s", listing.stderr[:200])
            return
        removed = 0
        for name in listing.stdout.split():
            in_use = await _run(
                [docker_bin, "network", "inspect", name, "--format", "{{ len .Containers }}"],
                env=env,
            )
            if in_use.returncode != 0 or in_use.stdout.strip() != "0":
                continue
            rm = await _run([docker_bin, "network", "rm", name], env=env)
            if rm.returncode == 0:
                removed += 1
                await _retire_policy_firewall_state(docker_bin, env, name, settings)
        if removed:
            logger.info(
                "Removed orphaned egress policy networks",
                extra={"action": "egress_network_cleanup", "removed": removed},
            )
    except EgressEnforcementError as exc:
        # _run wraps a missing/unrunnable CLI, so match on the cause to keep
        # "docker isn't installed" quiet the way a bare FileNotFoundError was;
        # anything else is a real sweep failure worth surfacing.
        if isinstance(exc.__cause__, FileNotFoundError):
            logger.debug("Docker binary not found at '%s', skipping egress sweep", docker_bin)
        else:
            logger.warning("Egress network sweep failed: %s", exc)
    except FileNotFoundError:
        logger.debug("Docker binary not found at '%s', skipping egress sweep", docker_bin)
    except Exception as exc:
        logger.warning("Egress network sweep failed: %s", exc)
