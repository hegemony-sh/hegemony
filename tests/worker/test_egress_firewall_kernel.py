# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The generated firewall program, executed against a real kernel.

Every other enforcement test asserts on the *text* of the script. Text
assertions cannot tell you that iptables accepts the specs, that the rules
land in the intended order, that a re-assertion is genuinely inert, or that
the chain swap leaves no stale state — and those are precisely the properties
the security control rests on. This module runs the real script in a private
network namespace (``unshare -n``, so nothing on the host is touched) and
inspects the resulting ruleset.

Skipped automatically where the sandbox cannot be built (no ``iptables``, no
``unshare``, or no permission to create a netns), which keeps it harmless on
a developer laptop while CI runs it for real — see the "Egress firewall
(kernel)" job in ci.yml.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess

import pytest

from apps.worker.egress_enforcement import (
    _accounting_failures,
    _family_specs,
    build_firewall_script,
    container_chain_name,
)
from packages.core.egress import EffectiveEgressPolicy

_NETWORK = "hegemony-egress-kerneltest"
_V4 = "10.213.0.0/24"
_V6 = "fd00:dead:beef::/64"
_BRIDGE = "br-kerneltest0"


def _privilege_prefix() -> list[str] | None:
    """Argv prefix that gets us CAP_NET_ADMIN, or None if unobtainable.

    Creating a netns and writing iptables rules needs root. Test runners are
    usually unprivileged with passwordless sudo (GitHub Actions), while
    container shells are often already root — support both rather than
    silently skipping in CI, which would leave the security control's only
    end-to-end check untested while still reporting green.
    """
    if os.geteuid() == 0:
        return []
    # capture_output: this runs at import time, so sudo's refusal message would
    # otherwise land on the runner's stderr during collection on every
    # unprivileged host without passwordless sudo.
    if (
        shutil.which("sudo")
        and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    ):
        return ["sudo", "-n"]
    return None


_PREFIX = _privilege_prefix()


def _can_build_netns() -> bool:
    if _PREFIX is None:
        return False
    if not all(shutil.which(tool) for tool in ("unshare", "iptables", "ip6tables")):
        return False
    probe = subprocess.run(
        [*_PREFIX, "unshare", "-n", "iptables", "-S"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(
    not _can_build_netns(),
    reason="needs unshare(1) + iptables and permission to create a network namespace",
)

_POLICY = EffectiveEgressPolicy(
    mode="allow-listed",
    allow=("172.20.30.0/24:22/tcp", "10.9.0.1/32", "10.0.0.0/8:1000-2000/udp"),
    deny=("1.1.1.1", "[2001:db8::/32]"),
)

# Fixed launch clock. The accounting sweep spares chains younger than the grace
# period, so tests that need one launch to be "old" to another simply pick
# their own timestamps rather than sleeping through a real half-hour.
_T0 = 1_800_000_000


def _run_in_netns(script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in a fresh netns with an empty DOCKER-USER in both tables.

    A pre-existing unrelated DOCKER-USER rule is seeded so the test also
    proves the program leaves other tenants of that chain alone.
    """
    preamble = (
        "iptables -N DOCKER-USER; ip6tables -N DOCKER-USER; iptables -A DOCKER-USER -j RETURN; "
    )
    return subprocess.run(
        [*(_PREFIX or []), "unshare", "-n", "sh", "-c", preamble + script],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _script(
    policy: EffectiveEgressPolicy = _POLICY,
    *,
    bridge: str = "",
    nonce: str = "n0000001",
    api_ports: tuple[int, ...] = (),
    container_mac: str = "",
    live_macs: set[str] | None = None,
    now: int | None = None,
    nflog_group: int = 0,
) -> str:
    """One launch's program. Each caller gets a distinct nonce by default only
    within a single call — pass one explicitly when a test runs two launches,
    the way two concurrent steps would.

    ``now`` is fixed by default so a test can put a launch on either side of
    another's grace period without waiting out the real one.
    """
    return build_firewall_script(
        policy,
        _NETWORK,
        {4: _V4, 6: _V6},
        bridge,
        nonce=nonce,
        api_ports=api_ports,
        container_mac=container_mac,
        live_macs=live_macs,
        now=_T0 if now is None else now,
        nflog_group=nflog_group,
    )


def _forged_packet_tools_available() -> bool:
    """Whether a routed topology can be built to send a real packet.

    ``python3`` counts: :func:`_send_ip_packet` builds the frame in a heredoc'd
    interpreter inside the namespace, and the surrounding scripts run under
    ``set -e``, so a host without it would fail the test with an opaque
    non-zero exit instead of skipping.
    """
    return _PREFIX is not None and all(shutil.which(tool) for tool in ("ip", "python3"))


def _send_ip_packet(iface: str, peer: str, src: str, dst: str, dport: int) -> str:
    """A shell snippet that emits one TCP SYN with an arbitrary source address.

    Built by hand over AF_PACKET because the point is to forge the source,
    which no ordinary socket API will do.
    """
    return (
        f"python3 - {iface} {peer} {src} {dst} {dport} <<'PYEOF'\n"
        "import socket, struct, sys\n"
        "iface, peer, src, dst, dport = sys.argv[1:6]\n"
        "def mac(name):\n"
        "    import subprocess\n"
        "    out = subprocess.run(['ip', '-o', 'link', 'show', name],\n"
        "                         capture_output=True, text=True).stdout\n"
        "    return bytes.fromhex(out.split('link/ether ')[1][:17].replace(':', ''))\n"
        "tcp = struct.pack('!HHIIBBHHH', 4444, int(dport), 0, 0, 5 << 4, 0x02, 8192, 0, 0)\n"
        "hdr = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(tcp), 1, 0, 64,\n"
        "                  socket.IPPROTO_TCP, 0,\n"
        "                  socket.inet_aton(src), socket.inet_aton(dst))\n"
        "c = sum(struct.unpack('!10H', hdr))\n"
        "c = (c & 0xFFFF) + (c >> 16)\n"
        "c = (c & 0xFFFF) + (c >> 16)\n"
        "hdr = hdr[:10] + struct.pack('!H', ~c & 0xFFFF) + hdr[12:]\n"
        "s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)\n"
        "s.bind((iface, 0))\n"
        "frame = mac(peer) + mac(iface) + b'\\x08\\x00' + hdr + tcp\n"
        "for _ in range(3):\n"
        "    s.send(frame)\n"
        "PYEOF"
    )


#: Builds a routed topology inside the netns: a veth pair whose far end is
#: named like a policy bridge and carries the policy gateway address, so a
#: frame written to the near end is *received* by the kernel on the "bridge"
#: and routed — the only way to exercise the FORWARD and INPUT hooks for real.
#:
#: `set -e` up front because this runs *before* the generated script sets it:
#: a kernel without veth support would otherwise sail past the failed setup and
#: surface as a baffling assertion on a packet that was never sent.
_TOPOLOGY = f"""
set -e
ip link add veth-feed type veth peer name {_BRIDGE}
ip link set {_BRIDGE} up
ip link set veth-feed up
ip addr add {_V4.replace(".0/24", ".1/24")} dev {_BRIDGE}
ip link add veth-ext type veth peer name ext0
ip link set ext0 up
ip link set veth-ext up
ip addr add 198.51.100.1/24 dev ext0
sysctl -qw net.ipv4.ip_forward=1 >/dev/null
sysctl -qw net.ipv4.conf.all.rp_filter=0 >/dev/null
sysctl -qw net.ipv4.conf.{_BRIDGE}.rp_filter=0 >/dev/null
iptables -I FORWARD -j DOCKER-USER
"""


def test_program_applies_cleanly_and_is_accepted_by_iptables() -> None:
    # `set -e` plus a non-zero exit is how prepare_step_egress fails closed;
    # a spec the kernel rejects must therefore never reach production silently.
    result = _run_in_netns(
        f"{_script()}\necho APPLIED; echo ---V4---; iptables -S; echo ---V6---; ip6tables -S"
    )
    assert result.returncode == 0, result.stderr
    assert "APPLIED" in result.stdout

    v4_block, _, v6_block = result.stdout.partition("---V6---")
    v4_lines = v4_block.splitlines()
    # One jump per direction per family.
    for block in (v4_block, v6_block):
        jumps = [
            ln for ln in block.splitlines() if ln.startswith("-A DOCKER-USER") and _NETWORK in ln
        ]
        assert len(jumps) == 2, jumps
    # The unrelated pre-existing rule survives, and stays below our jumps —
    # inserting at position 1 must not displace another tenant's rule.
    assert "-A DOCKER-USER -j RETURN" in v4_lines
    v4_jumps = [ln for ln in v4_lines if ln.startswith("-A DOCKER-USER") and _NETWORK in ln]
    assert v4_lines.index("-A DOCKER-USER -j RETURN") > max(v4_lines.index(j) for j in v4_jumps)


def test_rule_order_inside_the_chain_matches_the_policy_semantics() -> None:
    result = _run_in_netns(f"{_script()}\niptables -S")
    assert result.returncode == 0, result.stderr
    chain = next(
        ln.split()[-1]
        for ln in result.stdout.splitlines()
        if ln.startswith("-A DOCKER-USER") and f"-s {_V4}" in ln
    )
    rules = [ln for ln in result.stdout.splitlines() if ln.startswith(f"-A {chain} ")]
    # ESTABLISHED first, isolation second, deny before allow, default drop last.
    assert "ESTABLISHED" in rules[0] and f"-d {_V4}" in rules[0]
    assert f"-s {_V4} -d {_V4}" in rules[1] and rules[1].endswith("-j DROP")
    deny_at = next(i for i, r in enumerate(rules) if "1.1.1.1" in r)
    allow_at = next(i for i, r in enumerate(rules) if "172.20.30.0/24" in r)
    assert deny_at < allow_at, "deny must win over allow"
    assert rules[-1] == f"-A {chain} -s {_V4} -j DROP"


def test_reassertion_of_an_identical_policy_mutates_nothing(tmp_path) -> None:
    """The no-window guarantee, observed as *actions* rather than end state.

    Comparing the final ruleset is not sufficient: tearing the chain down and
    rebuilding it identically leaves the same ruleset behind while exposing
    every concurrent step under that policy to an unenforced window. What
    must be true is that the second assertion issues no mutating command at
    all, so this shims ``iptables``/``ip6tables`` to record every invocation
    and asserts on the log.
    """
    real_v4 = shutil.which("iptables")
    real_v6 = shutil.which("ip6tables")
    log = tmp_path / "calls.log"
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    for name, real in (("iptables", real_v4), ("ip6tables", real_v6)):
        shim = shim_dir / name
        shim.write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\nexec {real} "$@"\n')
        shim.chmod(0o755)

    script = _script()
    second_script = _script(nonce="n0000002")
    result = _run_in_netns(
        f"PATH={shim_dir}:$PATH\n{script}\necho === SECOND >> {log}\n{second_script}\necho DONE"
    )
    assert result.returncode == 0, result.stderr
    assert "DONE" in result.stdout

    _, _, second = log.read_text().partition("=== SECOND")
    mutating = [
        line
        for line in second.splitlines()
        if any(f" {flag} " in f" {line} " for flag in ("-A", "-D", "-F", "-X", "-I", "-R", "-Z"))
    ]
    assert mutating == [], f"re-assertion must not touch the ruleset, but ran: {mutating}"
    # It did still *check* — the assertion is not being skipped wholesale.
    assert any("-C DOCKER-USER" in line or "-N " in line for line in second.splitlines())


def test_changed_policy_swaps_the_chain_and_reaps_the_old_one() -> None:
    # Carrying api_ports here too: the guards must survive a content swap
    # untouched (they name no chain, so a naive "retire everything wearing our
    # comment" sweep would delete and reinsert them on every launch), and the
    # superseded chain must be reaped only once *both* hooks have stopped
    # referencing it — a chain still reached from INPUT would otherwise be
    # flushed while the jump to it survived, leaving it enforcing nothing.
    first = _script(bridge=_BRIDGE, api_ports=(2375,))
    second = _script(
        EffectiveEgressPolicy(
            mode="allow-listed", allow=("172.20.30.0/24:22/tcp",), deny=("9.9.9.9",)
        ),
        nonce="n0000002",
        bridge=_BRIDGE,
        api_ports=(2375,),
    )
    result = _run_in_netns(
        f"{first}\n"
        'old=$(iptables -S DOCKER-USER | sed -n "s/.*-j \\(HEG-[0-9a-f]*\\)$/\\1/p" | head -1)\n'
        f"{second}\n"
        'new=$(iptables -S DOCKER-USER | sed -n "s/.*-j \\(HEG-[0-9a-f]*\\)$/\\1/p" | head -1)\n'
        'echo "OLD=$old NEW=$new"\n'
        'echo "STALE_JUMPS=$(iptables -S DOCKER-USER | grep -c "j $old" || true)"\n'
        'echo "OLD_CHAIN_PRESENT=$(iptables -S | grep -c "^-N $old" || true)"\n'
        'echo "TOTAL_CHAINS=$(iptables -S | grep -c "^-N HEG")"\n'
        'echo "NEW_JUMPS=$(iptables -S DOCKER-USER | grep -c "j $new")"\n'
        'echo "API_GUARDS=$(iptables -S INPUT | grep -c "dport 2375")"\n'
        'echo "INPUT_JUMPS=$(iptables -S INPUT | grep -c "j $new")"\n'
        'echo "LIVE_RULES=$(iptables -S "$new" | grep -c "^-A")"'
    )
    assert result.returncode == 0, result.stderr
    out = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line and " " not in line
    )
    old, new = (
        result.stdout.splitlines()[0].split()[0].split("=")[1],
        result.stdout.splitlines()[0].split()[1].split("=")[1],
    )
    assert old != new, "changed rules must land on a different chain"
    assert out["STALE_JUMPS"] == "0", "the previous jump must be retired"
    assert out["OLD_CHAIN_PRESENT"] == "0", "the superseded chain must be garbage-collected"
    assert out["TOTAL_CHAINS"] == "1", "chains must not accumulate"
    assert out["NEW_JUMPS"] == "3", "every direction must reach the new chain"
    assert out["API_GUARDS"] == "2", "the daemon-API guards must survive a content swap"
    assert out["INPUT_JUMPS"] == "2", "INPUT must reach the new chain too"
    assert int(out["LIVE_RULES"]) > 0, "the surviving chain was flushed while still referenced"


def test_repeated_assertions_never_accumulate_rules() -> None:
    result = _run_in_netns(
        "\n".join(_script(nonce=f"n000000{i}") for i in range(1, 5)) + "\n"
        'echo "JUMPS=$(iptables -S DOCKER-USER | grep -c hegemony-egress-kerneltest)"\n'
        'echo "CHAINS=$(iptables -S | grep -c "^-N HEG")"\n'
        'echo "V6JUMPS=$(ip6tables -S DOCKER-USER | grep -c hegemony-egress-kerneltest)"'
    )
    assert result.returncode == 0, result.stderr
    out = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    assert out["JUMPS"] == "2"
    assert out["V6JUMPS"] == "2"
    assert out["CHAINS"] == "1"


def test_a_build_that_dies_midway_leaves_no_chain_the_next_launch_trusts(tmp_path) -> None:
    """The half-built-chain hole, reproduced against a real kernel.

    Filling a chain under its final name means the name exists before the
    rules behind it do. A helper killed midway — or one ``-A`` the kernel
    rejects, which ``set -e`` turns into an abort — then leaves a chain that
    the *next* launch reads as "already current" and jumps to, while it is
    missing the deny and default-drop rules that come last. Publishing by
    rename makes the final name appear only once the chain is complete.

    The kill is simulated by shimming ``iptables`` to fail on the last v4
    append (the allow-listed default drop).
    """
    real = shutil.which("iptables")
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "iptables"
    # Fail only the terminal default-drop append; everything else is real.
    shim.write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" -A "*" -s {_V4} -j DROP "*) exit 1 ;; esac\n'
        f'exec {real} "$@"\n'
    )
    shim.chmod(0o755)

    # The dying launch runs as its own process: `set -e` is *suppressed* inside
    # a subshell that sits on the left of `||`, so `(script) || echo …` would
    # sail past the failing append and prove nothing.
    first = tmp_path / "first.sh"
    first.write_text(_script(nonce="n0000001"))
    result = _run_in_netns(
        f"PATH={shim_dir}:$PATH sh {first} || echo FIRST_FAILED\n"
        f"{_script(nonce='n0000002')}\n"
        'chain=$(iptables -S DOCKER-USER | sed -n "s/.*-j \\(HEG-[0-9a-f]*\\)$/\\1/p" | head -1)\n'
        'echo "PUBLISHED=$chain"\n'
        'echo "RULES=$(iptables -S "$chain" | grep -c "^-A")"\n'
        f'echo "HAS_DEFAULT_DROP=$(iptables -S "$chain" | grep -c -- "-s {_V4} -j DROP")"\n'
        f'echo "HAS_DENY=$(iptables -S "$chain" | grep -c -- "1.1.1.1")"'
    )
    assert result.returncode == 0, result.stderr
    assert "FIRST_FAILED" in result.stdout, "the shim must have aborted the first launch"
    out = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    # The recovering launch published a chain, and it is the complete one.
    assert out["PUBLISHED"].startswith("HEG-")
    assert out["HAS_DEFAULT_DROP"] == "1", "the published chain lost its default drop"
    assert out["HAS_DENY"] == "1", "the published chain lost its deny rule"
    assert int(out["RULES"]) == len(_family_specs(_POLICY, _V4, 4)), (
        "the published chain is not the full rule set"
    )


def test_the_anti_spoof_guard_is_reachable_from_docker_user() -> None:
    # A forged source matches neither the -s nor the -d jump, so without the
    # interface-scoped jump the guard sits in a chain the spoofed packet never
    # enters. Assert the kernel really holds all three jumps to one chain, and
    # that the guard is the first rule evaluated inside it.
    result = _run_in_netns(f"{_script(bridge=_BRIDGE)}\niptables -S")
    assert result.returncode == 0, result.stderr
    jumps = [
        ln
        for ln in result.stdout.splitlines()
        if ln.startswith("-A DOCKER-USER") and _NETWORK in ln
    ]
    assert len(jumps) == 3, jumps
    targets = {ln.split()[-1] for ln in jumps}
    assert len(targets) == 1, "all three jumps must reach the same chain"
    assert any(f"-i {_BRIDGE}" in ln for ln in jumps), "no interface-scoped jump"
    chain = targets.pop()
    rules = [ln for ln in result.stdout.splitlines() if ln.startswith(f"-A {chain} ")]
    assert rules[0] == f"-A {chain} ! -s {_V4} -i {_BRIDGE} -j DROP", rules[0]


@pytest.mark.skipif(
    not _forged_packet_tools_available(), reason="needs iproute2 for a netns topology"
)
def test_a_forged_source_packet_is_actually_dropped() -> None:
    """The anti-spoof guard, proven with a real packet rather than by structure.

    Asserting the rule's position inside the chain does not prove a spoofed
    packet ever reaches that chain — the bug this guards against was exactly
    an unreachable rule that looked right in the ruleset. Send a frame with a
    source outside the policy subnet and read the guard's own counter.
    """
    result = _run_in_netns(
        _TOPOLOGY
        + _script(bridge=_BRIDGE)
        + "\n"
        # Forged source, external destination: the shape of one-way exfiltration.
        + _send_ip_packet("veth-feed", _BRIDGE, "203.0.113.9", "198.51.100.7", 443)
        # Rule 1 of the policy chain is the anti-spoof guard; read its counter.
        + '\nchain=$(iptables -S DOCKER-USER | sed -n "s/.*-j \\(HEG-[0-9a-f]*\\)$/\\1/p" | head -1)'
        + "\necho GUARD=$(iptables -L \"$chain\" -v -x -n | awk 'NR==3 {print $1}')"
        + '\niptables -L "$chain" -v -x -n'
    )
    assert result.returncode == 0, result.stderr
    guard = next(
        int(line.split("=", 1)[1])
        for line in result.stdout.splitlines()
        if line.startswith("GUARD=")
    )
    assert guard >= 1, f"the forged-source packet was not dropped by the guard\n{result.stdout}"


@pytest.mark.skipif(
    not _forged_packet_tools_available(), reason="needs iproute2 for a netns topology"
)
def test_the_daemon_api_is_unreachable_from_a_policy_network() -> None:
    """DOCKER-USER cannot protect the daemon: it hangs off FORWARD.

    A packet addressed to the daemon host itself — the policy bridge's own
    gateway address — is delivered locally and traverses INPUT, which
    DOCKER-USER is never called from. Without an INPUT guard an allow-listed
    container dials the Docker API straight past its own default drop and
    creates an unpoliced (or privileged) sibling: a complete escape from the
    policy. Both the honest and the forged source must be dropped.
    """
    gateway = _V4.replace(".0/24", ".1")
    result = _run_in_netns(
        _TOPOLOGY
        + _script(bridge=_BRIDGE, api_ports=(2375,))
        + "\n"
        + _send_ip_packet("veth-feed", _BRIDGE, "10.213.0.5", gateway, 2375)
        + "\n"
        + _send_ip_packet("veth-feed", _BRIDGE, "203.0.113.9", gateway, 2375)
        + "\necho ---INPUT---\niptables -L INPUT -v -x -n"
    )
    assert result.returncode == 0, result.stderr
    _, _, block = result.stdout.partition("---INPUT---")
    guards = [ln for ln in block.splitlines() if "dpt:2375" in ln and "DROP" in ln]
    assert guards, f"no INPUT guard on the daemon API port\n{block}"
    dropped = sum(int(ln.split()[0]) for ln in guards)
    assert dropped >= 6, f"API packets reached the daemon\n{block}"
    # And the guard sits above the policy jump, so no allow rule can shadow it.
    lines = [ln for ln in block.splitlines() if _NETWORK in ln]
    first_jump = next(i for i, ln in enumerate(lines) if "HEG-" in ln)
    assert all(i < first_jump for i, ln in enumerate(lines) if "dpt:2375" in ln)


def test_v6_rules_land_in_ip6tables_and_never_cross_families() -> None:
    result = _run_in_netns(f"{_script()}\necho ---V4---; iptables -S; echo ---V6---; ip6tables -S")
    assert result.returncode == 0, result.stderr
    v4_block, _, v6_block = result.stdout.partition("---V6---")
    assert "2001:db8" not in v4_block
    assert "172.20.30.0" not in v6_block
    # Each family closes itself: allow-listed default drop on both subnets.
    assert f"-s {_V4} -j DROP" in v4_block
    assert f"-s {_V6} -j DROP" in v6_block


# ── Per-container accounting ──────────────────────────────────────────────────
#
# The rules the enforcement chain is built from are scoped to the policy
# *subnet*, so their counters belong to every step under the policy at once —
# which is why a parallel loop's iterations used to read identical reports. The
# fix is a counting-only mirror per container. What the kernel has to confirm
# is that iptables accepts the mirror, that it sits above the policy jump (a
# mirror below it never sees a packet the policy decides), and that it decides
# nothing itself.

# Two steps' hardware addresses, shaped the way container_mac() derives them.
_C1 = "02:42:ac:1f:00:07"
_C2 = "02:42:ac:1f:00:08"


def _accounting_chains(dump: str) -> list[str]:
    return sorted({ln.split()[-1] for ln in dump.splitlines() if " -j HEGC-" in ln})


def test_accounting_chain_is_accepted_and_evaluated_before_the_policy() -> None:
    result = _run_in_netns(f"{_script(container_mac=_C1)}\necho APPLIED; iptables -S; ip6tables -S")
    assert result.returncode == 0, result.stderr
    assert "APPLIED" in result.stdout
    lines = result.stdout.splitlines()

    chains = _accounting_chains(result.stdout)
    assert len(chains) == 2, chains  # one per family
    v4_chain = next(
        ln.split()[-1]
        for ln in lines
        if ln.startswith("-A DOCKER-USER") and f"--mac-source {_C1}" in ln and " -j HEGC-" in ln
    )
    # Above the policy's own jump: DOCKER-USER is evaluated top down, and a
    # mirror the policy has already ACCEPTed or DROPped past never counts.
    policy_jump = next(
        i
        for i, ln in enumerate(lines)
        if ln.startswith("-A DOCKER-USER") and f"-s {_V4} " in ln and _NETWORK in ln
    )
    accounting_jump = next(
        i for i, ln in enumerate(lines) if ln.startswith("-A DOCKER-USER") and v4_chain in ln
    )
    assert accounting_jump < policy_jump

    # Both hooks the policy uses, so the mirror sees the same packets it does.
    # One jump each: the address scope this replaced also had a `-d` jump in
    # DOCKER-USER for replies, which a hardware address cannot express.
    assert sum(1 for ln in lines if ln.startswith("-A DOCKER-USER") and v4_chain in ln) == 1
    assert sum(1 for ln in lines if ln.startswith("-A INPUT") and v4_chain in ln) == 1


def test_accounting_rules_decide_nothing() -> None:
    """Every rule in the mirror returns — the policy chain still decides.

    This is the property that makes a wrong mirror a reporting bug rather than
    a containment one, so it is worth pinning against the real ruleset instead
    of against the generated text.
    """
    result = _run_in_netns(f"{_script(container_mac=_C1)}\niptables -S; ip6tables -S")
    assert result.returncode == 0, result.stderr
    for chain in _accounting_chains(result.stdout):
        rules = [ln for ln in result.stdout.splitlines() if ln.startswith(f"-A {chain} ")]
        assert rules, chain
        assert all(ln.endswith("-j RETURN") for ln in rules), rules
        # ...and each carries the verdict the policy chain would have reached,
        # which is the only place that survives once the target is RETURN. The
        # birth marker is the exception: it is the sweep's clock, not a
        # mirrored rule, and it sits below the default drop where no packet
        # reaches it.
        mirrored = [ln for ln in rules if "hegts:" not in ln]
        assert all("hegc:ACCEPT" in ln or "hegc:DROP" in ln for ln in mirrored), mirrored
        assert sum("hegts:" in ln for ln in rules) == 1, rules
        assert "hegts:" in rules[-1], rules


def test_the_mirror_matches_what_the_policy_would_have_matched() -> None:
    """Same rules in the same order, differing only in scope and target.

    A mirror that drifts from the enforcement chain reports a policy nobody is
    running, and the drift would be invisible: both sides still look plausible
    on their own.
    """
    result = _run_in_netns(f"{_script(container_mac=_C1)}\niptables -S")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    policy_chain = next(
        ln.split()[-1]
        for ln in lines
        if ln.startswith("-A DOCKER-USER") and f"-s {_V4} " in ln and _NETWORK in ln
    )
    mirror_chain = next(
        ln.split()[-1] for ln in lines if ln.startswith("-A DOCKER-USER") and " -j HEGC-" in ln
    )

    def normalize(chain: str) -> list[str]:
        """A chain's rules with target, ownership comment and scope erased.

        The two chains say "this container" differently — the enforcement
        chain by subnet, the mirror by hardware address — so both sender forms
        collapse to one token. The subnet does too where it appears as a
        *destination*, which the isolation rule keeps in both (it is about the
        network, not about the sender). What is left is exactly what must not
        drift: which rules, in which order, matching which destinations, ports
        and protocols.
        """
        out = []
        for ln in lines:
            if not ln.startswith(f"-A {chain} "):
                continue
            # The mirror's birth marker records when the sweep may reclaim the
            # chain. It mirrors nothing, so it takes no part in this comparison.
            if "hegts:" in ln:
                continue
            # Nor does the reply rule, which the mirror deliberately lacks: a
            # MAC match identifies the sender of a frame and has no
            # destination form, so replies stay with the shared chain.
            if "conntrack" in ln:
                continue
            body = ln[len(f"-A {chain} ") :]
            for target in (" -j ACCEPT", " -j DROP", " -j RETURN"):
                body = body.replace(target, "")
            body = re.sub(r" -m comment --comment \S+", "", body)
            body = re.sub(r"-m mac --mac-source \S+", "SENDER", body)
            body = body.replace(f"-s {_V4}", "SENDER").replace(_V4, "SCOPE")
            # Tokens sorted, rules not: iptables prints address selectors ahead
            # of match modules, so the same isolation rule renders as
            # "SENDER -d SCOPE" in one chain and "-d SCOPE SENDER" in the
            # other. That is its rendering order, not a difference in what the
            # rule matches — and rule order, which is what must not drift, is
            # still the order of this list.
            out.append(" ".join(sorted(body.split())))
        return out

    assert normalize(mirror_chain) == normalize(policy_chain)
    # And the narrowing is real: nothing in the mirror is scoped to the subnet
    # the way the enforcement chain is, or it would be counting the policy
    # network's traffic again under a per-container name.
    mirror_rules = [ln for ln in lines if ln.startswith(f"-A {mirror_chain} ")]
    assert not any(f"-s {_V4} " in ln for ln in mirror_rules), mirror_rules


def test_two_containers_are_counted_separately() -> None:
    """Two steps under one policy, launching back to back as a parallel loop's
    iterations do: each gets its own chain, and neither disturbs the other."""
    result = _run_in_netns(
        f"{_script(container_mac=_C1)}\n{_script(nonce='n0000002', container_mac=_C2)}\niptables -S"
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()

    chains = _accounting_chains(result.stdout)
    assert len(chains) == 2, chains
    for mac in (_C1, _C2):
        jumps = [
            ln
            for ln in lines
            if ln.startswith(("-A DOCKER-USER", "-A INPUT")) and f"--mac-source {mac}" in ln
        ]
        # One per hook. The address scope this replaced also had a `-d` jump
        # for replies, which a hardware address cannot express.
        assert len(jumps) == 2, (mac, jumps)
    # The policy chain is still reached exactly as it was — the second launch's
    # stale sweep must walk past the first container's jumps rather than
    # deleting them as leftovers of a superseded policy.
    policy_jumps = [
        ln
        for ln in lines
        if ln.startswith("-A DOCKER-USER") and _NETWORK in ln and " -j HEGC-" not in ln
    ]
    assert len(policy_jumps) == 2, policy_jumps


def test_a_relaunch_on_the_same_address_starts_the_count_over() -> None:
    """A recycled address must not inherit the previous holder's packets.

    Docker hands addresses back out, and the chain is named for the address, so
    the second step would otherwise continue the first one's totals.
    """
    result = _run_in_netns(
        f"{_script(container_mac=_C1)}\n"
        # Stand in for traffic the first holder caused.
        "iptables -Z DOCKER-USER >/dev/null 2>&1 || true\n"
        f"{_script(nonce='n0000003', container_mac=_C1)}\n"
        "iptables -S; iptables -L -v -x -n"
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    chains = _accounting_chains(result.stdout)
    assert len(chains) == 1, chains
    # Re-running the same address rebuilds one chain rather than appending a
    # second copy of every rule to it.
    rules = [ln for ln in lines if ln.startswith(f"-A {chains[0]} ")]
    assert len(rules) == len(set(rules)), rules


@pytest.mark.skipif(
    not _forged_packet_tools_available(), reason="needs iproute2 for a netns topology"
)
def test_open_mode_counts_the_accepted_fall_through() -> None:
    """Open mode's permitted traffic matches no policy rule — it is accepted
    by falling through the chain, and only the mirror's trailing catch-all
    counts it. Proven with real packets: three to the denied address land on
    the deny row, three to an external one land on the catch-all, and the
    enforcement chain gains no row for either.
    """
    policy = EffectiveEgressPolicy(mode="open", deny=("198.51.100.99",))
    src = _V4.replace(".0/24", ".9")
    result = _run_in_netns(
        _TOPOLOGY
        # The mirror is scoped by hardware address; give the feeding veth the
        # container's so the frames carry the identity the jump matches.
        + "ip link set veth-feed down\n"
        + f"ip link set veth-feed address {_C1}\n"
        + "ip link set veth-feed up\n"
        + _script(policy, bridge=_BRIDGE, container_mac=_C1)
        + "\n"
        + _send_ip_packet("veth-feed", _BRIDGE, src, "198.51.100.99", 80)
        + "\n"
        + _send_ip_packet("veth-feed", _BRIDGE, src, "198.51.100.7", 443)
        + '\nchain=$(iptables -S DOCKER-USER | sed -n "s/.*-j \\(HEGC-[0-9a-f]*\\)$/\\1/p" | head -1)'
        + '\niptables -L "$chain" -v -x -n'
        + "\niptables -S"
    )
    assert result.returncode == 0, result.stderr

    def packets(marker: str) -> int:
        return next(
            int(ln.split()[0])
            for ln in result.stdout.splitlines()
            if marker in ln and "-A" not in ln
        )

    assert packets("hegc:DROP:deny") == 3, result.stdout
    assert packets("hegc:ACCEPT:open") == 3, result.stdout
    # The birth marker stays unreachable: the catch-all above it matches
    # everything the container sends.
    assert packets("hegts:") == 0, result.stdout
    # Mirror-only: the enforcement chain still accepts by fall-through, with
    # no trailing row of its own.
    policy_rules = [ln for ln in result.stdout.splitlines() if re.match(r"-A HEG-[0-9a-f]+ ", ln)]
    assert policy_rules, result.stdout
    assert not any(ln.endswith("-j RETURN") for ln in policy_rules), policy_rules


# ── Reclaiming the chains of steps that are over ─────────────────────────────


def test_a_finished_step_s_accounting_jumps_can_be_deleted() -> None:
    """The delete has to survive iptables quoting its own output back.

    Cleanup feeds a line of ``iptables -S`` to ``iptables -D``, and ``-S``
    quotes any comment containing "." or ":" — which every accounting comment
    does, because it names an address. The quotes then arrive as literal
    characters and nothing matches, so the jumps outlived their step and piled
    up at position 1 of DOCKER-USER. This is that path, run for real.
    """
    from apps.worker.egress_enforcement import _retirement_pipeline

    mac = _C1
    result = _run_in_netns(
        f"{_script(container_mac=_C1)}\n"
        # The exact production text, imported — a hand-copied pipeline here
        # would go on passing after the real one regressed.
        f"{_retirement_pipeline('iptables', shlex.quote(f'{_NETWORK}-hegc:{mac}'))}\n"
        "iptables -S"
    )
    assert result.returncode == 0, result.stderr
    assert f"{_NETWORK}-hegc:{mac}" not in result.stdout


def test_the_sweep_reclaims_a_leaked_chain_but_spares_a_live_one() -> None:
    """A step that never reported must not cost a rule for the daemon's life.

    Two containers get chains; then a later launch runs with only the first
    still attached and far enough ahead that the second is past its grace
    period. The first survives on the strength of being attached — that is the
    signal that covers a step running for hours — and the second goes.
    """
    from apps.worker.egress_enforcement import _ACCOUNTING_GRACE_SECONDS

    later = _T0 + _ACCOUNTING_GRACE_SECONDS + 60
    result = _run_in_netns(
        f"{_script(container_mac=_C1)}\n"
        f"{_script(nonce='n0000002', container_mac=_C2)}\n"
        # A third launch, by which time only _C1's container is attached.
        f"{_script(nonce='n0000003', live_macs={_C1}, now=later)}\n"
        "iptables -S; ip6tables -S"
    )
    assert result.returncode == 0, result.stderr
    assert f"hegc:{_C1}" in result.stdout, "an attached container lost its chain"
    assert f"hegc:{_C2}" not in result.stdout, "a leaked chain was not reclaimed"
    # The chain itself, not just the jump to it.
    assert len(_accounting_chains(result.stdout)) == 2, "expected only _C1's two families"


def test_the_sweep_spares_a_chain_inside_its_grace_period() -> None:
    """Between programming the policy and the container attaching, nothing is
    attached — and that gap holds the step image's pull. Age is what covers it,
    so a chain younger than the grace period is never swept."""
    result = _run_in_netns(
        f"{_script(container_mac=_C2)}\n"
        # Same instant, and _C2 is not among the attached addresses.
        f"{_script(nonce='n0000002', live_macs=set())}\n"
        "iptables -S"
    )
    assert result.returncode == 0, result.stderr
    assert f"hegc:{_C2}" in result.stdout


def test_the_nflog_samplers_apply_and_shadow_nothing() -> None:
    """The sampler rules are accepted by real iptables and decide nothing.

    Two properties only the kernel can vouch for: the generated script still
    applies cleanly under set -e with the samplers in (a sampler the backend
    rejected would not fail the step, since the accounting group absorbs it,
    but it would silently cost the step its whole per-step mirror), and each
    sampler precedes its RETURN inside the chain — behind it, a sampler would
    never see a packet, and the report's "sampled" clause would silently stop
    naming anything.
    """
    result = _run_in_netns(
        f"{_script(container_mac=_C1, nflog_group=32)}\necho APPLIED; iptables -S; ip6tables -S"
    )
    assert result.returncode == 0, result.stderr
    assert "APPLIED" in result.stdout
    lines = result.stdout.splitlines()
    for chain in _accounting_chains(result.stdout):
        rules = [ln for ln in lines if ln.startswith(f"-A {chain} ")]
        samplers = [i for i, ln in enumerate(rules) if "NFLOG" in ln]
        drops = [i for i, ln in enumerate(rules) if "hegc:DROP" in ln]
        assert samplers, f"no samplers landed in {chain}"
        assert len(samplers) == len(drops)
        for sampler_index, drop_index in zip(samplers, drops, strict=True):
            assert sampler_index == drop_index - 1, rules
        for ln in rules:
            if "NFLOG" in ln:
                assert (
                    f'--nflog-prefix "{_NETWORK.removeprefix("hegemony-egress-")[:8]}:{_C1}"' in ln
                    or (
                        f"--nflog-prefix {_NETWORK.removeprefix('hegemony-egress-')[:8]}:{_C1}"
                        in ln
                    )
                ), ln
                assert "-j NFLOG" in ln and "--nflog-group 32" in ln


def test_a_rejected_sampler_is_undone_and_reported_not_absorbed_in_silence() -> None:
    """A kernel without the NFLOG target costs the step its mirror and nothing
    else — and says so.

    With sampling on, the sampler ahead of the isolation drop is the first
    rule appended to the mirror, so a backend that rejects it leaves the
    chain created and empty — which the post-step read used to list as a
    step that sent nothing on a daemon that had perhaps restarted. A test
    cannot unload a kernel target, so the sampler's is renamed to one that
    cannot be loaded; what is proved is the shell and the backend: under
    ``set -e`` the group's failure is caught rather than fatal, no accounting
    chain or jump survives for a read to find, the ruleset is the one a step
    with no identity gets, byte for byte, and the failure is on stdout in
    the exact text the worker parses, with the backend's own words.
    """
    rejected = _script(container_mac=_C1, nflog_group=32).replace("-j NFLOG ", "-j HEGNOTARGET ")
    assert "-j NFLOG" not in rejected and "-j HEGNOTARGET" in rejected
    result = _run_in_netns(f"{rejected}\necho APPLIED; iptables -S; ip6tables -S")
    assert result.returncode == 0, result.stderr
    assert "APPLIED" in result.stdout
    failures = _accounting_failures(result.stdout)
    assert set(failures) == {4, 6}, result.stdout
    # The backend's own words, per family. Their shape is the backend's to
    # choose — nft complains about the sampler's first option once the target
    # fails to load, legacy about the target — so only their origin is pinned.
    assert failures[4].startswith("iptables "), failures
    assert failures[6].startswith("ip6tables "), failures
    lines = [ln for ln in result.stdout.splitlines() if not ln.startswith("hegacct-failed:")]
    assert _accounting_chains(result.stdout) == []
    assert not any(ln.startswith("-N HEGC-") for ln in lines)
    assert f"hegc:{_C1}" not in result.stdout
    bare = _run_in_netns(f"{_script()}\necho APPLIED; iptables -S; ip6tables -S")
    assert bare.returncode == 0, bare.stderr
    assert lines == bare.stdout.splitlines()


def test_a_mirror_rejected_in_one_family_is_removed_in_both() -> None:
    """A dual-stack step whose mirror only one backend rejects falls back whole.

    The fallback launches the step with no identity, so a mirror the other
    family did install would count a container nobody reads, and nothing of
    the step's own would retire it: the report never reads a chain the step
    has no identity for, and the launch's own sweep spares the MAC. Only a
    later launch's sweep, past the grace period, would take it out — and
    until then its two jumps sit at position 1 of both hooks. So the undo
    runs after the last family and covers every family: with only the
    ip6tables sampler unloadable, iptables' mirror must go too, and the
    ruleset must be the one a step with no identity gets.
    """
    lines_in = _script(container_mac=_C1, nflog_group=32).splitlines()
    v6_chain = container_chain_name(_NETWORK, _C1, 6)
    rejected = "\n".join(
        ln.replace("-j NFLOG ", "-j HEGNOTARGET ") if f"ip6tables -N {v6_chain}" in ln else ln
        for ln in lines_in
    )
    assert rejected.count("-j HEGNOTARGET ") and "iptables -A HEGC-" in rejected
    result = _run_in_netns(f"{rejected}\necho APPLIED; iptables -S; ip6tables -S")
    assert result.returncode == 0, result.stderr
    assert set(_accounting_failures(result.stdout)) == {6}, result.stdout
    lines = [ln for ln in result.stdout.splitlines() if not ln.startswith("hegacct-failed:")]
    assert _accounting_chains(result.stdout) == []
    assert not any(ln.startswith("-N HEGC-") for ln in lines)
    assert f"hegc:{_C1}" not in result.stdout
    bare = _run_in_netns(f"{_script()}\necho APPLIED; iptables -S; ip6tables -S")
    assert bare.returncode == 0, bare.stderr
    assert lines == bare.stdout.splitlines()


def test_without_a_group_the_ruleset_is_byte_identical() -> None:
    """nflog_group=0 is the rollback story and must stay perfect."""
    with_off = _run_in_netns(f"{_script(container_mac=_C1)}\niptables -S; ip6tables -S")
    with_default = _run_in_netns(
        f"{_script(container_mac=_C1, nflog_group=0)}\niptables -S; ip6tables -S"
    )
    assert with_off.returncode == 0 and with_default.returncode == 0
    assert with_off.stdout == with_default.stdout
    assert "NFLOG" not in with_off.stdout
