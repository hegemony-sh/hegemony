# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Route-level tests for the public webhook ingress limit.

The per-endpoint rate limit inside ``process_webhook_trigger`` runs only after
a request has authenticated and been found not to be a duplicate. Every
rejection before that point -- bad signature, replayed idempotency key, source
IP outside the allowlist -- still costs a database round trip while spending no
tokens, so replaying one signed request was unmetered work.

These tests pin both halves of the fix: replays are now shed, and legitimate
duplicate retries still receive 409 rather than being converted into 429.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

import apps.api.services.webhooks as webhooks_service
from apps.api.models import (
    FlowDefinition,
    WebhookDelivery as WebhookDeliveryModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from apps.api.routers.hooks import trigger_webhook
from apps.api.services.webhooks import _buckets, _ingress_buckets
from packages.core.enums import WebhookAuthMode


@pytest.fixture(autouse=True)
def clear_buckets():
    """Reset all three limiter registries so tests cannot leak budget into each other."""
    _buckets.clear()
    _ingress_buckets.clear()
    webhooks_service._global_ingress_bucket = None
    yield
    _buckets.clear()
    _ingress_buckets.clear()
    webhooks_service._global_ingress_bucket = None


@pytest_asyncio.fixture
async def flow(db_session: AsyncSession):
    """A committed flow for the endpoint to point at."""
    flow = FlowDefinition(
        id=uuid4(),
        name="Ingress flow",
        definition_json={"nodes": [], "edges": [], "target_roles": [], "inputs": {}},
        committed_version=1,
    )
    db_session.add(flow)
    await db_session.commit()
    await db_session.refresh(flow)
    return flow


@pytest_asyncio.fixture
async def endpoint(db_session: AsyncSession, flow: FlowDefinition):
    """A bearer-auth endpoint with a deliberately tiny rate_limit_per_minute."""
    ep = WebhookEndpointModel(
        id=uuid4(),
        name="Ingress endpoint",
        enabled=True,
        path_token="token-ingress",
        auth_mode=WebhookAuthMode.BEARER,
        replay_window_seconds=300,
        # Small on purpose: the ingress budget is a multiple of this, so a
        # low value keeps the test from having to send hundreds of requests.
        rate_limit_per_minute=1,
        flow_id=flow.id,
        created_at=datetime.now(UTC),
        created_by="tests",
    )
    db_session.add(ep)
    await db_session.commit()
    await db_session.refresh(ep)
    return ep


def _make_request(body: bytes, headers: dict[str, str]) -> Request:
    """Build a real Starlette Request so the handler runs its actual body read."""
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/hooks/token-ingress",
        "raw_path": b"/hooks/token-ingress",
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("203.0.113.7", 51234),
        "server": ("testserver", 80),
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def _post(db_session: AsyncSession, *, idempotency_key: str, token: str = "tok") -> int:
    """POST to the public trigger endpoint and return the resulting status code."""
    status, _ = await _post_for_headers(db_session, idempotency_key=idempotency_key, token=token)
    return status


async def _post_for_headers(
    db_session: AsyncSession, *, idempotency_key: str, token: str = "tok"
) -> tuple[int, str | None]:
    """POST to the public trigger endpoint; the status code and ``Retry-After``.

    The handler signals rejections two different ways -- a JSONResponse for the
    duplicate and shed paths, a raised HTTPException for the rest -- so both are
    normalised here.
    """
    request = _make_request(
        b"{}",
        {
            "content-type": "application/json",
            "authorization": f"Bearer {token}",
            "x-idempotency-key": idempotency_key,
        },
    )
    try:
        response = await trigger_webhook("token-ingress", request, db=db_session)
    except HTTPException as exc:
        return exc.status_code, (exc.headers or {}).get("Retry-After")
    return getattr(response, "status_code", 202), getattr(response, "headers", {}).get(
        "Retry-After"
    )


async def _delivery_count(db_session: AsyncSession, endpoint_id) -> int:
    """Count delivery rows for an endpoint, to prove shed requests write none."""
    result = await db_session.execute(
        select(func.count())
        .select_from(WebhookDeliveryModel)
        .where(WebhookDeliveryModel.webhook_endpoint_id == endpoint_id)
    )
    return int(result.scalar_one())


@pytest.mark.asyncio
async def test_replayed_request_is_eventually_shed(
    db_session: AsyncSession,
    endpoint: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """A replayed idempotency key must stop costing database work.

    Before the ingress limit this loop returned 409 indefinitely: the replay
    reached check_idempotency -- a SELECT -- on every request and never
    consumed a rate-limit token.
    """
    monkeypatch.setattr(
        "apps.api.routers.hooks._resolve_webhook_secret_value",
        lambda *a, **k: _async_value("tok"),
    )

    # rate_limit_per_minute=1 and the default multiplier of 10 give a budget
    # of 10 requests before shedding starts.
    statuses = [await _post(db_session, idempotency_key="replayed") for _ in range(14)]

    assert 429 in statuses, f"replay was never shed: {statuses}"
    assert statuses[-1] == 429
    # The budget is spent, not merely reached once.
    assert statuses.count(429) >= 4, statuses


@pytest.mark.asyncio
async def test_shed_request_writes_no_delivery_row(
    db_session: AsyncSession,
    endpoint: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """Recording a shed request is the database write the guard exists to avoid."""
    monkeypatch.setattr(
        "apps.api.routers.hooks._resolve_webhook_secret_value",
        lambda *a, **k: _async_value("tok"),
    )

    for _ in range(10):
        await _post(db_session, idempotency_key="fill-the-budget")
    await db_session.commit()
    before = await _delivery_count(db_session, endpoint.id)

    assert await _post(db_session, idempotency_key="fill-the-budget") == 429
    await db_session.commit()

    assert await _delivery_count(db_session, endpoint.id) == before


@pytest.mark.asyncio
async def test_duplicate_retry_still_conflicts_rather_than_shedding(
    db_session: AsyncSession,
    endpoint: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """The fix must not turn idempotent retries into 429.

    This is why the ingress budget is a multiple of the endpoint's own limit
    and why the guard is a separate bucket registry: a client retrying a
    delivery a handful of times must still see 409, the status that tells it
    the original was accepted.
    """
    monkeypatch.setattr(
        "apps.api.routers.hooks._resolve_webhook_secret_value",
        lambda *a, **k: _async_value("tok"),
    )

    first = await _post(db_session, idempotency_key="ordinary-retry")
    assert first != 429, "the first delivery must never be shed"

    second = await _post(db_session, idempotency_key="ordinary-retry")
    assert second == 409, "a normal retry must not be shed as 429"


async def _async_value(value):
    """Wrap a value in a coroutine, so it can stand in for an async resolver."""
    return value


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The limiters' clock, moved by hand, and a secret that resolves to "tok"."""
    now = [1_000.0]
    monkeypatch.setattr("apps.api.services.webhooks.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "apps.api.routers.hooks._resolve_webhook_secret_value",
        lambda *a, **k: _async_value("tok"),
    )
    return now


@pytest.mark.asyncio
async def test_a_rate_limited_caller_can_retry_with_its_key_after_the_wait(
    db_session: AsyncSession, endpoint: WebhookEndpointModel, clock: list[float]
):
    """The promised wait is enough, and the refusal does not use up the key."""
    await _post(db_session, idempotency_key="first")
    # One request a minute.
    assert await _post_for_headers(db_session, idempotency_key="second") == (429, "60")

    clock[0] += 60
    assert await _post(db_session, idempotency_key="second") not in (409, 429)


def test_the_wait_counts_what_the_bucket_earned_since_the_refusal(clock: list[float]):
    """Recording the refusal takes time; the caller is not asked to wait it twice."""
    bucket = webhooks_service._RateLimitBucket(1)
    assert bucket.allow()
    assert not bucket.allow()
    assert bucket.seconds_until_token() == 60

    clock[0] += 10
    assert bucket.seconds_until_token() == 50
    clock[0] += 60
    assert bucket.seconds_until_token() == 0


@pytest.mark.asyncio
async def test_a_run_limit_passes_its_wait_on_and_frees_the_key(
    db_session: AsyncSession,
    endpoint: WebhookEndpointModel,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
):
    async def at_capacity(*args, **kwargs):
        raise HTTPException(429, detail="Run limit reached", headers={"Retry-After": "91"})

    monkeypatch.setattr(webhooks_service, "create_run_from_request", at_capacity)
    assert await _post_for_headers(db_session, idempotency_key="same") == (429, "91")
    clock[0] += 91
    # Not 409: the flow is asked again.
    assert await _post_for_headers(db_session, idempotency_key="same") == (429, "91")


@pytest.mark.asyncio
async def test_both_ingress_limits_say_when_to_retry(
    db_session: AsyncSession, endpoint: WebhookEndpointModel, clock: list[float]
):
    # Ten a minute for the endpoint: the next token takes 6 s.
    for _ in range(10):
        await _post(db_session, idempotency_key="replayed")
    assert await _post_for_headers(db_session, idempotency_key="replayed") == (429, "6")

    shared = webhooks_service._global_ingress_bucket
    assert shared is not None
    shared.tokens = 0.0
    assert await _post_for_headers(db_session, idempotency_key="other") == (429, "1")


@pytest.mark.asyncio
async def test_global_backstop_sheds_before_the_endpoint_lookup(
    db_session: AsyncSession,
    endpoint: WebhookEndpointModel,
    monkeypatch: pytest.MonkeyPatch,
):
    """A shed request must not reach the database at all.

    The per-endpoint budget cannot cover this: sizing it needs the endpoint
    row, so charging it still costs one indexed SELECT per request. The global
    backstop runs first, which is only meaningful if the query is genuinely
    skipped -- so assert on the session, not just the status code.
    """
    monkeypatch.setattr(
        "apps.api.routers.hooks._resolve_webhook_secret_value",
        lambda *a, **k: _async_value("tok"),
    )
    monkeypatch.setattr(
        "apps.api.routers.hooks.get_settings",
        lambda: SimpleNamespace(
            webhook_max_body_bytes=1_048_576,
            webhook_ingress_limit_multiplier=10,
            webhook_global_ingress_per_minute=3,
        ),
    )

    executed: list[int] = []
    real_execute = db_session.execute

    async def counting_execute(*args, **kwargs):
        executed.append(1)
        return await real_execute(*args, **kwargs)

    monkeypatch.setattr(db_session, "execute", counting_execute)

    # Spend the global budget of 3.
    for _ in range(3):
        await _post(db_session, idempotency_key=f"warm-{uuid4()}")
    queries_before = len(executed)

    status = await _post(db_session, idempotency_key="shed-me")

    assert status == 429
    assert len(executed) == queries_before, (
        "a shed request still hit the database; the backstop must run before the endpoint lookup"
    )
