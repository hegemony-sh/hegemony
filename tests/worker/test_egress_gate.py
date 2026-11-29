# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow egress policy on worker-side dials (container-sandbox.md#worker-step-policy-gate).

What is pinned: the pure rule-matching semantics mirror the iptables specs
the sandbox emits (one semantics, two enforcement points), the gate's
fail-closed decisions (hostname resolution, service rules, multi-address
conservatism), and the services-layer placement — a refused device/probe
dial raises before credentials are resolved and before a probe runs, while
a denied *monitor* target is carried as blocked (kernel parity: the monitor
keeps running, only the blocked target's samples fail) and is never dialed.
"""

from __future__ import annotations

import ipaddress
from types import SimpleNamespace

import pytest

from apps.worker.egress_gate import (
    EgressDeniedError,
    begin_step_denial_recording,
    current_step_egress_denials,
    current_step_egress_policy,
    enforce_probe_target,
    enforce_worker_dial,
    format_worker_egress_report,
    reset_step_denial_recording,
    reset_step_egress_policy,
    set_step_egress_policy,
)
from apps.worker.step_handlers.services import WorkerHandlerServices
from packages.core.egress import (
    EffectiveEgressPolicy,
    egress_address_denial,
    rule_matches_address,
)

_V4 = ipaddress.ip_address("172.20.30.11")
_V6 = ipaddress.ip_address("2001:db8::7")


@pytest.fixture
def bound_policy():
    """Bind a policy for the duration of a test; yields a rebind helper.

    Teardown rebinds None instead of token-resetting: async tests call the
    helper inside the event-loop task's copied context, where the outer
    fixture context could not reset the token (and never saw the value).
    """

    def bind(policy: EffectiveEgressPolicy | None):
        set_step_egress_policy(policy)

    yield bind
    set_step_egress_policy(None)


# ── Rule matching (parity with the emitted iptables specs) ────────────────────


class TestRuleMatchesAddress:
    def test_family_never_crosses(self) -> None:
        assert rule_matches_address("172.20.30.0/24", _V4) is True
        assert rule_matches_address("172.20.30.0/24", _V6) is False
        assert rule_matches_address("[2001:db8::/32]", _V6) is True
        assert rule_matches_address("[2001:db8::/32]", _V4) is False

    def test_cidr_containment(self) -> None:
        assert rule_matches_address("172.20.30.11", _V4) is True
        assert rule_matches_address("172.20.30.12", _V4) is False
        assert rule_matches_address("0.0.0.0/0", _V4) is True

    def test_portless_rule_matches_any_port_and_proto(self) -> None:
        # Kernel parity: a port-less rule is a bare `-j ACTION` spec.
        assert rule_matches_address("172.20.30.0/24", _V4, 22, "tcp") is True
        assert rule_matches_address("172.20.30.0/24", _V4, None, "icmp") is True

    def test_ported_rule_needs_port_in_range(self) -> None:
        assert rule_matches_address("172.20.30.0/24:22", _V4, 22, "tcp") is True
        assert rule_matches_address("172.20.30.0/24:22", _V4, 23, "tcp") is False
        assert rule_matches_address("172.20.30.0/24:1000-2000", _V4, 1500, "udp") is True
        # Kernel parity: --dport specs never match a port-less (ICMP) dial.
        assert rule_matches_address("172.20.30.0/24:22", _V4, None, "icmp") is False

    def test_ported_rule_proto_scoping(self) -> None:
        assert rule_matches_address("172.20.30.0/24:53/udp", _V4, 53, "udp") is True
        assert rule_matches_address("172.20.30.0/24:53/udp", _V4, 53, "tcp") is False
        # No rule proto = tcp or udp (the kernel emits one spec per protocol).
        assert rule_matches_address("172.20.30.0/24:53", _V4, 53, "tcp") is True
        assert rule_matches_address("172.20.30.0/24:53", _V4, 53, "udp") is True

    def test_service_rules_never_match(self) -> None:
        assert rule_matches_address("dind:2222", _V4, 2222, "tcp") is False


class TestEgressAddressDenial:
    def test_deny_all(self) -> None:
        policy = EffectiveEgressPolicy(mode="deny-all")
        assert egress_address_denial(policy, _V4) == "the policy is deny-all"

    def test_deny_wins_over_open(self) -> None:
        policy = EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",))
        assert egress_address_denial(policy, ipaddress.ip_address("1.1.1.1")) is not None
        assert egress_address_denial(policy, _V4) is None

    def test_allow_listed_requires_cover(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",))
        assert egress_address_denial(policy, _V4, 22, "tcp") is None
        assert "no allow rule" in (egress_address_denial(policy, _V4, 443, "tcp") or "")
        assert "no allow rule" in (egress_address_denial(policy, _V6, 22, "tcp") or "")

    def test_unresolved_service_rule_raises(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("dind:2222",))
        with pytest.raises(ValueError, match="unresolved service rule"):
            egress_address_denial(policy, _V4, 2222, "tcp")


# ── The worker gate ───────────────────────────────────────────────────────────


def test_contextvar_roundtrip() -> None:
    assert current_step_egress_policy() is None
    token = set_step_egress_policy(EffectiveEgressPolicy(mode="deny-all"))
    try:
        policy = current_step_egress_policy()
        assert policy is not None and policy.mode == "deny-all"
    finally:
        reset_step_egress_policy(token)
    assert current_step_egress_policy() is None


def test_no_policy_is_a_noop() -> None:
    # Would raise on resolution if it tried: the host does not exist.
    enforce_worker_dial("no-such-host.invalid", 22, "tcp")


def test_open_policy_is_a_noop(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy())
    enforce_worker_dial("no-such-host.invalid", 22, "tcp")


def test_denied_ip_literal(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    with pytest.raises(EgressDeniedError, match=r"denied by rule '1\.1\.1\.1'"):
        enforce_worker_dial("1.1.1.1", None, "icmp", kind="probe")
    enforce_worker_dial("8.8.8.8", None, "icmp", kind="probe")


def test_deny_all_refuses_everything(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="deny-all"))
    with pytest.raises(EgressDeniedError, match="deny-all"):
        enforce_worker_dial("172.20.30.11", 22, "tcp", kind="device connection")


def test_allow_listed_permits_named_and_refuses_rest(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    enforce_worker_dial("172.20.30.11", 22, "tcp")
    with pytest.raises(EgressDeniedError, match="no allow rule"):
        enforce_worker_dial("172.20.30.11", 443, "tcp")
    with pytest.raises(EgressDeniedError, match="no allow rule"):
        enforce_worker_dial("192.0.2.1", 22, "tcp")


def test_hostname_resolves_and_every_address_must_pass(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_gate.socket.getaddrinfo",
        lambda host, *a, **k: [
            (2, 1, 6, "", ("172.20.30.11", 0)),
            (2, 1, 6, "", ("192.0.2.1", 0)),
        ],
    )
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24",)))
    # One resolved address falls outside the allow list — conservative refusal
    # (the dialer may pick either), and the message names the offender.
    with pytest.raises(EgressDeniedError, match=r"192\.0\.2\.1"):
        enforce_worker_dial("dual-homed.lab", 22, "tcp")


def test_unresolvable_host_fails_closed(bound_policy, monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_gaierror(*args, **kwargs):
        raise OSError("Name or service not known")

    monkeypatch.setattr("apps.worker.egress_gate.socket.getaddrinfo", raise_gaierror)
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    with pytest.raises(EgressDeniedError, match="cannot resolve"):
        enforce_worker_dial("ghost.lab", 22, "tcp")


def test_service_rule_resolves_and_allows(bound_policy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_gate.socket.getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("172.28.102.10", 0))],
    )
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("dind:2222",)))
    # The jump host by name: the service rule and the host resolve to the
    # same address, so the dial is covered.
    enforce_worker_dial("dind", 2222, "tcp", kind="jump-host connection")
    with pytest.raises(EgressDeniedError, match="no allow rule"):
        enforce_worker_dial("dind", 22, "tcp")


# ── Probe/monitor target mapping ──────────────────────────────────────────────


async def test_probe_target_icmp_is_portless(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    with pytest.raises(EgressDeniedError, match="icmp_ping probe"):
        await enforce_probe_target("icmp_ping", "1.1.1.1", {}, kind="probe")
    await enforce_probe_target("icmp_ping", "8.8.8.8", {}, kind="probe")


async def test_probe_target_tcp_uses_option_port(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    await enforce_probe_target("tcp_connect", "172.20.30.11", {"port": 22})
    with pytest.raises(EgressDeniedError):
        await enforce_probe_target("tcp_connect", "172.20.30.11", {"port": 443})


class TestSocksProxyHop:
    """The proxy is the connection the worker actually opens — and hands
    credentials to — so the policy governs it as well as the target, exactly
    as it already governs the SSH bastion hop."""

    async def test_denied_proxy_refuses_an_allowed_target(
        self, bound_policy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "apps.worker.egress_gate.socket.getaddrinfo",
            lambda host, *a, **k: [(2, 1, 6, "", ("192.0.2.99", 0))],
        )
        bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
        # Target is allowed; without this gate the worker would still dial
        # (and authenticate to) an arbitrary proxy host.
        with pytest.raises(EgressDeniedError, match="SOCKS proxy connection"):
            await enforce_probe_target(
                "tcp_connect",
                "172.20.30.11",
                {"port": 22, "socks_proxy": "socks5://user:pass@evil.example:1080"},
            )

    async def test_allowed_proxy_and_target_pass(
        self, bound_policy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "apps.worker.egress_gate.socket.getaddrinfo",
            lambda host, *a, **k: [(2, 1, 6, "", ("172.28.102.10", 0))],
        )
        bound_policy(
            EffectiveEgressPolicy(
                mode="allow-listed", allow=("172.20.30.0/24:22/tcp", "172.28.102.10/32:1080/tcp")
            )
        )
        await enforce_probe_target(
            "tcp_connect",
            "172.20.30.11",
            {"port": 22, "socks_proxy": "socks5://user:pass@dind:1080"},
        )

    async def test_denied_target_still_wins_over_an_allowed_proxy(self, bound_policy) -> None:
        bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
        # Proxying must never launder a denied destination.
        with pytest.raises(EgressDeniedError, match=r"1\.1\.1\.1"):
            await enforce_probe_target(
                "tcp_connect", "1.1.1.1", {"port": 443, "socks_proxy": "socks5://ok.example:1080"}
            )

    def test_endpoint_parsing_survives_awkward_credentials(self) -> None:
        from apps.worker.egress_gate import _socks_proxy_endpoint

        # A password containing "@" or "/" must not shift the parsed host —
        # the same hazard that breaks urlsplit-based parsing.
        assert _socks_proxy_endpoint({"socks_proxy": "socks5://u:p@ss@dind:1080"}) == ("dind", 1080)
        assert _socks_proxy_endpoint({"socks_proxy": "socks5://u:a/b@dind:1080"}) == ("dind", 1080)
        # An IPv6 literal is bracketed so its colons do not read as the port
        # separator. The brackets are URL syntax, not part of the address:
        # keeping them yields a host that is neither a parsable literal nor a
        # resolvable name, so a valid proxy gets refused with a resolution error.
        assert _socks_proxy_endpoint({"socks_proxy": "socks5://[fd00::1]:1080"}) == (
            "fd00::1",
            1080,
        )
        assert _socks_proxy_endpoint({"socks_proxy": "socks5h://u:p@[2001:db8::5]:1080"}) == (
            "2001:db8::5",
            1080,
        )
        assert _socks_proxy_endpoint({"socks_proxy": "socks5h://dind:1080"}) == ("dind", 1080)
        assert _socks_proxy_endpoint({"socks_proxy": "  "}) is None
        assert _socks_proxy_endpoint({}) is None
        # Unparsable port: no endpoint to check rather than a bogus one.
        assert _socks_proxy_endpoint({"socks_proxy": "socks5://dind"}) is None


async def test_probe_target_dns_resolve_is_exempt(bound_policy) -> None:
    # dns_resolve asks the system resolver about a name; it never dials the
    # address, so the policy has nothing to govern.
    bound_policy(EffectiveEgressPolicy(mode="deny-all"))
    await enforce_probe_target("dns_resolve", "172.20.30.11", {})


async def test_probe_target_unknown_check_is_portless_conservative(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    # Ported allow rules cannot cover a check whose dial shape is unknown.
    with pytest.raises(EgressDeniedError):
        await enforce_probe_target("future_check", "172.20.30.11", {})


# ── Services-layer placement ──────────────────────────────────────────────────


def test_connect_refuses_before_credentials(bound_policy, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("credential resolution must not run for a refused dial")

    monkeypatch.setattr(
        "apps.worker.step_handlers.credentials._resolve_device_credentials", explode
    )
    bound_policy(EffectiveEgressPolicy(mode="deny-all"))
    with pytest.raises(EgressDeniedError, match="device connection"):
        WorkerHandlerServices().connect({"mgmt_host": "172.20.30.11"})


def test_connect_evaluates_jump_host_too(bound_policy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_gate.socket.getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("172.28.102.10", 0))],
    )
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    device = {
        "mgmt_host": "172.20.30.11",
        "access_config": {
            "jump_host": {
                "host": "dind",
                "port": 2222,
                "username_ref": "{{ secret('bastion/user') }}",
                "password_ref": "{{ secret('bastion/pass') }}",
            }
        },
    }
    # The device is allowed but the bastion hop is not — refused.
    with pytest.raises(EgressDeniedError, match="jump-host connection"):
        WorkerHandlerServices().connect(device)


async def test_shell_transport_refuses_before_credentials(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shell path has its own two gate calls (device + bastion) in
    # open_shell_transport, separate from WorkerHandlerServices.connect. They
    # must refuse before any secret is resolved.
    from apps.worker.shell_transport import open_shell_transport

    async def explode(*args, **kwargs):
        raise AssertionError("credential resolution must not run for a refused dial")

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", explode)
    bound_policy(EffectiveEgressPolicy(mode="deny-all"))
    with pytest.raises(EgressDeniedError, match="shell connection"):
        await open_shell_transport(
            {
                "mgmt_host": "172.20.30.11",
                "mgmt_port": 22,
                "access_config": {"ssh": {"username_ref": "u", "password_ref": "p"}},
            }
        )


async def test_shell_transport_evaluates_jump_host_too(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.worker.shell_transport import open_shell_transport

    monkeypatch.setattr(
        "apps.worker.egress_gate.socket.getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("172.28.102.10", 0))],
    )
    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    # The device is allowed but the bastion hop is not.
    with pytest.raises(EgressDeniedError, match="jump-host connection"):
        await open_shell_transport(
            {
                "mgmt_host": "172.20.30.11",
                "mgmt_port": 22,
                "access_config": {
                    "ssh": {"username_ref": "u", "password_ref": "p"},
                    "jump_host": {
                        "host": "dind",
                        "port": 2222,
                        "username_ref": "{{ secret('bastion/user') }}",
                        "password_ref": "{{ secret('bastion/pass') }}",
                    },
                },
            }
        )


async def test_run_probe_refuses_before_probe_runs(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("the probe must not run for a refused target")

    monkeypatch.setattr("packages.core.probes.run_probe", explode)
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    with pytest.raises(EgressDeniedError, match="refused by the flow egress policy"):
        await WorkerHandlerServices().run_probe("icmp_ping", "1.1.1.1", {})


async def test_start_monitor_marks_denied_target_blocked_and_starts(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kernel parity: one denied target does not refuse the monitor — it is
    carried as blocked (never dialed, failing samples) while the allowed
    targets keep being monitored."""
    started = {}

    class _FakeManager:
        async def start_monitor(self, **kwargs):
            started.update(kwargs)
            return "mon-db-1"

    monkeypatch.setattr("apps.worker.monitor_handlers.get_monitor_manager", _FakeManager)
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    targets = [
        {"instance_id": "t0", "selector_index": 0, "selector_type": "ip", "address": "8.8.8.8"},
        {"instance_id": "t1", "selector_index": 1, "selector_type": "ip", "address": "1.1.1.1"},
    ]
    result = await WorkerHandlerServices().start_monitor(
        {"monitor_id": "m1", "check_id": "icmp_ping"},
        targets,
        run_id="run-1",
        step_id="s1",
        step_run_id="sr1",
        phase="PREPARE",
    )
    assert result == "mon-db-1"
    by_address = {t.address: t for t in started["resolved_targets"]}
    assert by_address["8.8.8.8"].policy_denial is None
    denial = by_address["1.1.1.1"].policy_denial
    assert denial is not None
    assert "refused by the flow egress policy" in denial
    assert "denied by rule '1.1.1.1'" in denial


async def test_monitor_loop_never_dials_blocked_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blocked target short-circuits to a failed ``policy_denied`` sample
    without reaching the check registry — even though the loop runs outside
    the step's policy context."""
    from apps.worker.monitor_handlers import MonitorManager, MonitorState, ResolvedTarget
    from packages.core.enums import MonitorCheckId, MonitorTargetType

    def explode(**kwargs):
        raise AssertionError("a blocked target must never be dialed")

    monkeypatch.setattr("apps.worker.monitor_handlers.execute_check", explode)
    target = ResolvedTarget(
        instance_id="t1",
        selector_index=0,
        selector_type=MonitorTargetType.IP,
        role=None,
        device_id=None,
        address="1.1.1.1",
        policy_denial="icmp_ping monitor target to 1.1.1.1 refused by the flow "
        "egress policy: denied by rule '1.1.1.1'",
    )
    state = MonitorState(
        key="run-1:m1",
        monitor_db_id="mon-db-1",
        run_id="run-1",
        step_id="s1",
        step_run_id="sr1",
        monitor_id="m1",
        phase="PREPARE",
        check_id=MonitorCheckId.ICMP_PING,
        targets=[target],
        interval_ms=1000,
        options={},
    )
    result = await MonitorManager()._probe_target(state, target)
    assert result.ok is False
    assert result.error_kind == "policy_denied"
    assert result.error_detail == target.policy_denial


# ── End-of-monitor egress statistics ──────────────────────────────────────────


def _blocked_target(address: str):
    from apps.worker.monitor_handlers import ResolvedTarget
    from packages.core.enums import MonitorTargetType

    return ResolvedTarget(
        instance_id=f"t-{address}",
        selector_index=0,
        selector_type=MonitorTargetType.IP,
        role=None,
        device_id=None,
        address=address,
        policy_denial=f"icmp_ping monitor target to {address} refused by the flow "
        f"egress policy: denied by rule '{address}'",
    )


def _monitor_state(targets, *, schedule_mode: str = "count", max_count=None, started_at=None):
    from apps.worker.monitor_handlers import MonitorState
    from packages.core.enums import MonitorCheckId

    return MonitorState(
        key="run-1:m1",
        monitor_db_id="mon-db-1",
        run_id="run-1",
        step_id="s1",
        step_run_id=None,
        monitor_id="m1",
        phase="PREPARE",
        check_id=MonitorCheckId.ICMP_PING,
        targets=targets,
        interval_ms=10,
        options={},
        schedule_mode=schedule_mode,
        max_count=max_count,
        started_at=started_at,
    )


def test_format_monitor_egress_report_none_when_nothing_blocked() -> None:
    from apps.worker.monitor_handlers import format_monitor_egress_report

    state = _monitor_state([_blocked_target("1.1.1.1")])
    state.total_samples = 40
    assert format_monitor_egress_report(state) is None


def test_format_monitor_egress_report_shows_per_target_statistics() -> None:
    from apps.worker.monitor_handlers import format_monitor_egress_report

    state = _monitor_state([_blocked_target("1.1.1.1")])
    state.total_samples = 160
    state.policy_denied_samples = {"1.1.1.1": 80}
    report = format_monitor_egress_report(state)
    assert report is not None
    assert "80 of 160 probe(s) blocked" in report
    assert "1.1.1.1: 80x blocked (denied by rule '1.1.1.1')" in report
    assert "monitor 'm1'" in report


async def test_monitor_loop_counts_blocked_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    """One full loop tick over a blocked target: the sample is counted into
    policy_denied_samples for the end-of-monitor report."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from apps.worker.monitor_handlers import MonitorManager

    def explode(**kwargs):
        raise AssertionError("a blocked target must never be dialed")

    monkeypatch.setattr("apps.worker.monitor_handlers.execute_check", explode)
    state = _monitor_state(
        [_blocked_target("1.1.1.1")],
        schedule_mode="count",
        max_count=1,
        started_at=datetime.now(UTC),
    )
    manager = MonitorManager()
    emitted_batches: list[list[dict]] = []

    async def capture_samples(samples):
        emitted_batches.append(samples)

    manager._emit_samples = capture_samples  # type: ignore[method-assign]
    manager._finalize = AsyncMock()  # type: ignore[method-assign]
    await manager._monitor_loop(state)

    assert state.total_samples == 1
    assert state.policy_denied_samples == {"1.1.1.1": 1}
    [batch] = emitted_batches
    assert batch[0]["error_kind"] == "policy_denied"
    assert "denied by rule '1.1.1.1'" in batch[0]["error_detail"]


# ── Denial recording & the worker egress report ───────────────────────────────


def test_gate_records_denials_for_the_step_report(bound_policy) -> None:
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    token = begin_step_denial_recording()
    try:
        with pytest.raises(EgressDeniedError):
            enforce_worker_dial("1.1.1.1", None, "icmp", kind="probe")
        enforce_worker_dial("8.8.8.8", None, "icmp", kind="probe")  # allowed, not recorded
        denials = current_step_egress_denials()
    finally:
        reset_step_denial_recording(token)
    assert len(denials) == 1
    assert "denied by rule '1.1.1.1'" in denials[0]


def test_gate_without_recorder_still_refuses(bound_policy) -> None:
    # No recorder bound (e.g. a dial outside the step dispatch): enforcement
    # is unaffected, nothing is recorded anywhere.
    bound_policy(EffectiveEgressPolicy(mode="deny-all"))
    with pytest.raises(EgressDeniedError):
        enforce_worker_dial("172.20.30.11", 22, "tcp")
    assert current_step_egress_denials() == []


async def test_start_monitor_records_blocked_targets(
    bound_policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeManager:
        async def start_monitor(self, **kwargs):
            return "mon-db-1"

    monkeypatch.setattr("apps.worker.monitor_handlers.get_monitor_manager", _FakeManager)
    bound_policy(EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",)))
    token = begin_step_denial_recording()
    try:
        await WorkerHandlerServices().start_monitor(
            {"monitor_id": "m1", "check_id": "icmp_ping"},
            [
                {
                    "instance_id": "t1",
                    "selector_index": 0,
                    "selector_type": "ip",
                    "address": "1.1.1.1",
                }
            ],
            run_id="run-1",
            step_id="s1",
            step_run_id="sr1",
            phase="PREPARE",
        )
        denials = current_step_egress_denials()
    finally:
        reset_step_denial_recording(token)
    assert len(denials) == 1 and "1.1.1.1" in denials[0]


def test_format_worker_egress_report_dedups_with_counts() -> None:
    message, attrs = format_worker_egress_report(["refused A", "refused A", "refused B"])
    assert "3 refused, 0 allowed" in message
    assert "2x refused A" in message
    assert "refused B" in message and "1x refused B" not in message

    # The dedup was already being computed and thrown away; the prose keeps
    # only its rendering, so a refused dial can be queried the way a dropped
    # packet can. Both halves of one policy, in comparable shapes.
    assert attrs["egress_scope"] == "worker"
    assert attrs["egress_connections_refused"] == 3
    assert attrs["egress_connections_allowed"] == 0
    assert attrs["egress_refusals"] == [
        {"count": 2, "reason": "refused A"},
        {"count": 1, "reason": "refused B"},
    ]
    assert attrs["egress_allowed"] == []


def test_format_worker_egress_report_names_the_allowed_side() -> None:
    """A fully-permitted step must not read as if the policy saw nothing."""
    message, attrs = format_worker_egress_report(
        [], ["probe to 1.1.1.1:443", "probe to 1.1.1.1:443", "device connection to r1:22"]
    )
    assert "3 allowed, none refused" in message
    assert "2x probe to 1.1.1.1:443" in message
    assert attrs["egress_connections_allowed"] == 3
    assert attrs["egress_connections_refused"] == 0
    assert attrs["egress_allowed"] == [
        {"count": 2, "target": "probe to 1.1.1.1:443"},
        {"count": 1, "target": "device connection to r1:22"},
    ]

    # Mixed: refusals lead the prose, the allowed total rides along.
    message, _ = format_worker_egress_report(["refused A"], ["probe to 1.1.1.1:443"])
    assert "1 refused, 1 allowed" in message
    assert "refused A" in message


def test_gate_records_the_connections_it_passes(bound_policy) -> None:
    """The allowed half of the report, recorded at the same choke point as
    the refusals: a vetted pass under a restrictive policy, and the trivial
    pass under an open one — but nothing without a bound recorder."""
    from apps.worker.egress_gate import (
        begin_step_allowed_recording,
        current_step_egress_allowed,
        reset_step_allowed_recording,
    )

    bound_policy(EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",)))
    # No recorder bound: the pass is silent, exactly like denials.
    enforce_worker_dial("172.20.30.11", 22, "tcp", kind="device connection")
    assert current_step_egress_allowed() == []

    token = begin_step_allowed_recording()
    try:
        enforce_worker_dial("172.20.30.11", 22, "tcp", kind="device connection")
        with pytest.raises(EgressDeniedError):
            enforce_worker_dial("198.51.100.9", 443, "tcp", kind="device connection")
        bound_policy(EffectiveEgressPolicy())
        enforce_worker_dial("no-such-host.invalid", 22, "tcp", kind="device connection")
        allowed = current_step_egress_allowed()
    finally:
        reset_step_allowed_recording(token)

    # The refusal is not in the allowed list; the open-policy pass recorded
    # without any resolution (the host does not resolve at all).
    assert allowed == [
        "device connection to 172.20.30.11:22",
        "device connection to no-such-host.invalid:22",
    ]


async def test_emit_worker_report_only_when_denials_recorded() -> None:
    from apps.worker.flow_activities import _emit_worker_egress_report

    emitted: list[str] = []

    async def emit(message, device_id=None, attrs=None):
        emitted.append(message)

    await _emit_worker_egress_report(emit)  # no recorder → nothing
    assert emitted == []

    token = begin_step_denial_recording()
    try:
        set_step_egress_policy(EffectiveEgressPolicy(mode="deny-all"))
        with pytest.raises(EgressDeniedError):
            enforce_worker_dial("172.20.30.11", 22, "tcp", kind="device connection")
        await _emit_worker_egress_report(emit)
    finally:
        set_step_egress_policy(None)
        reset_step_denial_recording(token)
    assert len(emitted) == 1
    assert "Egress report" in emitted[0] and "deny-all" in emitted[0]


# ── Dispatch binding ──────────────────────────────────────────────────────────


async def test_execute_step_binds_flow_policy_for_worker_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The activity binds the flow policy around a worker handler's execution
    and clears it afterwards."""
    import contextlib
    from unittest.mock import AsyncMock, MagicMock, patch

    from apps.worker.flow_activities import StepInput, execute_step

    seen: list[EffectiveEgressPolicy | None] = []

    async def record_policy(ctx):
        seen.append(current_step_egress_policy())
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )

    mock_handler = MagicMock()
    mock_handler.raw_config_keys = frozenset()
    mock_handler.execute = AsyncMock(side_effect=record_policy)

    step_input = StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="step-001",
        name="Probe",
        tags={"phase": "PREPARE", "kind": "CHECK"},
        handler="probe.connectivity",
        config={},
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
        network_policy={"egress": {"mode": "open", "deny": ["1.1.1.1"]}},
    )

    fake_activity = MagicMock()
    fake_activity.info.return_value = SimpleNamespace(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=mock_handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=({}, {})),
        ),
        patch(
            "apps.worker.flow_activities.bind_log_context",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "apps.worker.flow_activities.tracer.start_as_current_span",
            return_value=contextlib.nullcontext(MagicMock()),
        ),
        patch("apps.worker.flow_activities.activity", fake_activity),
    ):
        result = await execute_step(step_input)

    assert result.success is True
    assert seen == [EffectiveEgressPolicy(mode="open", deny=("1.1.1.1",))]
    # Cleared after the step.
    assert current_step_egress_policy() is None


class TestHandlersThatDialOutsideTheProbeSeam:
    """`run_probe` and `open_shell` gate what they dial, but `probe.http` drives
    its own httpx client and `probe.wait_reachable` opens a raw socket. Those
    sit outside both seams, so without an explicit gate a restricted flow
    policy never saw their targets at all (container-sandbox.md#worker-step-policy-gate)."""

    async def test_enforce_egress_refuses_a_denied_target(self) -> None:
        from apps.worker.egress_gate import EgressDeniedError, set_step_egress_policy
        from apps.worker.step_handlers.services import WorkerHandlerServices

        services = WorkerHandlerServices.__new__(WorkerHandlerServices)
        token = set_step_egress_policy(
            EffectiveEgressPolicy(mode="allow-listed", allow=("172.20.30.0/24:22/tcp",))
        )
        try:
            with pytest.raises(EgressDeniedError, match="egress policy"):
                await services.enforce_egress("1.1.1.1", 443, proto="tcp", kind="http check")
            # ...and permits what the policy allows.
            await services.enforce_egress("172.20.30.5", 22, proto="tcp", kind="http check")
        finally:
            reset_step_egress_policy(token)

    async def test_enforce_egress_checks_off_the_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check can resolve names; on the loop it would stall the step."""
        import threading

        from apps.worker import egress_gate
        from apps.worker.egress_gate import set_step_egress_policy
        from apps.worker.step_handlers.services import WorkerHandlerServices

        threads: list[int] = []

        def _denial(*_args: object, **_kwargs: object) -> None:
            threads.append(threading.get_ident())

        monkeypatch.setattr(egress_gate, "worker_dial_denial", _denial)
        services = WorkerHandlerServices.__new__(WorkerHandlerServices)
        token = set_step_egress_policy(EffectiveEgressPolicy(mode="allow-listed", allow=()))
        try:
            await services.enforce_egress("example.com", 443, proto="tcp")
        finally:
            reset_step_egress_policy(token)

        assert len(threads) == 1
        assert threads[0] != threading.get_ident()

    async def test_enforce_egress_is_a_no_op_without_a_policy(self) -> None:
        from apps.worker.step_handlers.services import WorkerHandlerServices

        services = WorkerHandlerServices.__new__(WorkerHandlerServices)
        await services.enforce_egress("1.1.1.1", 443, proto="tcp")


def test_refusal_recording_and_formatting_are_bounded() -> None:
    """A denied monitor target records one refusal per tick for the step's
    lifetime; unbounded, that list rides into the event attrs, the metrics
    path and the egress artifact. The totals must stay honest while the
    names are capped."""
    from apps.worker.egress_gate import (
        _MAX_RECORDED_DENIALS,
        _record_denial,
        begin_step_denial_recording,
        current_step_egress_denials,
        reset_step_denial_recording,
    )

    token = begin_step_denial_recording()
    try:
        for i in range(_MAX_RECORDED_DENIALS + 500):
            _record_denial(f"refused kind {i % 60}")
        denials = current_step_egress_denials()
    finally:
        reset_step_denial_recording(token)

    assert len(denials) == _MAX_RECORDED_DENIALS

    message, attrs = format_worker_egress_report(denials)
    assert "at least" in message
    assert "+50 more kinds" in message  # 60 kinds, prose names 10
    assert len(attrs["egress_refusals"]) == 50
    assert attrs["egress_refusals_elided_kinds"] == 10
    assert attrs["egress_refusals_recording_capped"] is True
    assert attrs["egress_connections_refused"] == _MAX_RECORDED_DENIALS
