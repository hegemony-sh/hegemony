# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Two decisions on one approval at the same moment, and a decision that races its expiry.

Both decision routes, ``POST /approvals/{approval_id}/decision`` and
``POST /runs/{run_id}/approvals/{approval_id}/decision``, read the approval
and check that it is pending before they decide it. Two approvers who click
at the same moment both pass that check, and the worker or the timeout job
can expire the approval in between. Only the writer that still finds the row
pending may decide it (``apps/api/services/approval_decisions.py``); the
other gets 409 and sends no signal, schedules no notification and writes no
audit entry.

Each request runs in a session of its own. The tests stop one request right
after its read of the approval and let the other writer finish before it
goes on, so both have seen the approval pending, and they check that the
stopped request then reached the conditional UPDATE. They run on SQLite, the
suite's database, and on PostgreSQL when ``HEGEMONY_TEST_DATABASE_URL`` names
a migrated database (CI's PostgreSQL job), where one more test has the
second write wait on the first one's row lock.

The same file checks the rest of the helper's contract: a failure after its
UPDATE and before its commit leaves the approval pending, and it never
writes another organization's approval.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import Select, delete, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from apps.api.auth.principal import Principal
from apps.api.models import ApprovalRequest, Organization, Run, RunEvent
from apps.api.routers.internal import update_approval_request_internal
from apps.api.schemas import UpdateApprovalPayload
from apps.api.services import approval_decisions
from apps.api.services.approval_decisions import decide_pending_approval
from apps.api.services.maintenance.jobs import approval_timeouts
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import ApprovalStatus
from tests.api.audit.test_audit_transactions import (
    _DECISION_ROUTES,
    _approval_audit_rows,
    _decide,
    _seed_gated_approval,
)
from tests.tenancy_helpers import org_ctx

_PG_URL = os.environ.get("HEGEMONY_TEST_DATABASE_URL", "")
#: Stamped on every PostgreSQL connection these tests open, so
#: ``pg_stat_activity`` can tell their sessions from anything else.
_APPLICATION_NAME = f"hegemony-test-approval-race-{os.getpid()}"
#: Generous: a lock wait on an idle database shows up within milliseconds.
_LOCK_WAIT_SECONDS = 10.0
_STATUS = {"approve": ApprovalStatus.APPROVED, "reject": ApprovalStatus.REJECTED}
_EVENT = {"approve": "approval.approved", "reject": "approval.rejected"}


@dataclass
class _Database:
    """Sessions on one test database, and the runs a test seeded in it."""

    sessions: async_sessionmaker[AsyncSession]
    runs: list[UUID] = field(default_factory=list)
    orgs: list[UUID] = field(default_factory=list)

    async def seed(self, *, timeout_seconds: int | None = None):
        """A running run waiting on one pending approval, and the default org.

        With ``timeout_seconds`` the approval has a timeout that has not run
        out yet; ``_expire_by_the_timeout_job`` puts it past its deadline.
        """
        async with self.sessions() as db:
            org = await db.get(Organization, DEFAULT_ORG_ID)
            assert org is not None, "the test database must hold the default organization"
            run, approval = await _seed_gated_approval(db, DEFAULT_ORG_ID)
            self.runs.append(run.id)
            if timeout_seconds is not None:
                approval.timeout_seconds = timeout_seconds
                await db.commit()
        return run, approval, org

    async def organization(self) -> Organization:
        """One more organization, removed with the test's runs."""
        async with self.sessions() as db:
            org = Organization(id=uuid4(), slug=f"race-{uuid4().hex[:8]}", name="Other org")
            db.add(org)
            await db.commit()
        self.orgs.append(org.id)
        return org

    async def approval(self, approval_id: UUID) -> ApprovalRequest:
        async with self.sessions() as db:
            approval = await db.get(ApprovalRequest, approval_id)
            assert approval is not None
            return approval

    async def audit(self, approval_id: UUID) -> list[tuple[str, str, str | None]]:
        async with self.sessions() as db:
            rows = await _approval_audit_rows(db, approval_id)
            return [(r.event_type, r.action, r.actor_username) for r in rows]


@asynccontextmanager
async def _postgresql() -> AsyncIterator[_Database]:
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("set HEGEMONY_TEST_DATABASE_URL to a migrated PostgreSQL database to run")
    engine: AsyncEngine = create_async_engine(
        _PG_URL, connect_args={"server_settings": {"application_name": _APPLICATION_NAME}}
    )
    database = _Database(async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession))
    try:
        yield database
    finally:
        async with database.sessions() as db:
            # Deleting a run deletes its approvals. Audit rows are append-only
            # unless the session says it is doing maintenance.
            await db.execute(text("SET LOCAL hegemony.audit_maintenance = 'on'"))
            await db.execute(
                text(
                    "DELETE FROM audit_logs WHERE resource_id IN"
                    " (SELECT CAST(id AS TEXT) FROM approval_requests WHERE run_id = ANY(:runs))"
                ),
                {"runs": database.runs},
            )
            await db.execute(delete(RunEvent).where(RunEvent.run_id.in_(database.runs)))
            await db.execute(delete(Run).where(Run.id.in_(database.runs)))
            await db.execute(delete(Organization).where(Organization.id.in_(database.orgs)))
            await db.commit()
        await engine.dispose()


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def database(request, db_engine) -> AsyncIterator[_Database]:
    """The suite's SQLite database, then PostgreSQL when one is configured."""
    if request.param == "sqlite":
        yield _Database(async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession))
        return
    async with _postgresql() as database:
        yield database


@pytest_asyncio.fixture
async def postgresql() -> AsyncIterator[_Database]:
    async with _postgresql() as database:
        yield database


@pytest.fixture
def signals(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    """Every workflow signal either decision route sends, with its workflow id."""
    sent: list[tuple[str, dict[str, Any]]] = []

    async def _temporal():
        def _handle(workflow_id):
            async def _signal(_name, payload):
                sent.append((workflow_id, payload))

            return SimpleNamespace(signal=_signal)

        return SimpleNamespace(get_workflow_handle=_handle)

    # Both routes signal through the shared decision service.
    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _temporal)
    return sent


@pytest.fixture
def updates(monkeypatch) -> dict[str, str | int]:
    """How each approver's conditional UPDATE ended: "decided", or the status it answered.

    A request that stops at the route's own pending check never gets here,
    so this shows that the request that lost really reached the UPDATE.
    """
    outcomes: dict[str, str | int] = {}

    async def _spy(db, approval, *, principal: Principal, **kwargs):
        try:
            await decide_pending_approval(db, approval, principal=principal, **kwargs)
        except HTTPException as refused:
            outcomes[principal.username] = refused.status_code
            raise
        outcomes[principal.username] = "decided"

    # Both routes decide through the shared decision service.
    monkeypatch.setattr("apps.api.services.approval_decisions.decide_pending_approval", _spy)
    return outcomes


def _reads_the_approval(statement: Any) -> bool:
    return isinstance(statement, Select) and [
        column["entity"] for column in statement.column_descriptions
    ] == [ApprovalRequest]


def _after_the_read(monkeypatch, db: AsyncSession, other_writer: Callable[[], Awaitable[Any]]):
    """Run ``other_writer`` right after ``db``'s first SELECT of the approval, the route's read."""
    execute = db.execute
    pending = [other_writer]

    async def _execute(statement, *args, **kwargs):
        result = await execute(statement, *args, **kwargs)
        if pending and _reads_the_approval(statement):
            await pending.pop()()
        return result

    monkeypatch.setattr(db, "execute", _execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_route", _DECISION_ROUTES)
@pytest.mark.parametrize("second_route", _DECISION_ROUTES)
@pytest.mark.parametrize("first_decision", ["approve", "reject"])
@pytest.mark.parametrize("second_decision", ["approve", "reject"])
async def test_of_two_approvers_at_once_only_the_first_decision_counts(
    database,
    signals,
    updates,
    monkeypatch,
    first_route,
    second_route,
    first_decision,
    second_decision,
):
    """Bob reads the approval pending; Alice decides it; then Bob's write comes in."""
    run, approval, org = await database.seed()
    alice_tasks, bob_tasks = BackgroundTasks(), BackgroundTasks()
    alice_result = []

    async with database.sessions() as alice_db, database.sessions() as bob_db:

        async def _alice_decides():
            alice_result.append(
                await _decide(
                    first_route,
                    run=run,
                    approval=approval,
                    decision=first_decision,
                    default_org=org,
                    background_tasks=alice_tasks,
                    db_session=alice_db,
                    username="alice",
                )
            )

        _after_the_read(monkeypatch, bob_db, _alice_decides)
        with pytest.raises(HTTPException) as bob:
            await _decide(
                second_route,
                run=run,
                approval=approval,
                decision=second_decision,
                default_org=org,
                background_tasks=bob_tasks,
                db_session=bob_db,
                username="bob",
            )

    status = _STATUS[first_decision]
    assert [r.status for r in alice_result] == [status]
    assert len(alice_tasks.tasks) == 1
    assert updates == {"alice": "decided", "bob": 409}
    assert bob.value.status_code == 409
    assert bob.value.detail == f"Approval is not pending (current status: {status.value})"
    assert bob_tasks.tasks == []
    assert [(wf, s["decision"], s["actor"]) for wf, s in signals] == [
        (run.workflow_id, first_decision, "alice")
    ]
    saved = await database.approval(approval.id)
    assert (saved.status, saved.decided_by) == (status, "alice")
    assert await database.audit(approval.id) == [(_EVENT[first_decision], first_decision, "alice")]


async def _expire_by_the_worker(db: AsyncSession, approval_id: UUID) -> None:
    """The workflow's timer fired: the worker marks the approval expired, as it does today."""
    await update_approval_request_internal(
        approval_id,
        UpdateApprovalPayload(
            status=ApprovalStatus.EXPIRED,
            decided_at=datetime.now(UTC),
            decided_by="system",
            decision_comment="Timed out",
        ),
        BackgroundTasks(),
        db=db,
    )


async def _expire_by_the_timeout_job(db: AsyncSession, approval_id: UUID) -> None:
    """The job finds the approval past its deadline and expires it.

    The approval passes its deadline in the job's own transaction. The job
    expires every timed-out approval in the database, so this keeps a job
    run by a test on another xdist worker, on the same PostgreSQL database,
    from expiring it earlier. The asserts after the decision show that it
    expired; the job's count may include other approvals.
    """
    await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == approval_id)
        .values(requested_at=datetime.now(UTC) - timedelta(days=1))
    )
    await approval_timeouts.run(db, datetime.now(UTC))
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize(
    "expired_by", [_expire_by_the_worker, _expire_by_the_timeout_job], ids=["worker", "timeout-job"]
)
async def test_a_decision_on_an_approval_that_expired_after_the_read_gets_409(
    database, signals, updates, monkeypatch, route, decision, expired_by
):
    async def _notify(**_kwargs):
        return {}

    monkeypatch.setattr(approval_timeouts, "trigger_notification_workflow", _notify)
    run, approval, org = await database.seed(timeout_seconds=3600)
    tasks = BackgroundTasks()

    async with database.sessions() as expiry_db, database.sessions() as alice_db:
        _after_the_read(monkeypatch, alice_db, lambda: expired_by(expiry_db, approval.id))
        with pytest.raises(HTTPException) as alice:
            await _decide(
                route,
                run=run,
                approval=approval,
                decision=decision,
                default_org=org,
                background_tasks=tasks,
                db_session=alice_db,
            )

    assert updates == {"alice": 409}
    assert alice.value.status_code == 409
    assert alice.value.detail == "Approval is not pending (current status: EXPIRED)"
    assert tasks.tasks == []
    assert signals == []
    saved = await database.approval(approval.id)
    assert (saved.status, saved.decided_by) == (ApprovalStatus.EXPIRED, "system")
    assert [(event, action) for event, action, _actor in await database.audit(approval.id)] == [
        ("approval.expired", "expire")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
async def test_on_postgresql_the_second_write_waits_for_the_first_and_then_changes_nothing(
    postgresql, signals, updates, monkeypatch, route
):
    """Alice's decision is written but not committed when Bob's write comes in.

    Bob read the approval still pending, since Alice had not committed. His
    write waits for her row lock, finds the row decided once she commits,
    and changes nothing.
    """
    run, approval, org = await postgresql.seed()
    alice_wrote, alice_may_commit = asyncio.Event(), asyncio.Event()
    bob_tasks = BackgroundTasks()

    async with postgresql.sessions() as alice_db, postgresql.sessions() as bob_db:
        commit = alice_db.commit

        async def _commit_when_allowed():
            alice_wrote.set()
            await alice_may_commit.wait()
            await commit()

        monkeypatch.setattr(alice_db, "commit", _commit_when_allowed)
        alice = asyncio.create_task(
            _decide(
                route,
                run=run,
                approval=approval,
                decision="approve",
                default_org=org,
                background_tasks=BackgroundTasks(),
                db_session=alice_db,
                username="alice",
            )
        )
        await asyncio.wait_for(alice_wrote.wait(), _LOCK_WAIT_SECONDS)
        bob = asyncio.create_task(
            _decide(
                route,
                run=run,
                approval=approval,
                decision="reject",
                default_org=org,
                background_tasks=bob_tasks,
                db_session=bob_db,
                username="bob",
            )
        )
        await _blocked_on_lock(postgresql)
        alice_may_commit.set()

        assert (await asyncio.wait_for(alice, _LOCK_WAIT_SECONDS)).status == ApprovalStatus.APPROVED
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(bob, _LOCK_WAIT_SECONDS)

    assert updates == {"alice": "decided", "bob": 409}
    assert refused.value.status_code == 409
    assert refused.value.detail == "Approval is not pending (current status: APPROVED)"
    assert bob_tasks.tasks == []
    assert [(s["decision"], s["actor"]) for _wf, s in signals] == [("approve", "alice")]
    saved = await postgresql.approval(approval.id)
    assert (saved.status, saved.decided_by) == (ApprovalStatus.APPROVED, "alice")
    assert await postgresql.audit(approval.id) == [("approval.approved", "approve", "alice")]


async def _blocked_on_lock(database: _Database) -> None:
    """Return once one of these tests' sessions is queued on a PostgreSQL lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    async with database.sessions() as observer:
        while True:
            waiting = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE application_name = :app AND wait_event_type = 'Lock'"
                ),
                {"app": _APPLICATION_NAME},
            )
            await observer.rollback()
            if waiting:
                return
            assert loop.time() < deadline, f"no session waited on a lock in {_LOCK_WAIT_SECONDS}s"
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
async def test_a_failure_between_the_update_and_the_commit_leaves_the_approval_pending(
    database, signals, monkeypatch, route
):
    """The decision and its audit entry commit together, or not at all.

    The audit entry is written after the UPDATE and before the commit. When
    writing it fails, the request's rollback (``get_db`` rolls back a
    request that raised) undoes the decision too: no signal, no
    notification, and the next decision goes through.
    """
    run, approval, org = await database.seed()
    alice_tasks = BackgroundTasks()

    async def _broken_audit(*_args, **_kwargs):
        raise RuntimeError("audit write failed")

    with monkeypatch.context() as broken:
        broken.setattr(approval_decisions, "emit_approval_audit", _broken_audit)
        async with database.sessions() as alice_db:
            with pytest.raises(RuntimeError, match="audit write failed"):
                try:
                    await _decide(
                        route,
                        run=run,
                        approval=approval,
                        decision="approve",
                        default_org=org,
                        background_tasks=alice_tasks,
                        db_session=alice_db,
                        username="alice",
                    )
                except Exception:
                    await alice_db.rollback()
                    raise

    assert alice_tasks.tasks == []
    assert signals == []
    saved = await database.approval(approval.id)
    assert (saved.status, saved.decided_by) == (ApprovalStatus.PENDING, None)
    assert await database.audit(approval.id) == []

    bob_tasks = BackgroundTasks()
    async with database.sessions() as bob_db:
        bob = await _decide(
            route,
            run=run,
            approval=approval,
            decision="reject",
            default_org=org,
            background_tasks=bob_tasks,
            db_session=bob_db,
            username="bob",
        )
    assert bob.status == ApprovalStatus.REJECTED
    assert len(bob_tasks.tasks) == 1
    assert [(s["decision"], s["actor"]) for _wf, s in signals] == [("reject", "bob")]
    assert await database.audit(approval.id) == [("approval.rejected", "reject", "bob")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ApprovalStatus.PENDING, ApprovalStatus.APPROVED])
async def test_the_decision_helper_never_writes_another_orgs_approval(database, status):
    """A caller that passed another org's approval still decides nothing.

    Both routes read the approval with a strict org filter first. The UPDATE
    names the org too, because a Core UPDATE skips the session's flush-time
    guard against writes to the shared organization's rows. The answer is
    404 whatever the approval's status, so its status is not disclosed.
    """
    _run, approval, _org = await database.seed()
    other = await database.organization()
    async with database.sessions() as db:
        if status != ApprovalStatus.PENDING:
            await db.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == approval.id)
                .values(status=status, decided_by="alice")
            )
            await db.commit()
        theirs = await db.get(ApprovalRequest, approval.id)
        assert theirs is not None
        with pytest.raises(HTTPException) as refused:
            await decide_pending_approval(
                db,
                theirs,
                status=ApprovalStatus.REJECTED,
                comment=None,
                principal=Principal(sub="mallory", username="mallory", realm_roles=["approver"]),
                org=org_ctx(other),
            )

    assert refused.value.status_code == 404
    assert refused.value.detail == "Approval request not found"
    saved = await database.approval(approval.id)
    assert (saved.status, saved.decided_by, saved.org_id) == (
        status,
        None if status == ApprovalStatus.PENDING else "alice",
        DEFAULT_ORG_ID,
    )
    assert await database.audit(approval.id) == []
