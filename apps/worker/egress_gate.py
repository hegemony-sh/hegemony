# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow egress policy applied to worker-side step connections.

Container steps get kernel enforcement on the sandbox daemon
(:mod:`apps.worker.egress_enforcement`); worker-side handlers (netcli,
probes, monitors, shell) run *trusted platform code* inside the worker
process, where kernel-level rules are impossible — one netns shared by
concurrent flows with different policies, plus the worker's own
infrastructure traffic (Temporal, API, the secret store) that no flow policy may
constrain. What the worker can honestly provide for its own dials is
*policy-checked connections*: every device, probe, and monitor target a
step aims at is evaluated against the step's flow-level egress policy
before anything is dialed, and refused with a clear error when the policy
denies it. That is enforcement against configuration (where the step is
pointed), not against malicious code — the right bar for handlers that are
part of the platform, and the same rule grammar and semantics as the
container-side kernel rules (:func:`packages.core.egress.rule_matches_address`
mirrors the emitted iptables specs).

The step dispatch binds the flow's policy for the executing step via a
contextvar (like the container path's docker-network channel); the
``WorkerHandlerServices`` connection brokers call :func:`enforce_worker_dial`
with each destination. Hostnames are resolved here, and every resolved
address must pass — the dialer may pick any of them. Fails closed: an
unresolvable host under a restrictive policy is refused, not waved through.

One-shot dials (device connections, probes) raise and fail the step —
kernel parity with a container whose only connection is dropped. A
*monitor* with several targets matches the kernel the other way around: a
container pinging an allowed and a denied address keeps running while only
the denied pings fail, so a denied monitor target is carried as blocked
(:func:`probe_target_denial`, evaluated once at start) and reports a failed
sample every tick instead of refusing the whole monitor.

Why the monitor is evaluated at start rather than per tick: its loop is an
``asyncio`` task created inside the step, so it carries a *copy* of the
step's context — the binding is frozen at task creation and outlives the
step that set it. Re-checking each tick against that snapshot would look
live while being incapable of observing any change, which is worse than an
explicit start-time verdict. Monitor targets are fixed for the monitor's
lifetime anyway, so the start-time verdict is the whole truth for every
later tick (a DNS name that moves mid-monitor keeps its start-time verdict
— docs/architecture/container-sandbox.md#worker-step-policy-gate).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from contextvars import ContextVar
from typing import Any

from packages.core.egress import (
    EffectiveEgressPolicy,
    egress_address_denial,
    parse_egress_rule,
)

# Bound by the step dispatch for worker-side steps; None = no policy (open).
_step_egress_policy: ContextVar[EffectiveEgressPolicy | None] = ContextVar(
    "hegemony_step_egress_policy", default=None
)

# Denials the gate issued while the current step executed, for the post-step
# egress report (the worker-side analog of the sandbox's packet counters).
# None = no recorder bound; the shared list is appended to from to_thread
# workers too (asyncio.to_thread copies the context, the list object is one).
_step_egress_denials: ContextVar[list[str] | None] = ContextVar(
    "hegemony_step_egress_denials", default=None
)

# Connections the gate vetted and passed — the "accepted" half of the report.
# Without it a fully-allowed worker step reads as if the policy saw nothing,
# while a container step under the same flow itemizes everything it sent.
# Same sharing rules as the denial recorder above.
_step_egress_allowed: ContextVar[list[str] | None] = ContextVar(
    "hegemony_step_egress_allowed", default=None
)


def current_step_egress_policy() -> EffectiveEgressPolicy | None:
    """The flow egress policy bound for the step currently executing, if any."""
    return _step_egress_policy.get()


def set_step_egress_policy(policy: EffectiveEgressPolicy | None):
    """Bind the policy for the current step; returns the reset token."""
    return _step_egress_policy.set(policy)


def reset_step_egress_policy(token) -> None:
    """Clear the binding set by :func:`set_step_egress_policy`."""
    _step_egress_policy.reset(token)


def begin_step_denial_recording():
    """Bind a fresh denial recorder for the current step; returns the token."""
    return _step_egress_denials.set([])


def current_step_egress_denials() -> list[str]:
    """Denials the gate issued for the current step (empty without a recorder)."""
    return list(_step_egress_denials.get() or ())


def reset_step_denial_recording(token) -> None:
    """Clear the binding set by :func:`begin_step_denial_recording`."""
    _step_egress_denials.reset(token)


def begin_step_allowed_recording():
    """Bind a fresh allowed-connection recorder for the step; returns the token."""
    return _step_egress_allowed.set([])


def current_step_egress_allowed() -> list[str]:
    """Connections the gate passed for the current step (empty without a recorder)."""
    return list(_step_egress_allowed.get() or ())


def reset_step_allowed_recording(token) -> None:
    """Clear the binding set by :func:`begin_step_allowed_recording`."""
    _step_egress_allowed.reset(token)


# Recording cap. A monitor with a denied target records one denial per tick
# for the step's whole lifetime; unbounded, that list rides into the run-event
# attrs, StepOutput's path and the egress artifact. Past the cap the count is
# still communicated as "at least" — the messages beyond it add nothing a
# reader can use.
_MAX_RECORDED_DENIALS = 1000


def _record_denial(message: str) -> None:
    sink = _step_egress_denials.get()
    if sink is not None and len(sink) < _MAX_RECORDED_DENIALS:
        sink.append(message)


def _record_allowed(kind: str, where: str) -> None:
    sink = _step_egress_allowed.get()
    if sink is not None and len(sink) < _MAX_RECORDED_DENIALS:
        sink.append(f"{kind} to {where}")


class EgressDeniedError(Exception):
    """A worker-side connection was refused by the flow egress policy."""


def _resolve_policy_services(policy: EffectiveEgressPolicy) -> EffectiveEgressPolicy:
    """Resolve ``service:port`` shorthands to address rules (both families).

    Same resolver semantics as the sandbox enforcement's service resolution:
    the worker's own resolver (the compose stack's DNS), at evaluation time.
    An unresolvable service fails closed for the same reason there — a
    silently dropped rule would either widen (deny) or break (allow) the
    policy.
    """

    def resolve(rules: tuple[str, ...], kind: str) -> tuple[str, ...]:
        resolved: list[str] = []
        for rule in rules:
            parsed = parse_egress_rule(rule)
            if parsed.service is None:
                resolved.append(rule)
                continue
            port = parsed.ports[0] if parsed.ports else None
            for address in _resolve_host(parsed.service, f"{kind} rule {rule!r}"):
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


def _resolve_host(host: str, what: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """All addresses ``host`` resolves to (an IP literal resolves to itself)."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise EgressDeniedError(
            f"cannot resolve {what} under the flow egress policy: {exc}"
        ) from exc
    addresses = sorted(
        {ipaddress.ip_address(info[4][0]) for info in infos}, key=lambda a: (a.version, a.packed)
    )
    if not addresses:
        raise EgressDeniedError(f"{what} resolved to no addresses under the flow egress policy")
    return addresses


def worker_dial_denial(
    host: str,
    port: int | None = None,
    proto: str | None = None,
    *,
    kind: str = "connection",
) -> str | None:
    """The policy's reason to refuse ``kind`` to ``host``/``port``, or None.

    None without a bound policy or under a fully open one. Every address a
    hostname resolves to must pass — the transport may dial any of them — and
    a host that cannot be resolved under a restrictive policy is a denial,
    not a pass (fail closed). The message names the destination and the
    matching rule.
    """
    policy = current_step_egress_policy()
    if policy is None:
        return None
    where = f"{host}:{port}" if port is not None else host
    if policy.is_open:
        # Trivially vetted, still the step's egress activity: the container
        # report's open-mode catch-all counts the same traffic, and the
        # worker report must not read "the policy saw nothing" under one
        # mode while itemizing everything under the other.
        _record_allowed(kind, where)
        return None
    try:
        resolved = _resolve_policy_services(policy)
        addresses = _resolve_host(host, f"{kind} target {host!r}")
    except EgressDeniedError as exc:
        _record_denial(str(exc))
        return str(exc)
    for address in addresses:
        denial = egress_address_denial(resolved, address, port, proto)
        if denial:
            detail = f" ({address})" if str(address) != host else ""
            message = f"{kind} to {where}{detail} refused by the flow egress policy: {denial}"
            _record_denial(message)
            return message
    _record_allowed(kind, where)
    return None


def enforce_worker_dial(
    host: str,
    port: int | None = None,
    proto: str | None = None,
    *,
    kind: str = "connection",
) -> None:
    """Refuse ``kind`` to ``host``/``port`` when the bound flow policy denies it.

    Raises :class:`EgressDeniedError` with the :func:`worker_dial_denial`
    message; no-op when that returns None.
    """
    denial = worker_dial_denial(host, port, proto, kind=kind)
    if denial:
        raise EgressDeniedError(denial)


async def enforce_worker_dial_async(
    host: str,
    port: int | None = None,
    proto: str | None = None,
    *,
    kind: str = "connection",
) -> None:
    """Async wrapper for :func:`enforce_worker_dial` (resolution can block)."""
    policy = current_step_egress_policy()
    if policy is None:
        return
    # is_open passes through too: worker_dial_denial returns before any
    # resolution for it, and records the pass on the way out.
    await asyncio.to_thread(enforce_worker_dial, host, port, proto, kind=kind)


# What a check type dials at its target: ICMP has no port; everything else in
# the built-in vocabulary is a TCP connection to the optioned port.
# ``dns_resolve`` never dials the target at all (it asks the system resolver
# about a name), so it is exempt. Unknown/future check types are evaluated
# port-less — only a port-less rule can allow them, bare denies still match.
_PORTLESS_CHECKS = {"icmp_ping": "icmp"}
_UNGATED_CHECKS = frozenset({"dns_resolve"})


def _socks_proxy_endpoint(options: dict) -> tuple[str, int] | None:
    """``(host, port)`` of a probe's SOCKS proxy option, if it declares one.

    Accepts the documented ``socks5[h]://[user:pass@]host:port`` form. The
    userinfo is split off at the *last* ``@`` so a password containing ``@``
    or ``/`` does not shift the host — the same reason the persistence-layer
    redaction parses this way rather than via ``urlsplit``.
    """
    raw = options.get("socks_proxy")
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    _, _, after_scheme = value.partition("://")
    authority = after_scheme or value
    _, _, hostport = authority.rpartition("@")
    host, _, port_text = hostport.rpartition(":")
    # An IPv6 literal is bracketed in a URL authority so its own colons do not
    # read as the port separator. The brackets are URL syntax, not part of the
    # address: leaving them on makes the host neither a parsable literal nor a
    # resolvable name, so a perfectly valid `socks5://[fd00::1]:1080` gets
    # refused with a resolution error instead of being evaluated.
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return None
    try:
        return host, int(port_text)
    except ValueError:
        return None


async def probe_target_denial(
    check_type: str,
    address: str,
    options: dict,
    *,
    kind: str = "probe",
) -> str | None:
    """The policy's reason to refuse a probe/monitor check target, or None.

    Both ends are evaluated. The *target* is governed whichever path carries
    the traffic — a SOCKS-proxied probe still aims at the target, so proxying
    never launders a denied destination. The *proxy* is governed too, because
    it is the connection the worker actually opens (and authenticates to):
    without this, an ``allow-listed`` policy naming only lab addresses would
    still let a step send its bastion credentials to an arbitrary host by
    pointing ``socks_proxy`` at it. Same rule as the SSH bastion hop, which
    ``connect``/``open_shell_transport`` have always evaluated.
    """
    policy = current_step_egress_policy()
    if policy is None:
        return None
    # dns_resolve never dials its target; there is nothing to vet or count.
    if check_type in _UNGATED_CHECKS:
        return None
    if check_type in _PORTLESS_CHECKS:
        port, proto = None, _PORTLESS_CHECKS[check_type]
    else:
        raw_port = options.get("port")
        port = raw_port if isinstance(raw_port, int) else None
        proto = "tcp" if port is not None else None
    denial = await asyncio.to_thread(
        worker_dial_denial, address, port, proto, kind=f"{check_type} {kind}"
    )
    if denial:
        return denial
    proxy = _socks_proxy_endpoint(options)
    if proxy is None:
        return None
    return await asyncio.to_thread(
        worker_dial_denial, proxy[0], proxy[1], "tcp", kind="SOCKS proxy connection"
    )


async def enforce_probe_target(
    check_type: str,
    address: str,
    options: dict,
    *,
    kind: str = "probe",
) -> None:
    """Refuse a probe/monitor check when the flow policy denies its target.

    Raises :class:`EgressDeniedError` with the :func:`probe_target_denial`
    message; no-op when that returns None.
    """
    denial = await probe_target_denial(check_type, address, options, kind=kind)
    if denial:
        raise EgressDeniedError(denial)


def _ranked_unique(messages: list[str]) -> list[tuple[str, int]]:
    """Deduplicate with counts, most frequent first, ties alphabetical."""
    unique: dict[str, int] = {}
    for message in messages:
        unique[message] = unique.get(message, 0) + 1
    return sorted(unique.items(), key=lambda item: (-item[1], item[0]))


def format_worker_egress_report(
    denials: list[str], allowed: list[str] | None = None
) -> tuple[str, dict[str, Any]]:
    """The gate's verdicts for a step, as one line of prose *and* as data.

    The worker-side analog of the sandbox's packet-counter report: instead of
    kernel counters (impossible for in-process dials) it lists the
    connections the flow policy refused *and* the ones it vetted and passed,
    deduplicated with counts. Both halves matter — without the allowed side a
    fully-permitted step reads as if the policy saw nothing, while a
    container step under the same flow itemizes everything it sent.

    The dedup was already being computed and thrown away — the prose keeps
    only its rendering. Returning it means a refused dial can be queried the
    same way a dropped packet can, which matters because these two halves of
    one policy are otherwise reported in incomparable forms.
    """
    allowed = allowed or []
    # Bounded at every surface. The prose names the most frequent few; the
    # attrs carry more but still a cap — the totals stay exact (or "at
    # least", when recording itself hit its cap) so nothing is silently
    # hidden, only elided by name.
    ranked = _ranked_unique(denials)
    ranked_allowed = _ranked_unique(allowed)
    refused_detail = "; ".join(
        f"{count}x {message}" if count > 1 else message for message, count in ranked[:10]
    )
    if len(ranked) > 10:
        refused_detail += f"; +{len(ranked) - 10} more kinds"
    allowed_detail = ", ".join(
        f"{count}x {target}" if count > 1 else target for target, count in ranked_allowed[:5]
    )
    if len(ranked_allowed) > 5:
        allowed_detail += f", +{len(ranked_allowed) - 5} more kinds"
    capped = len(denials) >= _MAX_RECORDED_DENIALS
    allowed_capped = len(allowed) >= _MAX_RECORDED_DENIALS
    refused_total = f"at least {len(denials)}" if capped else str(len(denials))
    allowed_total = f"at least {len(allowed)}" if allowed_capped else str(len(allowed))
    attrs: dict[str, Any] = {
        "milestone": "egress_report",
        "egress_scope": "worker",
        "egress_connections_refused": len(denials),
        "egress_connections_allowed": len(allowed),
        "egress_refusals": [{"count": count, "reason": message} for message, count in ranked[:50]],
        "egress_allowed": [
            {"count": count, "target": target} for target, count in ranked_allowed[:50]
        ],
    }
    if capped:
        attrs["egress_refusals_recording_capped"] = True
    if allowed_capped:
        attrs["egress_allowed_recording_capped"] = True
    if len(ranked) > 50:
        attrs["egress_refusals_elided_kinds"] = len(ranked) - 50
    if len(ranked_allowed) > 50:
        attrs["egress_allowed_elided_kinds"] = len(ranked_allowed) - 50
    if not denials:
        return (
            f"Egress report [flow policy, worker connections]: {allowed_total} allowed, "
            f"none refused — {allowed_detail}.",
            attrs,
        )
    return (
        f"Egress report [flow policy, worker connections]: {refused_total} "
        f"refused, {allowed_total} allowed — {refused_detail}",
        attrs,
    )
