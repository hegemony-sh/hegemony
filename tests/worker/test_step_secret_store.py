# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker side of a step's secret-store services (``apps.worker.step_handlers.secret_store``).

The internal API is replaced by an ``httpx.MockTransport``; what is checked
here is the worker's part: who may call, what joins the redaction registry
and when, and how the API's answers become the errors the step SDK names.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from apps.worker.secret_registry import bind_step_secrets, current_step_secrets, reset_step_secrets
from apps.worker.step_handlers import secret_store
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

VALUE = "-----BEGIN PRIVATE KEY-----MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"


@pytest.fixture(autouse=True)
def _writers(monkeypatch):
    monkeypatch.setattr(secret_store, "writes_secrets", lambda handler: handler == "secret.write")


@pytest.fixture
def step() -> Iterator[None]:
    """A running secret.write step, with its redaction registry bound."""
    secrets_token = bind_step_secrets()
    run_token = bind_step_run(
        StepRunBinding(
            run_id="run-1", step_run_id="sr-1", attempt=1, step_id="store", handler="secret.write"
        )
    )
    try:
        yield
    finally:
        reset_step_run(run_token)
        reset_step_secrets(secrets_token)


def _api(monkeypatch, answer: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    """Route the module's API client to ``answer``; returns the requests it saw."""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def _client(**kwargs):
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(secret_store.httpx, "AsyncClient", _client)
    return seen


@pytest.mark.asyncio
async def test_a_write_registers_the_values_before_it_sends_them(monkeypatch, step):
    registered_at_send: list[set[str]] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        registered_at_send.append(set(current_step_secrets() or ()))
        return httpx.Response(
            200,
            json={
                "path": "certs/web",
                "reference": "vault://orgs/acme/secrets/certs/web",
                "keys": ["key_b64", "chain"],
                "created": True,
            },
        )

    seen = _api(monkeypatch, _answer)

    result = await WorkerHandlerServices().write_secret("certs/web", {"key_b64": VALUE})

    assert registered_at_send == [{VALUE}]
    assert result.reference == "vault://orgs/acme/secrets/certs/web"
    assert result.keys == ("chain", "key_b64") and result.created is True
    [request] = seen
    assert request.url.path == "/internal/runs/run-1/secrets/write"
    assert json.loads(request.content) == {
        "step_run_id": "sr-1",
        "path": "certs/web",
        "values": {"key_b64": VALUE},
        "merge": False,
    }


@pytest.mark.asyncio
async def test_a_read_registers_what_it_returns(monkeypatch, step):
    _api(monkeypatch, lambda request: httpx.Response(200, json={"values": {"key_b64": VALUE}}))

    values = await WorkerHandlerServices().read_secret("certs/web")

    assert values == {"key_b64": VALUE}
    assert VALUE in (current_step_secrets() or set())


@pytest.mark.asyncio
async def test_a_read_of_nothing_is_none_and_a_delete_says_whether_it_deleted(monkeypatch, step):
    def _answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/read"):
            return httpx.Response(200, json={"values": None})
        return httpx.Response(200, json={"deleted": True})

    _api(monkeypatch, _answer)
    services = WorkerHandlerServices()

    assert await services.read_secret("certs/none") is None
    assert await services.delete_secret("certs/web") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (403, PermissionError),
        (422, ValueError),
        (413, ValueError),
        (404, RuntimeError),
        (409, RuntimeError),
        (503, RuntimeError),
    ],
)
async def test_the_api_answer_becomes_the_sdk_error(monkeypatch, step, status, error):
    _api(monkeypatch, lambda request: httpx.Response(status, json={"detail": "the reason"}))

    with pytest.raises(error, match="the reason"):
        await WorkerHandlerServices().read_secret("certs/web")


@pytest.mark.asyncio
async def test_a_validation_answer_names_where_but_never_echoes_the_input(monkeypatch, step):
    detail = [{"loc": ["body", "values"], "msg": "invalid", "input": VALUE}]
    _api(monkeypatch, lambda request: httpx.Response(422, json={"detail": detail}))

    with pytest.raises(ValueError) as exc:
        await WorkerHandlerServices().write_secret("certs/web", {"key_b64": VALUE})

    assert "body.values: invalid" in str(exc.value)
    assert VALUE not in str(exc.value)


@pytest.mark.asyncio
async def test_an_unreachable_api_is_a_runtime_error(monkeypatch, step):
    def _answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _api(monkeypatch, _answer)

    with pytest.raises(RuntimeError, match="could not be reached"):
        await WorkerHandlerServices().delete_secret("certs/web")


@pytest.mark.asyncio
async def test_a_handler_that_does_not_declare_writes_secrets_is_refused(monkeypatch):
    seen = _api(monkeypatch, lambda request: httpx.Response(200, json={"values": None}))
    token = bind_step_run(
        StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1, handler="container.run")
    )
    try:
        with pytest.raises(PermissionError, match="does not declare writes_secrets"):
            await WorkerHandlerServices().read_secret("certs/web")
    finally:
        reset_step_run(token)
    assert seen == []


@pytest.mark.asyncio
async def test_a_value_that_is_not_a_string_is_refused_before_anything_is_sent(monkeypatch, step):
    seen = _api(monkeypatch, lambda request: httpx.Response(200, json={}))

    with pytest.raises(ValueError, match="not a string"):
        await WorkerHandlerServices().write_secret("certs/web", {"serial": 42})  # type: ignore[dict-item]

    assert seen == []


class _SecretWriter:
    handler_id = "vendor.store"
    writes_secrets = True


class _Truthy:
    handler_id = "vendor.truthy"
    writes_secrets = "yes"


def test_the_registry_reads_writes_secrets_from_the_handler_class(monkeypatch):
    from packages.core.step_handlers import registry

    registry.ensure_handlers_loaded()
    for cls in (_SecretWriter, _Truthy):
        monkeypatch.setitem(
            registry._HANDLER_TYPES, cls.handler_id, registry._type_info_from_class(cls)
        )

    assert registry.writes_secrets("vendor.store") is True
    # Only a literal True declares it, as for the SDK's other flags.
    assert registry.writes_secrets("vendor.truthy") is False
    assert registry.writes_secrets("container.run") is False
    assert registry.writes_secrets("no.such_handler") is False
    assert registry.writes_secrets(None) is False
