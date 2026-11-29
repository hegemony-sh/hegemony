# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Turning the registry extension on, starting it with the API, stopping it.

Turning it on refuses, with the reason, without a usable token signing key,
when its bucket cannot be made or when zot's own S3 key does not work, so a
platform admin learns at once what is missing. Every start while it is on
makes the bucket again, gets zot's key ready again, writes the token public
key where zot reads it and fails the imports an API stopped in the middle of;
stopping fails the imports still running.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from apps.api.models import PlatformExtension
from apps.api.services.storage import bootstrap
from apps.api.services.storage.bootstrap import BucketBootstrapResult
from hegemony_registry import lifecycle
from hegemony_registry.services import image_transfers, zot_s3_key
from hegemony_registry.services.registry_tokens import signer_for
from hegemony_registry.settings import RegistrySettings
from packages.core import get_settings
from packages.core.extensions import ExtensionContext
from tests.api.registry_extension import set_registry_settings

TOKEN_KEY = "lifecycle-test-registry-token-key-0123456789abcdef"


class _Store:
    """The object store, as the bucket bootstrap sees it."""

    def __init__(self) -> None:
        self.result = BucketBootstrapResult(reachable=True, buckets_created=("hegemony-registry",))
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> BucketBootstrapResult:
        self.calls.append(kwargs)
        return self.result


@pytest.fixture
def store(monkeypatch) -> _Store:
    fake = _Store()
    monkeypatch.setattr(bootstrap, "bootstrap_buckets", fake)
    return fake


class _ZotKey:
    """zot's own S3 key, as the lifecycle sees it: why it does not work, or None."""

    def __init__(self) -> None:
        self.problem: str | None = None
        self.calls: list[RegistrySettings] = []

    def __call__(self, settings: RegistrySettings) -> str | None:
        self.calls.append(settings)
        return self.problem


@pytest.fixture
def zot_key(monkeypatch) -> _ZotKey:
    fake = _ZotKey()
    monkeypatch.setattr(zot_s3_key, "ensure_zot_s3_key", fake)
    return fake


def _context(**values: Any) -> ExtensionContext:
    return ExtensionContext(
        extension_id="registry",
        settings=get_settings(),
        logger=logging.getLogger("tests.registry"),
        extension_settings=RegistrySettings(**values),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("", "HEGEMONY_REGISTRY_TOKEN_KEY is required to turn the registry extension on"),
        ("short", "at least 32 characters"),
    ],
)
async def test_turning_on_refuses_without_a_usable_key(store, key, message) -> None:
    with pytest.raises(ValueError, match=message):
        await lifecycle.on_enable(_context(token_key=key))
    assert store.calls == []


@pytest.mark.asyncio
async def test_turning_on_makes_the_bucket(store) -> None:
    await lifecycle.on_enable(_context(token_key=TOKEN_KEY, bucket="images"))
    assert store.calls == [
        {"buckets": ["images"], "wait_seconds": lifecycle.ENABLE_STORE_WAIT_SECONDS}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "message"),
    [
        (BucketBootstrapResult(reachable=False), "the object store is not reachable"),
        (
            BucketBootstrapResult(reachable=True, buckets_refused=("hegemony-registry",)),
            "refused to make the bucket hegemony-registry",
        ),
    ],
)
async def test_turning_on_refuses_without_the_bucket(store, result, message) -> None:
    store.result = result
    with pytest.raises(RuntimeError, match=message):
        await lifecycle.on_enable(_context(token_key=TOKEN_KEY))


@pytest.mark.asyncio
async def test_turning_on_gets_zots_key_ready_after_the_bucket(store, zot_key) -> None:
    await lifecycle.on_enable(_context(token_key=TOKEN_KEY, bucket="images"))
    assert [settings.bucket for settings in zot_key.calls] == ["images"]

    zot_key.problem = "the key hegemony-registry may not use the bucket images"
    with pytest.raises(RuntimeError, match="zot's own S3 key does not work: the key"):
        await lifecycle.on_enable(_context(token_key=TOKEN_KEY, bucket="images"))

    # Without the bucket there is nothing to give zot's key.
    store.result = BucketBootstrapResult(reachable=False)
    with pytest.raises(RuntimeError, match="needs its bucket"):
        await lifecycle.on_enable(_context(token_key=TOKEN_KEY))
    assert len(zot_key.calls) == 2


@pytest.mark.asyncio
async def test_a_start_goes_on_when_zots_key_does_not_work(
    store, zot_key, monkeypatch, caplog
) -> None:
    async def recover() -> int:
        return 0

    monkeypatch.setattr(image_transfers, "recover_interrupted_transfers", recover)
    zot_key.problem = "the object store does not know the key hegemony-registry"
    with caplog.at_level(logging.WARNING):
        await lifecycle.startup(_context(token_key=TOKEN_KEY))
    assert "zot's own S3 key does not work: the object store does not know" in caplog.text

    caplog.clear()
    store.result = BucketBootstrapResult(reachable=False)
    with caplog.at_level(logging.WARNING):
        await lifecycle.startup(_context(token_key=TOKEN_KEY))
    assert "zot's own S3 key" not in caplog.text
    assert len(zot_key.calls) == 1


@pytest.mark.asyncio
async def test_the_switch_answers_409_with_the_reason(api_client, db_session, monkeypatch, store):
    set_registry_settings(monkeypatch, token_key="")
    answer = await api_client.put("/settings/extensions/registry", json={"enabled": True})
    assert answer.status_code == 409, answer.text
    assert "HEGEMONY_REGISTRY_TOKEN_KEY is required" in answer.json()["detail"]
    assert await db_session.get(PlatformExtension, "registry") is None

    set_registry_settings(monkeypatch, token_key=TOKEN_KEY, token_public_key_path="")
    recovered: list[str] = []

    async def recover() -> int:
        recovered.append("done")
        return 0

    monkeypatch.setattr(image_transfers, "recover_interrupted_transfers", recover)
    answer = await api_client.put("/settings/extensions/registry", json={"enabled": True})
    assert answer.status_code == 200, answer.text
    # Turned on, then started in this process (the bucket again, the recovery).
    assert len(store.calls) == 2
    assert recovered == ["done"]
    answer = await api_client.put("/settings/extensions/registry", json={"enabled": False})
    assert answer.status_code == 200, answer.text


@pytest.mark.asyncio
async def test_a_start_writes_the_key_and_recovers_transfers(store, monkeypatch, tmp_path):
    calls: list[str] = []

    async def recover() -> int:
        calls.append("recovered")
        return 0

    monkeypatch.setattr(image_transfers, "recover_interrupted_transfers", recover)
    path = tmp_path / "token" / "public.pem"
    await lifecycle.startup(_context(token_key=TOKEN_KEY, token_public_key_path=str(path)))
    assert path.read_bytes() == signer_for(TOKEN_KEY).public_key_pem()
    assert calls == ["recovered"]


@pytest.mark.asyncio
async def test_a_start_goes_on_without_the_bucket_but_not_without_the_key(
    store, monkeypatch, caplog
):
    async def recover() -> int:
        return 0

    monkeypatch.setattr(image_transfers, "recover_interrupted_transfers", recover)
    store.result = BucketBootstrapResult(reachable=False)
    with caplog.at_level(logging.WARNING):
        await lifecycle.startup(_context(token_key=TOKEN_KEY))
    assert "the object store is not reachable" in caplog.text
    with pytest.raises(ValueError, match="HEGEMONY_REGISTRY_TOKEN_KEY"):
        await lifecycle.startup(_context(token_key=""))


@pytest.mark.asyncio
async def test_stopping_stops_the_transfers(monkeypatch) -> None:
    calls: list[str] = []

    async def shutdown() -> None:
        calls.append("stopped")

    monkeypatch.setattr(image_transfers, "shutdown", shutdown)
    await lifecycle.shutdown(_context(token_key=TOKEN_KEY))
    assert calls == ["stopped"]
