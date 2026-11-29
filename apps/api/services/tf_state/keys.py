# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Where state data keys are wrapped: OpenBao/Vault Transit, or a platform key.

New versions use, in order:

1. the secret backend named by ``HEGEMONY_TF_STATE_KEY_BACKEND`` (its tag),
   which must support Transit key wrapping (``none`` selects the platform key);
2. otherwise the internal OpenBao (tag ``vault_internal``) when it is set up;
3. otherwise the platform key ``HEGEMONY_TF_STATE_ENCRYPTION_KEY``.

The choice follows configuration only. A Transit failure is a 503 (the tools
retry it), never a silent switch to another key: the key a version is sealed
with decides what must be backed up to read it. An internal OpenBao set up
before Transit support cannot enable the engine itself; such a deployment sets
``HEGEMONY_TF_STATE_KEY_BACKEND=none`` to use the platform key.

With none of these, managed state is unavailable (503 with the reason).

Each organization has its own Transit key, ``hegemony-org-<org id>-tf-state``,
created on first use. Reading a version uses the key its ``key_ref`` names,
so changing the setting later keeps older versions readable.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ...models import SecretBackend
from ..secret_backend_validation import INTERNAL_VAULT_TAG
from ..secret_clients import get_backend_client_for
from .crypto import KeyWrapper, LocalKeyWrapper, local_key_fingerprint
from .store import KeyResolver, TfStateError

logger = logging.getLogger(__name__)

_UNAVAILABLE = (
    "Managed Terraform/OpenTofu state is not available: no key to encrypt it with. "
    "Run the internal OpenBao, name a Transit-capable secret backend in "
    "HEGEMONY_TF_STATE_KEY_BACKEND, or set HEGEMONY_TF_STATE_ENCRYPTION_KEY."
)


#: ``HEGEMONY_TF_STATE_KEY_BACKEND`` value that skips Transit for the platform key.
NO_TRANSIT = "none"


def transit_key_name(org_id: UUID) -> str:
    """The organization's Transit key name."""
    return f"hegemony-org-{org_id}-tf-state"


def supports_key_wrapping(client: Any) -> bool:
    """Duck-typed ``DataKeyWrappingSecretBackend`` check (older SDKs lack the protocol)."""
    return callable(getattr(client, "wrap_data_key", None)) and callable(
        getattr(client, "unwrap_data_key", None)
    )


def platform_key() -> bytes | None:
    """The configured platform key (32 bytes, base64), or None."""
    raw = get_settings().tf_state_encryption_key.strip()
    if not raw:
        return None
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TfStateError(503, "HEGEMONY_TF_STATE_ENCRYPTION_KEY is not valid base64") from exc
    if len(key) != 32:
        raise TfStateError(503, "HEGEMONY_TF_STATE_ENCRYPTION_KEY must decode to 32 bytes")
    return key


def key_source(key_ref: str) -> str:
    """Which kind of key wrapped a version: ``transit`` or ``platform``."""
    kind = key_ref.partition(":")[0]
    return "platform" if kind == "local" else kind


class TransitKeyWrapper:
    """Data keys from a backend's Transit engine; its calls block, so they run in a thread.

    A failure is logged with its detail and reported to the client without it:
    the backend's error text carries its address and paths.
    """

    def __init__(self, client: Any, backend_id: UUID, key_name: str, backend_tag: str = "") -> None:
        self._client = client
        self._key_name = key_name
        self._backend_tag = backend_tag
        self.key_ref = f"transit:{backend_id}:{key_name}"

    def _unavailable(self, action: str, exc: Exception) -> TfStateError:
        logger.error(
            "Transit could not %s for managed state",
            action,
            extra={"backend": self._backend_tag, "key_name": self._key_name, "error": str(exc)},
        )
        hint = ""
        if self._backend_tag == INTERNAL_VAULT_TAG and action == "issue a data key":
            hint = (
                " If this internal OpenBao was set up before Transit support, set "
                "HEGEMONY_TF_STATE_KEY_BACKEND=none and HEGEMONY_TF_STATE_ENCRYPTION_KEY."
            )
        return TfStateError(
            503,
            f"The key service (secret backend {self._backend_tag or 'unnamed'!r}) could not "
            f"{action}; the API log has the reason.{hint}",
        )

    async def new_data_key(self) -> tuple[bytes, bytes, str]:
        """A fresh data key from Transit (``transit/datakey/plaintext``)."""
        try:
            plaintext, wrapped = await asyncio.to_thread(self._client.wrap_data_key, self._key_name)
        except Exception as exc:
            raise self._unavailable("issue a data key", exc) from exc
        return plaintext, wrapped.encode(), self.key_ref

    async def unwrap(self, wrapped_key: bytes) -> bytes:
        """The data key inside ``wrapped_key`` (``transit/decrypt``)."""
        try:
            return await asyncio.to_thread(
                self._client.unwrap_data_key, self._key_name, wrapped_key.decode()
            )
        except Exception as exc:
            raise self._unavailable("unwrap a data key", exc) from exc


class PlatformKeyResolver(KeyResolver):
    """Resolves key wrappers from the deployment's settings and secret backends."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def for_new_version(self, org_id: UUID) -> KeyWrapper:
        """The wrapper new versions of ``org_id``'s states are sealed with."""
        tag = get_settings().tf_state_key_backend.strip()
        key = platform_key()
        local = LocalKeyWrapper(key) if key is not None else None
        if tag.lower() == NO_TRANSIT:
            if local is None:
                raise TfStateError(503, _UNAVAILABLE)
            return local
        backend = await self._backend_by_tag(tag or INTERNAL_VAULT_TAG)
        if tag and backend is None:
            raise TfStateError(
                503, f"HEGEMONY_TF_STATE_KEY_BACKEND names no enabled secret backend {tag!r}"
            )
        if backend is not None:
            wrapper = await self._transit(backend, org_id)
            if wrapper is not None:
                return wrapper
            if tag:
                raise TfStateError(
                    503, f"Secret backend {tag!r} cannot wrap keys (it has no Transit support)"
                )
        if local is None:
            raise TfStateError(503, _UNAVAILABLE)
        return local

    async def for_key_ref(self, org_id: UUID, key_ref: str) -> KeyWrapper:
        """The wrapper that can open a version sealed under ``key_ref``."""
        kind, _, rest = key_ref.partition(":")
        if kind == "local":
            key = platform_key()
            if key is None or local_key_fingerprint(key) != rest:
                raise TfStateError(
                    503,
                    "This state version was encrypted with a platform key that is no longer "
                    "configured (HEGEMONY_TF_STATE_ENCRYPTION_KEY)",
                )
            return LocalKeyWrapper(key)
        if kind == "transit":
            backend_id, _, key_name = rest.partition(":")
            if key_name != transit_key_name(org_id):
                raise TfStateError(500, "This state version names another organization's key")
            try:
                backend = await self._db.get(SecretBackend, UUID(backend_id))
            except ValueError:
                backend = None
            if backend is None or not backend.enabled:
                raise TfStateError(
                    503,
                    "The secret backend holding this state version's key is missing or disabled",
                )
            wrapper = await self._transit(backend, org_id)
            if wrapper is None:
                raise TfStateError(503, "The secret backend holding this state's key is unusable")
            return wrapper
        raise TfStateError(500, f"Unknown key reference {key_ref!r}")

    async def _backend_by_tag(self, tag: str) -> SecretBackend | None:
        result = await self._db.execute(
            select(SecretBackend).where(SecretBackend.tag == tag, SecretBackend.enabled.is_(True))
        )
        return result.scalar_one_or_none()

    async def _transit(self, backend: SecretBackend, org_id: UUID) -> TransitKeyWrapper | None:
        client = await get_backend_client_for(self._db, backend)
        if client is None or not supports_key_wrapping(client):
            if client is None:
                # Semgrep FP: logs the backend's tag, never secret values.
                # nosemgrep: python-logger-credential-disclosure
                logger.warning("Secret backend %s could not be built for state keys", backend.tag)
            return None
        return TransitKeyWrapper(client, backend.id, transit_key_name(org_id), backend.tag)
