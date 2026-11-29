# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which key protects managed state: chosen by configuration, never by an outage.

Each version records the key that wrapped it, so a later read finds that key
even after the deployment's choice changed; one organization's versions never
open with another organization's Transit key.
"""

from __future__ import annotations

import base64
import os
from uuid import uuid4

import pytest

from apps.api.models import SecretBackend
from apps.api.services.tf_state import crypto, keys
from apps.api.services.tf_state.store import TfStateError
from packages.core import get_settings

ORG = uuid4()


class _Transit:
    """A fake Transit-capable backend client: wraps with a per-key local key."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []
        self._keys: dict[str, crypto.LocalKeyWrapper] = {}

    def _wrapper(self, name: str) -> crypto.LocalKeyWrapper:
        return self._keys.setdefault(name, crypto.LocalKeyWrapper(os.urandom(32)))

    def wrap_data_key(self, key_name: str) -> tuple[bytes, str]:
        self.calls.append(key_name)
        if self.fail:
            raise RuntimeError("no handler for route 'transit/datakey'")
        import asyncio

        plaintext, wrapped, _ = asyncio.run(self._wrapper(key_name).new_data_key())
        return plaintext, base64.b64encode(wrapped).decode()

    def unwrap_data_key(self, key_name: str, wrapped_key: str) -> bytes:
        import asyncio

        return asyncio.run(self._wrapper(key_name).unwrap(base64.b64decode(wrapped_key)))


@pytest.fixture
def platform_key(monkeypatch) -> bytes:
    key = os.urandom(32)
    monkeypatch.setattr(get_settings(), "tf_state_encryption_key", base64.b64encode(key).decode())
    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "")
    return key


@pytest.fixture
def no_platform_key(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "tf_state_encryption_key", "")
    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "")


async def _backend(db, tag: str, client: object, monkeypatch) -> SecretBackend:
    backend = SecretBackend(
        id=uuid4(), tag=tag, scheme="vault", name=tag, type="openbao", config={}, enabled=True
    )
    db.add(backend)
    await db.commit()

    async def build(_db, row):
        return client if row.id == backend.id else None

    monkeypatch.setattr(keys, "get_backend_client_for", build)
    return backend


async def _roundtrip(resolver: keys.PlatformKeyResolver) -> str:
    wrapper = await resolver.for_new_version(ORG)
    sealed = await crypto.seal(b'{"a": 1}', wrapper, aad=b"x")
    reader = await resolver.for_key_ref(ORG, sealed.key_ref)
    opened = await crypto.open_sealed(
        sealed.content, sealed.wrapped_key, reader, aad=b"x", max_bytes=100
    )
    assert opened == b'{"a": 1}'
    return sealed.key_ref


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_platform_key")
async def test_the_internal_openbao_transit_is_used_per_org(db_session, monkeypatch):
    transit = _Transit()
    backend = await _backend(db_session, "vault_internal", transit, monkeypatch)
    key_ref = await _roundtrip(keys.PlatformKeyResolver(db_session))
    assert key_ref == f"transit:{backend.id}:hegemony-org-{ORG}-tf-state"
    assert transit.calls == [f"hegemony-org-{ORG}-tf-state"]

    with pytest.raises(TfStateError, match="another organization"):
        await keys.PlatformKeyResolver(db_session).for_key_ref(uuid4(), key_ref)


@pytest.mark.asyncio
async def test_a_failing_internal_transit_never_switches_to_the_platform_key(
    db_session, monkeypatch, platform_key, caplog
):
    """An outage must not seal versions with another key: what a version needs to be
    read decides what must be backed up. The 503 says how to choose the platform key,
    and keeps the backend's own error text (its address, paths) in the log only."""
    await _backend(db_session, "vault_internal", _Transit(fail=True), monkeypatch)
    wrapper = await keys.PlatformKeyResolver(db_session).for_new_version(ORG)
    with pytest.raises(TfStateError) as err:
        await wrapper.new_data_key()
    assert err.value.status_code == 503
    assert "HEGEMONY_TF_STATE_KEY_BACKEND=none" in err.value.detail
    assert "transit/datakey" not in err.value.detail
    assert any("transit/datakey" in str(r.__dict__.get("error")) for r in caplog.records)


@pytest.mark.asyncio
async def test_none_selects_the_platform_key_even_with_a_working_transit(
    db_session, monkeypatch, platform_key
):
    await _backend(db_session, "vault_internal", _Transit(), monkeypatch)
    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "none")
    key_ref = await _roundtrip(keys.PlatformKeyResolver(db_session))
    assert key_ref == f"local:{crypto.local_key_fingerprint(platform_key)}"
    assert keys.key_source(key_ref) == "platform"
    assert keys.key_source("transit:x:y") == "transit"


@pytest.mark.asyncio
async def test_a_named_backend_must_work(db_session, monkeypatch, platform_key):
    await _backend(db_session, "vault_ops", _Transit(fail=True), monkeypatch)
    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "vault_ops")
    wrapper = await keys.PlatformKeyResolver(db_session).for_new_version(ORG)
    with pytest.raises(TfStateError):
        await wrapper.new_data_key()

    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "vault_missing")
    with pytest.raises(TfStateError, match="no enabled secret backend"):
        await keys.PlatformKeyResolver(db_session).for_new_version(ORG)


@pytest.mark.asyncio
async def test_none_skips_transit(db_session, monkeypatch, platform_key):
    transit = _Transit()
    await _backend(db_session, "vault_internal", transit, monkeypatch)
    monkeypatch.setattr(get_settings(), "tf_state_key_backend", "none")
    key_ref = await _roundtrip(keys.PlatformKeyResolver(db_session))
    assert key_ref.startswith("local:")
    assert transit.calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_platform_key")
async def test_nothing_configured_is_a_clear_503(db_session):
    with pytest.raises(TfStateError, match="HEGEMONY_TF_STATE_ENCRYPTION_KEY") as err:
        await keys.PlatformKeyResolver(db_session).for_new_version(ORG)
    assert err.value.status_code == 503


@pytest.mark.asyncio
async def test_a_replaced_platform_key_is_reported_as_such(db_session, monkeypatch, platform_key):
    key_ref = await _roundtrip(keys.PlatformKeyResolver(db_session))
    monkeypatch.setattr(
        get_settings(), "tf_state_encryption_key", base64.b64encode(os.urandom(32)).decode()
    )
    with pytest.raises(TfStateError, match="no longer configured"):
        await keys.PlatformKeyResolver(db_session).for_key_ref(ORG, key_ref)


@pytest.mark.parametrize("value", ["not base64!", base64.b64encode(b"short").decode()])
def test_a_malformed_platform_key_is_refused(monkeypatch, value):
    monkeypatch.setattr(get_settings(), "tf_state_encryption_key", value)
    with pytest.raises(TfStateError):
        keys.platform_key()
