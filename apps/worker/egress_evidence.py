# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The egress policy a step ran under, as step evidence.

The egress reports say what a step's policy did: packets dropped and
accepted, connections refused and allowed. This record says which policy it
was and how it was carried out. The step dispatch builds it from the values
it enforces, once enforcement is in place, so it cannot name a policy the
step did not run under:

- a container step: the effective policy handed to the sandbox, and whether
  it became firewall rules on a policy network (with the rules as programmed),
  no network at all, or nothing to enforce;
- an image build: whether its ``RUN`` instructions got a network;
- a worker-side step: the policy bound for the connection gate.

``execute_step`` saves it as the ``egress_report`` artifact ``egress-policy``
for every step whose flow or own settings declare an egress policy. A step
with neither runs open and saves none.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from packages.core.egress import EffectiveEgressPolicy

#: Name of the step artifact the record is saved under.
ARTIFACT_NAME = "egress-policy"

#: How a step's policy was carried out:
#:
#: - ``none``: open with no deny rules, so there was nothing to enforce;
#: - ``sandbox_firewall``: rules on the sandbox daemon for the container's
#:   policy network;
#: - ``no_network``: the container or the image build got no network at all;
#: - ``network_disabled``: the container step disables its own network, which
#:   is narrower than any policy;
#: - ``worker_gate``: every connection the worker opens for the step is
#:   checked against the policy before it is dialed.
EgressEnforcement = Literal[
    "none", "sandbox_firewall", "no_network", "network_disabled", "worker_gate"
]


def declared_by(
    flow_policy: Mapping[str, Any] | None, step_params: Mapping[str, Any]
) -> tuple[str, ...]:
    """Which declarations a step's effective policy comes from: ``flow``, ``step``, both or none.

    Reads what :func:`packages.core.egress.resolve_effective_egress` reads:
    the flow's ``network_policy.egress`` block, and the step's
    ``egress_mode``. A step's allow and deny lists count only with a mode.
    """
    sources: list[str] = []
    if isinstance(flow_policy, dict) and isinstance(flow_policy.get("egress"), dict):
        sources.append("flow")
    if step_params.get("egress_mode"):
        sources.append("step")
    return tuple(sources)


@dataclass(frozen=True)
class EgressPolicyRecord:
    """The effective egress policy one step ran under, and how it was carried out."""

    policy: EffectiveEgressPolicy
    #: The declarations it was resolved from (:func:`declared_by`).
    sources: tuple[str, ...]
    enforcement: EgressEnforcement
    #: The rules programmed on the sandbox, service names resolved to the
    #: addresses they had then (``sandbox_firewall`` only).
    enforced_rules: EffectiveEgressPolicy | None = None
    #: The allow rule added so the step's container reaches the platform API.
    platform_api_rule: str = ""

    def artifact(self) -> dict[str, Any] | None:
        """The ``egress-policy`` artifact content; None when no policy was declared."""
        if not self.sources:
            return None
        content: dict[str, Any] = {
            "mode": self.policy.mode,
            "allow": list(self.policy.allow),
            "deny": list(self.policy.deny),
            "sources": list(self.sources),
            "enforcement": self.enforcement,
        }
        if self.platform_api_rule:
            content["platform_api_rule"] = self.platform_api_rule
        if self.enforced_rules is not None and self.enforcement == "sandbox_firewall":
            content["enforced_allow"] = list(self.enforced_rules.allow)
            content["enforced_deny"] = list(self.enforced_rules.deny)
        return content
