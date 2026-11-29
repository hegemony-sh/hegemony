# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Workers and the scheduler apply the platform settings stored in the UI."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

import apps.worker.platform_settings as platform_settings
from packages.core.settings import Settings, get_settings
from packages.core.settings_overrides import reset_applied_for_tests


@pytest.fixture(autouse=True)
def _restore_settings() -> Iterator[None]:
    settings = get_settings()
    saved = {name: getattr(settings, name) for name in Settings.model_fields}
    # The listener registry and the flag saying it holds the worker's listener
    # are reset together, so each test registers the listener afresh.
    reset_applied_for_tests()
    platform_settings._listening = False
    yield
    for name, value in saved.items():
        setattr(settings, name, value)
    reset_applied_for_tests()
    platform_settings._listening = False


def _serve(monkeypatch, overrides: dict) -> list[str]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"overrides": overrides, "fingerprint": "x"})

    real_client = httpx.AsyncClient

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(platform_settings.httpx, "AsyncClient", client)
    return seen


@pytest.mark.asyncio
async def test_stored_values_are_fetched_and_applied(monkeypatch) -> None:
    seen = _serve(monkeypatch, {"worker_heartbeat_stale_seconds": 123})

    changed = await platform_settings.load_platform_settings()

    assert seen == ["/internal/platform-configuration/overrides"]
    # Only this one is checked: applying also puts back any setting an earlier
    # test in this process left off its environment value.
    assert "worker_heartbeat_stale_seconds" in changed
    assert get_settings().worker_heartbeat_stale_seconds == 123
    # Unchanged on the next fetch: nothing to apply.
    assert await platform_settings.load_platform_settings() == []


@pytest.mark.asyncio
async def test_values_that_do_not_validate_here_are_not_applied(monkeypatch) -> None:
    before = get_settings().worker_heartbeat_stale_seconds
    _serve(monkeypatch, {"worker_heartbeat_stale_seconds": 0})

    assert await platform_settings.load_platform_settings() == []
    assert get_settings().worker_heartbeat_stale_seconds == before


@pytest.mark.asyncio
async def test_startup_retries_until_the_api_answers(monkeypatch) -> None:
    attempts: list[bool] = []
    slept: list[float] = []

    async def load(*, at_startup: bool = False) -> list[str]:
        attempts.append(at_startup)
        if len(attempts) < 3:
            raise httpx.ConnectError("api not up yet")
        return []

    async def sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(platform_settings, "load_platform_settings", load)
    monkeypatch.setattr(platform_settings.asyncio, "sleep", sleep)
    monkeypatch.setattr(platform_settings, "STARTUP_RETRY_DELAYS", (1, 2, 4))

    assert await platform_settings.load_platform_settings_at_startup() is True
    assert attempts == [True, True, True]  # restart-only settings apply on each try
    assert slept == [1, 2]


@pytest.mark.asyncio
async def test_startup_goes_on_with_the_environment_when_the_api_never_answers(
    monkeypatch, caplog
) -> None:
    async def load(*, at_startup: bool = False) -> list[str]:
        raise httpx.ConnectError("api down")

    async def sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(platform_settings, "load_platform_settings", load)
    monkeypatch.setattr(platform_settings.asyncio, "sleep", sleep)
    monkeypatch.setattr(platform_settings, "STARTUP_RETRY_DELAYS", (1, 2))

    with caplog.at_level("ERROR"):
        assert await platform_settings.load_platform_settings_at_startup() is False
    assert "after the next restart" in caplog.text
