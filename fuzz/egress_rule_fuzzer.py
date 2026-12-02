#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz egress rules: :mod:`packages.core.egress` parsing, coverage and matching.

Input: egress allow rules a flow author writes on a step, checked against the
flow-level rules. The admission gate (``apps/api/services/egress_admission.py``)
lets a non-admin keep a step rule only when :func:`rule_covered_by` says a
flow rule covers it; a wrong "covered" lets a step reach what the flow does
not allow. The input is used twice: as text, one rule per line (the first is
the step's rule, the rest the flow's), and as bytes driving a generator of
well-formed rules, so that nested networks, port ranges and protocols meet
often.

Oracle:

* Parsing raises only ``ValueError``, and a parsed rule's canonical spelling
  parses back to the same rule (the policy digest relies on it).
* Differential: when :func:`rule_covered_by` says the step rule is covered,
  every dial ``(address, port, protocol)`` the step rule matches, sampled at
  the edges of its network and port range, is matched by some flow rule
  under :func:`rule_matches_address`, the same semantics the kernel rules
  enforce. A covered service rule (``name:port``) has a flow rule naming the
  same service over a port range that holds its port.
"""

import ipaddress
import sys
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["packages.core.egress"]):
    from packages.core.egress import (
        EgressRule,
        format_egress_rule,
        parse_egress_rule,
        rule_covered_by,
        rule_matches_address,
    )

PROTOCOLS = (None, "tcp", "udp", "icmp")


def _parse(text: str) -> EgressRule | None:
    try:
        rule = parse_egress_rule(text)
    except ValueError:
        return None
    assert parse_egress_rule(format_egress_rule(rule)) == rule, f"{text!r} does not round-trip"
    return rule


def _generated_rule(fdp: atheris.FuzzedDataProvider, base: EgressRule | None = None) -> str:
    """A well-formed rule; with ``base``, usually one over a supernet of its network."""
    if fdp.ConsumeIntInRange(0, 15) == 0:
        return f"svc-{fdp.ConsumeIntInRange(0, 2)}:{fdp.ConsumeIntInRange(0, 65536)}"
    if base is not None and base.network is not None and fdp.ConsumeBool():
        network = base.network.supernet(new_prefix=fdp.ConsumeIntInRange(0, base.network.prefixlen))
        text = str(network) if network.version == 4 else f"[{network}]"
    elif fdp.ConsumeBool():
        address = str(ipaddress.IPv4Address(fdp.ConsumeIntInRange(0, 2**32 - 1) & 0xFF0000FF))
        text = f"{address}/{fdp.ConsumeIntInRange(0, 32)}"
    else:
        address = str(
            ipaddress.IPv6Address(
                fdp.ConsumeIntInRange(0, 3) << 120 | fdp.ConsumeIntInRange(0, 255)
            )
        )
        text = f"[{address}/{fdp.ConsumeIntInRange(0, 128)}]"
    if fdp.ConsumeBool():
        start = fdp.ConsumeIntInRange(1, 65535)
        end = fdp.ConsumeIntInRange(start, 65535) if fdp.ConsumeBool() else start
        text += f":{start}" if start == end else f":{start}-{end}"
    if fdp.ConsumeBool():
        text += "/" + fdp.PickValueInList(["tcp", "udp"])
    return text


def _dials(
    rule: EgressRule, fdp: atheris.FuzzedDataProvider
) -> list[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int | None, str | None]]:
    """Dials at the edges of ``rule``: first, last and one inner address, each port edge."""
    network = rule.network
    assert network is not None
    offset = fdp.ConsumeIntInRange(0, network.num_addresses - 1)
    addresses = [network.network_address, network.broadcast_address, network[offset]]
    ports: list[int | None] = [None, 1, 65535, fdp.ConsumeIntInRange(1, 65535)]
    if rule.ports is not None:
        start, end = rule.ports
        ports.extend([start, end, max(1, start - 1), min(65535, end + 1)])
    return [(a, p, proto) for a in addresses for p in ports for proto in PROTOCOLS]


def _service_covers(outer: EgressRule, inner: EgressRule) -> bool:
    if outer.service != inner.service:
        return False
    if outer.ports is None:
        return True
    return (
        inner.ports is not None
        and outer.ports[0] <= inner.ports[0] <= inner.ports[1] <= (outer.ports[1])
    )


def _check_coverage(inner: str, outers: list[str], fdp: atheris.FuzzedDataProvider) -> None:
    rule = _parse(inner)
    flow_rules = [text for text in outers if _parse(text) is not None]
    if rule is None or not flow_rules or not rule_covered_by(inner, flow_rules):
        return
    if rule.network is None:
        # A service rule's addresses are unknown until enforcement: only the
        # same service, with every port it names, may cover it.
        assert any(_service_covers(parse_egress_rule(text), rule) for text in flow_rules), (
            f"service rule {inner!r} is covered by {flow_rules!r}, which name no such service"
        )
        return
    for address, port, proto in _dials(rule, fdp):
        if not rule_matches_address(inner, address, port, proto):
            continue
        assert any(rule_matches_address(o, address, port, proto) for o in flow_rules), (
            f"{inner!r} is covered by {flow_rules!r}, yet only it allows "
            f"{address} port {port} {proto}"
        )


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    fdp = atheris.FuzzedDataProvider(data)
    lines = data.decode("utf-8", errors="replace").splitlines()
    if lines:
        _check_coverage(lines[0], lines[1:8], fdp)
    inner = _generated_rule(fdp)
    base = _parse(inner)
    outers = [_generated_rule(fdp, base) for _ in range(fdp.ConsumeIntInRange(1, 4))]
    _check_coverage(inner, outers, fdp)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
