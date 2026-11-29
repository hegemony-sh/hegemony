# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Adapter from the background-monitor subsystem to the probe registry.

``MonitorManager`` runs connectivity checks by :class:`MonitorCheckId`; this
module maps each id to the matching probe in the core ``hegemony.probes``
registry (populated from probe wheels such as ``hegemony-probe-net``) and
adapts the probe result into the :class:`CheckResult` the monitor stores and
samples. The probe implementations themselves live in the wheels and are
shared with the one-shot ``probe.*`` step handlers (via
``HandlerServices.run_probe``) — one implementation per check type, not one
copy here and another in the handler.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from packages.core import probes as probe_registry
from packages.core.enums import MonitorCheckId


@dataclass
class CheckResult:
    """Result of a single check execution against one target."""

    ok: bool
    """Whether the check succeeded."""

    ts: datetime = field(default_factory=lambda: datetime.now(UTC))
    """Timestamp when result was produced."""

    metrics: dict[str, Any] = field(default_factory=dict)
    """Check-specific metrics (e.g., rtt_ms, connect_ms)."""

    error_kind: str | None = None
    """Error category if check failed (e.g., 'timeout', 'connection_refused')."""

    error_detail: str | None = None
    """Detailed error message if check failed."""

    raw_text: str | None = None
    """Optional raw output (e.g., ping output, SSH banner)."""


def check_is_registered(check_id: MonitorCheckId) -> bool:
    """Whether a probe is registered for ``check_id`` in the probe registry."""
    return probe_registry.has_probe(check_id.value)


async def execute_check(
    check_id: MonitorCheckId,
    address: str,
    options: dict[str, Any],
) -> CheckResult:
    """Run the probe for ``check_id`` against ``address`` and adapt its result.

    Raises:
        KeyError: if no probe is registered for ``check_id``.
    """
    result = await probe_registry.run_probe(check_id.value, address, options)
    return CheckResult(
        ok=result.ok,
        metrics=dict(result.metrics),
        error_kind=result.error_kind,
        error_detail=result.error_detail,
        raw_text=result.raw_text,
    )
