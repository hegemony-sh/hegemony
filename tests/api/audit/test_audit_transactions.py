# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Reliability of the audit write path.

Rows commit with the change they describe; a rollback or a session closed
with entries pending writes their payload to the ``hegemony.audit`` log
instead of losing them (a savepoint's rollback, the entries added in it);
``emit_audit_log_now`` writes through an independent session and never
raises; the ORM refuses to modify or delete a row; and the handlers that
used to commit before emitting now emit first.
"""

import copy
import json
import logging
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.audit import emit_audit_log, emit_audit_log_now
from apps.api.audit_coverage import get_route_policy
from apps.api.audit_session import AUDIT_PENDING_KEY, AuditImmutableError
from apps.api.models import AuditLog, RunEvent
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType
from packages.core.logging_setup import ContextInjectingJsonFormatter

AUDIT_LOGGER = "hegemony.audit"


async def _emit(db, **overrides) -> AuditLog:
    kwargs: dict[str, Any] = {
        "event_type": "entity.created",
        "action": AuditAction.CREATE,
        "outcome": AuditOutcome.SUCCESS,
        "resource_type": AuditResourceType.DEVICE,
        "resource_id": str(uuid4()),
    }
    kwargs.update(overrides)
    return await emit_audit_log(db, **kwargs)


async def _count(db, resource_id: str | None) -> int:
    rows = await db.execute(select(AuditLog).where(AuditLog.resource_id == resource_id))
    return len(rows.scalars().all())


def _records(caplog, message: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == AUDIT_LOGGER and r.getMessage() == message]


@pytest.mark.asyncio
async def test_commit_persists_the_row_and_clears_pending(db_session, caplog):
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        entry = await _emit(db_session)
        assert db_session.info[AUDIT_PENDING_KEY] == [entry]
        await db_session.commit()
    assert db_session.info[AUDIT_PENDING_KEY] == []
    assert await _count(db_session, entry.resource_id) == 1
    assert not _records(caplog, "audit_entry_rolled_back")


@pytest.mark.asyncio
async def test_rollback_logs_the_lost_entry_with_its_payload(db_session, caplog):
    with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
        entry = await _emit(db_session, resource_name="edge-1", after_state={"name": "edge-1"})
        resource_id = entry.resource_id
        await db_session.rollback()
    assert await _count(db_session, resource_id) == 0
    lost = _records(caplog, "audit_entry_rolled_back")
    assert len(lost) == 1
    payload = lost[0].audit  # type: ignore[attr-defined]
    assert payload["resource_id"] == resource_id
    assert payload["resource_name"] == "edge-1"
    assert payload["details_json"]["after"] == {"name": "edge-1"}
    assert db_session.info[AUDIT_PENDING_KEY] == []


@pytest.mark.asyncio
async def test_an_autoflushed_entry_that_rolls_back_is_still_logged(db_session, caplog):
    """The common path, not an edge case: any SELECT after the emit autoflushes it.

    A flushed row stays ``persistent`` until the rollback reverts it, and the
    session events do not agree on when that is — so an entry drained on
    object state was dropped from the log as well as from the table, which is
    the one thing these guards exist to prevent.
    """
    with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
        entry = await _emit(db_session, resource_name="edge-1", after_state={"name": "edge-1"})
        resource_id = entry.resource_id
        await db_session.flush()
        await db_session.rollback()

    assert await _count(db_session, resource_id) == 0
    lost = _records(caplog, "audit_entry_rolled_back")
    assert len(lost) == 1, "the entry is gone from the table; the log is the only record left"
    assert lost[0].audit["resource_id"] == resource_id  # type: ignore[attr-defined]
    assert db_session.info[AUDIT_PENDING_KEY] == []


@pytest.mark.asyncio
async def test_session_closed_with_pending_entries_logs_them_as_orphaned(db_engine, caplog):
    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
        session = factory()
        entry = await _emit(session)
        await session.close()
    orphaned = _records(caplog, "audit_entry_orphaned")
    assert len(orphaned) == 1
    assert orphaned[0].audit["resource_id"] == entry.resource_id  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_committed_entries_are_mirrored_when_enabled(db_session, caplog, monkeypatch):
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        entry = await _emit(db_session)
        await db_session.commit()
    mirrored = _records(caplog, "audit_entry_committed")
    assert len(mirrored) == 1
    assert mirrored[0].audit["id"] == str(entry.id)  # type: ignore[attr-defined]


#: Docker splits a log line longer than this.
DOCKER_LINE_LIMIT = 16 * 1024


def _nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth):
        value = {"n": value}
    return value


async def _commit_mirrored(db_session, caplog, monkeypatch, **overrides) -> tuple[AuditLog, bytes]:
    """Commit one entry with the mirror on; return it and the line the API writes."""
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    # Above every case here, so the row is stored whole.
    monkeypatch.setattr(get_settings(), "audit_details_max_bytes", 10_000_000)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        entry = await _emit(db_session, **overrides)
        await db_session.commit()
    (record,) = _records(caplog, "audit_entry_committed")
    return entry, ContextInjectingJsonFormatter().format(record).encode("utf-8")


@pytest.mark.asyncio
async def test_a_large_entry_is_mirrored_in_one_short_line_and_stored_whole(
    db_session, caplog, monkeypatch
):
    before = {"name": "edge-1", "notes": "ž" * 10_000}
    after = {"name": "edge-2", "notes": "🔧" * 10_000}
    entry, line = await _commit_mirrored(
        db_session,
        caplog,
        monkeypatch,
        actor_sub="user-1",
        resource_name="edge-2",
        before_state=before,
        after_state=after,
    )

    assert len(line) < DOCKER_LINE_LIMIT
    audit = json.loads(line)["audit"]
    await db_session.refresh(entry)
    stored = entry.details_json
    assert (stored["before"], stored["after"]) == (before, after)
    assert audit["details_truncated"] is True
    assert audit["details_original_bytes"] == len(json.dumps(stored, ensure_ascii=False).encode())
    # What changed is still readable; only the large values are gone.
    assert audit["details_json"]["changes"]["name"] == {"from": "edge-1", "to": "edge-2"}
    assert set(audit["details_json"]["changes"]["notes"]) == {"truncated", "sha256", "bytes"}
    # `truncated` inside the details would say the stored row was cut.
    assert "truncated" not in audit["details_json"]
    assert audit["id"] == str(entry.id)
    for column in ("event_type", "actor_sub", "resource_type", "resource_id", "outcome"):
        assert audit[column] == getattr(entry, column)
    assert audit["resource_name"] == "edge-2"


@pytest.mark.asyncio
async def test_an_entry_under_the_budget_is_mirrored_unchanged(db_session, caplog, monkeypatch):
    # 12 KB of UTF-8 that would take 36 KB with every character escaped.
    entry, line = await _commit_mirrored(
        db_session, caplog, monkeypatch, extra_details={"notes": "ž" * 6_000}
    )
    audit = json.loads(line)["audit"]
    assert audit["details_json"] == entry.details_json
    assert "details_truncated" not in audit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        pytest.param({f"key-{i}": i for i in range(5_000)}, id="many-keys"),
        pytest.param({"reason": "x" * 50_000}, id="a-key-that-is-never-digested"),
        pytest.param({"reason": _nested(900)}, id="deep-nesting"),
    ],
)
async def test_details_that_cannot_be_shortened_are_left_out_of_the_mirror(
    db_session, caplog, monkeypatch, details
):
    from apps.api import audit_session

    # Set on the entry, not passed to emit_audit_log: redacting deeply nested
    # details is not what is tested here. Control characters are the text that
    # grows most when escaped, so these columns are at their largest.
    wide = "\x01" * 255
    entry = AuditLog(
        id=uuid4(),
        event_type="entity.updated",
        actor_sub=wide,
        actor_username=wide,
        action="update",
        outcome="success",
        resource_type="device",
        resource_id=wide,
        resource_name=wide,
        details_json=details,
        user_agent="\x01" * 50_000,
    )
    expected = copy.copy(details)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        audit_session._mirror(entry)

    (record,) = _records(caplog, "audit_entry_committed")
    line = ContextInjectingJsonFormatter().format(record).encode("utf-8")
    assert len(line) < DOCKER_LINE_LIMIT
    audit = json.loads(line)["audit"]
    assert audit["details_json"] == {}
    assert audit["details_truncated"] is True
    assert audit["id"] == str(entry.id)
    assert audit["actor_sub"] == audit["resource_id"] == audit["resource_name"] == wide
    assert entry.details_json is details
    assert details == expected


@pytest.mark.asyncio
async def test_a_failing_mirror_does_not_fail_the_commit(db_session, caplog, monkeypatch):
    from apps.api import audit_session
    from packages.core.settings import get_settings

    def _broken(_entry):
        raise RuntimeError("cannot build the payload")

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    monkeypatch.setattr(audit_session, "mirror_payload", _broken)
    entry = await _emit(db_session)
    await db_session.commit()

    assert db_session.info[AUDIT_PENDING_KEY] == []
    assert await _count(db_session, entry.resource_id) == 1
    (failed,) = _records(caplog, "audit_entry_mirror_failed")
    assert failed.audit_id == str(entry.id)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_released_savepoints_entry_waits_for_the_transaction_around_it(
    db_session, caplog, monkeypatch
):
    """Releasing a savepoint fires after_commit, but nothing is committed yet."""
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        # Written first, as a handler's own change is: SQLite begins its
        # transaction at the first write, and a savepoint opened before that
        # would commit when released.
        outer = await _emit(db_session)
        await db_session.flush()
        async with db_session.begin_nested():
            inner = await _emit(db_session)
        assert db_session.info[AUDIT_PENDING_KEY] == [outer, inner]
        assert not _records(caplog, "audit_entry_committed")
        await db_session.rollback()

    assert await _count(db_session, inner.resource_id) == 0
    assert not _records(caplog, "audit_entry_committed")
    lost = _records(caplog, "audit_entry_rolled_back")
    assert [r.audit["resource_id"] for r in lost] == [outer.resource_id, inner.resource_id]  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize("flushed", [False, True])
async def test_a_savepoints_rollback_loses_only_its_own_entries(
    db_session, caplog, monkeypatch, flushed: bool
):
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        kept = await _emit(db_session)
        await db_session.flush()
        with pytest.raises(RuntimeError):
            async with db_session.begin_nested():
                lost = await _emit(db_session)
                if flushed:
                    await db_session.flush()
                raise RuntimeError("the savepoint's work failed")
        assert db_session.info[AUDIT_PENDING_KEY] == [kept]
        await db_session.commit()

    assert await _count(db_session, kept.resource_id) == 1
    assert await _count(db_session, lost.resource_id) == 0
    rolled_back = _records(caplog, "audit_entry_rolled_back")
    assert [r.audit["resource_id"] for r in rolled_back] == [lost.resource_id]
    committed = _records(caplog, "audit_entry_committed")
    assert [r.audit["resource_id"] for r in committed] == [kept.resource_id]


@pytest.mark.asyncio
async def test_a_flush_refused_in_a_savepoint_loses_only_the_savepoints_entries(
    db_session, caplog, monkeypatch
):
    """The database refuses a flush inside a savepoint.

    after_soft_rollback then names the flush's own subtransaction, not the
    savepoint: the guard counts from the savepoint above it.
    """
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_log_mirror", True)
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        kept = await _emit(db_session)
        await db_session.flush()
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                lost = await _emit(db_session)
                # A run event without its required columns.
                db_session.add(RunEvent(run_id=uuid4()))
                await db_session.flush()
        assert db_session.info[AUDIT_PENDING_KEY] == [kept]
        await db_session.commit()

    assert await _count(db_session, kept.resource_id) == 1
    assert await _count(db_session, lost.resource_id) == 0
    rolled_back = _records(caplog, "audit_entry_rolled_back")
    assert [r.audit["resource_id"] for r in rolled_back] == [lost.resource_id]  # type: ignore[attr-defined]
    committed = _records(caplog, "audit_entry_committed")
    assert [r.audit["resource_id"] for r in committed] == [kept.resource_id]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_orm_updates_and_deletes_of_audit_rows_are_refused(db_session):
    entry = await _emit(db_session)
    await db_session.commit()
    entry_id, resource_id = entry.id, entry.resource_id

    entry.outcome = "failure"
    with pytest.raises(AuditImmutableError, match="refusing to modify"):
        await db_session.flush()
    await db_session.rollback()

    row = (await db_session.execute(select(AuditLog).where(AuditLog.id == entry_id))).scalar_one()
    await db_session.delete(row)
    with pytest.raises(AuditImmutableError, match="refusing to delete"):
        await db_session.flush()
    await db_session.rollback()
    assert await _count(db_session, resource_id) == 1


@pytest.mark.asyncio
async def test_emit_audit_log_now_writes_through_an_independent_session(db_session):
    resource_id = str(uuid4())
    entry = await emit_audit_log_now(
        event_type="run.notification_failed",
        action=AuditAction.CANCEL,
        outcome=AuditOutcome.FAILURE,
        resource_type=AuditResourceType.RUN,
        resource_id=resource_id,
        extra_details={"stage": "notification"},
        db=db_session,
    )
    assert entry is not None
    # Visible to the caller's session without it committing anything itself.
    assert await _count(db_session, resource_id) == 1
    assert db_session.info.get(AUDIT_PENDING_KEY, []) == []


@pytest.mark.asyncio
async def test_emit_audit_log_now_never_raises_and_logs_the_payload(caplog):
    class _BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("database unavailable")

        async def __aexit__(self, *_args):
            return None

    def _broken_factory():
        return _BrokenSession()

    resource_id = str(uuid4())
    with caplog.at_level(logging.ERROR, logger=AUDIT_LOGGER):
        entry = await emit_audit_log_now(
            event_type="authz.denied",
            action=AuditAction.ACCESS,
            outcome=AuditOutcome.DENIED,
            resource_type=AuditResourceType.API_ROUTE,
            resource_id=resource_id,
            session_factory=_broken_factory,
        )
    assert entry is None
    failed = _records(caplog, "audit_write_failed")
    assert len(failed) == 1
    assert failed[0].audit["resource_id"] == resource_id  # type: ignore[attr-defined]
    assert "database unavailable" in failed[0].error  # type: ignore[attr-defined]


# --- handlers that used to commit before emitting -----------------------------


# Both approval decision routes: the inbox route (POST /approvals/{id}/decision)
# and the run-specific one (POST /runs/{run_id}/approvals/{id}/decision).
_DECISION_ROUTE_PATHS = {
    "approvals": "/approvals/{approval_id}/decision",
    "runs": "/runs/{run_id}/approvals/{approval_id}/decision",
}
_DECISION_ROUTES = list(_DECISION_ROUTE_PATHS)
_SIGNAL_FAILED_DETAIL = "Approval decision saved, but workflow notification failed."


async def _seed_gated_approval(db_session, org_id):
    from apps.api.models import ApprovalRequest, Run
    from packages.core.enums import ApprovalStatus, RunStatus

    run = Run(
        id=uuid4(),
        name="gated",
        flow_name="gated",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        org_id=org_id,
    )
    approval = ApprovalRequest(
        id=uuid4(),
        run_id=run.id,
        step_id="gate",
        title="Approve?",
        status=ApprovalStatus.PENDING,
        org_id=org_id,
    )
    db_session.add_all([run, approval])
    await db_session.commit()
    return run, approval


async def _decide(
    route,
    *,
    run,
    approval,
    decision,
    default_org,
    background_tasks,
    db_session,
    username="alice",
):
    from apps.api.auth.principal import Principal
    from apps.api.routers import approvals as approvals_router, runs as runs_router
    from apps.api.schemas import ApprovalDecisionRequest
    from tests.tenancy_helpers import org_ctx

    principal = Principal(sub=username, username=username, realm_roles=["approver"])
    request = ApprovalDecisionRequest(decision=decision)
    if route == "approvals":
        return await approvals_router.submit_approval_decision(
            approval_id=approval.id,
            request=request,
            principal=principal,
            org=org_ctx(default_org),
            background_tasks=background_tasks,
            db=db_session,
        )
    return await runs_router.submit_approval_decision(
        run_id=run.id,
        approval_id=approval.id,
        request=request,
        principal=principal,
        org=org_ctx(default_org),
        background_tasks=background_tasks,
        db=db_session,
    )


async def _approval_audit_rows(db_session, approval_id) -> list[AuditLog]:
    return list(
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_id == str(approval_id))
                .order_by(AuditLog.event_type)
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
@pytest.mark.parametrize("failure_stage", ["connect", "signal"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_approval_decision_is_audited_even_when_the_signal_fails(
    db_session, default_org, monkeypatch, caplog, route, failure_stage, decision
):
    from types import SimpleNamespace

    from fastapi import BackgroundTasks, HTTPException

    from packages.core.enums import ApprovalStatus

    run, approval = await _seed_gated_approval(db_session, default_org.id)

    private_detail = "SYNTHETIC_PRIVATE_TRANSPORT_DETAIL"

    async def _broken_signal(*_args):
        raise RuntimeError(private_detail)

    async def _broken_temporal():
        if failure_stage == "connect":
            raise RuntimeError(private_detail)
        return SimpleNamespace(
            get_workflow_handle=lambda _id: SimpleNamespace(signal=_broken_signal)
        )

    monkeypatch.setattr(
        "apps.api.services.approval_decisions.get_temporal_client", _broken_temporal
    )
    background_tasks = BackgroundTasks()

    caplog.set_level(logging.DEBUG)
    with pytest.raises(HTTPException) as excinfo:
        await _decide(
            route,
            run=run,
            approval=approval,
            decision=decision,
            default_org=default_org,
            background_tasks=background_tasks,
            db_session=db_session,
        )
    assert excinfo.value.status_code == 500
    assert excinfo.value.detail == _SIGNAL_FAILED_DETAIL
    # Positive control: the failure is logged, with the exception type only.
    failures = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR
        and r.getMessage().startswith("Failed to signal workflow for approval decision")
    ]
    assert len(failures) == 1
    assert "RuntimeError" in failures[0].getMessage()
    assert private_detail not in caplog.text
    # The decision is not announced as done: no notification is dispatched.
    assert background_tasks.tasks == []

    await db_session.refresh(approval)
    assert approval.status == (
        ApprovalStatus.APPROVED if decision == "approve" else ApprovalStatus.REJECTED
    )
    rows = await _approval_audit_rows(db_session, approval.id)
    assert [(r.event_type, r.action, r.outcome) for r in rows] == [
        (f"approval.{'approved' if decision == 'approve' else 'rejected'}", decision, "success"),
        ("approval.signal_failed", decision, "failure"),
    ]
    # The registry declares mixed: the decision entry carries both states, the
    # failure entry none.
    policy = get_route_policy("POST", _DECISION_ROUTE_PATHS[route])
    assert policy is not None
    assert policy.snapshot == "mixed"
    assert {"before", "after"} <= rows[0].details_json.keys()
    assert not {"before", "after"} & rows[1].details_json.keys()
    assert rows[1].resource_type == "approval"
    assert rows[1].details_json["stage"] == "temporal_signal"
    assert rows[1].details_json["run_id"] == str(run.id)
    assert rows[1].details_json["code"] == "APPROVAL_SIGNAL_FAILED"
    assert "error" not in rows[1].details_json
    assert private_detail not in str(rows[1].details_json)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_approval_decision_success_records_no_signal_failure(
    db_session, default_org, monkeypatch, caplog, route, decision
):
    from types import SimpleNamespace

    from fastapi import BackgroundTasks

    from packages.core.enums import ApprovalStatus

    run, approval = await _seed_gated_approval(db_session, default_org.id)
    signals: list[dict[str, Any]] = []

    async def _signal(_name, payload):
        signals.append(payload)

    async def _temporal():
        return SimpleNamespace(get_workflow_handle=lambda _id: SimpleNamespace(signal=_signal))

    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _temporal)
    background_tasks = BackgroundTasks()

    caplog.set_level(logging.INFO)
    result = await _decide(
        route,
        run=run,
        approval=approval,
        decision=decision,
        default_org=default_org,
        background_tasks=background_tasks,
        db_session=db_session,
    )

    expected = ApprovalStatus.APPROVED if decision == "approve" else ApprovalStatus.REJECTED
    assert result.id == approval.id
    assert result.status == expected
    assert [(s["approval_id"], s["decision"]) for s in signals] == [(str(approval.id), decision)]
    assert len(background_tasks.tasks) == 1
    assert "Failed to signal workflow" not in caplog.text
    rows = await _approval_audit_rows(db_session, approval.id)
    assert [(r.event_type, r.outcome) for r in rows] == [
        (f"approval.{'approved' if decision == 'approve' else 'rejected'}", "success"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _DECISION_ROUTES)
@pytest.mark.parametrize("retry", ["same", "opposite"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_retry_after_a_signal_failure_gets_409_on_both_routes(
    db_session, default_org, monkeypatch, route, retry, decision
):
    from types import SimpleNamespace

    from fastapi import BackgroundTasks, HTTPException

    from packages.core.enums import ApprovalStatus

    run, approval = await _seed_gated_approval(db_session, default_org.id)
    signals: list[dict[str, Any]] = []
    temporal_down = True

    async def _signal(_name, payload):
        if temporal_down:
            raise RuntimeError("workflow service down")
        signals.append(payload)

    async def _temporal():
        return SimpleNamespace(get_workflow_handle=lambda _id: SimpleNamespace(signal=_signal))

    monkeypatch.setattr("apps.api.services.approval_decisions.get_temporal_client", _temporal)

    with pytest.raises(HTTPException) as first:
        await _decide(
            route,
            run=run,
            approval=approval,
            decision=decision,
            default_org=default_org,
            background_tasks=BackgroundTasks(),
            db_session=db_session,
        )
    assert first.value.status_code == 500

    # The workflow service is back and the user clicks again. The decision is
    # already saved, so both routes refuse the retry instead of answering 200
    # without telling the workflow anything.
    temporal_down = False
    retry_decision = (
        decision if retry == "same" else {"approve": "reject", "reject": "approve"}[decision]
    )
    background_tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as second:
        await _decide(
            route,
            run=run,
            approval=approval,
            decision=retry_decision,
            default_org=default_org,
            background_tasks=background_tasks,
            db_session=db_session,
        )

    saved = ApprovalStatus.APPROVED if decision == "approve" else ApprovalStatus.REJECTED
    assert second.value.status_code == 409
    assert second.value.detail == f"Approval is not pending (current status: {saved.value})"
    assert signals == []
    assert background_tasks.tasks == []
    await db_session.refresh(approval)
    assert approval.status == saved
    rows = await _approval_audit_rows(db_session, approval.id)
    assert [(r.event_type, r.action) for r in rows] == [
        (f"approval.{'approved' if decision == 'approve' else 'rejected'}", decision),
        ("approval.signal_failed", decision),
    ]


@pytest.mark.asyncio
async def test_run_cancellation_is_audited_even_when_notification_fails(
    db_session, default_org, monkeypatch
):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from apps.api.auth.principal import Principal
    from apps.api.models import Run
    from apps.api.routers.runs import cancel_run
    from packages.core.enums import RunStatus
    from tests.tenancy_helpers import org_ctx

    run = Run(
        id=uuid4(),
        name="running",
        flow_name="running",
        flow_version=1,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        status=RunStatus.RUNNING,
        org_id=default_org.id,
    )
    db_session.add(run)
    await db_session.commit()

    async def _cancel() -> None:
        return None

    async def _fake_temporal():
        return SimpleNamespace(get_workflow_handle=lambda _wf: SimpleNamespace(cancel=_cancel))

    async def _broken_notify(**_kwargs):
        raise RuntimeError("notifier down")

    monkeypatch.setattr("apps.api.routers.runs.get_temporal_client", _fake_temporal)
    monkeypatch.setattr("apps.api.routers.runs.trigger_notification_workflow", _broken_notify)
    principal = Principal(sub="alice", username="alice", realm_roles=["operator"])

    with pytest.raises(HTTPException) as excinfo:
        await cancel_run(
            run_id=run.id, principal=principal, org=org_ctx(default_org), db=db_session
        )
    assert excinfo.value.status_code == 500

    await db_session.refresh(run)
    assert run.status == RunStatus.CANCELLED
    rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_id == str(run.id))
                .order_by(AuditLog.event_type)
            )
        )
        .scalars()
        .all()
    )
    assert [(r.event_type, r.outcome) for r in rows] == [
        ("run.cancelled", "success"),
        ("run.notification_failed", "failure"),
    ]
    assert rows[0].details_json["changes"]["status"]["to"] == "CANCELLED"


@pytest.mark.asyncio
async def test_maintenance_jobs_run_as_the_system_actor(db_session):
    from datetime import UTC, datetime

    from apps.api.audit_context import current_audit_context
    from apps.api.services.maintenance import JobResult, JobSpec, _run_claimed_job
    from packages.core.enums import MaintenanceJobStatus

    seen: dict[str, object] = {}

    async def _probe(db, now) -> JobResult:
        seen["context"] = current_audit_context.get()
        return JobResult(scanned=0, affected=0)

    spec = JobSpec(
        name="audit_probe", interval_seconds=1, handler=_probe, lease_seconds=30, description="x"
    )
    summary = await _run_claimed_job(db_session, spec, datetime.now(UTC))
    assert summary.status is MaintenanceJobStatus.SUCCESS
    context = seen["context"]
    assert context is not None
    assert context.actor_sub == "system:maintenance"  # type: ignore[attr-defined]
    assert context.auth_method.value == "system"  # type: ignore[attr-defined]
    assert current_audit_context.get() is None
