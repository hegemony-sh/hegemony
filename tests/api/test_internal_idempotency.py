# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A service's internal write named with an Idempotency-Key is applied once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.models import InternalIdempotencyKey, RunEvent
from packages.core import get_settings
from tests.service_tokens import SCHEDULER_HEADERS, WORKER_HEADERS, use_service_tokens


@pytest.fixture(autouse=True)
def auth_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    use_service_tokens(monkeypatch)


def _event(message: str = "hello") -> dict:
    return {"kind": "log", "message": message, "attrs": {}}


async def _events(db_session, run_id) -> int:
    return await db_session.scalar(
        select(func.count()).select_from(RunEvent).where(RunEvent.run_id == run_id)
    )


async def _post(api_client, run_id, key: str | None, *, body=None, headers=WORKER_HEADERS):
    extra = {} if key is None else {"Idempotency-Key": key}
    return await api_client.post(
        f"/internal/runs/{run_id}/events", json=body or _event(), headers={**headers, **extra}
    )


@pytest.mark.asyncio
async def test_a_repeat_gets_the_first_answer_and_writes_nothing(
    api_client, db_session, sample_run
):
    before = await _events(db_session, sample_run.id)
    first = await _post(api_client, sample_run.id, "k-1")
    # A repeat may carry a value that changed in between: the first one wins.
    again = await _post(api_client, sample_run.id, "k-1", body=_event("changed"))

    assert first.status_code == 201, first.text
    assert again.status_code == first.status_code
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers
    assert await _events(db_session, sample_run.id) == before + 1


@pytest.mark.asyncio
async def test_without_a_key_every_request_writes(api_client, db_session, sample_run):
    before = await _events(db_session, sample_run.id)
    await _post(api_client, sample_run.id, None)
    await _post(api_client, sample_run.id, None)
    assert await _events(db_session, sample_run.id) == before + 2


@pytest.mark.asyncio
async def test_different_keys_write_separately(api_client, db_session, sample_run):
    before = await _events(db_session, sample_run.id)
    await _post(api_client, sample_run.id, "k-a")
    await _post(api_client, sample_run.id, "k-b")
    assert await _events(db_session, sample_run.id) == before + 2


@pytest.mark.asyncio
async def test_a_key_used_for_another_request_is_refused(api_client, sample_run, db_session):
    await _post(api_client, sample_run.id, "k-2")
    other = await api_client.post(
        "/internal/workers/heartbeat",
        json={"worker_id": "w1", "host_task_queue": "q", "capabilities": []},
        headers={**WORKER_HEADERS, "Idempotency-Key": "k-2"},
    )
    assert other.status_code == 422, other.text


@pytest.mark.asyncio
async def test_services_have_separate_key_spaces(api_client, db_session, sample_run):
    """The scheduler's key never replays a worker's answer (here: it is refused on its own)."""
    await _post(api_client, sample_run.id, "k-3")
    response = await _post(api_client, sample_run.id, "k-3", headers=SCHEDULER_HEADERS)
    assert response.status_code == 403
    assert "idempotent-replayed" not in response.headers


@pytest.mark.asyncio
async def test_an_invalid_key_is_refused(api_client, sample_run):
    response = await _post(api_client, sample_run.id, "has spaces")
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_a_refused_request_is_not_kept(api_client, db_session):
    """A 404 applied nothing: it is not kept, and the same key is processed again."""
    missing = uuid4()
    first = await _post(api_client, missing, "k-4")
    again = await _post(api_client, missing, "k-4")
    assert first.status_code == again.status_code == 404
    assert "idempotent-replayed" not in again.headers
    assert await db_session.get(InternalIdempotencyKey, ("worker", "k-4")) is None


@pytest.mark.asyncio
async def test_a_malformed_secret_write_stores_no_secret(api_client, db_session, sample_run):
    """A 422 echoes the request body, a secret's values included: it must not be kept."""
    response = await api_client.post(
        f"/internal/runs/{sample_run.id}/secrets/write",
        json={"step_run_id": str(uuid4()), "values": {"password": "s3cret-value"}},
        headers={**WORKER_HEADERS, "Idempotency-Key": "secret-422"},
    )
    assert response.status_code == 422
    assert "s3cret-value" in response.text  # the echo this test is about
    db_session.expire_all()
    assert await db_session.get(InternalIdempotencyKey, ("worker", "secret-422")) is None
    rows = (await db_session.scalars(select(InternalIdempotencyKey.response_body))).all()
    assert not any(b"s3cret-value" in (body or b"") for body in rows)


@pytest.mark.asyncio
async def test_a_request_still_processed_answers_retry_later(api_client, db_session, sample_run):
    db_session.add(
        InternalIdempotencyKey(
            service="worker",
            key="k-5",
            method="POST",
            path=f"/internal/runs/{sample_run.id}/events",
            created_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    response = await _post(api_client, sample_run.id, "k-5")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.headers["idempotent-in-progress"] == "true"


@pytest.mark.asyncio
async def test_an_abandoned_request_is_taken_over(api_client, db_session, sample_run):
    before = await _events(db_session, sample_run.id)
    db_session.add(
        InternalIdempotencyKey(
            service="worker",
            key="k-6",
            method="POST",
            path=f"/internal/runs/{sample_run.id}/events",
            created_at=datetime.now(UTC) - timedelta(minutes=10),
            alive_at=datetime.now(UTC) - timedelta(minutes=10),
        )
    )
    await db_session.commit()
    response = await _post(api_client, sample_run.id, "k-6")
    assert response.status_code == 201, response.text
    assert await _events(db_session, sample_run.id) == before + 1


@pytest.mark.asyncio
async def test_a_read_ignores_the_key(api_client, sample_run):
    response = await api_client.get(
        f"/internal/runs/{sample_run.id}", headers={**WORKER_HEADERS, "Idempotency-Key": "k-7"}
    )
    assert response.status_code == 200
    assert "idempotent-replayed" not in response.headers


@pytest.mark.asyncio
async def test_the_pruning_job_deletes_old_answers(db_session):
    from apps.api.services.maintenance.jobs.internal_idempotency_key_pruning import run

    now = datetime.now(UTC)
    db_session.add_all(
        [
            InternalIdempotencyKey(
                service="worker",
                key="old",
                method="POST",
                path="/x",
                created_at=now - timedelta(days=2),
                completed_at=now - timedelta(days=2),
            ),
            InternalIdempotencyKey(
                service="worker", key="new", method="POST", path="/x", created_at=now
            ),
        ]
    )
    await db_session.commit()
    result = await run(db_session, now)
    await db_session.commit()
    assert result.affected == 1
    keys = (await db_session.scalars(select(InternalIdempotencyKey.key))).all()
    assert keys == ["new"]


# -- the middleware itself, on a bare ASGI app ------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    """The middleware's sessions share ``db_session``, one user at a time."""
    import asyncio
    from contextlib import asynccontextmanager

    import apps.api.db as db_module

    lock = asyncio.Lock()

    @asynccontextmanager
    async def factory():
        async with lock:
            yield db_session

    monkeypatch.setattr(db_module, "async_session_factory", factory)
    return factory


def _scope(key: str) -> dict:
    from types import SimpleNamespace

    return {
        "type": "http",
        "method": "POST",
        "path": "/x",
        "headers": [(b"idempotency-key", key.encode())],
        "state": {
            "rbac_rule": SimpleNamespace(policy="service"),
            "service_identity": SimpleNamespace(kind="worker"),
        },
    }


def _app(status: int = 201, headers=(), body: bytes = b'{"ok":true}', calls=None, wait=0.0):
    import asyncio

    async def app(scope, receive, send):
        if calls is not None:
            calls.append(scope["path"])
        if wait:
            await asyncio.sleep(wait)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json"), *headers],
            }
        )
        await send({"type": "http.response.body", "body": body})

    return app


async def _call(app, key: str, send=None) -> list[dict]:
    from apps.api.internal_idempotency import InternalIdempotencyMiddleware

    sent: list[dict] = []

    async def collect(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    await InternalIdempotencyMiddleware(app)(_scope(key), receive, send or collect)
    return sent


async def _row(db_session, key: str):
    db_session.expire_all()
    return await db_session.get(InternalIdempotencyKey, ("worker", key))


@pytest.mark.asyncio
async def test_a_no_store_answer_is_not_kept(db_session, sessions):
    """An answer carrying a credential is never stored; a repeat is processed again."""
    calls: list[str] = []
    app = _app(
        headers=[(b"cache-control", b"no-store")], body=b'{"values":{"p":"s3cret"}}', calls=calls
    )
    first = await _call(app, "cred-1")
    again = await _call(app, "cred-1")
    assert first[0]["status"] == again[0]["status"] == 201
    assert len(calls) == 2
    assert await _row(db_session, "cred-1") is None


@pytest.mark.asyncio
async def test_a_lost_connection_does_not_free_an_applied_write(db_session, sessions):
    """The answer is kept before it is sent: a repeat after a failed send is replayed."""
    calls: list[str] = []
    app = _app(calls=calls)

    async def broken(message):
        raise OSError("connection reset")

    with pytest.raises(OSError):
        await _call(app, "lost-1", send=broken)
    row = await _row(db_session, "lost-1")
    assert row is not None and row.completed_at is not None
    again = await _call(app, "lost-1")
    assert len(calls) == 1
    assert (b"idempotent-replayed", b"true") in again[0]["headers"]


@pytest.mark.asyncio
async def test_a_long_request_renews_its_claim(db_session, sessions, monkeypatch):
    """A request processed longer than the abandon time is not taken over."""
    from apps.api import internal_idempotency as module

    monkeypatch.setattr(module, "_RENEW_EVERY", timedelta(milliseconds=20))
    seen: list = []

    async def app(scope, receive, send):
        import asyncio

        async def alive_at():
            async with sessions():
                return (await _row(db_session, "long-1")).alive_at

        first = await alive_at()
        await asyncio.sleep(0.1)
        seen.extend([first, await alive_at()])
        await _app()(scope, receive, send)

    await _call(app, "long-1")
    assert seen[1] > seen[0]


@pytest.mark.asyncio
async def test_only_the_claims_holder_completes_or_frees_it(db_session, sessions):
    """After a takeover, the first request can neither overwrite nor free the key."""
    from apps.api.internal_idempotency import _complete, _release

    db_session.add(
        InternalIdempotencyKey(
            service="worker", key="own-1", method="POST", path="/x", claim_id="new-holder"
        )
    )
    await db_session.commit()
    await _complete("worker", "own-1", "old-holder", 200, None, b"stale")
    await _release("worker", "own-1", "old-holder")
    row = await _row(db_session, "own-1")
    assert row is not None and row.completed_at is None and row.response_body is None


#: Every internal write, sorted by whether its answer may be kept. A new
#: write route fails the test below until someone puts it in one of the two:
#: an answer that holds a credential (a secret's values, a token, a password)
#: must be ``no_store``, never kept.
NO_STORE_ROUTES = {
    ("POST", "/internal/runs/{run_id}/secrets/read"),
    ("POST", "/internal/runs/{run_id}/step-access"),
    ("POST", "/internal/runs/{run_id}/tf-state-access"),
    ("POST", "/internal/runs/{run_id}/file-links"),
}
KEPT_ROUTES = {
    ("POST", "/internal/runs"),
    ("PATCH", "/internal/runs/{run_id}"),
    ("POST", "/internal/runs/{run_id}/cancel"),
    ("PUT", "/internal/runs/{run_id}/run-vars"),
    ("PATCH", "/internal/step-runs/{step_run_id}"),
    ("POST", "/internal/step-runs/{step_run_id}/window-wait/settle"),
    ("POST", "/internal/runs/{run_id}/events"),
    ("POST", "/internal/runs/{run_id}/artifacts"),
    ("POST", "/internal/runs/{run_id}/artifacts/upload"),
    ("DELETE", "/internal/runs/{run_id}/tf-state-access/{token_id}"),
    ("POST", "/internal/runs/{run_id}/tf-state-hold/release"),
    ("DELETE", "/internal/runs/{run_id}/step-access/{provider}"),
    ("POST", "/internal/runs/{run_id}/secrets/write"),
    ("POST", "/internal/runs/{run_id}/secrets/delete"),
    ("POST", "/internal/runs/{run_id}/inventory/sync"),
    ("POST", "/internal/runs/{run_id}/ssh-host-keys/trust"),
    ("POST", "/internal/runs/{run_id}/ssh-host-keys/learn"),
    ("POST", "/internal/runs/{run_id}/ssh-host-keys/mismatch"),
    ("DELETE", "/internal/runs/{run_id}/file-links/{token_id}"),
    ("POST", "/internal/runs/{run_id}/approvals"),
    ("PATCH", "/internal/approvals/{approval_id}"),
    ("POST", "/internal/approvals/{approval_id}/external-check"),
    ("POST", "/internal/runs/{run_id}/step-runs"),
    ("POST", "/internal/runs/{run_id}/assign-shared-worker"),
    ("POST", "/api/v1/monitors"),
    ("PATCH", "/api/v1/monitors/{monitor_db_id}"),
    ("POST", "/api/v1/monitor-samples/batch"),
    ("POST", "/api/v1/monitors/finalize-for-run/{run_id}"),
    ("POST", "/api/v1/monitors/set-status-for-run/{run_id}"),
    ("POST", "/internal/schedules/{schedule_id}/trigger"),
    ("POST", "/internal/maintenance/tick"),
    ("POST", "/internal/runtime/env-keys"),
    ("DELETE", "/internal/runtime/env-keys/{worker_id}"),
    ("POST", "/internal/workers/heartbeat"),
}


def test_every_internal_write_is_classified_kept_or_no_store():
    """Opt-in: a credential reaches the database only if someone lists its route as kept."""
    from fastapi.routing import APIRoute

    from apps.api.auth.service_identity import internal_route_access
    from apps.api.internal_idempotency import no_store
    from apps.api.main import app

    writes = {
        (method, path)
        for method, path in internal_route_access()
        if method in {"POST", "PUT", "PATCH", "DELETE"}
    }
    assert not NO_STORE_ROUTES & KEPT_ROUTES
    assert writes == NO_STORE_ROUTES | KEPT_ROUTES, (
        "classify each internal write route in NO_STORE_ROUTES or KEPT_ROUTES"
    )
    marked = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        and any(d.call is no_store for d in route.dependant.dependencies)
        for method in route.methods
    }
    assert marked & writes == NO_STORE_ROUTES


@pytest.mark.asyncio
async def test_a_key_still_processed_for_another_request_is_refused(
    api_client, db_session, sample_run
):
    """The binding is checked before "retry later", and blocks a takeover."""
    db_session.add(
        InternalIdempotencyKey(
            service="worker",
            key="bind-1",
            method="POST",
            path="/internal/runs/other/events",
            created_at=datetime.now(UTC) - timedelta(minutes=10),
            alive_at=datetime.now(UTC) - timedelta(minutes=10),
        )
    )
    await db_session.commit()
    before = await _events(db_session, sample_run.id)
    response = await _post(api_client, sample_run.id, "bind-1")
    assert response.status_code == 422
    assert await _events(db_session, sample_run.id) == before


@pytest.mark.asyncio
async def test_the_answer_is_sent_even_when_keeping_it_fails(db_session, sessions, monkeypatch):
    """The write is applied: the client must learn so, or it retries it."""
    from apps.api import internal_idempotency as module

    async def broken(*args, **kwargs):
        raise RuntimeError("database briefly down")

    monkeypatch.setattr(module, "_complete", broken)
    sent = await _call(_app(), "keep-fail-1")
    assert sent[0]["status"] == 201
    assert sent[1]["body"] == b'{"ok":true}'


@pytest.mark.asyncio
async def test_the_pruning_job_deletes_in_bounded_batches(db_session, monkeypatch):
    from apps.api.services.maintenance.jobs.internal_idempotency_key_pruning import run

    settings = get_settings()
    monkeypatch.setattr(settings, "maintenance_internal_idempotency_key_pruning_batch_size", 2)
    monkeypatch.setattr(settings, "maintenance_internal_idempotency_key_pruning_max_batches", 2)
    now = datetime.now(UTC)
    db_session.add_all(
        [
            InternalIdempotencyKey(
                service="worker",
                key=f"batch-{i}",
                method="POST",
                path="/x",
                created_at=now - timedelta(days=2, minutes=i),
                completed_at=now - timedelta(days=2, minutes=i),
            )
            for i in range(5)
        ]
    )
    await db_session.commit()
    first = await run(db_session, now)
    await db_session.commit()
    assert (first.affected, first.notes["batches"]) == (4, 2)
    second = await run(db_session, now)
    await db_session.commit()
    assert second.affected == 1


@pytest.mark.asyncio
async def test_the_pruning_job_keeps_a_live_unfinished_claim(db_session):
    """An unfinished claim past the retention window survives while it is renewed."""
    from apps.api.services.maintenance.jobs.internal_idempotency_key_pruning import run

    now = datetime.now(UTC)
    old = now - timedelta(days=2)
    db_session.add_all(
        [
            InternalIdempotencyKey(
                service="worker",
                key="live",
                method="POST",
                path="/x",
                created_at=old,
                alive_at=now,
            ),
            InternalIdempotencyKey(
                service="worker",
                key="abandoned",
                method="POST",
                path="/x",
                created_at=old,
                alive_at=old,
            ),
            InternalIdempotencyKey(
                service="worker",
                key="done",
                method="POST",
                path="/x",
                created_at=old,
                alive_at=old,
                completed_at=old,
                response_status=201,
            ),
        ]
    )
    await db_session.commit()
    await run(db_session, now)
    await db_session.commit()
    db_session.expire_all()
    keys = set((await db_session.scalars(select(InternalIdempotencyKey.key))).all())
    assert keys == {"live"}


def test_the_largest_pruning_batch_fits_asyncpgs_parameter_limit():
    """The delete at the highest accepted batch size binds at most 32767 parameters."""
    from datetime import UTC, datetime

    from sqlalchemy.dialects.postgresql import asyncpg

    from apps.api.services.maintenance.jobs.internal_idempotency_key_pruning import (
        _delete_batch,
        _prunable,
    )
    from packages.core.settings import Settings

    field = Settings.model_fields["maintenance_internal_idempotency_key_pruning_batch_size"]
    largest = next(m.le for m in field.metadata if getattr(m, "le", None) is not None)
    now = datetime.now(UTC)
    statement = _delete_batch([("worker", f"k{i}") for i in range(largest)], _prunable(now, now))
    compiled = statement.compile(
        dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
    )
    assert len(compiled.positiontup or compiled.params) <= 32767
    assert len(compiled.positiontup or compiled.params) == 2 * largest + 2
