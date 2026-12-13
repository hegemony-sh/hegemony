# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SSH host-key checks for the worker's SSH connections.

Before the shell transport (``services.open_shell``) dials a device or its
jump host, it asks the internal API which keys the run's organization trusts
for that host and port (:mod:`apps.api.services.ssh_host_keys`) and connects
accordingly:

- a trusted key exists: asyncssh accepts only the trusted keys. Any other key
  fails the connection during key exchange, before a password or key is sent.
- ``accept_new`` and no key yet (trust on first use): fetch the key the host
  presents without logging in, record it through the API, then log in
  accepting only that key. The record is atomic in the API: if another step
  recorded a different key in the meantime, this one is refused before any
  credential is sent. A host that then rejects the login keeps its recorded
  key, so the next attempt is checked against it.
- ``strict`` and no key: refuse without dialling.
- an exempt host (an admin let its key change, such as a lab's): as on first
  contact, in any mode but ``off``. The API stores the key the host presents
  in place of the host's earlier keys and says so, and the step reports the
  change on the run's Events tab (:func:`change_events`).
- ``off``: connect without a check.

A key that does not match is reported to the API, which audits it, and the
step fails with a :class:`HostKeyNotTrustedError` naming the host, the trusted
fingerprints and what an admin does about it. The checks need the step run
the connection belongs to: outside a step there is no organization to ask,
so the connection is refused.

Each refused host is also kept for the step that refused it (by host and
port, with how many of its connections were refused), and ``execute_step``
puts one event per host on the run's Events tab once the step ends
(:func:`step_events`), as it does for each exempt host whose key changed. A handler may fold a refused connection into a
per-device result the run's events never show, so without these events
the reason could be found only in the step's artifacts.

The network-CLI transports (netmiko, asyncssh, scrapli, behind
``services.connect``, and napalm, behind ``services.open_napalm``) live in the step-plugin wheels. They run the same
checks through :class:`StepHostKeyVerifier`, the step SDK's
``HostKeyVerifier``: they ask it for each hop's keys, have it record a key on
first contact, and report a mismatch to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import threading
from dataclasses import dataclass, field, replace
from typing import Any

import asyncssh
import httpx

from hegemony_step_sdk import HostKeyRejectedError
from packages.core.settings import get_settings

from .step_run_context import StepRunBinding, current_step_run

logger = logging.getLogger(__name__)

MODE_ACCEPT_NEW = "accept_new"
MODE_STRICT = "strict"
MODE_OFF = "off"
_MODES = frozenset({MODE_ACCEPT_NEW, MODE_STRICT, MODE_OFF})

_TIMEOUT_SECONDS = 15.0
#: How long a refused connection may spend fetching the key the host presents,
#: so the report names it. Best effort: the refusal stands either way.
_PRESENTED_KEY_TIMEOUT_SECONDS = 5.0

#: Hosts one step keeps refusals of. A step that dials many devices whose keys
#: all changed keeps the first ones and counts the rest.
_MAX_RECORDED_HOSTS = 1000
#: Refused hosts that get an event of their own; the rest share one.
_REPORTED_HOSTS = 10
#: Hosts the shared event names.
_NAMED_HOSTS = 20

#: The milestone of a refused host's run event.
REFUSAL_MILESTONE = "host_key_refused"
#: The milestone of the run event of an exempt host whose key changed.
CHANGE_MILESTONE = "host_key_changed"


class HostKeyNotTrustedError(HostKeyRejectedError):
    """The host's SSH key is not one its organization trusts; nothing was sent to it."""


# ---------------------------------------------------------------------------
# What a step refused
# ---------------------------------------------------------------------------


@dataclass
class HostKeyRefusal:
    """One host a step refused for its SSH host key, and how many of its connections."""

    host: str
    port: int
    #: The message the first refused connection failed with.
    detail: str
    trusted_fingerprints: tuple[str, ...] = ()
    #: The key the host presented, when it was fetched.
    presented_fingerprint: str | None = None
    connections: int = 1


@dataclass
class HostKeyChange:
    """An exempt host whose key a step stored in place of its earlier keys."""

    host: str
    port: int
    fingerprint: str
    #: The fingerprints the new key replaced.
    replaced: tuple[str, ...] = ()


@dataclass
class _StepRefusals:
    """One step's refused hosts, in the order first refused, and its changed keys."""

    hosts: dict[tuple[str, int], HostKeyRefusal] = field(default_factory=dict)
    #: Hosts refused after the cap, so not kept.
    more_hosts: set[tuple[str, int]] = field(default_factory=set)
    changes: dict[tuple[str, int], HostKeyChange] = field(default_factory=dict)
    more_changes: set[tuple[str, int]] = field(default_factory=set)


#: Each running step's refusals, by the attempt's key. Kept by the step run,
#: not in a contextvar: netmiko calls the verifier on behalf of an executor
#: thread, which does not see the step's context, and every refusal knows the
#: step run it was made for.
_step_refusals: dict[str, _StepRefusals] = {}
_refusals_lock = threading.Lock()


def begin_step_refusal_recording(bound: StepRunBinding) -> None:
    """Keep the hosts the step run ``bound`` refuses from now on."""
    with _refusals_lock:
        _step_refusals[bound.cancellation_key] = _StepRefusals()


def current_step_refusals(bound: StepRunBinding) -> tuple[list[HostKeyRefusal], int]:
    """The hosts ``bound`` refused, first refused first, and how many more were not kept."""
    with _refusals_lock:
        record = _step_refusals.get(bound.cancellation_key)
        if record is None:
            return [], 0
        return [replace(refusal) for refusal in record.hosts.values()], len(record.more_hosts)


def current_step_changes(bound: StepRunBinding) -> tuple[list[HostKeyChange], int]:
    """The exempt hosts whose key ``bound`` replaced, and how many more were not kept."""
    with _refusals_lock:
        record = _step_refusals.get(bound.cancellation_key)
        if record is None:
            return [], 0
        return [replace(change) for change in record.changes.values()], len(record.more_changes)


def end_step_refusal_recording(bound: StepRunBinding) -> None:
    """Stop keeping what ``bound`` refuses, and drop what it kept."""
    with _refusals_lock:
        _step_refusals.pop(bound.cancellation_key, None)


def _same_host(host: str) -> str:
    """``host`` as the API stores keys under it, so two spellings of one host count once.

    The API's ``normalize_host`` (``apps.api.services.ssh_host_keys``) without
    its checks: devices may name one jump host ``DIND`` and ``dind.``.
    """
    value = host.strip().lower()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.rstrip(".")
    with contextlib.suppress(ValueError):
        value = str(ipaddress.ip_address(value))
    return value


def _note_refusal(
    bound: StepRunBinding | None,
    host: str,
    port: int,
    detail: str,
    *,
    trusted: tuple[str, ...] = (),
    presented: str | None = None,
) -> None:
    """Count a refused connection to ``host:port`` for the step that made it."""
    if bound is None:
        return
    with _refusals_lock:
        record = _step_refusals.get(bound.cancellation_key)
        if record is None:
            return
        target = (_same_host(host), port)
        known = record.hosts.get(target)
        if known is not None:
            known.connections += 1
        elif len(record.hosts) < _MAX_RECORDED_HOSTS:
            record.hosts[target] = HostKeyRefusal(
                host=host,
                port=port,
                detail=detail,
                trusted_fingerprints=trusted,
                presented_fingerprint=presented,
            )
        else:
            record.more_hosts.add(target)


def _note_change(
    bound: StepRunBinding, host: str, port: int, fingerprint: str, replaced: tuple[str, ...]
) -> None:
    """Keep that the step replaced the key of exempt ``host:port``; the latest change wins."""
    with _refusals_lock:
        record = _step_refusals.get(bound.cancellation_key)
        if record is None:
            return
        target = (_same_host(host), port)
        change = HostKeyChange(host=host, port=port, fingerprint=fingerprint, replaced=replaced)
        if target in record.changes or len(record.changes) < _MAX_RECORDED_HOSTS:
            record.changes[target] = change
        else:
            record.more_changes.add(target)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def refusal_events(
    refusals: list[HostKeyRefusal], more_hosts: int = 0
) -> list[tuple[str, dict[str, Any]]]:
    """The run events that say which hosts a step refused: ``(message, attrs)`` each.

    One event per host, with the message its connections failed with, for the
    first hosts; one more event names the rest.
    """
    events: list[tuple[str, dict[str, Any]]] = []
    for refusal in refusals[:_REPORTED_HOSTS]:
        target = f"{refusal.host}:{refusal.port}"
        events.append(
            (
                f"SSH host key check refused {target} "
                f"({_plural(refusal.connections, 'connection')}): {refusal.detail}",
                {
                    "milestone": REFUSAL_MILESTONE,
                    "host": refusal.host,
                    "port": refusal.port,
                    "connections": refusal.connections,
                    "trusted_fingerprints": list(refusal.trusted_fingerprints),
                    "presented_fingerprint": refusal.presented_fingerprint,
                },
            )
        )
    rest = refusals[_REPORTED_HOSTS:]
    if rest or more_hosts:
        named = [f"{refusal.host}:{refusal.port}" for refusal in rest[:_NAMED_HOSTS]]
        unnamed = len(rest) - len(named) + more_hosts
        if unnamed:
            named.append(f"+{unnamed} more")
        total = len(rest) + more_hosts
        events.append(
            (
                f"SSH host key check refused {_plural(total, 'more host')}: {', '.join(named)}.",
                {
                    "milestone": REFUSAL_MILESTONE,
                    "hosts": [f"{refusal.host}:{refusal.port}" for refusal in rest[:_NAMED_HOSTS]],
                    "more_hosts": total,
                },
            )
        )
    return events


def change_events(
    changes: list[HostKeyChange], more_hosts: int = 0
) -> list[tuple[str, dict[str, Any]]]:
    """The run events that say which exempt hosts' keys a step replaced: ``(message, attrs)``.

    One event per host for the first hosts; one more event names the rest.
    """
    events: list[tuple[str, dict[str, Any]]] = []
    for change in changes[:_REPORTED_HOSTS]:
        target = f"{change.host}:{change.port}"
        was = ", ".join(change.replaced) or "no key"
        events.append(
            (
                f"SSH host key of {target} changed, and was accepted because the host is "
                f"exempt from the key check: now {change.fingerprint}, was {was}.",
                {
                    "milestone": CHANGE_MILESTONE,
                    "host": change.host,
                    "port": change.port,
                    "fingerprint": change.fingerprint,
                    "replaced_fingerprints": list(change.replaced),
                },
            )
        )
    rest = changes[_REPORTED_HOSTS:]
    if rest or more_hosts:
        named = [f"{change.host}:{change.port}" for change in rest[:_NAMED_HOSTS]]
        unnamed = len(rest) - len(named) + more_hosts
        if unnamed:
            named.append(f"+{unnamed} more")
        total = len(rest) + more_hosts
        events.append(
            (
                f"SSH host key changed on {_plural(total, 'more exempt host')}, and was "
                f"accepted: {', '.join(named)}.",
                {
                    "milestone": CHANGE_MILESTONE,
                    "hosts": [f"{change.host}:{change.port}" for change in rest[:_NAMED_HOSTS]],
                    "more_hosts": total,
                },
            )
        )
    return events


def step_events(bound: StepRunBinding) -> list[tuple[str, dict[str, Any]]]:
    """Every host key event of the step ``bound``: changed exempt hosts, then refused hosts."""
    changes, more_changes = current_step_changes(bound)
    refusals, more_refusals = current_step_refusals(bound)
    return change_events(changes, more_changes) + refusal_events(refusals, more_refusals)


@dataclass(frozen=True)
class HostKeyTrust:
    """How to check one host: the organization's mode and the keys it trusts there."""

    host: str
    port: int
    mode: str
    #: OpenSSH public key lines (``<type> <base64>``) and their fingerprints.
    keys: tuple[str, ...] = ()
    fingerprints: tuple[str, ...] = ()
    #: The host may change its key: any key is accepted, then recorded.
    exempt: bool = False

    @property
    def learns(self) -> bool:
        """First contact under ``accept_new``, or an exempt host: any key is accepted,
        then recorded."""
        if self.mode == MODE_OFF:
            return False
        return self.exempt or (self.mode == MODE_ACCEPT_NEW and not self.keys)

    @property
    def verifies(self) -> bool:
        """The connection accepts only the trusted keys."""
        return self.mode != MODE_OFF and not self.exempt and bool(self.keys)

    def trusted_keys(self) -> list[asyncssh.SSHKey]:
        """The trusted keys, imported."""
        try:
            return [asyncssh.import_public_key(line) for line in self.keys]
        except (asyncssh.KeyImportError, ValueError) as exc:
            raise RuntimeError(
                f"a trusted SSH host key of {self.host}:{self.port} cannot be read: {exc}"
            ) from exc

    def known_hosts(self) -> tuple[list[asyncssh.SSHKey], list[Any], list[Any]] | None:
        """asyncssh's ``known_hosts`` argument: the trusted keys, or None for no check.

        With a list, asyncssh offers the server only the trusted keys' algorithms
        and fails the key exchange on any other key (``HostKeyNotVerifiable``).
        """
        if not self.verifies:
            return None
        return (self.trusted_keys(), [], [])


def _bound_step() -> StepRunBinding:
    bound = current_step_run()
    if bound is None:
        raise RuntimeError(
            "SSH host keys are checked against the run's organization, and no step is "
            "running here; refusing to connect unchecked"
        )
    return bound


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or f"HTTP {response.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    return str(detail) if detail else f"HTTP {response.status_code}"


async def _call(operation: str, bound: StepRunBinding, body: dict[str, Any]) -> dict[str, Any]:
    """POST ``operation`` for the bound step; a 409 is a refused key."""
    from .api_utils import internal_auth

    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.api_base_url.rstrip("/"),
            auth=internal_auth(),
            timeout=_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                f"/internal/runs/{bound.run_id}/ssh-host-keys/{operation}",
                json={"step_run_id": bound.step_run_id, **body},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"the API could not be reached to check SSH host keys: {str(exc) or type(exc).__name__}"
        ) from exc
    if response.status_code == 200:
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                "the SSH host-key check answered with something other than JSON"
            ) from exc
        if not isinstance(payload, dict):
            raise RuntimeError(
                "the SSH host-key check answered with something other than an object"
            )
        return payload
    detail = _detail(response)
    if response.status_code == 409 and operation == "learn":
        raise HostKeyNotTrustedError(detail)
    raise RuntimeError(f"the SSH host-key check refused the {operation}: {detail}")


async def fetch_trust(host: str, port: int, *, bound: StepRunBinding | None = None) -> HostKeyTrust:
    """The run organization's mode and trusted keys for ``host:port``.

    ``bound`` is the step run to ask for; by default the one running here.

    Raises:
        HostKeyNotTrustedError: ``strict`` and no trusted key for the host.
        RuntimeError: no step is running, or the API cannot answer.
    """
    if bound is None:
        bound = _bound_step()
    payload = await _call("trust", bound, {"host": host, "port": port})
    mode = payload.get("mode")
    if mode not in _MODES:
        raise RuntimeError(f"the SSH host-key check answered an unknown mode {mode!r}")
    entries = payload.get("keys") or []
    keys = tuple(str(entry.get("public_key")) for entry in entries if isinstance(entry, dict))
    fingerprints = tuple(
        str(entry.get("fingerprint")) for entry in entries if isinstance(entry, dict)
    )
    trust = HostKeyTrust(
        host=host,
        port=port,
        mode=mode,
        keys=keys,
        fingerprints=fingerprints,
        exempt=payload.get("exempt") is True,
    )
    if mode == MODE_STRICT and not keys and not trust.exempt:
        detail = (
            f"no SSH host key of {host}:{port} is trusted, and the organization connects only "
            "to hosts with a trusted key (strict). An organization admin pins the host's key "
            "(POST /ssh-host-keys)."
        )
        _note_refusal(bound, host, port, detail)
        raise HostKeyNotTrustedError(detail)
    return trust


def _openssh_line(key: asyncssh.SSHKey) -> str:
    """``<type> <base64>`` of a key, without the comment."""
    return " ".join(key.export_public_key("openssh").decode("ascii").split()[:2])


async def learn_before_login(
    trust: HostKeyTrust,
    *,
    tunnel: asyncssh.SSHClientConnection | None = None,
    timeout: float,
    allow_legacy: bool = False,
    stall_seconds: float | None = None,
    retry_seconds: float = 0.0,
    deadline: float | None = None,
) -> HostKeyTrust:
    """On first contact or for an exempt host, record the host's key before any
    credential is sent.

    Fetches the key the host presents (key exchange only, no login), records
    it through the API, and returns a trust holding that key alone, so the
    login that follows accepts only the key just recorded. A trust that is not
    a first contact or an exempt host is returned unchanged.

    The key exchange uses the step SDK's SSH policy, and a weak or small key
    is refused before it is recorded, unless ``allow_legacy`` (the step's
    explicit opt-in for older hosts).

    With ``stall_seconds``, a key exchange still unfinished that long after
    the TCP connection opened is given up with ``HandshakeStalled`` (see
    ``ssh_handshake.HandshakeWatch``; ``retry_seconds`` and ``deadline`` as
    there), so the caller can try a new connection.

    Raises:
        HostKeyNotTrustedError: another key was recorded for the host meanwhile,
            or the organization stopped learning keys.
        RuntimeError: the host presented no key, or the API cannot record it.
        ValueError: the host's key is weak or too small for the SSH policy.
        OSError / asyncssh.Error / TimeoutError: the host cannot be reached.
        HandshakeStalled: the key exchange stalled (with ``stall_seconds``).
    """
    if not trust.learns:
        return trust
    from hegemony_step_sdk.ssh import validate_ssh_public_key

    from .ssh_handshake import HandshakeWatch
    from .ssh_policy import asyncssh_algorithms

    algorithms = asyncssh_algorithms(allow_legacy)
    watch = HandshakeWatch(stall_seconds, retry_seconds, deadline)
    watched = watch.wrap({})
    key = await watch.run(
        asyncssh.get_server_host_key(
            trust.host,
            trust.port,
            tunnel=tunnel if tunnel is not None else (),
            kex_algs=algorithms["kex_algs"],
            server_host_key_algs=algorithms["server_host_key_algs"],
            options=asyncssh.SSHClientConnectionOptions(**watched) if watched else None,
        ),
        timeout=timeout,
        host=f"{trust.host}:{trust.port}",
    )
    if key is None:
        raise RuntimeError(
            f"{trust.host}:{trust.port} completed its key exchange without a host key "
            "(GSS), so there is no key to trust"
        )
    if not allow_legacy:
        try:
            validate_ssh_public_key(_openssh_line(key))
        except ValueError as exc:
            raise ValueError(
                f"the SSH host key of {trust.host}:{trust.port} is not recorded: {exc}"
            ) from exc
    return await _record(trust, key, _bound_step())


async def _record(trust: HostKeyTrust, key: asyncssh.SSHKey, bound: StepRunBinding) -> HostKeyTrust:
    """Record ``key`` as the first key of ``trust.host``, or as the new key of an
    exempt host; a trust holding that key alone.

    Raises:
        HostKeyNotTrustedError: another key was recorded for the host meanwhile,
            or the organization stopped learning keys.
    """
    line = _openssh_line(key)
    fingerprint = key.get_fingerprint("sha256")
    try:
        payload = await _call(
            "learn", bound, {"host": trust.host, "port": trust.port, "public_key": line}
        )
    except HostKeyNotTrustedError as exc:
        _note_refusal(bound, trust.host, trust.port, str(exc), presented=fingerprint)
        raise
    status = payload.get("status")
    if status == "learned":
        logger.info(
            "Trusting the SSH host key of %s:%d on first contact (%s)",
            trust.host,
            trust.port,
            fingerprint,
        )
    elif status == "changed":
        replaced = tuple(str(value) for value in payload.get("replaced") or ())
        logger.warning(
            "The SSH host key of exempt host %s:%d changed; trusting %s in place of %s",
            trust.host,
            trust.port,
            fingerprint,
            ", ".join(replaced) or "no key",
        )
        _note_change(bound, trust.host, trust.port, fingerprint, replaced)
    # The login that follows accepts only this key, checked as a trusted key.
    return replace(trust, keys=(line,), fingerprints=(fingerprint,), exempt=False)


async def presented_key(
    trust: HostKeyTrust,
    *,
    tunnel: asyncssh.SSHClientConnection | None = None,
    same_type: bool = True,
) -> asyncssh.SSHKey | None:
    """The key ``trust.host`` presents now, fetched without logging in; None on failure.

    ``same_type`` asks for a key of the trusted keys' types, which is what a
    host that failed the check presented.
    """
    algorithms: list[str] = []
    if same_type:
        with contextlib.suppress(RuntimeError):
            for key in trust.trusted_keys():
                algorithms.extend(alg.decode("ascii") for alg in key.sig_algorithms)
    try:
        return await asyncio.wait_for(
            asyncssh.get_server_host_key(
                trust.host,
                trust.port,
                tunnel=tunnel if tunnel is not None else (),
                server_host_key_algs=algorithms or (),
            ),
            timeout=_PRESENTED_KEY_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - the report is best effort
        logger.debug(
            "could not fetch the SSH host key of %s:%d", trust.host, trust.port, exc_info=True
        )
        return None


async def refuse(
    trust: HostKeyTrust,
    presented: asyncssh.SSHKey | None,
    *,
    bound: StepRunBinding | None = None,
) -> HostKeyNotTrustedError:
    """Report a host whose key did not match; returns the error the step fails with."""
    if bound is None:
        bound = current_step_run()
    fingerprint = presented.get_fingerprint("sha256") if presented is not None else None
    logger.warning(
        "Refusing %s:%d: its SSH host key %s is not trusted (trusted: %s)",
        trust.host,
        trust.port,
        fingerprint or "(not fetched)",
        ", ".join(trust.fingerprints),
    )
    fallback = (
        f"The SSH host key of {trust.host}:{trust.port} does not match the trusted key "
        f"({', '.join(trust.fingerprints)})."
    )
    if fingerprint:
        fallback += f" The host presented {fingerprint}."
    try:
        payload = await _call(
            "mismatch",
            bound or _bound_step(),
            {
                "host": trust.host,
                "port": trust.port,
                "presented_key": _openssh_line(presented) if presented is not None else None,
            },
        )
        detail = str(payload.get("detail") or "")
    except asyncio.CancelledError:
        # The step is cancelled while reporting: it still says which host it refused.
        _note_refusal(
            bound,
            trust.host,
            trust.port,
            fallback,
            trusted=trust.fingerprints,
            presented=fingerprint,
        )
        raise
    except Exception:  # noqa: BLE001 - the refusal stands without the report
        logger.warning(
            "could not report the refused SSH host key of %s:%d",
            trust.host,
            trust.port,
            exc_info=True,
        )
        detail = ""
    detail = detail or fallback
    _note_refusal(
        bound, trust.host, trust.port, detail, trusted=trust.fingerprints, presented=fingerprint
    )
    return HostKeyNotTrustedError(detail)


async def check_refusal(
    trust: HostKeyTrust,
    exc: BaseException,
    *,
    tunnel: asyncssh.SSHClientConnection | None = None,
) -> HostKeyNotTrustedError | None:
    """The error to fail with when ``exc`` was the host failing its key check, else None.

    ``HostKeyNotVerifiable`` is a key of a trusted type that did not match. A
    key exchange that found no common host key algorithm is a mismatch too
    when the host now presents a key of another type.
    """
    if not trust.verifies:
        return None
    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return await refuse(trust, await presented_key(trust, tunnel=tunnel))
    if isinstance(exc, asyncssh.KeyExchangeFailed):
        presented = await presented_key(trust, tunnel=tunnel, same_type=False)
        if presented is None or presented.get_fingerprint("sha256") in trust.fingerprints:
            return None
        return await refuse(trust, presented)
    return None


class StepHostKeyVerifier:
    """The step SDK's ``HostKeyVerifier``, for the network-CLI transports.

    ``services.connect`` builds one per connection and hands it to transports
    that advertise ``supports_host_key_verifier`` (netmiko, asyncssh,
    scrapli, napalm). The transport asks it before it dials each hop, the jump host
    first, and it answers from the same mode and trusted keys as the shell
    transport's check. It keeps the step run it was built for: netmiko calls
    it on behalf of an executor thread, where no step is bound.

    Raises (on construction):
        RuntimeError: no step is running here.
    """

    def __init__(self, bound: StepRunBinding | None = None) -> None:
        self._bound = bound if bound is not None else _bound_step()
        self._trust: dict[tuple[str, int], HostKeyTrust] = {}

    def _trust_for(self, host: str, port: int, mode: str) -> HostKeyTrust:
        return self._trust.get((host, port)) or HostKeyTrust(host=host, port=port, mode=mode)

    async def trusted_keys(self, host: str, port: int) -> tuple[str, ...] | None:
        """The keys ``host:port`` may present; empty on first contact and for an exempt
        host (the transport then records the key it presents), None when off."""
        trust = await fetch_trust(host, port, bound=self._bound)
        self._trust[(host, port)] = trust
        if trust.mode == MODE_OFF:
            return None
        return () if trust.exempt else trust.keys

    async def learn(self, host: str, port: int, presented_key: str) -> None:
        """Record the key ``host:port`` presented on first contact, or as an exempt
        host's new key, before any login."""
        try:
            key = asyncssh.import_public_key(presented_key)
        except (asyncssh.KeyImportError, ValueError) as exc:
            detail = f"{host}:{port} presented an SSH host key that cannot be read: {exc}"
            _note_refusal(self._bound, host, port, detail)
            raise HostKeyNotTrustedError(detail) from exc
        trust = self._trust_for(host, port, MODE_ACCEPT_NEW)
        self._trust[(host, port)] = await _record(trust, key, self._bound)

    async def rejected(
        self, host: str, port: int, presented_key: str | None
    ) -> HostKeyNotTrustedError:
        """Report that ``host:port`` presented an untrusted key; the error to raise."""
        presented = None
        if presented_key:
            with contextlib.suppress(asyncssh.KeyImportError, ValueError):
                presented = asyncssh.import_public_key(presented_key)
        return await refuse(self._trust_for(host, port, MODE_STRICT), presented, bound=self._bound)
