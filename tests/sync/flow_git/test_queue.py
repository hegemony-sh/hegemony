# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from apps.api.models import FlowDefinition, GitRepository, GitSyncHistory
from apps.api.services.sync.flow_git.queue import _resolve_flow_org_id, claim_and_process_one
from apps.api.tenancy import UNSCOPED, current_org_id
from packages.core.enums import SyncMode


async def _make_queued_history_for_org(db_session, org_id):
    """Queue a push for a flow that lives in ``org_id`` (not the default org)."""
    repo = GitRepository(
        id=uuid4(),
        name="org-scoped-repo",
        url="git@github.com:org/scoped.git",
        branch="main",
        org_id=org_id,
        created_at=datetime.now(UTC),
    )
    flow = FlowDefinition(
        id=uuid4(),
        name="org-scoped-flow",
        version=1,
        definition_json={"graph": {"nodes": [], "edges": []}},
        git_repo_id=repo.id,
        git_branch="main",
        git_path="flows/org-scoped-flow",
        sync_mode=SyncMode.SYNCED,
        org_id=org_id,
        created_at=datetime.now(UTC),
    )
    db_session.add(repo)
    db_session.add(flow)
    await db_session.commit()

    history = GitSyncHistory(
        id=uuid4(),
        git_repo_id=repo.id,
        flow_id=flow.id,
        operation="push",
        status="queued",
        trigger_source="system",
        git_branch="main",
        git_path="flows/org-scoped-flow",
        changes_json={},
        attempt_count=0,
        next_retry_at=datetime.now(UTC),
    )
    db_session.add(history)
    await db_session.commit()
    return flow, history


async def _make_queued_history(db_session):
    repo = GitRepository(
        id=uuid4(),
        name="queue-repo",
        url="git@github.com:org/queue.git",
        branch="main",
        created_at=datetime.now(UTC),
    )
    flow = FlowDefinition(
        id=uuid4(),
        name="queue-flow",
        version=1,
        definition_json={"graph": {"nodes": [], "edges": []}},
        git_repo_id=repo.id,
        git_branch="main",
        git_path="flows/queue-flow",
        sync_mode=SyncMode.SYNCED,
        created_at=datetime.now(UTC),
    )
    db_session.add(repo)
    db_session.add(flow)
    await db_session.commit()

    history = GitSyncHistory(
        id=uuid4(),
        git_repo_id=repo.id,
        flow_id=flow.id,
        operation="push",
        status="queued",
        trigger_source="system",
        git_branch="main",
        git_path="flows/queue-flow",
        changes_json={},
        attempt_count=0,
        next_retry_at=datetime.now(UTC),
    )
    db_session.add(history)
    await db_session.commit()
    return history


@pytest.mark.asyncio
async def test_claim_and_process_one_requeues_on_operation_in_progress(db_session, monkeypatch):
    from fastapi import HTTPException

    async def _raise_operation_busy(*_args, **_kwargs):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OPERATION_IN_PROGRESS",
                "message": "Git operation in progress for this repository branch",
            },
        )

    history = await _make_queued_history(db_session)
    monkeypatch.setattr(
        "apps.api.services.sync.flow_git.push.push_flow_to_git", _raise_operation_busy
    )

    processed = await claim_and_process_one(db_session)
    assert processed is True

    await db_session.refresh(history)
    assert history.attempt_count == 1
    assert history.status == "queued"
    assert history.next_retry_at is not None


@pytest.mark.asyncio
async def test_claim_and_process_one_marks_conflict_for_stale_remote_409(db_session, monkeypatch):
    from fastapi import HTTPException

    async def _raise_stale(*_args, **_kwargs):
        raise HTTPException(
            status_code=409,
            detail="Remote HEAD (abcdef12) advanced beyond base SHA (12345678).",
        )

    history = await _make_queued_history(db_session)
    pre_retry_at = history.next_retry_at
    monkeypatch.setattr("apps.api.services.sync.flow_git.push.push_flow_to_git", _raise_stale)

    processed = await claim_and_process_one(db_session)
    assert processed is True

    await db_session.refresh(history)
    assert history.attempt_count == 1
    assert history.status == "conflict"
    assert history.next_retry_at is not None
    assert pre_retry_at is not None
    assert history.next_retry_at.replace(tzinfo=None) == pre_retry_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_claim_and_process_one_binds_flow_org(db_session, second_org, monkeypatch):
    """The dispatcher runs unscoped, so it must bind the flow's own org.

    Without the binding, org-scoped resources (notification subscriptions,
    secrets, variables) serialized during the push would span every org.
    """
    flow, history = await _make_queued_history_for_org(db_session, second_org.id)

    captured: dict[str, object] = {}

    async def _capture_push(_db, *, flow_id, **_kwargs):
        captured["org"] = current_org_id.get()
        captured["flow_id"] = flow_id
        return {"pushed_sha": "abc1234"}

    monkeypatch.setattr("apps.api.services.sync.flow_git.push.push_flow_to_git", _capture_push)

    # The dispatcher loop enters with no org bound.
    assert current_org_id.get() is UNSCOPED
    processed = await claim_and_process_one(db_session)
    assert processed is True

    # The push ran bound to the flow's org — not UNSCOPED, not the default org.
    assert captured["org"] == second_org.id
    assert captured["flow_id"] == flow.id
    # And the binding is torn down afterwards so it cannot bleed into the next job.
    assert current_org_id.get() is UNSCOPED

    await db_session.refresh(history)
    assert history.status == "succeeded"
    assert history.result_sha == "abc1234"


@pytest.mark.asyncio
async def test_claim_and_process_one_fails_closed_when_flow_missing(db_session, monkeypatch):
    """A queued push whose flow no longer exists must fail, never push unscoped."""
    history = await _make_queued_history(db_session)

    async def _no_org(_db, _flow_id):
        return None

    called = False

    async def _must_not_push(*_args, **_kwargs):
        nonlocal called
        called = True
        return {"pushed_sha": "nope"}

    monkeypatch.setattr("apps.api.services.sync.flow_git.queue._resolve_flow_org_id", _no_org)
    monkeypatch.setattr("apps.api.services.sync.flow_git.push.push_flow_to_git", _must_not_push)

    processed = await claim_and_process_one(db_session)
    assert processed is True
    assert called is False

    await db_session.refresh(history)
    assert history.status == "failed"
    assert history.error_message is not None
    assert current_org_id.get() is UNSCOPED


@pytest.mark.asyncio
async def test_resolve_flow_org_id(db_session, second_org):
    flow, _history = await _make_queued_history_for_org(db_session, second_org.id)
    assert await _resolve_flow_org_id(db_session, flow.id) == second_org.id
    assert await _resolve_flow_org_id(db_session, uuid4()) is None
