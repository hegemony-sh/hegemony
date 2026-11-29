# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker side of a step's inventory sync (``apps.worker.step_handlers.inventory_sync``).

The internal API is replaced by an ``httpx.MockTransport``; what is checked
here is the worker's part: who may call, what it sends, how long it waits,
and how the API's answers become the errors the step SDK names.
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from apps.worker.step_handlers import inventory_sync
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run
from packages.core import get_settings


@pytest.fixture(autouse=True)
def _syncers(monkeypatch):
    monkeypatch.setattr(
        inventory_sync, "syncs_inventory", lambda handler: handler == "inventory.sync"
    )


def _bind(handler: str) -> contextvars.Token[StepRunBinding | None]:
    return bind_step_run(
        StepRunBinding(
            run_id="run-1", step_run_id="sr-1", attempt=1, step_id="refresh", handler=handler
        )
    )


@pytest.fixture
def step() -> Iterator[None]:
    """A running inventory.sync step."""
    token = _bind("inventory.sync")
    try:
        yield
    finally:
        reset_step_run(token)


def _api(
    monkeypatch, answer: Callable[[httpx.Request], httpx.Response]
) -> tuple[list[httpx.Request], list[float | None]]:
    """Route the module's API client to ``answer``; returns the requests and timeouts it saw."""
    seen: list[httpx.Request] = []
    timeouts: list[float | None] = []
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def _client(**kwargs):
        timeouts.append(kwargs.get("timeout"))
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(inventory_sync.httpx, "AsyncClient", _client)
    return seen, timeouts


@pytest.mark.asyncio
async def test_a_sync_sends_the_step_run_and_provider_and_returns_the_answer(monkeypatch, step):
    answer = {"status": "ok", "provider_id": "netbox:primary", "counts": {"items_added": 1}}
    seen, timeouts = _api(monkeypatch, lambda request: httpx.Response(200, json=answer))
    monkeypatch.setattr(get_settings(), "inventory_sync_deadline_seconds", 900)

    result = await WorkerHandlerServices().sync_inventory(" netbox:primary ", max_age_seconds=60)

    assert result == answer
    [request] = seen
    assert request.url.path == "/internal/runs/run-1/inventory/sync"
    assert json.loads(request.content) == {
        "step_run_id": "sr-1",
        "provider": "netbox:primary",
        "max_age_seconds": 60,
    }
    # The API holds the request for as long as the sync may take, and some more.
    assert timeouts == [900 + 300]


@pytest.mark.asyncio
async def test_without_max_age_the_request_leaves_it_out(monkeypatch, step):
    seen, _ = _api(monkeypatch, lambda request: httpx.Response(200, json={"status": "busy"}))

    await WorkerHandlerServices().sync_inventory("primary")

    assert json.loads(seen[0].content) == {"step_run_id": "sr-1", "provider": "primary"}


@pytest.mark.asyncio
async def test_a_handler_that_does_not_declare_syncs_inventory_is_refused(monkeypatch):
    seen, _ = _api(monkeypatch, lambda request: httpx.Response(200, json={}))
    token = _bind("shell.execute")
    try:
        with pytest.raises(PermissionError, match="does not declare syncs_inventory"):
            await WorkerHandlerServices().sync_inventory("primary")
    finally:
        reset_step_run(token)
    assert seen == []


@pytest.mark.asyncio
async def test_outside_a_step_the_service_is_not_available(monkeypatch):
    _api(monkeypatch, lambda request: httpx.Response(200, json={}))
    with pytest.raises(RuntimeError, match="only available while a step runs"):
        await WorkerHandlerServices().sync_inventory("primary")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "detail", "error"),
    [
        (403, "Flows may not sync inventory provider netbox:primary", PermissionError),
        (404, "No inventory provider 'x' in the run's organization", LookupError),
        (422, "Several providers are named 'primary'", ValueError),
        (409, "The step is not running", RuntimeError),
        (404, "Run not found", RuntimeError),
    ],
)
async def test_the_apis_refusals_become_the_sdks_errors(monkeypatch, step, status, detail, error):
    _api(monkeypatch, lambda request: httpx.Response(status, json={"detail": detail}))

    with pytest.raises(error, match=detail.split(" ", 1)[0]):
        await WorkerHandlerServices().sync_inventory("primary")


@pytest.mark.asyncio
async def test_an_unreachable_api_is_a_runtime_error(monkeypatch, step):
    def _answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _api(monkeypatch, _answer)

    with pytest.raises(RuntimeError, match="could not be requested"):
        await WorkerHandlerServices().sync_inventory("primary")


@pytest.mark.asyncio
async def test_bad_arguments_are_refused_before_anything_is_sent(monkeypatch, step):
    seen, _ = _api(monkeypatch, lambda request: httpx.Response(200, json={}))

    with pytest.raises(ValueError, match="provider"):
        await WorkerHandlerServices().sync_inventory("  ")
    with pytest.raises(ValueError, match="max_age_seconds"):
        await WorkerHandlerServices().sync_inventory("primary", max_age_seconds=True)
    assert seen == []
