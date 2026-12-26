# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Connection tests of secret backends and file repositories, and their last outcome.

One place for the checks themselves and for keeping what they found. The
``connection_checks`` maintenance job, the manual "Test connection" endpoints
and the platform health page all go through here; the first two also keep the
outcome on the row (``last_tested_at``, ``last_test_ok``, ``last_test_error``),
which is the health the settings pages show.

Every check only reads: a passing one says that the service answers, accepts
the credentials and can be listed, not that a write would succeed.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CONNECTION_TEST_INPUTS, FileRepository, SecretBackend
from .storage import StorageConnectionTestOutcome, StorageKindInfo, get_storage_kind
from .storage.connections import StorageConnectionError, resolve_repository_connection

logger = logging.getLogger(__name__)

#: Longest failure text kept on a row: a backend may embed a payload dump.
MAX_ERROR_LENGTH = 500

#: Longest a file repository's test may take. A kind's own test is expected to
#: end sooner (S3 stops at 10 seconds); this bounds a plugin kind that does not.
REPOSITORY_TEST_TIMEOUT_SECONDS = 15.0

# ============================================================
# Secret backends
# ============================================================

#: Most threads the secret-backend health checks may occupy, in their own pool.
#:
#: ``asyncio.wait_for`` cancels the await, not the thread: a synchronous check
#: that has hung on a dead backend keeps running after the timeout fires, and
#: its worker is gone until the call returns. On the default executor — which
#: ``asyncio.to_thread`` uses, and which the rest of the process shares — a
#: backend that hangs on every check would leak a worker each time until
#: unrelated ``to_thread`` calls started queueing behind it. Two bounds contain
#: that: a backend whose check still runs gets no second one (see
#: ``_secret_checks_running``), so it holds one thread however often it is
#: checked, and this pool caps the total. The cap is far above the number of
#: backends a deployment has, because a check that waits for a thread spends its
#: timeout waiting and reports a working backend as unhealthy. Threads are only
#: started when needed.
SECRET_CHECK_MAX_THREADS = 32

#: The work now running per key, with the client it runs on (None while that is
#: being built). Work that has outlived its timeout is waited for again instead of
#: being doubled.
#: An entry leaves when its check ends: keeping the client of a deleted backend
#: would keep what it holds, such as Bitwarden's unlocked command-line process.
#: Checks end on their own threads, hence the lock.
_secret_checks_running: dict[tuple[Any, ...], tuple[Any, Future[Any]]] = {}
_secret_checks_lock = threading.Lock()

_secret_check_executor: ThreadPoolExecutor | None = None


def _get_secret_check_executor() -> ThreadPoolExecutor:
    """The checks' own thread pool, created once and never shut down.

    Shutting it down would mean waiting on exactly the hung calls it exists to
    contain, so it lives for the life of the process. Threads are daemons, so
    they do not hold up interpreter exit.
    """
    global _secret_check_executor
    if _secret_check_executor is None:
        _secret_check_executor = ThreadPoolExecutor(
            max_workers=SECRET_CHECK_MAX_THREADS, thread_name_prefix="secret-check"
        )
    return _secret_check_executor


def _start_secret_check(backend_id: UUID, client: Any) -> Future[None]:
    """The running health check of ``client``, started unless one still runs.

    A plugin's optional ``check_health()`` answers whether secrets can be read
    now. ``test()`` is the fallback: it proves the configured credentials, which
    can mean signing in afresh (Bitwarden restarts its command-line process) on
    the very client that real reads use, too slow and too disruptive to repeat
    unasked.
    """
    return _start_once((backend_id,), client, getattr(client, "check_health", None) or client.test)


def _start_once(key: tuple[Any, ...], client: Any, work: Callable[[], Any]) -> Future[Any]:
    """``work`` on a thread of the pool, or what already runs for ``key`` and ``client``."""
    with _secret_checks_lock:
        running = _secret_checks_running.get(key)
        if running is not None and running[0] is client and not running[1].done():
            return running[1]
        future = _get_secret_check_executor().submit(work)
        _secret_checks_running[key] = (client, future)

    def forget(ended: Future[Any]) -> None:
        with _secret_checks_lock:
            # A newer check, on a client built since, may have taken the place.
            current = _secret_checks_running.get(key)
            if current is not None and current[1] is ended:
                del _secret_checks_running[key]

    # Outside the lock: a check that has already ended calls back right here.
    future.add_done_callback(forget)
    return future


async def check_secret_backends(
    db: AsyncSession, backends: Sequence[SecretBackend], *, timeout: float
) -> dict[UUID, str | None]:
    """Check that ``backends`` answer: why each one does not, or None, by id.

    Read-only, and light where the plugin offers it (see
    :func:`_start_secret_check`). ``timeout`` bounds building a backend's client,
    which can read another backend's secrets, and then its check; both again when
    a client from the cache fails it (see
    :func:`~apps.api.services.secret_clients.check_backend_client`).
    """
    from .secret_clients import backend_client_builder, check_backend_client

    failures: dict[UUID, str | None] = {}
    # This half reads the database, so it stays sequential — an AsyncSession is
    # not safe to share across concurrent tasks.
    builds: list[tuple[UUID, tuple[Any, ...], Callable[[], Any]]] = []
    for backend in backends:
        try:
            build = await backend_client_builder(db, backend)
        except Exception as exc:
            failures[backend.id] = str(exc) or type(exc).__name__
            continue
        # With the config: a build of settings changed since is not waited for.
        key = (backend.id, "build", backend.type, repr(backend.config))
        builds.append((backend.id, key, build))

    # The rest are independent network calls. Sequentially, N unreachable backends
    # cost N timeouts; gathered, the wait does not grow with N.
    async def check(backend_id: UUID, key: tuple[Any, ...], build: Callable[[], Any]) -> None:
        async def get_client() -> Any:
            return await asyncio.wait_for(
                asyncio.wrap_future(_start_once(key, None, build)), timeout=timeout
            )

        async def run_check(client: Any) -> None:
            await asyncio.wait_for(
                asyncio.wrap_future(_start_secret_check(backend_id, client)), timeout=timeout
            )

        if not await check_backend_client(backend_id, get_client, run_check):
            raise RuntimeError("client could not be initialized")

    outcomes = await asyncio.gather(*(check(*build) for build in builds), return_exceptions=True)
    for (backend_id, *_), outcome in zip(builds, outcomes, strict=True):
        if isinstance(outcome, TimeoutError):
            failures[backend_id] = "timed out"
        elif isinstance(outcome, BaseException):
            failures[backend_id] = str(outcome) or type(outcome).__name__
        else:
            failures[backend_id] = None
    return failures


# ============================================================
# File repositories
# ============================================================


async def prepare_repository_test(
    db: AsyncSession, repository: FileRepository
) -> tuple[StorageKindInfo, Any] | StorageConnectionTestOutcome:
    """Resolve what ``repository``'s test needs: its kind and connection.

    The half that uses the session. A repository that fails already here has
    its outcome returned instead.
    """
    info = get_storage_kind(repository.kind)
    if info is None:
        return StorageConnectionTestOutcome(
            ok=False,
            message=f"Kind '{repository.kind}' is not registered",
            error_kind="unknown",
        )
    try:
        return info, await resolve_repository_connection(db, repository)
    except StorageConnectionError as exc:
        return StorageConnectionTestOutcome(ok=False, message=str(exc), error_kind=exc.error_kind)


async def run_repository_test(
    repository: FileRepository, info: StorageKindInfo, connection: Any
) -> StorageConnectionTestOutcome:
    """Test ``repository`` over the network, without the session. Never raises."""
    try:
        return await asyncio.wait_for(
            info.test_connection(repository, connection), timeout=REPOSITORY_TEST_TIMEOUT_SECONDS
        )
    except TimeoutError:
        return StorageConnectionTestOutcome(
            ok=False, message="Connection timed out", error_kind="network"
        )
    except Exception as exc:
        # The kind contract says test_connection encodes failures in the
        # outcome instead of raising; a raising kind (plugin bug) must not
        # break the caller. Class name only — the exception text may embed
        # endpoint or credential material.
        logger.warning(
            "file_repository_test_kind_raised",
            extra={
                "file_repository_id": str(repository.id),
                "kind": repository.kind,
                "error": type(exc).__name__,
            },
        )
        return StorageConnectionTestOutcome(
            ok=False,
            message=f"Connection test failed ({type(exc).__name__})",
            error_kind="unknown",
        )


async def check_file_repository(
    db: AsyncSession, repository: FileRepository
) -> StorageConnectionTestOutcome:
    """Test ``repository`` with its effective connection identity. Never raises."""
    prepared = await prepare_repository_test(db, repository)
    if isinstance(prepared, StorageConnectionTestOutcome):
        return prepared
    return await run_repository_test(repository, *prepared)


# ============================================================
# The kept outcome
# ============================================================


async def record_connection_test(
    db: AsyncSession, row: SecretBackend | FileRepository, error: str | None
) -> bool:
    """Keep the outcome of a test of ``row`` as it is loaded; ``error`` None means it passed.

    Commits. Returns False, keeping nothing, when the row is gone or its
    connection settings have changed since it was loaded: the outcome is then
    that of settings nobody uses any more.
    """
    model = type(row)
    inputs = CONNECTION_TEST_INPUTS[model]
    # Columns, not the entity: the loaded row says what was tested, so it must
    # not be refreshed before the comparison.
    current = (
        await db.execute(
            select(model.last_test_ok, *(getattr(model, name) for name in inputs))
            .where(model.id == row.id)
            .with_for_update()
        )
    ).one_or_none()
    if current is None or tuple(current[1:]) != tuple(getattr(row, name) for name in inputs):
        # Ends the row lock. Not a rollback, which would expire every loaded row,
        # the ones the caller has yet to record included.
        await db.commit()
        return False

    ok = error is None
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "last_tested_at": now,
        "last_test_ok": ok,
        "last_test_error": None if error is None else error[:MAX_ERROR_LENGTH],
        # A test is not an edit: without this the column's onupdate would
        # make it one.
        "updated_at": model.updated_at,
    }
    if ok and model is FileRepository:
        values["last_connected_at"] = now
    await db.execute(update(model).where(model.id == row.id).values(values))
    await db.commit()

    was_ok = current[0]
    if was_ok != ok and not (ok and was_ok is None):
        # Only a change is logged: a service that stays down would repeat the
        # same line on every check.
        logger.log(
            logging.INFO if ok else logging.WARNING,
            "Connection restored" if ok else "Connection test failed",
            extra={
                "action": "connection_test",
                "resource_type": model.__tablename__,
                "resource_id": str(row.id),
                "ok": ok,
            },
        )
    return True
