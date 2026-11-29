# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A run's end: the platform shortens its tokens, then managed state ends its holds.

The worker's status report, a parent run's cancel, a person's cancel and the
status sync call ``run_tokens.end_run_access`` in the transaction that ends
the run; a run whose workflow fails to start has no tokens or holds to end.
Managed state's clean-up (``end_run_holds``) runs in a savepoint of its own,
scoped to the run's organization; if it fails, it is rolled back alone and
logged, and the run still ends.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit import emit_audit_log
from apps.api.audit_session import AUDIT_PENDING_KEY
from apps.api.models import AuditLog, Run, RunAccessToken, RunEvent, TfState
from apps.api.services import run_tokens
from apps.api.services.run_status_sync import sync_run_status_from_temporal
from apps.api.services.tf_state import lifecycle, store
from apps.api.tenancy import DEFAULT_ORG_ID, current_org_id, shared_org_id
from packages.core import get_settings
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType, RunStatus
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"
INTERNAL = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
AUDIT_LOGGER = "hegemony.audit"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_disabled", False)
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


async def _run(db, org_id: UUID) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="nightly",
        flow_version=1,
        flow_name="IaC",
        workflow_id=f"run-{run_id}",
        status=RunStatus.RUNNING,
    )
    db.add(run)
    await db.commit()
    return run


async def _long_token(db, run: Run) -> UUID:
    """A token of the run that would last a day; its run's end shortens it."""
    _, row = await run_tokens.mint_run_token(
        db, run, step_id="apply", scope="alpha:core", ttl_seconds=24 * 3600
    )
    await db.commit()
    return row.id


async def _held_state(db, run: Run, name: str = "core") -> UUID:
    """A state of the run's organization that the run holds from its plan until its apply."""
    state = TfState(
        org_id=run.org_id,
        name=name,
        held_by_run_id=run.id,
        held_by_step_id="plan",
        held_at=datetime.now(UTC),
    )
    db.add(state)
    await db.commit()
    return state.id


async def _end(api_client, run_id: UUID):
    """The worker reports the run cancelled."""
    return await api_client.patch(
        f"/internal/runs/{run_id}", json={"status": RunStatus.CANCELLED.value}, headers=INTERNAL
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _shortened(db, token_id: UUID) -> bool:
    expires_at = await db.scalar(
        select(RunAccessToken.expires_at)
        .where(RunAccessToken.id == token_id)
        .execution_options(populate_existing=True)
    )
    grace = timedelta(seconds=get_settings().run_token_end_grace_seconds)
    return _aware(expires_at) <= datetime.now(UTC) + grace


async def _status(db, run_id: UUID) -> RunStatus | None:
    return await db.scalar(
        select(Run.status).where(Run.id == run_id).execution_options(populate_existing=True)
    )


async def _holder(db, state_id: UUID) -> UUID | None:
    return await db.scalar(
        select(TfState.held_by_run_id)
        .where(TfState.id == state_id)
        .execution_options(populate_existing=True)
    )


async def _messages(db, run_id: UUID) -> list[str]:
    return list(await db.scalars(select(RunEvent.message).where(RunEvent.run_id == run_id)))


def _break_run_notes(monkeypatch) -> None:
    """Managed state's clean-up releases the hold, then fails to write its run event."""

    async def _broken_flush(db):
        raise RuntimeError("run events are down")

    monkeypatch.setattr(lifecycle, "flush_run_notes", _broken_flush)


def _refuse_run_notes(monkeypatch, run_id: UUID) -> None:
    """Managed state's clean-up releases the hold, then the database refuses its run event."""

    async def _refused_flush(db):
        # A run event without its required columns.
        db.add(RunEvent(run_id=run_id))
        await db.flush()

    monkeypatch.setattr(lifecycle, "flush_run_notes", _refused_flush)


def _temporal_says(status: str) -> Callable[[], Awaitable[Any]]:
    """A fake Temporal client whose every workflow has ``status`` (as in tests/runs)."""
    description = SimpleNamespace(status=SimpleNamespace(name=status))

    class _Handle:
        async def describe(self) -> Any:
            return description

    class _Client:
        def get_workflow_handle(self, workflow_id: str) -> _Handle:
            return _Handle()

    async def _client() -> _Client:
        return _Client()

    return _client


@pytest.mark.asyncio
async def test_a_runs_end_shortens_its_tokens_and_ends_its_holds(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    token_id = await _long_token(db_session, run)
    state_id = await _held_state(db_session, run)

    answer = await _end(api_client, run.id)

    assert answer.status_code == 200, answer.text
    assert await _shortened(db_session, token_id)
    assert await _holder(db_session, state_id) is None
    assert "Hold on state 'core' released: the run ended" in await _messages(db_session, run.id)


@pytest.mark.asyncio
async def test_a_failing_managed_state_clean_up_leaves_the_hold_and_ends_the_run(
    api_client, db_session, default_org, monkeypatch, caplog
):
    caplog.set_level(logging.ERROR)
    run = await _run(db_session, default_org.id)
    token_id = await _long_token(db_session, run)
    state_id = await _held_state(db_session, run)
    _break_run_notes(monkeypatch)

    answer = await _end(api_client, run.id)

    assert answer.status_code == 200, answer.text
    assert await _status(db_session, run.id) == RunStatus.CANCELLED
    assert "Run cancelled" in await _messages(db_session, run.id)
    assert await _shortened(db_session, token_id)
    # Managed state's savepoint was rolled back: the hold is still recorded, and
    # an ended run's hold gives way to the next locker (store.ended_holds).
    assert await _holder(db_session, state_id) == run.id
    state = await db_session.get(TfState, state_id, populate_existing=True)
    assert state is not None and await store.ended_holds(db_session, [state]) == {state_id}
    assert any(
        record.levelno == logging.ERROR and "Managed state" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_managed_state_cleans_up_in_the_runs_organization_only(
    db_session, default_org, second_org, monkeypatch
):
    run = await _run(db_session, default_org.id)
    scopes: list[tuple[Any, Any]] = []
    real_end_run_holds = lifecycle.end_run_holds

    async def _end_run_holds(db: AsyncSession, run_id: UUID) -> None:
        scopes.append((current_org_id.get(), shared_org_id.get()))
        await real_end_run_holds(db, run_id)

    monkeypatch.setattr(lifecycle, "end_run_holds", _end_run_holds)

    # A person of another organization whose shared-organization read
    # fallback is on, as on the run page's status sync.
    org_token = current_org_id.set(second_org.id)
    shared_token = shared_org_id.set(DEFAULT_ORG_ID)
    try:
        await run_tokens.end_run_access(db_session, run.id)
        assert (current_org_id.get(), shared_org_id.get()) == (second_org.id, DEFAULT_ORG_ID)
    finally:
        shared_org_id.reset(shared_token)
        current_org_id.reset(org_token)

    assert scopes == [(run.org_id, None)]


@pytest.mark.asyncio
async def test_a_failing_clean_up_in_a_batched_sync_leaves_the_batch_intact(
    db_session, default_org, monkeypatch
):
    runs = [await _run(db_session, default_org.id) for _ in range(2)]
    states = [await _held_state(db_session, run, name=f"core-{i}") for i, run in enumerate(runs)]
    _break_run_notes(monkeypatch)
    monkeypatch.setattr(
        "apps.api.services.run_status_sync.get_temporal_client", _temporal_says("CANCELED")
    )
    commits: list[int] = []
    real_commit = db_session.commit

    async def _spy_commit() -> None:
        commits.append(1)
        await real_commit()

    monkeypatch.setattr(db_session, "commit", _spy_commit)

    for run in runs:
        await sync_run_status_from_temporal(run, db_session, commit=False)

    assert commits == []
    # The caller (the maintenance batch) commits.
    await real_commit()
    for run, state_id in zip(runs, states, strict=True):
        assert await _status(db_session, run.id) == RunStatus.CANCELLED
        assert await _holder(db_session, state_id) == run.id


async def _emit(db) -> AuditLog:
    """An audit entry the caller adds before it ends the run."""
    return await emit_audit_log(
        db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.RUN,
        resource_id=str(uuid4()),
    )


def _audit_records(caplog, message: str) -> list[Any]:
    return [r for r in caplog.records if r.name == AUDIT_LOGGER and r.getMessage() == message]


@pytest.mark.asyncio
async def test_the_callers_audit_entry_waits_for_its_transaction_past_the_clean_up(
    db_session, default_org, caplog, monkeypatch
):
    """Releasing the clean-up's savepoint commits nothing: the entry waits for the caller."""
    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    run = await _run(db_session, default_org.id)
    await _held_state(db_session, run)

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        entry = await _emit(db_session)
        await run_tokens.end_run_access(db_session, run.id)
        assert db_session.info[AUDIT_PENDING_KEY] == [entry]
        # The caller fails after the run's end, and rolls it all back.
        await db_session.rollback()

    assert not _audit_records(caplog, "audit_entry_committed")
    lost = _audit_records(caplog, "audit_entry_rolled_back")
    assert [r.audit["resource_id"] for r in lost] == [entry.resource_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_by_the_database", [False, True])
async def test_a_failed_clean_up_keeps_the_callers_audit_entry(
    db_session, default_org, caplog, monkeypatch, refused_by_the_database: bool
):
    """Rolling back the clean-up's savepoint loses only what the clean-up did.

    When the database refuses the clean-up's flush, the rollback event names
    the flush's own subtransaction, not the savepoint; the entry is kept all
    the same.
    """
    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    run = await _run(db_session, default_org.id)
    state_id = await _held_state(db_session, run)
    if refused_by_the_database:
        _refuse_run_notes(monkeypatch, run.id)
    else:
        _break_run_notes(monkeypatch)

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        entry = await _emit(db_session)
        await run_tokens.end_run_access(db_session, run.id)
        await db_session.commit()

    # The clean-up failed, and its savepoint's rollback kept the hold.
    assert await _holder(db_session, state_id) == run.id
    assert not _audit_records(caplog, "audit_entry_rolled_back")
    committed = _audit_records(caplog, "audit_entry_committed")
    assert [r.audit["resource_id"] for r in committed] == [entry.resource_id]
    stored = await db_session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.resource_id == entry.resource_id)
    )
    assert stored == 1


@pytest.mark.asyncio
async def test_the_end_of_a_gone_run_changes_nothing(db_session, caplog):
    caplog.set_level(logging.INFO)
    await run_tokens.end_run_access(db_session, uuid4())
    assert not [r for r in caplog.records if r.name.startswith("apps.api.services")]


def test_the_paths_that_end_a_run_end_its_access():
    from apps.api.routers import internal, runs
    from apps.api.services import run_status_sync

    assert internal.end_run_access is run_tokens.end_run_access
    assert runs.end_run_access is run_tokens.end_run_access
    assert run_status_sync.end_run_access is run_tokens.end_run_access
    # Managed state no longer shortens a run's tokens itself.
    assert not hasattr(lifecycle, "limit_run_tokens")
