# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the page that says exactly what the legacy SSH opt-in allows.

The lists are not written by hand: each SSH transport reports, from the
library version installed here (the same pins the worker image installs),
what its connections offer with and without ``allow_legacy_ssh``
(``ssh_algorithm_lists`` in the step SDK). The page is regenerated whenever a
pin or the policy changes, and CI fails while it is stale.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from scripts.docs_gen.common import code_span, finalize, page_header

OUTPUT = "docs/reference/legacy-ssh-algorithms.md"
#: The lock file pins the step plugins and the SSH libraries the lists come from.
SOURCES = ["uv.lock", "apps/worker/ssh_policy.py"]

_KIND_NAMES = {
    "kex": "Key exchange",
    "host_key": "Host key",
    "cipher": "Cipher",
    "mac": "MAC",
}

_INTRO = """\
# Legacy SSH Algorithms

Hegemony connects to devices and servers with secure SSH algorithms only. Weak
ones are off by default. Two settings turn them on, and nothing else does:

- **On a device.** **Allow legacy SSH algorithms for this device**
  (`access_config.ssh.allow_legacy_ssh`) covers connections to that one device,
  in every step. Its jump host is not affected; a jump host has its own setting
  (`access_config.jump_host.allow_legacy_ssh`). Prefer this: only the old
  device is weakened.
- **On a step.** **Allow legacy SSH algorithms** (`allow_legacy_ssh`), on
  `shell.execute` and on the network-CLI steps, covers every device that step
  connects to, including their jump hosts.

Either way, every run of the flow records what each connection actually used.

This page lists exactly what the setting adds, for each way Hegemony connects.
The lists come from the SSH libraries Hegemony installs, so they match this
release.

## What changes when you turn it on

- **More algorithms are offered, after every secure one.** The connection
  also offers the algorithms listed below as *added*: SHA-1 key exchanges and
  signatures, CBC and 64-bit ciphers, SHA-1 and MD5 MACs, and key exchanges
  whose group size Hegemony cannot check. The *added* lists also name the
  secure algorithms the library leaves off by default, which the setting turns
  on too. Every secure algorithm comes first, in the order listed. So a device that
  supports any secure algorithm still agrees on one; only a device that
  supports none falls back to a weak one, and the run's evidence says which.
- **Small and old keys are accepted.** RSA host and login keys under {rsa}
  bits, and DSA keys, are no longer refused.
- **Host keys are still checked.** A device must still present the key Hegemony
  trusts for it. The setting never turns off host-key verification.
- **A failed secure connection is never retried weakly.** Without the setting,
  a device that offers only legacy algorithms is refused. Hegemony does not
  fall back on its own.
- **The run says what was used.** The step's `ssh-algorithms` evidence lists,
  for each connection, the key exchange, host key, cipher and MAC it agreed
  on, and names any of them that only this setting allowed
  (`legacy_algorithms`).
- **The run warns when a device did not need it.** A device or jump host that
  has the setting but agreed only on secure algorithms, with a strong host
  key, would have connected the same way without it. The evidence marks that
  connection (`legacy_flag_unneeded`) and the step logs a warning, so you know
  when to turn the setting off. A small login key is the one thing this check
  cannot see.

Use it only for an older device on a network you trust, while the device is
being upgraded. Turn it off again once the device supports modern algorithms.
"""


def _lists() -> list[tuple[str, dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]]:
    """(transports, secure, with the opt-in) for each distinct set of lists."""
    from apps.worker.ssh_policy import asyncssh_algorithm_lists
    from hegemony_transport_asyncssh.transport import AsyncSSHTransport
    from hegemony_transport_netmiko.transport import SSHTransport
    from hegemony_transport_scrapli.transport import ScrapliTransport

    # The worker's own shell sessions use asyncssh with the SDK's policy.
    sources = [
        ("shell steps", asyncssh_algorithm_lists),
        ("asyncssh transport", AsyncSSHTransport.ssh_algorithm_lists),
        ("scrapli transport", ScrapliTransport.ssh_algorithm_lists),
        ("netmiko transport", SSHTransport.ssh_algorithm_lists),
    ]
    groups: list[tuple[list[str], dict, dict]] = []
    for name, lists in sources:
        secure, legacy = lists(False), lists(True)
        for names, group_secure, group_legacy in groups:
            if group_secure == secure and group_legacy == legacy:
                names.append(name)
                break
        else:
            groups.append(([name], secure, legacy))
    return [(_join(names), secure, legacy) for names, secure, legacy in groups]


def _join(names: Sequence[str]) -> str:
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _bullets(algorithms: Sequence[str]) -> str:
    if not algorithms:
        return "- None: the library implements no weaker one, so the setting adds nothing here.\n"
    return "".join(f"- {code_span(name)}\n" for name in algorithms)


def _section(
    title: str, secure: Mapping[str, Sequence[str]], legacy: Mapping[str, Sequence[str]]
) -> str:
    parts = [f"## {title[0].upper()}{title[1:]}\n"]
    for kind, label in _KIND_NAMES.items():
        added = [name for name in legacy[kind] if name not in secure[kind]]
        default = ", ".join(code_span(name) for name in secure[kind])
        parts.append(
            f"### {label}\n\n"
            f"Added by **Allow legacy SSH algorithms**:\n\n"
            f"{_bullets(added)}\n"
            f"Offered by default, in order: {default}.\n"
        )
    return "\n".join(parts)


def render() -> str:
    """Render the explanation and one table per distinct set of lists."""
    from hegemony_step_sdk.ssh import MIN_DH_GROUP_BITS, MIN_RSA_BITS

    intro = _INTRO.format(rsa=MIN_RSA_BITS)
    sections = [_section(title, secure, legacy) for title, secure, legacy in _lists()]
    notes = f"""\
## Notes

- **Group exchange.** In a Diffie-Hellman group exchange
  (`diffie-hellman-group-exchange-*`) the server chooses the group. The netmiko
  transport refuses a group under {MIN_DH_GROUP_BITS} bits, so it offers that
  exchange by default; the others cannot check the size, so they offer it only
  with the setting.
- **"None" under a kind** means the library does not implement any weaker
  algorithm of that kind, so the setting cannot add one. A device that needs
  one cannot be reached over that transport, with or without the setting:
  choose another transport for it.
"""
    body = intro + "\n" + "\n".join(sections) + "\n" + notes
    return finalize(page_header(SOURCES) + "\n" + body)
