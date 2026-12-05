# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress-policy vocabulary shared by the API admission gate and the worker.

The rule grammar mirrors ``hegemony_steps_container.run.egress_rule_error``
(the step wheel validates its own config independently); this module is the
platform's authority for parsing, validating, and comparing rules so the
flow-level ``network_policy`` admission checks and the worker's enforcement
(docs/architecture/container-sandbox.md#egress-policies) agree on one semantics without importing a
plugin wheel into core code.

Rule forms:

- IPv4 ``CIDR[:port[-port]][/tcp|udp]`` — e.g. ``172.20.30.0/24``,
  ``0.0.0.0/0:443/tcp``, ``10.0.0.0/8:1000-2000/udp``. A bare address is a
  /32. No port means every port; no protocol means both.
- IPv6 ``[CIDR][:port[-port]][/tcp|udp]`` — the address is bracketed so the
  port colon is unambiguous, e.g. ``[2001:db8::/64]``, ``[::/0]:443/tcp``,
  ``[fd00::/8]:53/udp``. A bare ``[address]`` is a /128.
- ``service:port`` — a compose-service shorthand (e.g. ``dind:3000``)
  resolved against the stack's DNS at enforcement time, to both families.

IPv6 rules are enforced with ``ip6tables`` alongside the IPv4 ``iptables``
rules; a rule only ever governs its own address family.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
from dataclasses import dataclass

EGRESS_MODES = ("open", "allow-listed", "deny-all")

# Ordered from most to least restrictive; a step whose mode ranks higher
# than the flow's is a widening attempt.
EGRESS_MODE_RANK = {"deny-all": 0, "allow-listed": 1, "open": 2}

# Cap on one allow/deny list, applied identically at flow level
# (``FlowEgressPolicy``, a validated model) and step level (raw params in the
# definition JSON, checked by the flow admission gate). Every rule becomes one
# or two iptables specs in the sandbox chain, so an uncapped step list would
# let a saved flow grow that chain without bound. The two levels share this
# constant so they cannot drift apart.
MAX_EGRESS_RULES = 128

# One canonical policy-network name shared by provisioning, attachment,
# cleanup, and tests (container-sandbox.md#enforcement). The 16-hex prefix is
# only a name; the full digest lives in the network's labels and is what
# reuse verification compares.
EGRESS_NETWORK_PREFIX = "hegemony-egress-"
EGRESS_NETWORK_DIGEST_LABEL = "hegemony.egress.digest"
EGRESS_NETWORK_POLICY_LABEL = "hegemony.egress.policy"
# Sandbox attestation: dind-init stamps this volume on the sandbox daemon
# with a deployment-scoped token label. A daemon whose marker is absent or
# carries a different token is not the sandbox: the worker refuses to start
# on it and to program egress rules on it, and the API's image-pruning job
# refuses to prune it. One definition, so the three checks cannot drift:
# the names below, and the comparison in sandbox_token_matches().
SANDBOX_MARKER_VOLUME = "hegemony-sandbox-marker"
SANDBOX_TOKEN_LABEL = "hegemony.sandbox.token"


def sandbox_token_matches(label: str | None, token: str) -> bool:
    """Whether a sandbox marker's token label carries this deployment's token.

    ``label`` is the marker volume's :data:`SANDBOX_TOKEN_LABEL` value (None
    when the label is absent). Both sides are stripped: dind-init stamps the
    env value verbatim, so a quoted ``HEGEMONY_SANDBOX_TOKEN="abc "`` lands
    in the label with its space while the settings side is read stripped,
    and the worker and the pruning job must agree on whether that daemon is
    the sandbox. An empty token matches nothing, not an unlabelled marker.
    """
    expected = token.strip()
    # In constant time, so how long a wrong label takes to refuse says nothing
    # about the token.
    return bool(expected) and hmac.compare_digest((label or "").strip().encode(), expected.encode())


_SERVICE_RULE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9._-]{0,253}:\d{1,5}$")
_CIDR_RULE_RE = re.compile(
    r"^(?P<addr>\d{1,3}(?:\.\d{1,3}){3})(?:/(?P<prefix>\d{1,2}))?"
    r"(?::(?P<port>\d{1,5})(?:-(?P<port_end>\d{1,5}))?)?"
    r"(?:/(?P<proto>tcp|udp))?$"
)
# IPv6 rules bracket the address so the port colon is unambiguous. The address
# body is matched loosely; ipaddress does the real validation. Dots are allowed
# because an IPv4-mapped address ends in dotted IPv4 (``::ffff:192.0.2.1``),
# which is also how ipaddress writes one back.
_CIDR6_RULE_RE = re.compile(
    r"^\[(?P<addr6>[0-9A-Fa-f:.]+)(?:/(?P<prefix6>\d{1,3}))?\]"
    r"(?::(?P<port>\d{1,5})(?:-(?P<port_end>\d{1,5}))?)?"
    r"(?:/(?P<proto>tcp|udp))?$"
)


@dataclass(frozen=True, slots=True)
class EgressRule:
    """One parsed egress rule.

    ``network`` is None for service-shorthand rules; ``service`` is None for
    CIDR rules and may be an IPv4 or IPv6 network. ``ports`` is an inclusive
    (start, end) range, or None for every port. ``proto`` is ``tcp``/``udp``,
    or None for both.
    """

    network: ipaddress.IPv4Network | ipaddress.IPv6Network | None
    service: str | None
    ports: tuple[int, int] | None
    proto: str | None


def _parse_ports(rule: str, match: re.Match[str]) -> tuple[int, int] | None:
    """Parse the shared ``port``/``port_end`` groups (v4 and v6 use both)."""
    port = match.group("port")
    if port is None:
        return None
    start = int(port)
    end = int(match.group("port_end") or start)
    if not (1 <= start <= 65535 and 1 <= end <= 65535):
        raise ValueError(f"egress rule {rule!r} port out of range (1-65535)")
    if end < start:
        raise ValueError(f"egress rule {rule!r} has an inverted port range")
    return (start, end)


def parse_egress_rule(rule: str) -> EgressRule:
    """Parse one rule string; raises ``ValueError`` with a user-facing message."""
    if not isinstance(rule, str) or not rule.strip():
        raise ValueError("egress rule must be a non-empty string")
    rule = rule.strip()
    match = _CIDR_RULE_RE.match(rule)
    if match:
        prefix = match.group("prefix")
        try:
            network: ipaddress.IPv4Network | ipaddress.IPv6Network = ipaddress.IPv4Network(
                f"{match.group('addr')}/{prefix if prefix is not None else 32}", strict=False
            )
        except ValueError as exc:
            raise ValueError(f"invalid CIDR in egress rule {rule!r}: {exc}") from exc
        return EgressRule(
            network=network,
            service=None,
            ports=_parse_ports(rule, match),
            proto=match.group("proto"),
        )
    match6 = _CIDR6_RULE_RE.match(rule)
    if match6:
        prefix6 = match6.group("prefix6")
        try:
            network = ipaddress.IPv6Network(
                f"{match6.group('addr6')}/{prefix6 if prefix6 is not None else 128}", strict=False
            )
        except ValueError as exc:
            raise ValueError(f"invalid IPv6 CIDR in egress rule {rule!r}: {exc}") from exc
        return EgressRule(
            network=network,
            service=None,
            ports=_parse_ports(rule, match6),
            proto=match6.group("proto"),
        )
    if _SERVICE_RULE_RE.match(rule):
        service, _, port_text = rule.rpartition(":")
        port_number = int(port_text)
        if not 1 <= port_number <= 65535:
            raise ValueError(f"egress rule {rule!r} port out of range (1-65535)")
        return EgressRule(
            network=None, service=service, ports=(port_number, port_number), proto=None
        )
    raise ValueError(
        f"invalid egress rule {rule!r} (expected 'CIDR[:port[-port]][/tcp|udp]', "
        "'[IPv6CIDR][:port[-port]][/tcp|udp]', or 'service:port')"
    )


def format_egress_rule(rule: EgressRule) -> str:
    """Render a parsed rule back into the grammar, in one canonical spelling.

    The inverse of :func:`parse_egress_rule` for everything the parser keeps.
    It is deliberately *not* a round trip of the input text: several spellings
    parse to one rule (``10.0.0.1/24`` and ``10.0.0.0/24`` — the parser masks
    host bits — or ``:80`` and ``:80-80``, or a mixed-case IPv6 literal), and
    this function collapses them onto the one spelling
    :func:`canonical_egress_rule` needs.
    """
    if rule.service is not None:
        port = rule.ports[0] if rule.ports else 0
        return f"{rule.service}:{port}"
    assert rule.network is not None  # a rule is either a service or a network
    network = rule.network
    # A single address keeps its bare form — the grammar's documented spelling
    # for a host — rather than gaining a /32 or /128 nobody wrote.
    address = (
        str(network.network_address) if network.prefixlen == network.max_prefixlen else str(network)
    )
    text = f"[{address}]" if network.version == 6 else address
    if rule.ports is not None:
        start, end = rule.ports
        text += f":{start}" if start == end else f":{start}-{end}"
    if rule.proto is not None:
        text += f"/{rule.proto}"
    return text


def canonical_egress_rule(rule: str) -> str:
    """One spelling per rule *meaning*, or the input verbatim if unparsable.

    The policy digest is a hash of the rule strings, and the digest names the
    enforcement network and chains — so two policies that mean the same thing
    but spell a rule differently used to provision two Docker networks with
    byte-identical iptables rules, burning two of the daemon's ~30 address-pool
    slots and reporting each step's drops against a different chain.

    Unparsable text is returned unchanged rather than raised on: callers here
    are normalising unvalidated stored JSON, and the rule still has to reach
    the enforcement path so it fails there — loudly, and with the operator's
    own spelling in the message.
    """
    try:
        return format_egress_rule(parse_egress_rule(rule))
    except ValueError:
        return rule.strip()


def egress_rule_error(rule: str) -> str | None:
    """Validate one rule string; return an error message or None."""
    try:
        parse_egress_rule(rule)
    except ValueError as exc:
        return str(exc)
    return None


def rule_matches_address(
    rule_text: str,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    port: int | None = None,
    proto: str | None = None,
) -> bool:
    """Whether a CIDR rule covers a single dial ``(address, port, proto)``.

    Mirrors the iptables specs the sandbox enforcement emits, so the
    worker-side gate and the kernel agree on one semantics:

    - a port-less rule matches any port and any protocol (the kernel spec is
      a bare ``-j ACTION``, which its proto suffix cannot narrow);
    - a ported rule matches only a dial that carries a port in range and a
      ``tcp``/``udp`` protocol (``--dport`` specs never match e.g. ICMP);
      with no rule proto it matches both, with one it matches only that one.

    Service-shorthand rules never match here — callers resolve them to
    address rules first (they need a resolver; this stays pure).
    """
    rule = parse_egress_rule(rule_text)
    if rule.network is None:
        return False
    if address.version != rule.network.version or address not in rule.network:
        return False
    if rule.ports is None:
        return True
    if port is None or not (rule.ports[0] <= port <= rule.ports[1]):
        return False
    if rule.proto is not None:
        return proto == rule.proto
    return proto in ("tcp", "udp")


def egress_address_denial(
    policy: EffectiveEgressPolicy,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    port: int | None = None,
    proto: str | None = None,
) -> str | None:
    """Why ``policy`` refuses a dial to ``(address, port, proto)``, or None.

    Deny wins over allow; ``open`` mode permits everything not denied;
    ``allow-listed`` additionally requires a covering allow rule. The policy
    must not contain unresolved service-shorthand rules (resolve them first
    — a service rule that silently never matched would widen an allow-listed
    policy's *denials* and never its allowance, but the asymmetry is a trap).
    """
    for rule in (*policy.allow, *policy.deny):
        if parse_egress_rule(rule).service is not None:
            raise ValueError(f"unresolved service rule {rule!r}; resolve before evaluating")
    if policy.mode == "deny-all":
        return "the policy is deny-all"
    for rule in policy.deny:
        if rule_matches_address(rule, address, port, proto):
            return f"denied by rule {rule!r}"
    if policy.mode == "open":
        return None
    for rule in policy.allow:
        if rule_matches_address(rule, address, port, proto):
            return None
    return "no allow rule covers it (allow-listed mode)"


@dataclass(frozen=True, slots=True)
class EffectiveEgressPolicy:
    """The flow ∩ step egress policy a single container.run step runs under.

    ``mode`` is the more restrictive of the two declarations; ``allow`` only
    matters for ``allow-listed``; ``deny`` is the union of both deny lists.
    """

    mode: str = "open"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    @property
    def is_open(self) -> bool:
        """True when nothing needs enforcing (open mode, no deny rules)."""
        return self.mode == "open" and not self.deny


def _normalized_rules(rules: object) -> tuple[str, ...]:
    """Deduplicated, sorted, canonically-spelled rules from raw stored JSON.

    Sorting and canonical spelling (:func:`canonical_egress_rule`) are what
    make the policy digest stable, so two policies that differ only in rule
    order — or in how a rule was written — resolve to one enforcement chain
    rather than two. Non-list input yields no rules rather than raising: the
    caller is reading unvalidated JSON and a malformed block must not widen
    anything.
    """
    if not isinstance(rules, (list, tuple)):
        return ()
    cleaned = {
        canonical_egress_rule(rule) for rule in rules if isinstance(rule, str) and rule.strip()
    }
    return tuple(sorted(cleaned))


def _validated_mode(mode: object, where: str) -> str:
    """One egress mode, or a hard failure — never a silently permissive one.

    ``FlowEgressPolicy`` rejects a bad mode on the normal API write path, but
    this function consumes *raw stored JSON* and raw step params, which reach
    it from paths that model never saw (a hand-edited definition, an older
    row, a plugin-supplied param). An unrecognised mode used to flow straight
    through: with no step mode it became the effective mode verbatim, and
    since it then matched neither ``"allow-listed"`` nor ``"deny-all"`` in
    :func:`_family_specs`, the chain got no default drop and unmatched egress
    stayed *allowed*. A typo in a stored policy silently disabled it.

    Fail closed by refusing to resolve at all: the caller turns this into a
    failed step, which is loud, rather than a policy that quietly permits.
    """
    if mode == "" or mode in EGRESS_MODES:
        return str(mode)
    raise ValueError(
        f"{where} has an unknown mode {mode!r}; expected one of {', '.join(EGRESS_MODES)}"
    )


def resolve_effective_egress(
    flow_policy: dict | None,
    step_params: dict,
) -> EffectiveEgressPolicy:
    """Intersect the flow-level ``network_policy`` with a step's egress params.

    Both inputs are raw JSON shapes (the stored ``definition_json`` block and
    the step's resolved params); admission has already validated grammar and
    narrowing, so this only combines them. An unset step mode inherits the
    flow policy unchanged; otherwise the lower mode rank wins, allow lists
    come from whichever side is ``allow-listed`` (the step's, when both are —
    admission guaranteed it is covered), and deny lists are unioned.
    """
    flow_egress = (flow_policy or {}).get("egress") if isinstance(flow_policy, dict) else None
    if not isinstance(flow_egress, dict):
        flow_egress = {}
    flow_mode = _validated_mode(flow_egress.get("mode") or "open", "flow network_policy.egress")
    flow_allow = _normalized_rules(flow_egress.get("allow"))
    flow_deny = _normalized_rules(flow_egress.get("deny"))

    step_mode = _validated_mode(step_params.get("egress_mode") or "", "step egress_mode")
    step_allow = _normalized_rules(step_params.get("egress_allow"))
    step_deny = _normalized_rules(step_params.get("egress_deny"))

    if not step_mode:
        return EffectiveEgressPolicy(mode=flow_mode, allow=flow_allow, deny=flow_deny)

    mode = step_mode if EGRESS_MODE_RANK[step_mode] <= EGRESS_MODE_RANK[flow_mode] else flow_mode
    if mode == "deny-all":
        return EffectiveEgressPolicy(mode="deny-all")
    deny = tuple(sorted(set(flow_deny) | set(step_deny)))
    if mode == "open":
        return EffectiveEgressPolicy(mode="open", deny=deny)
    allow = step_allow if step_mode == "allow-listed" else flow_allow
    return EffectiveEgressPolicy(mode="allow-listed", allow=allow, deny=deny)


def platform_endpoint_rule(host: str, port: int) -> str:
    """The allow rule for one platform endpoint: ``ip:port/tcp`` or ``service:port``."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        rule = f"{host}:{port}"
        if not _SERVICE_RULE_RE.match(rule):
            raise ValueError(f"{host!r} is not a host name an egress rule can name") from None
        return rule
    return f"[{address}]:{port}/tcp" if address.version == 6 else f"{address}:{port}/tcp"


def with_platform_endpoint(policy: EffectiveEgressPolicy, rule: str) -> EffectiveEgressPolicy:
    """Let a step's container reach one platform endpoint under any mode.

    For steps whose container calls the platform API itself (managed
    Terraform state), with a token limited to that step. ``open`` is left as
    it is; ``allow-listed`` gains the rule; ``deny-all`` becomes
    ``allow-listed`` with only that rule. Deny rules still win, so a flow that
    explicitly denies the platform's address keeps it denied.
    """
    if policy.mode == "open":
        return policy
    allow = policy.allow if policy.mode == "allow-listed" else ()
    return EffectiveEgressPolicy(
        mode="allow-listed", allow=tuple(sorted(set(allow) | {rule})), deny=policy.deny
    )


def canonical_egress_policy(policy: EffectiveEgressPolicy) -> str:
    """Deterministic JSON identity for a policy (sorted keys and rules)."""
    return json.dumps(
        {"mode": policy.mode, "allow": sorted(policy.allow), "deny": sorted(policy.deny)},
        sort_keys=True,
        separators=(",", ":"),
    )


# Prefixed to the message so a digest under this key can never coincide with
# one some other use of the same key computes.
_EGRESS_DIGEST_CONTEXT = "hegemony-egress-network\n"


def egress_policy_digest(policy: EffectiveEgressPolicy, key: str) -> str:
    """Full HMAC-SHA256 hex digest of the canonical policy under ``key``.

    The policy network's name, labels and IPv6 subnet all derive from this.
    The name is shown in step reports, run events, errors and logs, so the
    digest is keyed and carries nothing about the rules without the key. The
    worker keys it with the sandbox token, which every replica that programs
    the sandbox daemon has to share to attest it, so equal policies still map
    to one network across replicas and restarts. An empty key is refused.
    """
    if not key:
        raise ValueError("an egress policy digest needs a non-empty key")
    message = _EGRESS_DIGEST_CONTEXT + canonical_egress_policy(policy)
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def egress_network_name(digest: str) -> str:
    """Policy-network name from a full digest — the single naming helper."""
    return f"{EGRESS_NETWORK_PREFIX}{digest[:16]}"


def _ports_covered(inner: tuple[int, int] | None, outer: tuple[int, int] | None) -> bool:
    """Whether ``outer``'s port range fully contains ``inner``'s.

    None means "every port" on both sides, which is why an unbounded inner
    against a bounded outer is *not* covered — that is the widening case.
    """
    if outer is None:
        return True
    if inner is None:
        return False  # "every port" is wider than any bounded range
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _proto_covered(inner: str | None, outer: str | None) -> bool:
    """Whether ``outer``'s protocol scope fully contains ``inner``'s.

    None means "both protocols"; an unspecified inner under a specific outer
    is therefore wider, not narrower.
    """
    if outer is None:
        return True
    return inner == outer  # inner None means both protocols, wider than one


def rule_covered_by(rule: str, superset_rules: list[str]) -> bool:
    """Whether ``rule`` grants nothing beyond what ``superset_rules`` grant.

    Used by the admission gate's narrowing check: a step's allow rule is
    acceptable without the admin role only when some flow-level rule covers
    it. Service shorthands are only comparable to service shorthands (their
    addresses are unknown until enforcement); CIDRs cover sub-CIDRs with
    contained port ranges and protocols.
    """
    inner = parse_egress_rule(rule)
    for candidate in superset_rules:
        outer = parse_egress_rule(candidate)
        if inner.service is not None:
            if (
                outer.service == inner.service
                and _ports_covered(inner.ports, outer.ports)
                and _proto_covered(inner.proto, outer.proto)
            ):
                return True
            continue
        if outer.network is None or inner.network is None:
            continue
        # subnet_of() raises across families; a v4 rule never covers a v6 one.
        if inner.network.version != outer.network.version:
            continue
        if (
            inner.network.subnet_of(outer.network)
            and _ports_covered(inner.ports, outer.ports)
            and _proto_covered(inner.proto, outer.proto)
        ):
            return True
    return False
