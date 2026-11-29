# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the monitor checks adapter over the probe registry.

The probe implementations live in probe wheels (hegemony-probe-net) and are
loaded through the ``hegemony.probes`` registry; this module's ``execute_check``
maps a MonitorCheckId to a probe and adapts its result into a CheckResult.
"""

from datetime import UTC, datetime
from typing import Any

import pytest

from apps.worker.checks import CheckResult, check_is_registered, execute_check
from packages.core import probes as probe_registry
from packages.core.enums import MonitorCheckId

# ==============================================================================
# CheckResult Tests
# ==============================================================================


class TestCheckResult:
    """Tests for CheckResult dataclass."""

    def test_default_values(self):
        result = CheckResult(ok=True)
        assert result.ok is True
        assert isinstance(result.ts, datetime)
        assert result.ts.tzinfo == UTC
        assert result.metrics == {}
        assert result.error_kind is None
        assert result.error_detail is None
        assert result.raw_text is None

    def test_all_fields(self):
        custom_ts = datetime(2025, 6, 15, 12, 30, 0, tzinfo=UTC)
        result = CheckResult(
            ok=False,
            ts=custom_ts,
            metrics={"connect_ms": 150},
            error_kind="connection_refused",
            error_detail="Port 22 refused connection",
            raw_text="Connection refused",
        )
        assert result.ok is False
        assert result.ts == custom_ts
        assert result.metrics == {"connect_ms": 150}
        assert result.error_kind == "connection_refused"


# ==============================================================================
# Probe-registry adapter tests
# ==============================================================================


class _StubProbeResult:
    """Minimal stand-in for hegemony_step_sdk.ProbeResult."""

    def __init__(self, ok: bool, metrics: dict[str, Any]) -> None:
        self.ok = ok
        self.metrics = metrics
        self.error_kind = None if ok else "boom"
        self.error_detail = None if ok else "it failed"
        self.raw_text = None


class _StubProbe:
    probe_id = MonitorCheckId.ICMP_PING.value

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, address: str, options: dict[str, Any]) -> _StubProbeResult:
        self.calls.append((address, options))
        return _StubProbeResult(ok=True, metrics={"rtt_ms": 10.0})


@pytest.fixture
def reset_probe_registry():
    """Snapshot and restore the global probe registry around a test."""
    import packages.core.probes.registry as reg

    saved_probes = dict(reg._PROBES)
    saved_loaded = reg._loaded
    reg._PROBES.clear()
    reg._loaded = True  # skip entry-point discovery; tests register explicitly
    yield reg
    reg._PROBES.clear()
    reg._PROBES.update(saved_probes)
    reg._loaded = saved_loaded


def test_check_is_registered_reflects_probe_registry(reset_probe_registry):
    assert check_is_registered(MonitorCheckId.ICMP_PING) is False
    probe_registry.register_probe_class(_StubProbe)
    assert check_is_registered(MonitorCheckId.ICMP_PING) is True


async def test_execute_check_runs_probe_and_adapts_result(reset_probe_registry):
    probe_registry.register_probe_class(_StubProbe)

    result = await execute_check(
        check_id=MonitorCheckId.ICMP_PING,
        address="192.168.1.1",
        options={"count": 3},
    )

    assert isinstance(result, CheckResult)
    assert result.ok is True
    assert result.metrics == {"rtt_ms": 10.0}
    probe = reset_probe_registry._PROBES[MonitorCheckId.ICMP_PING.value]
    assert probe.calls == [("192.168.1.1", {"count": 3})]


async def test_execute_check_unregistered_raises(reset_probe_registry):
    with pytest.raises(KeyError, match="Probe not registered"):
        await execute_check(
            check_id=MonitorCheckId.ICMP_PING,
            address="192.168.1.1",
            options={},
        )
