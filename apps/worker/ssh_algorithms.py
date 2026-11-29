# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the SSH connections of a step agreed on.

Device transports that advertise ``supports_ssh_algorithm_recorder`` report,
once each hop is logged in, the key exchange, host key, cipher and MAC it
agreed on (the step-handler SDK's ``SshAlgorithmRecorder``). The step keeps
one entry per hop, and ``execute_step`` saves them as the step's
``transport_meta`` artifact ``ssh-algorithms``, so the evidence shows which
devices are reached with a post-quantum key exchange and which are not yet.

The worker's own shell sessions (:mod:`apps.worker.shell_transport`) record
their hops the same way, as transport ``shell``.

Each entry also names, under ``legacy_algorithms``, what the hop agreed on
that its transport offers only with the step's ``allow_legacy_ssh`` setting,
and the artifact's ``legacy_algorithms_used`` says whether any hop did: the
run shows exactly what the opt-in let through (docs/reference/
legacy-ssh-algorithms.md lists what it can).

A hop can also be allowed legacy SSH by the inventory, for that host only
(``access_config.ssh.allow_legacy_ssh`` for the device,
``access_config.jump_host.allow_legacy_ssh`` for the jump host). Each entry
says so (``legacy_allowed_by_inventory``), and whether the host presented a
key the secure policy refuses (``weak_host_key``). A hop that was allowed by
the inventory but agreed only on secure algorithms and presented a strong host
key did not need its flag: the entry says ``legacy_flag_unneeded``, the
artifact ``legacy_flags_unneeded``, and the step logs a warning, so the flag
can be removed once the device is upgraded.

Bound per step like the egress gate's recorders: a contextvar holds the
step's list, and each recorder keeps the list it was built with, since
netmiko reports from an executor thread that does not see the context.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

from hegemony_step_sdk import SshAlgorithms
from packages.core import bind_log_context, current_log_context

logger = logging.getLogger(__name__)

#: Name of the step artifact the entries are saved under.
ARTIFACT_NAME = "ssh-algorithms"

#: Key exchanges that pair a classical exchange with a post-quantum one
#: (ML-KEM, Streamlined NTRU Prime, Classic McEliece), so traffic recorded
#: today stays safe if a quantum computer breaks the classical half.
_POST_QUANTUM_KEX_PREFIXES = ("mlkem", "sntrup", "mceliece")

#: Entries kept per step. A step that dials many devices records one per hop
#: and device; past the cap the record says it is incomplete instead.
_MAX_RECORDED = 1000


@dataclass
class _StepRecord:
    """One step's entries, and whether any were left out at the cap."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    #: Whether any hop, kept or past the cap, agreed on a legacy algorithm.
    legacy_used: bool = False
    #: Whether any hop, kept or past the cap, did not need its inventory flag.
    flag_unneeded: bool = False


_step_ssh_record: ContextVar[_StepRecord | None] = ContextVar(
    "hegemony_step_ssh_record", default=None
)
_lock = threading.Lock()


@functools.cache
def _algorithm_lists(
    transport_id: str,
) -> tuple[Mapping[str, tuple[str, ...]], Mapping[str, tuple[str, ...]]] | None:
    """What ``transport_id`` offers without and with the legacy opt-in; None when unknown."""
    try:
        # The shell and NETCONF sessions are the worker's own asyncssh
        # connections (shell_transport.connect_device_ssh), not a registered
        # device transport.
        if transport_id in ("shell", "netconf"):
            from .ssh_policy import asyncssh_algorithm_lists

            return asyncssh_algorithm_lists(), asyncssh_algorithm_lists(True)
        from packages.core.transports import get_transport_class

        lists = getattr(get_transport_class(transport_id), "ssh_algorithm_lists", None)
        return (lists(), lists(True)) if callable(lists) else None
    except Exception:
        logger.debug("no SSH algorithm lists for transport %s", transport_id, exc_info=True)
        return None


def legacy_algorithms_of(transport_id: str, algorithms: SshAlgorithms) -> dict[str, str]:
    """What a hop agreed on that ``transport_id`` offers only with ``allow_legacy_ssh``."""
    lists = _algorithm_lists(transport_id)
    if lists is None:
        return {}
    from hegemony_step_sdk.ssh import legacy_algorithms

    return legacy_algorithms(algorithms, *lists)


def _with_host_key_strength(algorithms: SshAlgorithms, connection: Any) -> SshAlgorithms:
    """``algorithms`` with whether asyncssh ``connection``'s host key is a weak one.

    A key that cannot be read leaves the strength unknown (``None``) and keeps
    what was agreed: the record is evidence, and an unknown key is not a
    strong one.
    """
    from dataclasses import replace

    from hegemony_step_sdk.ssh import is_weak_ssh_public_key

    try:
        line = connection.get_server_host_key().export_public_key("openssh").decode("ascii")
    except Exception:
        logger.debug("could not read the SSH host key to classify it", exc_info=True)
        return algorithms
    return replace(algorithms, weak_host_key=is_weak_ssh_public_key(line))


def is_post_quantum_kex(name: str) -> bool:
    """Whether key exchange ``name`` includes a post-quantum algorithm."""
    return name.startswith(_POST_QUANTUM_KEX_PREFIXES)


def begin_step_ssh_recording() -> Token[_StepRecord | None]:
    """Bind a fresh record for the current step; returns the reset token."""
    return _step_ssh_record.set(_StepRecord())


def current_step_ssh_connections() -> list[dict[str, Any]]:
    """The SSH hops the current step's connections recorded (empty without a record)."""
    record = _step_ssh_record.get()
    if record is None:
        return []
    with _lock:
        return list(record.entries)


def current_step_ssh_artifact() -> dict[str, Any] | None:
    """The current step's ``ssh-algorithms`` artifact content; None when nothing was recorded."""
    record = _step_ssh_record.get()
    if record is None:
        return None
    with _lock:
        if not record.entries:
            return None
        return ssh_algorithms_artifact(
            list(record.entries),
            truncated=record.truncated,
            legacy_used=record.legacy_used,
            flag_unneeded=record.flag_unneeded,
        )


def reset_step_ssh_recording(token: Token[_StepRecord | None]) -> None:
    """Clear the binding set by :func:`begin_step_ssh_recording`."""
    _step_ssh_record.reset(token)


def ssh_algorithms_artifact(
    connections: list[dict[str, Any]],
    *,
    truncated: bool = False,
    legacy_used: bool = False,
    flag_unneeded: bool = False,
) -> dict[str, Any]:
    """The step's ``ssh-algorithms`` artifact content for ``connections``.

    ``truncated`` says hops past the cap were left out. Their key exchanges are
    unknown, so the artifact then does not claim a post-quantum one for all.
    ``legacy_used`` says a hop agreed on a legacy algorithm, also one past the
    cap, so a left-out hop cannot hide that. ``flag_unneeded`` says the same
    for a hop that did not need the inventory's legacy flag.
    """
    return {
        "connections": connections,
        "post_quantum_kex": bool(connections)
        and not truncated
        and all(entry["post_quantum_kex"] for entry in connections),
        "legacy_algorithms_used": legacy_used
        or any(entry.get("legacy_algorithms") for entry in connections),
        "legacy_flags_unneeded": flag_unneeded
        or any(entry.get("legacy_flag_unneeded") for entry in connections),
        "truncated": truncated,
    }


class StepSshAlgorithmRecorder:
    """The SDK's ``SshAlgorithmRecorder`` for one ``connect()`` call or shell session of a step.

    Each entry names the device (inventory id and name), the hop (``device`` or
    ``jump_host``) and its endpoint, the transport, and what the hop agreed on.
    It also says whether the inventory allows legacy SSH for that hop and, if
    so, whether the hop needed it.
    The same hop agreeing on the same algorithms again (a reconnect) adds
    nothing. Never raises.
    """

    def __init__(
        self,
        *,
        transport_id: str,
        device: dict[str, Any],
        jump_host: tuple[str, int] | None = None,
    ) -> None:
        # Kept here: netmiko records from an executor thread, outside the context.
        self._record = _step_ssh_record.get()
        self._log_context = current_log_context()
        self._transport_id = transport_id
        self._device_id = device.get("id")
        self._device_name = device.get("name") or device.get("mgmt_host")
        self._jump_host = jump_host
        from .step_handlers.credentials import _inventory_allows_legacy_ssh

        #: The inventory's legacy flag of each hop.
        self._inventory_legacy = {
            "device": _inventory_allows_legacy_ssh(device, "ssh"),
            "jump_host": _inventory_allows_legacy_ssh(device, "jump_host"),
        }

    def record(self, host: str, port: int, algorithms: SshAlgorithms) -> None:
        """Record what hop ``host:port`` agreed on."""
        record = self._record
        if record is None:
            return
        kex = algorithms.kex
        device_id = str(self._device_id) if self._device_id is not None else None
        hop = "jump_host" if (host, port) == self._jump_host else "device"
        legacy = legacy_algorithms_of(self._transport_id, algorithms)
        # True, False, or None when the transport could not classify the key.
        weak_host_key = getattr(algorithms, "weak_host_key", None)
        by_inventory = self._inventory_legacy[hop]
        entry = {
            "device_id": device_id,
            "device_name": self._device_name,
            "hop": hop,
            "host": host,
            "port": port,
            "transport": self._transport_id,
            "kex": kex,
            "post_quantum_kex": is_post_quantum_kex(kex),
            "host_key": algorithms.host_key,
            "cipher": algorithms.cipher,
            "mac": algorithms.mac,
            "legacy_algorithms": legacy,
            "weak_host_key": weak_host_key,
            "legacy_allowed_by_inventory": by_inventory,
            # Nothing legacy agreed on and a strong host key: the hop would
            # have connected the same way without its inventory flag. Only when
            # the transport's lists are known: without them "nothing legacy"
            # is not known either, and advising to remove a flag the device
            # needs would break its next connection.
            "legacy_flag_unneeded": by_inventory
            and not legacy
            # Known to be strong: an unclassified key may be a weak one.
            and weak_host_key is False
            and _algorithm_lists(self._transport_id) is not None,
        }
        if legacy or entry["legacy_flag_unneeded"]:
            context = self._log_context
            # The step's context, bound again: netmiko calls from an executor thread.
            with bind_log_context(
                run_id=context.run_id,
                step_id=context.step_id,
                step_run_id=context.step_run_id,
                device_id=device_id or context.device_id,
            ):
                if legacy:
                    logger.warning(
                        "SSH hop %s:%s of %s agreed on legacy algorithms %s (allow_legacy_ssh)",
                        host,
                        port,
                        self._device_name,
                        legacy,
                    )
                else:
                    logger.warning(
                        "SSH hop %s:%s of %s is allowed legacy SSH by the inventory "
                        "(access_config.%s.allow_legacy_ssh) but agreed only on secure "
                        "algorithms and presented a strong host key; the flag is probably "
                        "no longer needed and can be removed",
                        host,
                        port,
                        self._device_name,
                        "jump_host" if hop == "jump_host" else "ssh",
                    )
        with _lock:
            if legacy:
                record.legacy_used = True
            if entry["legacy_flag_unneeded"]:
                record.flag_unneeded = True
            if entry in record.entries:
                return
            if len(record.entries) < _MAX_RECORDED:
                record.entries.append(entry)
            else:
                record.truncated = True

    def record_connection(self, host: str, port: int, connection: Any) -> None:
        """Record what asyncssh ``connection`` to ``host:port`` agreed on. Never raises.

        asyncssh keeps both sides' KEXINIT messages for the exchange hash; the
        SDK works the agreed algorithms out from them, as the asyncssh
        transport does.
        """
        if self._record is None:
            return
        try:
            algorithms = SshAlgorithms.from_kexinit(
                connection._client_kexinit, connection._server_kexinit
            )
            algorithms = _with_host_key_strength(algorithms, connection)
        except Exception:
            logger.debug(
                "could not read what the SSH connection to %s:%s agreed on",
                host,
                port,
                exc_info=True,
            )
            return
        self.record(host, port, algorithms)
