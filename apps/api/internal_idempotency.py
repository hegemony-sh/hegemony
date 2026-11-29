# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Repeatable internal writes: the ``Idempotency-Key`` header.

A worker that sends a write and loses the answer (a dropped connection, a
timeout, a retry of its activity) cannot tell whether the API applied it.
So it names the write with a key, and sends the same key when it tries
again. The first request with a key is processed; every later one with the
same key gets the first one's answer back, with ``Idempotent-Replayed: true``,
and writes nothing.

- Only the internal routes (policy ``service``) and only writes (POST, PUT,
  PATCH, DELETE). A request without the header is processed as always, so
  workers from before the header keep working.
- The key names one logical write; the first request wins. A repeat is not
  compared with it, except that it must be the same method and path (else
  422): a repeat may carry a value that changed in between, such as a
  monitor's duration in a repeated end event.
- Keys are kept per kind of service (``worker``, ``scheduler``).
- Only a success (2xx) is kept. A refused or failed write applied nothing,
  so its next try is simply processed again; and an error answer may echo
  the request (a 422 lists the fields it got, a secret's values included).
- An answer marked ``Cache-Control: no-store`` is not kept either: routes
  that hand out a credential (a secret's values, a token, a registry
  password) mark theirs, so no credential is stored in the database. A
  repeat of such a write is processed again.
- The answer is kept before it is sent, so a connection lost while sending
  it does not free the key of a write that was applied.
- A repeat that arrives while the first is still processed gets 503 with
  ``Retry-After: 1``, which every retry path of the worker already retries.
  The request processing a key renews its claim every ``_RENEW_EVERY``; a
  claim not renewed for ``ABANDONED_AFTER`` (the API stopped while
  processing it) is given up, and the next try takes the key. Only the
  request holding the claim can complete or free it.
- Answers are pruned after ``HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS``
  by the ``internal_idempotency_key_pruning`` maintenance job.

What it cannot cover: the API applying a write and stopping before it keeps
the answer. The key is then free again after ``ABANDONED_AFTER``, and a
retry writes a second time. Answers are buffered whole before they are sent,
which suits the small JSON answers of internal writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Response
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import db as db_module
from .models import InternalIdempotencyKey

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

HEADER = b"idempotency-key"
REPLAYED_HEADER = b"idempotent-replayed"
#: On the 503 for a key whose first request is still processed: the worker's
#: retry helpers wait longer for this answer than for other 503s.
IN_PROGRESS_HEADER = b"idempotent-in-progress"
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: Letters, digits and ``._:/@+=-``, at most 200: a UUID or a name like
#: ``monitor:<id>:end``.
_KEY_RE = re.compile(r"^[A-Za-z0-9._:/@+=-]{1,200}$")
#: How often the request processing a key renews its claim.
_RENEW_EVERY = timedelta(seconds=30)
#: A claim not renewed for this long is taken to be lost (the API stopped).
ABANDONED_AFTER = timedelta(minutes=2)


def no_store(response: Response) -> None:
    """Route dependency for an answer that carries a credential.

    Marks it ``Cache-Control: no-store``: no cache keeps it, and neither does
    this middleware, so the credential is never stored in the database.
    """
    response.headers["Cache-Control"] = "no-store"


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return None


def _service_route(scope: Scope) -> str | None:
    """The kind of service of an internal write, or None when the header does not apply."""
    if scope.get("type") != "http" or scope.get("method") not in _WRITE_METHODS:
        return None
    state = scope.get("state") or {}
    rule = state.get("rbac_rule")
    if rule is None or getattr(rule, "policy", None) != "service":
        return None
    identity = state.get("service_identity")
    # None only with authentication disabled, which the API refuses in production.
    return getattr(identity, "kind", None) or "unverified"


async def _json(send: Send, status: int, detail: str, headers: list[tuple[bytes, bytes]]) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), *headers],
        }
    )
    await send({"type": "http.response.body", "body": body})


class InternalIdempotencyMiddleware:
    """Keeps the answer of an internal write named by ``Idempotency-Key``; runs inside RBAC."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:  # noqa: D102 - ASGI
        service = _service_route(scope)
        key = _header(scope, HEADER) if service is not None else None
        if service is None or key is None:
            await self.app(scope, receive, send)
            return
        if not _KEY_RE.match(key):
            await _json(send, 400, "Invalid Idempotency-Key", [])
            return

        method, path = scope["method"], scope["path"]
        claim = await _claim(service, key, method, path)
        if isinstance(claim, InternalIdempotencyKey) or claim is None:
            await _answer_repeat(send, claim, method, path)
            return

        # The whole answer is held back until it is kept (or the key freed):
        # a connection lost while sending must not free an applied write.
        start: Message | None = None
        body = bytearray()
        settled = False

        async def settle_and_send() -> None:
            nonlocal settled
            settled = True
            assert start is not None
            status = start["status"]
            headers = start.get("headers", [])
            try:
                if not 200 <= status < 300 or _no_store(headers):
                    await _release(service, key, claim)
                else:
                    await _complete(
                        service, key, claim, status, _content_type(headers), bytes(body)
                    )
            except Exception:
                # The write is applied: still tell the client so, or it retries.
                # The claim then lapses after ABANDONED_AFTER, and a later
                # repeat would be processed again.
                logger.exception(
                    "Could not keep the answer of an internal write",
                    extra={"action": "internal_idempotency_keep_failed", "service": service},
                )
            await send(start)
            await send({"type": "http.response.body", "body": bytes(body)})

        async def capture(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    await settle_and_send()
            else:
                await send(message)

        renewer = asyncio.create_task(_renew(service, key, claim))
        try:
            await self.app(scope, receive, capture)
        except BaseException:
            if not settled:
                await _release(service, key, claim)
            raise
        finally:
            renewer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewer
        if not settled:
            if start is None:  # the app answered nothing
                await _release(service, key, claim)
            else:
                await settle_and_send()


def _content_type(headers: list[tuple[bytes, bytes]]) -> str | None:
    for name, value in headers:
        if name.lower() == b"content-type":
            return value.decode("latin-1")
    return None


def _no_store(headers: list[tuple[bytes, bytes]]) -> bool:
    for name, value in headers:
        if name.lower() == b"cache-control" and b"no-store" in value.lower():
            return True
    return False


async def _renew(service: str, key: str, claim: str) -> None:
    """Keep the claim alive while its request is processed."""
    while True:
        await asyncio.sleep(_RENEW_EVERY.total_seconds())
        try:
            async with db_module.async_session_factory() as db:
                await db.execute(
                    update(InternalIdempotencyKey)
                    .where(
                        InternalIdempotencyKey.service == service,
                        InternalIdempotencyKey.key == key,
                        InternalIdempotencyKey.claim_id == claim,
                        InternalIdempotencyKey.completed_at.is_(None),
                    )
                    .values(alive_at=datetime.now(UTC))
                )
                await db.commit()
        except Exception:  # a missed renewal only shortens the claim
            logger.warning("Could not renew an internal write's claim", exc_info=True)


async def _claim(
    service: str, key: str, method: str, path: str
) -> str | InternalIdempotencyKey | None:
    """A new claim id when this request may process the write; else the kept row.

    None when the row vanished in between (pruned): the caller answers 503
    and the next try claims the key.
    """
    now = datetime.now(UTC)
    claim = str(uuid.uuid4())
    async with db_module.async_session_factory() as db:
        # PostgreSQL in production; SQLite where the test suite runs.
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        inserted = await db.execute(
            insert(InternalIdempotencyKey)
            .values(
                service=service,
                key=key,
                method=method,
                path=path,
                claim_id=claim,
                created_at=now,
                alive_at=now,
            )
            .on_conflict_do_nothing()
            .returning(InternalIdempotencyKey.key)
        )
        if inserted.first() is not None:
            await db.commit()
            return claim
        row = await db.get(InternalIdempotencyKey, (service, key), populate_existing=True)
        if row is None:
            # Pruned in between: the next try claims it.
            await db.commit()
            return None
        alive = row.alive_at
        if alive.tzinfo is None:  # SQLite keeps no time zone; the value is UTC
            alive = alive.replace(tzinfo=UTC)
        same_request = (row.method, row.path) == (method, path)
        if row.completed_at is None and same_request and alive < now - ABANDONED_AFTER:
            if await _take_over(db, service, key, row.claim_id, claim, now):
                await db.commit()
                logger.warning(
                    "Took over an unfinished internal write: %s %s",
                    method,
                    path,
                    extra={"action": "internal_idempotency_takeover", "service": service},
                )
                return claim
            # The holder renewed (or finished) in between: answer from the row as it is now.
            row = await db.get(InternalIdempotencyKey, (service, key), populate_existing=True)
        await db.commit()
        return row


async def _take_over(
    db: Any, service: str, key: str, stale_claim: str, claim: str, now: datetime
) -> bool:
    """Take a stale claim over, if it is still stale when the update runs.

    The staleness is checked again in the update itself: a renewal that
    commits after the row was read keeps the claim with its holder, so two
    requests never process one key at once.
    """
    taken = await db.execute(
        update(InternalIdempotencyKey)
        .where(
            InternalIdempotencyKey.service == service,
            InternalIdempotencyKey.key == key,
            InternalIdempotencyKey.claim_id == stale_claim,
            InternalIdempotencyKey.completed_at.is_(None),
            InternalIdempotencyKey.alive_at < now - ABANDONED_AFTER,
        )
        .values(claim_id=claim, alive_at=now)
        .returning(InternalIdempotencyKey.key)
        # The database decides; no in-Python evaluation against loaded rows.
        .execution_options(synchronize_session=False)
    )
    return taken.first() is not None


async def _answer_repeat(
    send: Send, row: InternalIdempotencyKey | None, method: str, path: str
) -> None:
    if row is not None and (row.method, row.path) != (method, path):
        await _json(send, 422, "Idempotency-Key already used for another request", [])
        return
    if row is None or row.completed_at is None:
        await _json(
            send,
            503,
            "The first request with this Idempotency-Key is still being processed",
            [(b"retry-after", b"1"), (IN_PROGRESS_HEADER, b"true")],
        )
        return
    headers = [(REPLAYED_HEADER, b"true")]
    if row.response_content_type:
        headers.append((b"content-type", row.response_content_type.encode("latin-1")))
    await send(
        {"type": "http.response.start", "status": row.response_status or 200, "headers": headers}
    )
    await send({"type": "http.response.body", "body": row.response_body or b""})


async def _complete(
    service: str, key: str, claim: str, status: int, content_type: str | None, body: bytes
) -> None:
    """Keep the answer, if this request still holds the claim."""
    async with db_module.async_session_factory() as db:
        await db.execute(
            update(InternalIdempotencyKey)
            .where(
                InternalIdempotencyKey.service == service,
                InternalIdempotencyKey.key == key,
                InternalIdempotencyKey.claim_id == claim,
                InternalIdempotencyKey.completed_at.is_(None),
            )
            .values(
                response_status=status,
                response_content_type=content_type,
                response_body=body,
                completed_at=datetime.now(UTC),
            )
        )
        await db.commit()


async def _release(service: str, key: str, claim: str) -> None:
    """Free the key, so the next try is processed again; only by the claim's holder."""
    async with db_module.async_session_factory() as db:
        await db.execute(
            delete(InternalIdempotencyKey).where(
                InternalIdempotencyKey.service == service,
                InternalIdempotencyKey.key == key,
                InternalIdempotencyKey.claim_id == claim,
                InternalIdempotencyKey.completed_at.is_(None),
            )
        )
        await db.commit()
