# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Apply the step SDK's SSH policy to the worker's own asyncssh connections.

The policy itself (which algorithms and keys are weak, the legacy opt-in) is
the SDK's public contract, ``hegemony_step_sdk.ssh``. This module only maps it
onto asyncssh's options for the connections the worker opens itself: shell and
NETCONF sessions (:mod:`apps.worker.shell_transport`) and the host-key fetch
on first contact (:mod:`apps.worker.host_key_trust`).

The built-in device transports do the same mapping with their own internal
package, ``hegemony-transport-support``. That package promises no stable API,
so the platform keeps this copy and must not import it
(``tests/core/test_no_transport_support_import.py``). A test compares the
algorithm lists of the two copies so they cannot drift apart unnoticed
(``tests/worker/test_ssh_policy.py``).
"""

from __future__ import annotations

import base64
import hashlib
import logging
from typing import Any, cast

import asyncssh

from hegemony_step_sdk.ssh import algorithm_policy, validate_ssh_public_key

logger = logging.getLogger(__name__)


def _plain_host_key_algorithm(name: str) -> bool:
    """Host trust stores plain keys: no certificates, X.509 or security-key types."""
    return not (
        name.endswith("-cert-v01@openssh.com") or name.startswith(("x509v3-", "sk-", "webauthn-"))
    )


def validate_client_key(keypair: Any) -> None:
    """Validate a login identity's keys, including certificate subject and signing keys.

    OpenSSH certificates are checked for both the user key and the signing
    (certificate authority) key; X.509 identities for the key of every
    certificate in the chain they present.

    Raises:
        ValueError: a key is weak or too small for the SSH policy, or the
            identity cannot be read.
    """
    data = keypair.public_data
    size = int.from_bytes(data[:4], "big")
    algorithm = data[4 : 4 + size].decode("ascii")
    keys: list[Any]
    if algorithm.startswith("x509v3-"):
        keys = [asyncssh.import_certificate(der).key for der in _x509_chain(data, 4 + size)]
    elif algorithm.endswith("-cert-v01@openssh.com"):
        # asyncssh types the result as its base certificate class, which has
        # no signing key; an OpenSSH certificate does.
        certificate = cast(
            Any, asyncssh.import_certificate(algorithm + " " + base64.b64encode(data).decode())
        )
        keys = [certificate.key, certificate.signing_key]
    else:
        keys = [asyncssh.import_public_key(algorithm + " " + base64.b64encode(data).decode())]
    for key in keys:
        validate_ssh_public_key(
            key.export_public_key("openssh").decode("ascii"), allow_security_keys=True
        )


def _x509_chain(data: bytes, offset: int) -> list[bytes]:
    """DER certificates of an X.509 public key blob (RFC 6187), after its algorithm name."""
    if offset + 4 > len(data):
        raise ValueError("truncated X.509 certificate chain")
    count = int.from_bytes(data[offset : offset + 4], "big")
    offset += 4
    certificates = []
    for _ in range(count):
        size = int.from_bytes(data[offset : offset + 4], "big")
        certificate = data[offset + 4 : offset + 4 + size]
        if offset + 4 > len(data) or len(certificate) != size:
            raise ValueError("truncated X.509 certificate chain")
        certificates.append(certificate)
        offset += 4 + size
    if not certificates:
        raise ValueError("empty X.509 certificate chain")
    return certificates


def _identity_label(keypair: Any) -> str:
    """Algorithm, SHA-256 fingerprint and comment of a login identity, for logs."""
    data = keypair.public_data
    kind = data[4 : 4 + int.from_bytes(data[:4], "big")].decode("ascii", "replace")
    digest = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
    label = f"{kind} SHA256:{digest}"
    get_comment = getattr(keypair, "get_comment", None)
    comment = get_comment() if callable(get_comment) else None
    return f"{label} ({comment})" if comment else label


def asyncssh_algorithms(allow_legacy: bool = False) -> dict[str, Any]:
    """asyncssh's own algorithm lists, without weak ones unless legacy is allowed.

    Keyed by asyncssh's connection option names (``kex_algs``,
    ``encryption_algs``, ``mac_algs``, ``signature_algs``,
    ``server_host_key_algs``).

    Raises:
        ValueError: asyncssh has no algorithm left of some kind.
    """
    # These options objects only enumerate the library's lists; they never connect.
    defaults = asyncssh.SSHClientConnectionOptions(config=None)
    implemented = asyncssh.SSHClientConnectionOptions(
        config=None, kex_algs="*", encryption_algs="*", mac_algs="*", signature_algs="*"
    )
    policy: dict[str, Any] = {}
    for name, kind in (
        ("kex_algs", "kex"),
        ("encryption_algs", "cipher"),
        ("mac_algs", "mac"),
        ("signature_algs", "signature"),
    ):
        policy[name] = algorithm_policy(
            kind,
            (alg.decode("ascii") for alg in getattr(defaults, name)),
            (alg.decode("ascii") for alg in getattr(implemented, name)),
            allow_legacy,
        )
    # asyncssh accepts X.509 signatures only with X.509 trust anchors, which
    # the worker never configures (host trust uses plain keys). With PyOpenSSL
    # installed its defaults still list them, so drop them here.
    policy["signature_algs"] = tuple(
        alg for alg in policy["signature_algs"] if not alg.startswith("x509v3-")
    )
    policy["server_host_key_algs"] = tuple(
        alg for alg in policy["signature_algs"] if _plain_host_key_algorithm(alg)
    )
    for name, algorithms in policy.items():
        if not algorithms:
            raise ValueError(f"the SSH library has no supported {name} for this policy")
    return policy


def asyncssh_algorithm_lists(allow_legacy: bool = False) -> dict[str, tuple[str, ...]]:
    """What a worker asyncssh connection offers, by kind (``SSH_ALGORITHM_KINDS``), in order.

    The same lists :func:`asyncssh_algorithms` gives a connection, named the
    way ``SshAlgorithms`` names what a connection agreed on, so the evidence
    and the docs can show the exact effect of the legacy opt-in.
    """
    policy = asyncssh_algorithms(allow_legacy)
    return {
        "kex": tuple(policy["kex_algs"]),
        "host_key": tuple(policy["server_host_key_algs"]),
        "cipher": tuple(policy["encryption_algs"]),
        "mac": tuple(policy["mac_algs"]),
    }


def asyncssh_security_options(
    keys: tuple[str, ...] | None, allow_legacy: bool = False
) -> dict[str, Any]:
    """asyncssh connect options that check strength before authentication.

    ``keys`` are the host's trusted public keys (OpenSSH lines); ``None``
    switches the identity check off, and the presented key is then checked for
    strength only. The options carry a ``client_factory`` whose client refuses
    a weak host key and skips weak login identities, unless ``allow_legacy``.

    Raises:
        ValueError: the trusted keys work only with algorithms the policy
            refuses, or asyncssh has no algorithm left of some kind.
    """
    options = asyncssh_algorithms(allow_legacy)
    parsed = [asyncssh.import_public_key(line) for line in keys] if keys is not None else None
    if parsed is not None:
        accepted = {alg.decode("ascii") for key in parsed for alg in key.sig_algorithms}
        options["server_host_key_algs"] = tuple(
            alg for alg in options["server_host_key_algs"] if alg in accepted
        )
        if not options["server_host_key_algs"]:
            raise ValueError("trusted SSH keys require allow_legacy_ssh or a host-key upgrade")

    class PolicyClient(asyncssh.SSHClient):
        def connection_made(self, conn: Any) -> None:
            """Filter each selected identity before asyncssh can send a key offer.

            asyncssh's owner callback runs only after agent/default identities.
            Wrap the per-connection selection method to cover those identities,
            PKCS#11 keys, and certificate retries without changing global state.
            """
            if allow_legacy:
                return
            select_key = getattr(conn, "public_key_auth_requested", None)
            if not callable(select_key):
                raise RuntimeError("this AsyncSSH version cannot enforce client-key strength")

            async def select_secure_key() -> Any:
                """Skip rejected identities and let other keys or passwords proceed."""
                while (keypair := await select_key()) is not None:
                    try:
                        validate_client_key(keypair)
                    except ValueError as exc:
                        logger.warning(
                            "Skipping SSH login identity %s: %s", _identity_label(keypair), exc
                        )
                        continue
                    return keypair
                return None

            conn.public_key_auth_requested = select_secure_key

        def validate_host_public_key(self, host: str, addr: str, port: int, key: Any) -> bool:
            """Check key strength before matching the host's trusted identities."""
            if not allow_legacy:
                # Raises with the SDK's "rejected by secure policy" phrase, which
                # shell_transport._policy_refusal tells apart from a key change.
                validate_ssh_public_key(key.export_public_key("openssh").decode("ascii"))
            return parsed is None or key in parsed

    # An empty known_hosts list delegates to the callback; None would bypass it.
    options.update(known_hosts=([], [], []), client_factory=PolicyClient)
    return options
