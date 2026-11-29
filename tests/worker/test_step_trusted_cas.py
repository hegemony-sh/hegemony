# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's trusted CAs: the worker hands each step its run organization's bundle.

The internal API is replaced by an ``httpx.MockTransport``. What is checked:
the worker asks for the bundle of the step's own run (the API, not the worker,
picks the organization from it), asks once per step attempt, and fails loudly
rather than handing a step less than its organization trusts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest

from apps.worker.step_handlers import trusted_cas
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

PEM = "-----BEGIN CERTIFICATE-----\nT1JH\n-----END CERTIFICATE-----\n"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    trusted_cas.clear_cache()
    yield
    trusted_cas.clear_cache()


def _binding(run_id: str = "run-1", attempt: int = 1) -> StepRunBinding:
    return StepRunBinding(
        run_id=run_id,
        step_run_id=f"sr-{run_id}",
        attempt=attempt,
        step_id="tls",
        handler="probe.tls",
    )


def _bind(run_id: str = "run-1", attempt: int = 1):
    """Bind an attempt as the step dispatch does, with its bundle slot."""
    binding = _binding(run_id, attempt)
    trusted_cas.begin_step_trusted_cas(binding)
    return bind_step_run(binding)


def _api(monkeypatch, answer: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def _client(**kwargs):
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(trusted_cas.httpx, "AsyncClient", _client)
    return seen


async def test_a_step_gets_its_runs_bundle_once_per_attempt(monkeypatch):
    seen = _api(monkeypatch, lambda request: httpx.Response(200, json={"pem": PEM, "count": 1}))
    services = WorkerHandlerServices()
    token = _bind("run-1")
    try:
        assert await services.trusted_ca_certificates() == PEM
        assert await services.trusted_ca_certificates() == PEM
    finally:
        reset_step_run(token)
    assert [request.url.path for request in seen] == ["/internal/runs/run-1/trusted-cas"]
    trusted_cas.end_step_trusted_cas(_binding("run-1"))

    # A retry is a new attempt: it sees a list an admin changed meanwhile.
    token = _bind("run-1", attempt=2)
    try:
        await services.trusted_ca_certificates()
    finally:
        reset_step_run(token)
    assert len(seen) == 2


async def test_each_run_asks_for_its_own_bundle(monkeypatch):
    bundles = {"run-a": PEM, "run-b": ""}

    def answer(request: httpx.Request) -> httpx.Response:
        run_id = request.url.path.split("/")[3]
        return httpx.Response(200, json={"pem": bundles[run_id], "count": 1})

    _api(monkeypatch, answer)
    services = WorkerHandlerServices()
    got = {}
    for run_id in bundles:
        token = _bind(run_id)
        try:
            got[run_id] = await services.trusted_ca_certificates()
        finally:
            reset_step_run(token)
    # An empty bundle is "no extra CA", which the SDK treats as the system store alone.
    assert got == {"run-a": PEM, "run-b": ""}


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404, json={"detail": "Run not found"}), httpx.Response(200, json={})],
    ids=["refused", "no-pem"],
)
async def test_an_unusable_answer_fails_the_call(monkeypatch, response):
    _api(monkeypatch, lambda request: response)
    token = _bind()
    try:
        with pytest.raises(RuntimeError):
            await WorkerHandlerServices().trusted_ca_certificates()
    finally:
        reset_step_run(token)


async def test_outside_a_step_there_is_no_run_to_ask_for():
    with pytest.raises(RuntimeError, match="only available while a step runs"):
        await WorkerHandlerServices().trusted_ca_certificates()


async def test_the_sdk_helper_handlers_use_sees_the_runs_bundle(monkeypatch):
    """Handlers read the list through hegemony_step_sdk.trust, which this host now serves."""
    from hegemony_step_sdk.trust import org_trusted_ca_pem

    _api(monkeypatch, lambda request: httpx.Response(200, json={"pem": PEM, "count": 1}))
    token = _bind("run-1")
    try:
        assert await org_trusted_ca_pem(WorkerHandlerServices()) == PEM
    finally:
        reset_step_run(token)


async def test_a_failed_fetch_is_not_kept_and_an_ended_attempt_is_forgotten(monkeypatch):
    """Only running attempts are held: a failure leaves nothing, the attempt's end frees its slot."""
    answers = [httpx.Response(503), httpx.Response(200, json={"pem": PEM, "count": 1})]
    seen = _api(monkeypatch, lambda request: answers.pop(0) if len(answers) > 1 else answers[0])
    # One try per call, so the 503 reaches the step.
    monkeypatch.setattr("apps.worker.api_utils._API_RETRY_ATTEMPTS", 1)
    token = _bind("run-1")
    try:
        with pytest.raises(RuntimeError):
            await WorkerHandlerServices().trusted_ca_certificates()
        # The next call asks again, and that answer is kept for the attempt.
        assert await WorkerHandlerServices().trusted_ca_certificates() == PEM
        assert await WorkerHandlerServices().trusted_ca_certificates() == PEM
    finally:
        reset_step_run(token)
    assert len(seen) == 2
    trusted_cas.end_step_trusted_cas(_binding("run-1"))
    assert trusted_cas._attempts == {}


async def test_many_attempts_do_not_evict_a_running_one(monkeypatch):
    """A long step keeps its bundle however many other attempts come and go meanwhile."""
    seen = _api(monkeypatch, lambda request: httpx.Response(200, json={"pem": PEM, "count": 1}))
    services = WorkerHandlerServices()
    token = _bind("long")
    try:
        assert await services.trusted_ca_certificates() == PEM
    finally:
        reset_step_run(token)
    for index in range(300):
        other = _bind(f"other-{index}")
        try:
            await services.trusted_ca_certificates()
        finally:
            reset_step_run(other)
            trusted_cas.end_step_trusted_cas(_binding(f"other-{index}"))
    again = bind_step_run(_binding("long"))
    try:
        assert await services.trusted_ca_certificates() == PEM
    finally:
        reset_step_run(again)
    long_fetches = [r for r in seen if r.url.path == "/internal/runs/long/trusted-cas"]
    assert len(long_fetches) == 1
    assert list(trusted_cas._attempts) == [_binding("long").cancellation_key]
