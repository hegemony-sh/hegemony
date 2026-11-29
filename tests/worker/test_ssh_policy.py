# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's own mapping of the SDK's SSH policy onto asyncssh.

``apps.worker.ssh_policy`` is the platform's copy of what the built-in device
transports keep in their internal ``hegemony-transport-support`` package. The
first tests compare the two, so a policy change in one that is not made in the
other fails here. The rest check the client the options carry: it refuses a
weak host key and skips weak login identities. Real servers are dialled
through it in ``test_connect_host_keys.py`` and ``test_host_key_trust.py``.
"""

from __future__ import annotations

import logging
from typing import Any

import asyncssh
import pytest

from apps.worker import ssh_policy
from apps.worker.shell_transport import _policy_refusal


def _line(key: asyncssh.SSHKey) -> str:
    return key.export_public_key("openssh").decode("ascii").strip()


@pytest.mark.parametrize("legacy", [False, True])
def test_algorithm_lists_match_the_device_transports(legacy):
    """Both copies offer the same algorithms, in the same order.

    transport-support is only a dev dependency of the platform: this test is
    the one place allowed to import it.
    """
    support = pytest.importorskip("hegemony_transport_support.ssh")
    assert ssh_policy.asyncssh_algorithms(legacy) == support.asyncssh_algorithms(asyncssh, legacy)
    assert ssh_policy.asyncssh_algorithm_lists(legacy) == support.asyncssh_algorithm_lists(
        asyncssh, legacy
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("trusted", [None, "ssh-ed25519", "ssh-rsa"])
def test_security_options_match_the_device_transports(legacy, trusted):
    """With and without trusted keys, both copies give asyncssh the same options."""
    support = pytest.importorskip("hegemony_transport_support.ssh")
    keys = None if trusted is None else (_line(asyncssh.generate_private_key(trusted)),)
    ours = ssh_policy.asyncssh_security_options(keys, legacy)
    theirs = support.asyncssh_security_options(asyncssh, keys, legacy)
    our_client = ours.pop("client_factory")
    their_client = theirs.pop("client_factory")
    assert our_client.__name__ == their_client.__name__
    assert ours == theirs


def test_secure_lists_are_a_subset_of_the_legacy_lists():
    secure = ssh_policy.asyncssh_algorithm_lists()
    legacy = ssh_policy.asyncssh_algorithm_lists(True)
    assert set(secure) == set(legacy) == {"kex", "host_key", "cipher", "mac"}
    for kind, algorithms in secure.items():
        assert algorithms
        assert set(algorithms) <= set(legacy[kind])
    assert "ssh-rsa" not in secure["host_key"]


def test_trusted_keys_limit_the_host_key_algorithms():
    key = asyncssh.generate_private_key("ssh-ed25519")
    options = ssh_policy.asyncssh_security_options((_line(key),))
    assert options["server_host_key_algs"] == ("ssh-ed25519",)
    assert options["known_hosts"] == ([], [], [])


def test_trusted_key_that_needs_legacy_is_refused():
    """A DSA key signs with SHA-1 only, which the secure policy never offers."""
    key = asyncssh.generate_private_key("ssh-dss")
    with pytest.raises(ValueError, match="allow_legacy_ssh"):
        ssh_policy.asyncssh_security_options((_line(key),))


def test_host_key_strength_is_checked_before_trust():
    weak = asyncssh.generate_private_key("ssh-rsa", key_size=1024).convert_to_public()
    strong = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
    other = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()

    unchecked = ssh_policy.asyncssh_security_options(None)["client_factory"]()
    assert unchecked.validate_host_public_key("h", "h", 22, strong) is True
    with pytest.raises(ValueError) as refused:
        unchecked.validate_host_public_key("h", "h", 22, weak)
    # The shell transport reports this as a policy refusal, not a key change.
    assert _policy_refusal(refused.value)

    pinned = ssh_policy.asyncssh_security_options((_line(strong),))["client_factory"]()
    assert pinned.validate_host_public_key("h", "h", 22, strong) is True
    assert pinned.validate_host_public_key("h", "h", 22, other) is False

    legacy = ssh_policy.asyncssh_security_options(None, True)["client_factory"]()
    assert legacy.validate_host_public_key("h", "h", 22, weak) is True


class _Connection:
    """The part of an asyncssh connection the policy client wraps."""

    def __init__(self, identities: list[Any]) -> None:
        self._identities = iter(identities)

    async def public_key_auth_requested(self) -> Any:
        return next(self._identities, None)


async def test_weak_login_identities_are_skipped(caplog):
    weak, strong = (
        asyncssh.load_keypairs([asyncssh.generate_private_key("ssh-rsa", key_size=1024)])[0],
        asyncssh.load_keypairs([asyncssh.generate_private_key("ssh-ed25519")])[0],
    )
    connection = _Connection([weak, strong])
    ssh_policy.asyncssh_security_options(None)["client_factory"]().connection_made(connection)
    with caplog.at_level(logging.WARNING, logger="apps.worker.ssh_policy"):
        assert await connection.public_key_auth_requested() is strong
        assert await connection.public_key_auth_requested() is None
    assert "Skipping SSH login identity ssh-rsa SHA256:" in caplog.text


async def test_legacy_offers_every_login_identity():
    weak = asyncssh.load_keypairs([asyncssh.generate_private_key("ssh-rsa", key_size=1024)])[0]
    connection = _Connection([weak])
    client = ssh_policy.asyncssh_security_options(None, True)["client_factory"]()
    client.connection_made(connection)
    assert await connection.public_key_auth_requested() is weak


def test_client_without_the_key_hook_is_refused():
    client = ssh_policy.asyncssh_security_options(None)["client_factory"]()
    with pytest.raises(RuntimeError, match="client-key strength"):
        client.connection_made(object())


@pytest.mark.parametrize("user_bits", [1024, 2048])
@pytest.mark.parametrize("ca_bits", [1024, 2048])
def test_certificate_subject_and_signing_key_strength(user_bits, ca_bits):
    """A certificate must not hide a weak user key or certificate-authority key."""
    user = asyncssh.generate_private_key("ssh-rsa", key_size=user_bits)
    ca = asyncssh.generate_private_key("ssh-rsa", key_size=ca_bits)
    certificate = ca.generate_user_certificate(user, "test", principals=["admin"])
    pair = asyncssh.load_keypairs([(user, certificate)])[0]
    if min(user_bits, ca_bits) < 2048:
        with pytest.raises(ValueError, match="2048"):
            ssh_policy.validate_client_key(pair)
    else:
        ssh_policy.validate_client_key(pair)


def test_truncated_x509_chain_is_refused():
    with pytest.raises(ValueError, match="truncated"):
        ssh_policy._x509_chain(b"\x00\x00\x00\x01\x00\x00\x00\x09abc", 0)
    with pytest.raises(ValueError, match="empty"):
        ssh_policy._x509_chain(b"\x00\x00\x00\x00", 0)
