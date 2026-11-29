# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the probe.wait_reachable handler."""

import pytest

from apps.worker.egress_gate import EgressDeniedError
from hegemony_step_sdk import ProbeResult
from hegemony_steps_probe.wait_reachable import WaitReachableHandler
from tests.conftest import make_handler_context
from tests.handler_fakes import FakeHandlerServices


def _probe_services(
    answers=None, denied: set[str] | None = None
) -> tuple[FakeHandlerServices, list[tuple[str, int | None]]]:
    """Shared services fake whose ``run_probe`` answers each poll.

    The handler polls every target through ``services.run_probe``, which is
    where the host applies the flow egress gate; a denied target raises the
    gate's real error type from there. ``answers`` yields each poll's
    reachability (True when exhausted or absent); each call is recorded as
    (address, port).
    """
    services = FakeHandlerServices()
    polls: list[tuple[str, int | None]] = []
    replies = iter(answers or [])

    async def _run_probe(check_type, address, options):
        polls.append((address, options.get("port")))
        if address in (denied or set()):
            raise EgressDeniedError(f"probe to {address} refused by the flow egress policy")
        return ProbeResult(ok=next(replies, True))

    services.run_probe = _run_probe
    return services, polls


def _make_ctx(config, devices, services=None):
    return make_handler_context(
        services=services or FakeHandlerServices(),
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="VERIFY",
        kind="WAIT",
        config=config,
        target_roles=["primary"],
        target_devices_by_role={"primary": devices},
    )


@pytest.mark.asyncio
async def test_wait_reachable_fails_without_target_devices():
    handler = WaitReachableHandler()

    result = await handler.execute(_make_ctx({}, devices=[]))

    assert result.success is False
    # Devices or direct IPs both satisfy targeting now; with neither, the
    # handler names the union in its refusal.
    assert result.summary == "Missing targets"


@pytest.mark.asyncio
async def test_wait_reachable_fails_fast_on_missing_mgmt_host():
    handler = WaitReachableHandler()

    result = await handler.execute(_make_ctx({}, devices=[{"id": "device-1", "name": "router-1"}]))

    assert result.success is False
    assert "missing mgmt_host" in (result.summary or "")


# The smallest windows the config allows (1 s each) keep these tests to a few
# seconds of real waiting.
_QUICK = {"stable_seconds": 1, "poll_interval_seconds": 1}


@pytest.mark.asyncio
async def test_wait_reachable_succeeds_once_devices_are_stable():
    handler = WaitReachableHandler()
    services, polls = _probe_services()

    result = await handler.execute(
        _make_ctx(
            {**_QUICK, "max_wait_seconds": 10},
            devices=[{"id": "device-1", "name": "router-1", "mgmt_host": "192.0.2.1"}],
            services=services,
        )
    )

    assert result.success is True
    assert "stable" in result.summary
    assert polls and polls[0] == ("192.0.2.1", 22)
    assert result.evidence[0]["content_json"]["success"] is True


@pytest.mark.asyncio
async def test_wait_reachable_times_out_when_unreachable():
    handler = WaitReachableHandler()
    services, polls = _probe_services(answers=[False] * 10)

    # The wait must be longer than the stable window, or the handler refuses
    # the settings before it polls.
    result = await handler.execute(
        _make_ctx(
            {**_QUICK, "max_wait_seconds": 2},
            devices=[{"id": "device-1", "name": "router-1", "mgmt_host": "192.0.2.1"}],
            services=services,
        )
    )

    assert result.success is False
    assert len(polls) >= 1
    assert "router-1" in (result.error or "")
    assert "not reachable" in result.summary


@pytest.mark.asyncio
async def test_wait_reachable_resets_stability_on_flap():
    handler = WaitReachableHandler()
    # reachable -> unreachable (reset) -> reachable -> stable
    services, _polls = _probe_services(answers=[True, False, True, True, True])

    result = await handler.execute(
        _make_ctx(
            {**_QUICK, "max_wait_seconds": 10},
            devices=[{"id": "device-1", "name": "router-1", "mgmt_host": "192.0.2.1"}],
            services=services,
        )
    )

    assert result.success is True
    assert result.metrics["attempts"] >= 3


@pytest.mark.asyncio
async def test_wait_reachable_polls_every_target_through_the_host_egress_gate():
    # Each poll goes through services.run_probe, where the host applies the
    # flow egress policy; the handler opens no socket of its own.
    handler = WaitReachableHandler()
    services, polls = _probe_services()
    devices = [
        {"id": "d1", "name": "r1", "mgmt_host": "172.20.30.11", "mgmt_port": 22},
        {"id": "d2", "name": "r2", "mgmt_host": "172.20.30.12", "mgmt_port": 830},
    ]
    ctx = _make_ctx({**_QUICK, "max_wait_seconds": 10}, devices, services=services)

    result = await handler.execute(ctx)

    assert result.success is True
    assert set(polls[:2]) == {("172.20.30.11", 22), ("172.20.30.12", 830)}


@pytest.mark.asyncio
async def test_wait_reachable_fails_fast_on_a_denied_target():
    # A denial is a configuration fact, not a transient condition: it must
    # surface immediately with the policy's reason rather than after
    # max_wait_seconds of polling a host the flow may not reach.
    handler = WaitReachableHandler()
    services, polls = _probe_services(denied={"1.1.1.1"})
    devices = [{"id": "d1", "name": "r1", "mgmt_host": "1.1.1.1", "mgmt_port": 22}]
    ctx = _make_ctx({"max_wait_seconds": 300, "stable_seconds": 30}, devices, services=services)

    with pytest.raises(EgressDeniedError, match="refused by the flow egress policy"):
        await handler.execute(ctx)
    assert polls == [("1.1.1.1", 22)]
