# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Managed Terraform/OpenTofu state: encryption, the HTTP backend semantics, history.

The store must behave like the server the tools' ``http`` backend expects:
a second locker gets the holder's lock document, the holder's own retry
succeeds, writes need the lock's ID, and writes under one lock coalesce into
one version. A lock whose run ended is never left stuck.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import tracemalloc
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from apps.api.models import Base, Run, RunAccessToken, TfState, TfStateEvent, TfStateVersion
from apps.api.services import run_tokens
from apps.api.services.run_tokens import run_step_ref
from apps.api.services.tf_state import crypto, events, store
from apps.api.services.tf_state.store import StateActor, StateLimits, TfStateError
from packages.core import get_settings
from packages.core.enums import RunStatus

ORG = UUID("00000000-0000-0000-0000-000000000001")
OTHER_ORG = UUID("00000000-0000-0000-0000-0000000000aa")
LIMITS = StateLimits(max_bytes=1024 * 1024, keep_versions=3)
USER = StateActor(ref="alice")


class _Keys(store.KeyResolver):
    def __init__(self) -> None:
        self.wrapper = crypto.LocalKeyWrapper(os.urandom(32))

    async def for_new_version(self, org_id: UUID) -> crypto.KeyWrapper:
        return self.wrapper

    async def for_key_ref(self, org_id: UUID, key_ref: str) -> crypto.KeyWrapper:
        assert key_ref == self.wrapper.key_ref
        return self.wrapper


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def keys() -> _Keys:
    return _Keys()


def _state(serial: int, lineage: str = "lin-1", marker: str = "") -> bytes:
    return json.dumps(
        {
            "version": 4,
            "terraform_version": "1.12.6",
            "serial": serial,
            "lineage": lineage,
            "outputs": {"marker": {"value": marker, "type": "string"}},
            "resources": [],
        }
    ).encode()


def _lock(lock_id: str = "lock-1", operation: str = "OperationTypeApply") -> dict:
    return (
        store.parse_lock_info(
            json.dumps(
                {
                    "ID": lock_id,
                    "Operation": operation,
                    "Info": "",
                    "Who": "runner@sandbox",
                    "Version": "1.12.6",
                    "Created": "2026-09-27T10:00:00Z",
                    "Path": "",
                }
            ).encode(),
            required=True,
        )
        or {}
    )


async def _write(db, keys, body, *, lock_id=None, actor=USER, name="core", org=ORG):
    version = await store.write_state(
        db, org, name, body, lock_id=lock_id, actor=actor, keys=keys, limits=LIMITS
    )
    await db.commit()
    return version


# --- encryption ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_sealed_state_round_trips_and_is_bound_to_its_row():
    wrapper = crypto.LocalKeyWrapper(os.urandom(32))
    aad = crypto.associated_data(ORG, "state-1")
    sealed = await crypto.seal(b'{"secret": "p4ss"}', wrapper, aad=aad)

    assert b"p4ss" not in sealed.content and b"p4ss" not in sealed.wrapped_key
    assert sealed.key_ref.startswith("local:")
    opened = await crypto.open_sealed(
        sealed.content, sealed.wrapped_key, wrapper, aad=aad, max_bytes=1024
    )
    assert opened == b'{"secret": "p4ss"}'
    with pytest.raises(crypto.StateCryptoError, match="authentication"):
        await crypto.open_sealed(
            sealed.content,
            sealed.wrapped_key,
            wrapper,
            aad=crypto.associated_data(OTHER_ORG, "state-1"),
            max_bytes=1024,
        )


@pytest.mark.asyncio
async def test_every_version_gets_its_own_data_key():
    wrapper = crypto.LocalKeyWrapper(os.urandom(32))
    first = await crypto.seal(b"{}", wrapper, aad=b"a")
    second = await crypto.seal(b"{}", wrapper, aad=b"a")
    assert first.wrapped_key != second.wrapped_key
    assert first.content != second.content


@pytest.mark.asyncio
async def test_a_different_platform_key_cannot_unwrap():
    sealed = await crypto.seal(b"{}", crypto.LocalKeyWrapper(os.urandom(32)), aad=b"a")
    other = crypto.LocalKeyWrapper(os.urandom(32))
    with pytest.raises(crypto.StateCryptoError):
        await crypto.open_sealed(sealed.content, sealed.wrapped_key, other, aad=b"a", max_bytes=9)


@pytest.mark.asyncio
async def test_decompression_is_bounded():
    wrapper = crypto.LocalKeyWrapper(os.urandom(32))
    sealed = await crypto.seal(b"x" * 10_000, wrapper, aad=b"a")
    with pytest.raises(crypto.StateCryptoError, match="limit"):
        await crypto.open_sealed(
            sealed.content, sealed.wrapped_key, wrapper, aad=b"a", max_bytes=1000
        )


@pytest.mark.asyncio
async def test_sealing_and_opening_leave_the_event_loop_free(monkeypatch):
    """Compressing and encrypting a large state must not stall every other request.

    The blocking work in ``_seal_bytes`` and ``_open_bytes`` asks the event loop
    to serve another request and waits for it, so it only finishes if the loop
    is free while it runs. The zlib and AES-GCM calls are also checked: none of
    them may run on the event loop's thread, wherever they are called from. A
    task created before the await is no proof: since CPython 3.13.12 and 3.14.3,
    an await on a worker that has already finished returns without letting
    other tasks run.
    """
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    wrapper = crypto.LocalKeyWrapper(os.urandom(32))
    ran: list[str] = []
    on_loop: list[str] = []

    async def other_request(label: str) -> None:
        ran.append(label)

    def serving_another_request(blocking, label):
        def run(*args):
            if threading.get_ident() == loop_thread:
                pytest.fail(f"the work {label} ran on the event loop")
            try:
                asyncio.run_coroutine_threadsafe(other_request(label), loop).result(timeout=10)
            except TimeoutError:
                pytest.fail(f"the event loop did not answer while the work {label} ran")
            return blocking(*args)

        return run

    def off_the_loop(name, call):
        def checked(*args, **kwargs):
            if threading.get_ident() == loop_thread:
                on_loop.append(name)
            return call(*args, **kwargs)

        return checked

    real_zlib = crypto.zlib

    class CheckedZlib:
        compress = staticmethod(off_the_loop("zlib.compress", real_zlib.compress))
        decompressobj = staticmethod(off_the_loop("zlib.decompressobj", real_zlib.decompressobj))

        def __getattr__(self, name):
            return getattr(real_zlib, name)

    monkeypatch.setattr(crypto, "zlib", CheckedZlib())
    monkeypatch.setattr(crypto, "AESGCM", off_the_loop("AESGCM", crypto.AESGCM))
    monkeypatch.setattr(
        crypto, "_seal_bytes", serving_another_request(crypto._seal_bytes, "during seal")
    )
    monkeypatch.setattr(
        crypto, "_open_bytes", serving_another_request(crypto._open_bytes, "during open")
    )

    sealed = await crypto.seal(b"{}" * 1000, wrapper, aad=b"a")
    assert ran == ["during seal"]

    opened = await crypto.open_sealed(
        sealed.content, sealed.wrapped_key, wrapper, aad=b"a", max_bytes=10_000
    )
    assert ran == ["during seal", "during open"]
    assert opened == b"{}" * 1000
    assert on_loop == []


# --- documents ----------------------------------------------------------------


def test_state_documents_are_recognised():
    meta = store.parse_state_document(_state(7))
    assert (meta.serial, meta.lineage, meta.client_encrypted) == (7, "lin-1", False)
    envelope = json.dumps(
        {
            "meta": {"key_provider.pbkdf2.x": "…"},
            "encrypted_data": "AAAA",
            "encryption_version": "v0",
        }
    ).encode()
    assert store.parse_state_document(envelope).client_encrypted is True
    for body in (
        b"not json",
        b"[]",
        b'{"serial": 1}',
        b'{"version": 4, "serial": -1, "lineage": "x"}',
    ):
        with pytest.raises(TfStateError) as err:
            store.parse_state_document(body)
        assert err.value.status_code == 400


def test_only_the_top_level_keys_make_a_state_document():
    """Keys of nested objects (an output's value, a resource) never count."""
    nested = json.dumps(
        {
            "outputs": {"o": {"value": {"version": 4, "serial": 1, "lineage": "l"}}},
            "resources": [{"encrypted_data": "x", "encryption_version": "v0"}],
        }
    ).encode()
    with pytest.raises(TfStateError) as err:
        store.parse_state_document(nested)
    assert err.value.status_code == 400
    assert (
        store.parse_state_document(
            nested[:-1] + b', "version": 4, "serial": 2, "lineage": "top"}'
        ).lineage
        == "top"
    )


def test_parsing_a_large_state_keeps_only_what_it_checks():
    """A parse needs about the body's size in memory, not several times it."""
    resources = [
        {
            "mode": "managed",
            "type": "null_resource",
            "name": f"r{index}",
            "instances": [{"attributes": {"id": str(index), "triggers": {"k": "v" * 40}}}],
        }
        for index in range(5000)
    ]
    body = json.dumps({"version": 4, "serial": 9, "lineage": "l", "resources": resources})
    encoded = body.encode()
    tracemalloc.start()
    try:
        meta = store.parse_state_document(encoded)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert meta.serial == 9
    assert peak < 2 * len(encoded)


def test_force_unlock_is_an_empty_or_id_only_body():
    assert store.is_force_unlock(store.parse_lock_info(b"", required=False))
    assert store.is_force_unlock(store.parse_lock_info(b'{"ID": "x"}', required=False))
    assert not store.is_force_unlock(_lock())


@pytest.mark.parametrize(
    "info",
    [{"ID": "x", "Created": 1}, {"ID": "x", "Operation": {"a": [1]}}, {"ID": "x", "Who": None}],
)
def test_lock_info_fields_must_be_strings(info):
    """The document is answered to other lockers and shown in the state list."""
    with pytest.raises(TfStateError) as err:
        store.parse_lock_info(json.dumps(info).encode(), required=True)
    assert err.value.status_code == 400


def test_lock_info_is_bounded_and_keeps_only_a_time_as_created():
    with pytest.raises(TfStateError) as err:
        store.parse_lock_info(
            json.dumps({"ID": "x", "Info": "a" * store.MAX_LOCK_INFO_BYTES}).encode(),
            required=True,
        )
    assert err.value.status_code == 413
    for created in ("yesterday", "2026-09-27 10:00:00Z", "2026-13-01T00:00:00Z"):
        info = store.parse_lock_info(
            json.dumps({"ID": "x", "Created": created}).encode(), required=True
        )
        assert info == {"ID": "x"}
    created = "2026-09-27T10:00:00.123456789+02:00"
    info = store.parse_lock_info(
        json.dumps({"ID": "x", "Created": created}).encode(), required=True
    )
    assert info == {"ID": "x", "Created": created}


@pytest.mark.parametrize("name", ["", "-x", "a/b", "a" * 129, "sp ace"])
def test_state_names_are_restricted(name):
    with pytest.raises(TfStateError):
        store.validate_name(name)


# --- read / write / history ---------------------------------------------------------


@pytest.mark.asyncio
async def test_first_read_is_empty_then_returns_the_latest(db, keys):
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) is None
    await _write(db, keys, _state(1))
    await _write(db, keys, _state(2, marker="b"))
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(2, marker="b")
    stored = (await db.execute(select(TfStateVersion.content))).scalars().all()
    assert all(b"lin-1" not in blob for blob in stored)


@pytest.mark.asyncio
async def test_states_are_per_organization(db, keys):
    await _write(db, keys, _state(1))
    assert await store.read_latest(db, OTHER_ORG, "core", keys, LIMITS) is None


@pytest.mark.asyncio
async def test_an_identical_write_adds_no_version(db, keys):
    await _write(db, keys, _state(1))
    unchanged = await _write(db, keys, _state(1))
    assert unchanged is None
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.latest_version == 1


@pytest.mark.asyncio
async def test_stale_serial_and_foreign_lineage_are_refused(db, keys):
    await _write(db, keys, _state(5))
    with pytest.raises(TfStateError, match="Stale") as stale:
        await _write(db, keys, _state(4, marker="old"))
    assert stale.value.status_code == 409
    with pytest.raises(TfStateError, match="lineage"):
        await _write(db, keys, _state(6, lineage="other"))


@pytest.mark.asyncio
async def test_oversized_state_is_refused(db, keys):
    small = StateLimits(max_bytes=10, keep_versions=0)
    with pytest.raises(TfStateError) as err:
        await store.write_state(
            db, ORG, "core", _state(1), lock_id=None, actor=USER, keys=keys, limits=small
        )
    assert err.value.status_code == 413


@pytest.mark.asyncio
async def test_old_versions_are_pruned(db, keys):
    for serial in range(1, 6):
        await _write(db, keys, _state(serial))
    versions = (await db.execute(select(TfStateVersion.version))).scalars().all()
    assert sorted(versions) == [3, 4, 5]


# --- locking --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lock_conflict_returns_the_holder_and_retry_by_holder_succeeds(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)  # retried request

    with pytest.raises(TfStateError) as err:
        await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=StateActor(ref="bob"))
    assert err.value.status_code == 423
    assert err.value.lock_info is not None and err.value.lock_info["ID"] == "lock-1"


@pytest.mark.asyncio
async def test_a_conflict_names_the_run_step_holding_the_lock(db, keys):
    """The tools print the conflict's lock document; its Who is only the container."""
    run = await _run(db, RunStatus.RUNNING)
    _, holder = await _step_actor(db, run)
    info = {**_lock("lock-1"), "Who": "root@9c1f2a3b4c5d", "Info": "from the tool"}
    await store.lock_state(db, ORG, "core", info, actor=holder)
    await db.commit()

    with pytest.raises(TfStateError) as locked:
        await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)
    with pytest.raises(TfStateError) as write:
        await _write(db, keys, _state(1), lock_id="lock-9")

    for err in (locked, write):
        body = err.value.lock_info
        assert body is not None and body["ID"] == "lock-1"
        assert body["Who"] == "root@9c1f2a3b4c5d"
        assert body["Info"].startswith(f"Locked in Hegemony by run {run.id} step apply since ")
        assert body["Info"].endswith(" UTC; from the tool")
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.lock_info == info


@pytest.mark.asyncio
async def test_writes_need_the_lock_and_coalesce_under_it(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()

    with pytest.raises(TfStateError) as missing:
        await _write(db, keys, _state(1), actor=StateActor(ref="bob"))
    assert missing.value.status_code == 423
    with pytest.raises(TfStateError) as wrong:
        await _write(db, keys, _state(1), lock_id="lock-9")
    assert wrong.value.status_code == 409

    await _write(db, keys, _state(1, marker="a"), lock_id="lock-1")
    await _write(db, keys, _state(2, marker="b"), lock_id="lock-1")
    await _write(db, keys, _state(3, marker="c"), lock_id="lock-1")
    versions = (await db.execute(select(TfStateVersion))).scalars().all()
    assert [(v.version, v.serial) for v in versions] == [(1, 3)]
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(3, marker="c")


@pytest.mark.asyncio
async def test_a_lock_taken_again_with_an_earlier_id_starts_a_new_version(db, keys):
    """Coalescing belongs to one lock session: a reused ID never rewrites a released version."""
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    await _write(db, keys, _state(1, marker="first"), lock_id="lock-1")
    await store.unlock_state(db, ORG, "core", _lock("lock-1"), actor=USER, may_force=False)
    await db.commit()

    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    await _write(db, keys, _state(2, marker="second"), lock_id="lock-1")
    await _write(db, keys, _state(3, marker="second"), lock_id="lock-1")

    versions = (await db.execute(select(TfStateVersion).order_by(TfStateVersion.version))).scalars()
    assert [(v.version, v.serial) for v in versions] == [(1, 1), (2, 3)]
    state = await store.get_state(db, ORG, "core")
    assert state is not None
    first = await store.get_version(db, state, 1)
    assert first is not None
    assert await store.read_version_content(state, first, keys, LIMITS) == _state(1, marker="first")


@pytest.mark.asyncio
async def test_a_write_does_not_load_the_previous_versions_blob(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    await _write(db, keys, _state(1, marker="a"), lock_id="lock-1")
    db.expunge_all()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        await _write(db, keys, _state(2, marker="b"), lock_id="lock-1")  # coalesces
        await _write(db, keys, _state(2, marker="b"), lock_id="lock-1")  # unchanged
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    reads = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert [s for s in reads if "tf_state_versions" in s]
    assert not [s for s in reads if "tf_state_versions.content" in s]
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(2, marker="b")
    assert (await db.execute(select(TfStateVersion.version))).scalars().all() == [1]


@pytest.mark.asyncio
async def test_a_write_parses_the_state_off_the_event_loop(db, keys, monkeypatch):
    threads: list[str] = []
    parse = store.parse_state_document

    def recording_parse(body: bytes) -> store.StateDocumentMeta:
        threads.append(threading.current_thread().name)
        return parse(body)

    monkeypatch.setattr(store, "parse_state_document", recording_parse)
    await _write(db, keys, _state(1))
    assert threads and threads[0] != threading.main_thread().name


@pytest.mark.asyncio
async def test_the_holder_saves_without_the_lock_id_as_a_version_of_its_own(db, keys):
    """tf.apply pushes a state the tool failed to save (`state push -lock=false`)
    while its own unlock failed too: the holder may leave the lock ID out."""
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    await _write(db, keys, _state(1, marker="apply"), lock_id="lock-1")

    await _write(db, keys, _state(2, marker="pushed"))

    versions = (await db.execute(select(TfStateVersion))).scalars().all()
    assert [(v.version, v.serial, v.lock_id) for v in versions] == [
        (1, 1, "lock-1"),
        (2, 2, None),
    ]
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(2, marker="pushed")


@pytest.mark.asyncio
async def test_unlock_needs_the_matching_document_and_force_needs_permission(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()

    with pytest.raises(TfStateError) as mismatch:
        await store.unlock_state(db, ORG, "core", _lock("lock-2"), actor=USER, may_force=False)
    assert mismatch.value.status_code == 409
    with pytest.raises(TfStateError) as forbidden:
        await store.unlock_state(db, ORG, "core", None, actor=USER, may_force=False)
    assert forbidden.value.status_code == 403

    unlocked = await store.unlock_state(
        db, ORG, "core", {"ID": "lock-1"}, actor=USER, may_force=True
    )
    assert unlocked.released is not None and unlocked.released["ID"] == "lock-1"
    assert unlocked.forced
    again = await store.unlock_state(db, ORG, "core", _lock("lock-1"), actor=USER, may_force=False)
    assert again.released is None


@pytest.mark.asyncio
async def test_the_holder_unlocks_with_its_lock_document(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()

    unlocked = await store.unlock_state(
        db, ORG, "core", _lock("lock-1"), actor=USER, may_force=False
    )

    assert unlocked.released is not None and not unlocked.forced
    assert unlocked.state is not None and unlocked.state.lock_id is None


@pytest.mark.asyncio
async def test_releasing_another_holders_lock_is_a_force_unlock(db, keys):
    """The lock ID is no secret (conflicts and the state list show it)."""
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    bob = StateActor(ref="bob")

    with pytest.raises(TfStateError) as forbidden:
        await store.unlock_state(db, ORG, "core", _lock("lock-1"), actor=bob, may_force=False)
    assert forbidden.value.status_code == 403
    unlocked = await store.unlock_state(db, ORG, "core", _lock("lock-1"), actor=bob, may_force=True)
    assert unlocked.released is not None and unlocked.forced


@pytest.mark.asyncio
async def test_a_write_after_the_lock_was_taken_away_is_refused(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await store.unlock_state(db, ORG, "core", None, actor=USER, may_force=True)
    await db.commit()
    with pytest.raises(TfStateError, match="not locked"):
        await _write(db, keys, _state(1), lock_id="lock-1")


async def _run(db, status: RunStatus) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=ORG,
        name="nightly",
        flow_version=1,
        flow_name="IaC",
        workflow_id=f"run-{run_id}",
        status=status,
    )
    db.add(run)
    await db.flush()
    return run


async def _step_actor(
    db, run: Run, step_id: str = "apply", name: str = "core", *, hold: bool = False
):
    """A run step attempt: its token and the actor it acts as."""
    _, token = await run_tokens.mint_run_token(
        db,
        run,
        step_id=step_id,
        scope=store.state_scope(name),
        ttl_seconds=900,
        hold_until_apply=hold,
    )
    actor = StateActor(
        ref=run_step_ref(run.id, step_id),
        run_id=run.id,
        step_id=step_id,
        token_id=token.id,
        hold_until_apply=token.hold_until_apply,
    )
    return token, actor


@pytest.mark.asyncio
async def test_a_step_end_releases_only_the_locks_its_token_took(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    other = await _run(db, RunStatus.RUNNING)
    token, apply = await _step_actor(db, run)
    _, retry = await _step_actor(db, run)  # a later attempt of the same step
    _, elsewhere = await _step_actor(db, other)
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=apply)
    await store.lock_state(db, ORG, "edge", _lock("lock-2"), actor=apply)
    await store.lock_state(db, ORG, "net", _lock("lock-3"), actor=retry)
    await store.lock_state(db, ORG, "dns", _lock("lock-4"), actor=elsewhere)
    await db.commit()

    released = await store.release_token_locks(db, run.id, token.id)

    assert released == ["core", "edge"]
    await db.commit()
    locks = {s.name: s.lock_id for s in (await db.execute(select(TfState))).scalars()}
    assert locks == {"core": None, "edge": None, "net": "lock-3", "dns": "lock-4"}


async def _step_lock(db, run: Run, step_id: str = "apply", lock_id: str = "lock-1"):
    """A run step's token and the lock it took."""
    token, actor = await _step_actor(db, run, step_id)
    await store.lock_state(db, ORG, "core", _lock(lock_id), actor=actor)
    await db.commit()
    return token


@pytest.mark.asyncio
async def test_a_run_steps_lock_holds_while_its_token_lives(db, keys):
    """A cancelled run's step may still be applying: its lock holds until its token dies."""
    run = await _run(db, RunStatus.RUNNING)
    token = await _step_lock(db, run)
    run.status = RunStatus.CANCELLED
    run.finished_at = datetime.now(UTC)
    await run_tokens.limit_run_tokens(db, run.id, 600)
    await db.commit()

    with pytest.raises(TfStateError) as refused:
        await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)
    assert refused.value.status_code == 423

    token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db.commit()
    locked = await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)
    assert locked.taken and locked.state.lock_id == "lock-2"


@pytest.mark.asyncio
async def test_a_lock_of_a_run_that_ended_past_the_grace_is_taken_over(db, keys, monkeypatch):
    """A run whose end never shortened its tokens: the authenticator refuses the
    token after the grace period, and the lock goes with it."""
    monkeypatch.setattr(get_settings(), "run_token_end_grace_seconds", 600)
    run = await _run(db, RunStatus.RUNNING)
    token = await _step_lock(db, run)
    run.status = RunStatus.FAILED
    run.finished_at = datetime.now(UTC) - timedelta(seconds=300)
    await db.commit()
    assert token.expires_at.replace(tzinfo=UTC) > datetime.now(UTC)

    with pytest.raises(TfStateError):
        await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)
    await db.rollback()
    run.finished_at = datetime.now(UTC) - timedelta(seconds=601)
    await db.commit()
    state = (await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)).state

    assert state.lock_id == "lock-2"


@pytest.mark.asyncio
async def test_a_run_steps_lock_goes_with_a_revoked_token(db, keys, caplog):
    run = await _run(db, RunStatus.RUNNING)
    token = await _step_lock(db, run)
    assert await run_tokens.revoke_run_token(db, run.id, token.id) == "apply"
    await db.commit()
    caplog.set_level(logging.INFO, logger=store.__name__)

    state = (await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)).state

    assert state.lock_id == "lock-2"
    # The takeover is the only trace that the step's lock went this way.
    [record] = [r for r in caplog.records if "dropping the lock" in r.getMessage()]
    assert record.tf_state == "core" and record.lock_id == "lock-1"
    assert record.locked_by == run_step_ref(run.id, "apply")
    assert record.token_id == str(token.id)


@pytest.mark.asyncio
async def test_a_lock_of_a_deleted_run_is_taken_over(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    await _step_lock(db, run)
    await db.execute(delete(RunAccessToken).where(RunAccessToken.run_id == run.id))
    await db.delete(run)
    await db.commit()

    state = (await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=USER)).state

    assert state.lock_id == "lock-2"


@pytest.mark.asyncio
async def test_a_persons_lock_is_never_taken_over(db, keys):
    await store.lock_state(db, ORG, "core", _lock("lock-1"), actor=USER)
    await db.commit()
    with pytest.raises(TfStateError):
        await store.lock_state(db, ORG, "core", _lock("lock-2"), actor=StateActor(ref="bob"))


@pytest.mark.asyncio
async def test_rollback_adds_a_version_with_the_old_content(db, keys):
    await _write(db, keys, _state(1, marker="good"))
    await _write(db, keys, _state(2, marker="bad"))
    state = await store.lock_row(db, ORG, "core")
    assert state is not None

    version = await store.rollback_state(db, state, 1, actor=USER, keys=keys, limits=LIMITS)
    await db.commit()
    assert version.version == 3 and version.source == "rollback"
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(1, marker="good")
    # The tool continues from the rolled-back serial.
    await _write(db, keys, _state(2, marker="next"))


@pytest.mark.asyncio
async def test_rollback_is_refused_while_locked_but_not_by_an_ended_steps_lock(db, keys):
    await _write(db, keys, _state(1, marker="good"))
    await _write(db, keys, _state(2, marker="bad"))
    run = await _run(db, RunStatus.RUNNING)
    token = await _step_lock(db, run)
    run_id, token_id = run.id, token.id  # the rollback below expires both

    state = await store.lock_row(db, ORG, "core")
    assert state is not None
    with pytest.raises(TfStateError) as locked:
        await store.rollback_state(db, state, 1, actor=USER, keys=keys, limits=LIMITS)
    assert locked.value.status_code == 423
    await db.rollback()

    assert await run_tokens.revoke_run_token(db, run_id, token_id) == "apply"
    await db.commit()
    state = await store.lock_row(db, ORG, "core")
    assert state is not None and state.lock_id is None
    version = await store.rollback_state(db, state, 1, actor=USER, keys=keys, limits=LIMITS)
    assert version.version == 3


# --- a run's hold from plan until apply ----------------------------------------


PLAN = "OperationTypePlan"


async def _held(db, run: Run):
    """A run whose plan held the state: the plan's and a later apply's actors."""
    _, plan = await _step_actor(db, run, "plan", hold=True)
    _, apply = await _step_actor(db, run, "apply")
    await store.lock_state(db, ORG, "core", _lock("plan-lock", PLAN), actor=plan)
    await store.unlock_state(db, ORG, "core", _lock("plan-lock", PLAN), actor=plan, may_force=False)
    await db.commit()
    return plan, apply


async def _refused_as_held(coro, run_id: UUID) -> dict:
    with pytest.raises(TfStateError) as refused:
        await coro
    assert refused.value.status_code == 423
    info = refused.value.lock_info or {}
    assert info["ID"] == f"hold-{run_id}"
    assert info["Operation"] == store.HOLD_OPERATION
    assert str(run_id) in info["Info"] and "until that run applies or ends" in info["Info"]
    # The tools parse Created as a time, and retry only on a non-empty ID.
    assert store._is_rfc3339(info["Created"])
    return info


@pytest.mark.asyncio
async def test_a_plan_holds_the_state_for_its_run_until_the_run_applies(db, keys):
    await _write(db, keys, _state(1))
    run = await _run(db, RunStatus.RUNNING)
    other = await _run(db, RunStatus.RUNNING)
    _, elsewhere = await _step_actor(db, other, "plan")
    _, apply = await _held(db, run)
    run_id = run.id  # a rollback below expires the row

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.lock_id is None
    assert (state.held_by_run_id, state.held_by_step_id) == (run_id, "plan")
    # Another run's plan, a person's lock and a person's write all wait.
    await _refused_as_held(store.lock_state(db, ORG, "core", _lock("x"), actor=elsewhere), run_id)
    await db.rollback()
    await _refused_as_held(store.lock_state(db, ORG, "core", _lock("x"), actor=USER), run_id)
    await db.rollback()
    await _refused_as_held(_write(db, keys, _state(2)), run_id)
    await db.rollback()
    # Reading does not.
    assert await store.read_latest(db, ORG, "core", keys, LIMITS) == _state(1)

    # The run's own apply locks, writes, and its unlock ends the hold.
    await store.lock_state(db, ORG, "core", _lock("apply-lock"), actor=apply)
    await _write(db, keys, _state(2), lock_id="apply-lock", actor=apply)
    unlocked = await store.unlock_state(
        db, ORG, "core", _lock("apply-lock"), actor=apply, may_force=False
    )
    await db.commit()
    assert not unlocked.forced and unlocked.released_hold is not None
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id is None and state.held_at is None
    await store.lock_state(db, ORG, "core", _lock("x"), actor=elsewhere)


@pytest.mark.asyncio
async def test_other_operations_of_the_holding_run_keep_the_hold(db, keys):
    """A second plan (or a refresh) of the same run is not its apply."""
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    _, replan = await _step_actor(db, run, "plan-again")

    await store.lock_state(db, ORG, "core", _lock("replan", PLAN), actor=replan)
    await store.unlock_state(db, ORG, "core", _lock("replan", PLAN), actor=replan, may_force=False)
    await db.commit()

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id == run.id


@pytest.mark.asyncio
async def test_a_plan_that_cannot_lock_takes_no_hold(db, keys):
    await store.lock_state(db, ORG, "core", _lock("mine"), actor=USER)
    await db.commit()
    run = await _run(db, RunStatus.RUNNING)
    _, plan = await _step_actor(db, run, "plan", hold=True)

    with pytest.raises(TfStateError):
        await store.lock_state(db, ORG, "core", _lock("plan-lock", PLAN), actor=plan)
    await db.rollback()

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_a_runs_end_releases_its_hold(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    run.status = RunStatus.FAILED
    run.finished_at = datetime.now(UTC)
    await run_tokens.end_run_access(db, run.id)
    await db.commit()

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id is None
    await store.lock_state(db, ORG, "core", _lock("x"), actor=USER)


@pytest.mark.asyncio
async def test_a_failing_state_clean_up_at_a_runs_end_is_rolled_back_alone(
    db, keys, monkeypatch, caplog
):
    """Managed state's part of a run's end runs in a savepoint: its failure ends no run."""
    from apps.api.services.tf_state import lifecycle

    caplog.set_level(logging.ERROR)
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    token, _ = await _step_actor(db, run, "apply")
    await events.flush_run_notes(db)  # what the router writes after the plan's lock
    await db.commit()

    async def broken_flush(session: AsyncSession) -> int:
        raise RuntimeError("run events are down")

    monkeypatch.setattr(lifecycle, "flush_run_notes", broken_flush)
    run.status = RunStatus.FAILED
    run.finished_at = datetime.now(UTC)
    await run_tokens.end_run_access(db, run.id)
    # The hold's release was noted, then rolled back: nothing is left to write.
    assert await events.flush_run_notes(db) == 0
    await db.commit()

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id == run.id
    assert await db.scalar(select(Run.status).where(Run.id == run.id)) == RunStatus.FAILED
    # The platform's part still happened: the run's tokens were shortened.
    shortened = await db.scalar(
        select(RunAccessToken.expires_at).where(RunAccessToken.id == token.id)
    )
    grace = timedelta(seconds=get_settings().run_token_end_grace_seconds)
    assert shortened.replace(tzinfo=UTC) <= datetime.now(UTC) + grace
    assert any(
        record.levelno == logging.ERROR
        and record.getMessage().startswith(f"Managed state could not clean up after run {run.id}")
        for record in caplog.records
    )
    # The next locker still ends the hold of the ended run (the lazy path).
    state = (await store.lock_state(db, ORG, "core", _lock("x"), actor=USER)).state
    assert state.held_by_run_id is None


@pytest.mark.asyncio
async def test_a_run_with_nothing_to_apply_ends_its_own_hold(db, keys):
    """Its apply takes no lock, so no apply unlock ends the hold; the run ends it itself."""
    run = await _run(db, RunStatus.RUNNING)
    other = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    run_id, other_id = run.id, other.id

    # Another run cannot end it.
    state = await store.lock_row(db, ORG, "core")
    assert state is not None
    assert await store.release_run_hold(db, other_id, state, "apply") is False
    await db.commit()
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id == run_id

    state = await store.lock_row(db, ORG, "core")
    assert state is not None
    assert await store.release_run_hold(db, run_id, state, "apply") is True
    await db.commit()

    state = await store.get_state(db, ORG, "core")
    assert state is not None
    assert (state.held_by_run_id, state.held_by_step_id, state.held_at) == (None, None, None)
    entry = (
        await db.execute(
            select(TfStateEvent).order_by(TfStateEvent.ts.desc(), TfStateEvent.id.desc()).limit(1)
        )
    ).scalar_one()
    assert (entry.kind, entry.operation, entry.forced) == ("unlocked", "hold", False)
    assert (entry.actor, entry.run_id, entry.step_id) == (f"run:{run_id}/apply", run_id, "apply")
    assert (entry.lock_id, entry.reason) == (f"hold-{run_id}", "nothing to apply")
    # Nothing is left to release, and everyone may lock again.
    assert await store.release_run_hold(db, run_id, state, "apply") is False
    await store.lock_state(db, ORG, "core", _lock("x"), actor=USER)


@pytest.mark.asyncio
async def test_ending_a_hold_early_stays_in_the_runs_organization(db, keys):
    from apps.api.services.tf_state.lifecycle import end_hold_early

    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    run_id = run.id

    assert await end_hold_early(db, run_id, OTHER_ORG, "core", "apply") is False
    assert await end_hold_early(db, run_id, ORG, "edge", "apply") is False
    await db.commit()
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id == run_id

    assert await end_hold_early(db, run_id, ORG, "core", "apply") is True
    await db.commit()
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_a_hold_of_a_run_whose_end_was_not_recorded_goes_on_the_next_lock(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    run.status = RunStatus.CANCELLED  # without end_run_access
    await db.commit()
    state = await store.get_state(db, ORG, "core")
    assert state is not None
    assert await store.ended_holds(db, [state]) == {state.id}

    state = (await store.lock_state(db, ORG, "core", _lock("x"), actor=USER)).state

    assert state.lock_id == "x" and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_a_hold_of_a_deleted_run_goes_on_the_next_lock(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    await db.execute(delete(RunAccessToken).where(RunAccessToken.run_id == run.id))
    await db.delete(run)
    await db.commit()

    state = (await store.lock_state(db, ORG, "core", _lock("x"), actor=USER)).state

    assert state.lock_id == "x" and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_an_apply_lock_released_at_its_steps_end_ends_the_hold(db, keys):
    """The apply's own unlock failed; the step's end releases its lock, and the hold."""
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    token, apply = await _step_actor(db, run, "apply")
    await store.lock_state(db, ORG, "core", _lock("apply-lock"), actor=apply)
    await db.commit()

    assert await store.release_token_locks(db, run.id, token.id) == ["core"]
    await db.commit()

    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.lock_id is None and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_a_hold_is_force_unlocked_by_its_id_or_with_no_body(db, keys):
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)
    run_id = run.id  # a rollback below expires the row
    by_id = {"ID": f"hold-{run_id}"}

    with pytest.raises(TfStateError) as refused:
        await store.unlock_state(db, ORG, "core", by_id, actor=USER, may_force=False)
    assert refused.value.status_code == 403
    await db.rollback()
    unlocked = await store.unlock_state(db, ORG, "core", by_id, actor=USER, may_force=True)
    await db.commit()
    assert unlocked.forced and unlocked.released is None
    assert (unlocked.released_hold or {})["ID"] == f"hold-{run_id}"

    # No body releases both the lock and the hold; the lock's own ID only the lock.
    other = await _run(db, RunStatus.RUNNING)
    _, apply = await _held(db, other)
    await store.lock_state(db, ORG, "core", _lock("apply-lock"), actor=apply)
    await db.commit()
    unlocked = await store.unlock_state(
        db, ORG, "core", {"ID": "apply-lock"}, actor=USER, may_force=True
    )
    await db.commit()
    assert unlocked.released is not None and unlocked.released_hold is None
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.lock_id is None and state.held_by_run_id == other.id
    await store.lock_state(db, ORG, "core", _lock("apply-lock"), actor=apply)
    await db.commit()
    unlocked = await store.unlock_state(db, ORG, "core", None, actor=USER, may_force=True)
    await db.commit()
    assert unlocked.released is not None and unlocked.released_hold is not None
    state = await store.get_state(db, ORG, "core")
    assert state is not None and state.lock_id is None and state.held_by_run_id is None


@pytest.mark.asyncio
async def test_rollback_is_refused_while_held(db, keys):
    await _write(db, keys, _state(1, marker="good"))
    await _write(db, keys, _state(2, marker="bad"))
    run = await _run(db, RunStatus.RUNNING)
    await _held(db, run)

    state = await store.lock_row(db, ORG, "core")
    assert state is not None
    await _refused_as_held(
        store.rollback_state(db, state, 1, actor=USER, keys=keys, limits=LIMITS), run.id
    )
