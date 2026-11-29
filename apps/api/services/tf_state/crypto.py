# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Envelope encryption for stored Terraform/OpenTofu state.

Every state version gets a fresh 256-bit data key. The state is compressed,
then encrypted with AES-GCM under that key; only the *wrapped* (encrypted)
data key is stored next to the blob. Unwrapping needs the key-encryption key,
which lives outside the database (OpenBao/Vault Transit, or a platform key
setting), so a database dump alone does not reveal a state. The version's
SHA-256, size, serial and lineage are stored in clear beside it.

The associated data binds a blob to its organization and state row: a blob
copied into another org's row, or another state's row, fails authentication
instead of decrypting.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import zlib
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: Blob format marker: version 1 = zlib + AES-256-GCM, 12-byte nonce.
_MAGIC = b"HTS1"
_NONCE_BYTES = 12
_DATA_KEY_BYTES = 32
_WRAP_MAGIC = b"HTW1"


class StateCryptoError(Exception):
    """A state blob or wrapped key could not be sealed or opened."""


class KeyWrapper(Protocol):
    """Wraps and unwraps per-version data keys with a key kept outside the database."""

    async def new_data_key(self) -> tuple[bytes, bytes, str]:
        """Return ``(plaintext data key, wrapped data key, key reference)``.

        The key reference is stored with the version so a later read finds the
        same key again: ``transit:<backend id>:<key name>`` or ``local:<fingerprint>``.
        """
        ...

    async def unwrap(self, wrapped_key: bytes) -> bytes:
        """Return the plaintext data key for ``wrapped_key``."""
        ...


@dataclass(frozen=True)
class SealedState:
    """A sealed version: the blob, its wrapped data key, and facts about the plaintext."""

    content: bytes
    wrapped_key: bytes
    key_ref: str
    sha256: str
    size_bytes: int


def associated_data(org_id: object, state_id: object) -> bytes:
    """Bind a blob to its organization and state row (AES-GCM associated data)."""
    return f"hegemony-tf-state:v1:{org_id}:{state_id}".encode()


def sha256_hex(data: bytes) -> str:
    """Hex SHA-256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


async def seal(plaintext: bytes, wrapper: KeyWrapper, *, aad: bytes) -> SealedState:
    """Compress and encrypt ``plaintext`` under a fresh data key from ``wrapper``."""
    data_key, wrapped_key, key_ref = await wrapper.new_data_key()
    if len(data_key) != _DATA_KEY_BYTES:
        raise StateCryptoError("the key service returned a data key of the wrong size")
    # Compressing a large state takes long enough to stall every other request,
    # so it runs off the event loop (zlib and AES-GCM release the GIL).
    content, digest = await asyncio.to_thread(_seal_bytes, plaintext, data_key, aad)
    return SealedState(
        content=content,
        wrapped_key=wrapped_key,
        key_ref=key_ref,
        sha256=digest,
        size_bytes=len(plaintext),
    )


def _seal_bytes(plaintext: bytes, data_key: bytes, aad: bytes) -> tuple[bytes, str]:
    """The sealed blob of ``plaintext`` and its SHA-256 (blocking)."""
    nonce = os.urandom(_NONCE_BYTES)
    compressed = zlib.compress(plaintext, 6)
    ciphertext = AESGCM(data_key).encrypt(nonce, compressed, aad)
    del compressed
    return b"".join((_MAGIC, nonce, ciphertext)), sha256_hex(plaintext)


async def open_sealed(
    content: bytes, wrapped_key: bytes, wrapper: KeyWrapper, *, aad: bytes, max_bytes: int
) -> bytes:
    """Decrypt and decompress a sealed blob; refuse output larger than ``max_bytes``."""
    if not content.startswith(_MAGIC) or len(content) < len(_MAGIC) + _NONCE_BYTES + 16:
        raise StateCryptoError("unknown state blob format")
    data_key = await wrapper.unwrap(wrapped_key)
    return await asyncio.to_thread(_open_bytes, content, data_key, aad, max_bytes)


def _open_bytes(content: bytes, data_key: bytes, aad: bytes, max_bytes: int) -> bytes:
    """The plaintext of a sealed blob (blocking)."""
    header = len(_MAGIC) + _NONCE_BYTES
    nonce = content[len(_MAGIC) : header]
    try:
        # A view, not a slice: the ciphertext is not copied before decryption.
        compressed = AESGCM(data_key).decrypt(nonce, memoryview(content)[header:], aad)
    except InvalidTag as exc:
        raise StateCryptoError("state blob failed authentication") from exc
    inflater = zlib.decompressobj()
    plaintext = inflater.decompress(compressed, max_bytes + 1)
    if len(plaintext) > max_bytes or inflater.unconsumed_tail:
        raise StateCryptoError("state blob is larger than the configured limit")
    return plaintext


class LocalKeyWrapper:
    """Wraps data keys with a platform key from settings (the fallback key source).

    The key reference carries a fingerprint of the platform key, so a
    replaced key is reported as such instead of as corrupt data.
    """

    def __init__(self, master_key: bytes) -> None:
        if len(master_key) != _DATA_KEY_BYTES:
            raise StateCryptoError("the platform state key must be 32 bytes")
        self._aead = AESGCM(master_key)
        self.key_ref = f"local:{local_key_fingerprint(master_key)}"

    async def new_data_key(self) -> tuple[bytes, bytes, str]:
        """A fresh data key, wrapped under the platform key."""
        data_key = os.urandom(_DATA_KEY_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        wrapped = _WRAP_MAGIC + nonce + self._aead.encrypt(nonce, data_key, _WRAP_MAGIC)
        return data_key, wrapped, self.key_ref

    async def unwrap(self, wrapped_key: bytes) -> bytes:
        """The data key inside ``wrapped_key``."""
        if not wrapped_key.startswith(_WRAP_MAGIC):
            raise StateCryptoError("unknown wrapped key format")
        nonce = wrapped_key[len(_WRAP_MAGIC) : len(_WRAP_MAGIC) + _NONCE_BYTES]
        try:
            return self._aead.decrypt(
                nonce, wrapped_key[len(_WRAP_MAGIC) + _NONCE_BYTES :], _WRAP_MAGIC
            )
        except InvalidTag as exc:
            raise StateCryptoError("wrapped key failed authentication") from exc


def local_key_fingerprint(master_key: bytes) -> str:
    """A short, non-reversible identifier of a platform key."""
    return hashlib.sha256(b"hegemony-tf-state-key:" + master_key).hexdigest()[:16]
