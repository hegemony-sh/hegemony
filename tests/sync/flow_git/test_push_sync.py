# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for Git push sync service (Phase 3)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.models import FlowDefinition, GitRepository
from apps.api.services.sync._shared.errors import StaleRemoteError
from packages.core.enums import SyncMode


@pytest.fixture
def git_repo(db_session):
    async def _make(**overrides):
        defaults = {
            "id": uuid4(),
            "name": "push-repo",
            "url": "git@github.com:org/push.git",
            "branch": "main",
            "sync_stale_seconds": 300,
            "created_at": datetime.now(UTC),
        }
        defaults.update(overrides)
        repo = GitRepository(**defaults)
        db_session.add(repo)
        await db_session.flush()
        return repo

    return _make


@pytest.fixture
def synced_flow(db_session, git_repo):
    async def _make(**overrides):
        repo = await git_repo()
        defaults = {
            "id": uuid4(),
            "name": "push-flow",
            "version": 2,
            "description": "Flow for push test",
            "definition_json": {"graph": {"nodes": [], "edges": []}},
            "committed_version": 2,
            "git_repo_id": repo.id,
            "git_path": "flows/push-flow",
            "git_branch": "main",
            "sync_mode": SyncMode.SYNCED,
            "auto_commit": True,
            "last_synced_sha": "def456",
            "last_synced_at": datetime.now(UTC),
            "created_at": datetime.now(UTC),
        }
        defaults.update(overrides)
        flow = FlowDefinition(**defaults)
        db_session.add(flow)
        await db_session.flush()
        return flow, repo

    return _make


@pytest.mark.asyncio
async def test_push_flow_not_linked_raises(db_session):
    """Pushing a flow without git linkage raises 400."""
    flow = FlowDefinition(
        id=uuid4(),
        name="unlinked",
        version=1,
        definition_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    from fastapi import HTTPException

    from apps.api.services.sync.flow_git.push import push_flow_to_git

    with pytest.raises(HTTPException) as exc:
        await push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_push_flow_read_only_raises(db_session, git_repo):
    """Pushing a read-only flow raises 400."""
    repo = await git_repo()
    flow = FlowDefinition(
        id=uuid4(),
        name="readonly-flow",
        version=1,
        definition_json={},
        committed_version=1,
        git_repo_id=repo.id,
        git_path="flows/readonly-flow",
        sync_mode=SyncMode.READONLY,
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    from fastapi import HTTPException

    from apps.api.services.sync.flow_git.push import push_flow_to_git

    with pytest.raises(HTTPException) as exc:
        await push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_enqueue_async_push(db_session, synced_flow):
    """Enqueueing an async push creates a queued history record."""
    flow, repo = await synced_flow()

    from apps.api.services.sync.flow_git.push import enqueue_async_push

    history = await enqueue_async_push(db_session, flow=flow, requested_by="user1")
    assert history is not None
    assert history.status == "queued"
    assert history.operation == "push"
    assert history.flow_id == flow.id
    assert history.git_repo_id == repo.id


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_mode", [SyncMode.READONLY, SyncMode.DETACHED])
async def test_enqueue_async_push_skips_a_flow_that_is_not_synced(
    db_session, synced_flow, sync_mode
):
    """A read-only or detached flow is linked to Git, but a save must not push it."""
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.sync.flow_git.push import enqueue_async_push

    flow, _repo = await synced_flow(sync_mode=sync_mode)

    history = await enqueue_async_push(db_session, flow=flow, requested_by="user1")

    assert history is None
    queued = await db_session.execute(
        select(GitSyncHistory).where(GitSyncHistory.flow_id == flow.id)
    )
    assert queued.first() is None


@pytest.mark.asyncio
async def test_push_flow_lock_not_acquired_returns_operation_in_progress(
    db_session, synced_flow, monkeypatch
):
    """Repo+branch operation lock contention returns 409 with OPERATION_IN_PROGRESS marker."""
    flow, _repo = await synced_flow(committed_version=None)

    from fastapi import HTTPException

    from apps.api.services.sync.flow_git import push as git_push

    mock_auth = AsyncMock(return_value=({}, lambda: None))
    monkeypatch.setattr(git_push, "resolve_auth_env", mock_auth)

    @asynccontextmanager
    async def _lock_false(*_args, **_kwargs):
        yield False

    monkeypatch.setattr(git_push, "operation_lock", _lock_false)

    with pytest.raises(HTTPException) as exc:
        await git_push.push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")

    assert exc.value.status_code == 409
    assert isinstance(exc.value.detail, dict)
    assert exc.value.detail.get("code") == "OPERATION_IN_PROGRESS"
    assert "operation in progress" in str(exc.value.detail.get("message", "")).lower()
    mock_auth.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_flow_stale_remote_remains_conflict_and_does_not_advance_markers(
    db_session,
    synced_flow,
    monkeypatch,
):
    """Stale freshness check raises 409 conflict and does not touch flow sync markers."""
    flow, _repo = await synced_flow(committed_version=None, last_synced_sha="base123")
    original_synced_at = flow.last_synced_at

    from fastapi import HTTPException
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.sync.flow_git import push as git_push

    monkeypatch.setattr(git_push, "resolve_auth_env", AsyncMock(return_value=({}, lambda: None)))

    @asynccontextmanager
    async def _lock_true(*_args, **_kwargs):
        yield True

    async def _stale(*_args, **_kwargs):
        raise StaleRemoteError(base_sha="base123", remote_head="remote456", branch="main")

    monkeypatch.setattr(git_push, "operation_lock", _lock_true)
    monkeypatch.setattr(git_push, "clone_repo", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "write_flow_exploded", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git_push, "stage_all", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "commit_staged", AsyncMock(return_value=True))
    monkeypatch.setattr(git_push, "get_head_sha", AsyncMock(return_value="remote456"))
    monkeypatch.setattr(git_push, "check_before_push", _stale)

    with pytest.raises(HTTPException) as exc:
        await git_push.push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")

    assert exc.value.status_code == 409

    await db_session.refresh(flow)
    assert flow.last_synced_sha == "base123"
    assert flow.last_synced_at is not None
    assert original_synced_at is not None
    assert flow.last_synced_at.replace(tzinfo=UTC) == original_synced_at

    hist_result = await db_session.execute(
        select(GitSyncHistory)
        .where(GitSyncHistory.flow_id == flow.id, GitSyncHistory.operation == "push")
        .order_by(GitSyncHistory.started_at.desc())
        .limit(1)
    )
    history = hist_result.scalar_one()
    assert history.status == "conflict"
    assert history.remote_head_sha == "remote456"


@pytest.mark.asyncio
async def test_push_flow_retry_after_successful_remote_push_reconciles_as_noop(
    db_session,
    synced_flow,
    monkeypatch,
):
    """If the previous attempt pushed but failed before DB commit, retry succeeds as no-op."""
    flow, _repo = await synced_flow(committed_version=None, last_synced_sha="base123")

    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.sync.flow_git import push as git_push

    monkeypatch.setattr(git_push, "resolve_auth_env", AsyncMock(return_value=({}, lambda: None)))

    @asynccontextmanager
    async def _lock_true(*_args, **_kwargs):
        yield True

    check_before_push = AsyncMock(return_value="remote-already-pushed")
    push_head = AsyncMock(return_value=None)
    monkeypatch.setattr(git_push, "operation_lock", _lock_true)
    monkeypatch.setattr(git_push, "clone_repo", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "write_flow_exploded", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git_push, "stage_all", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "commit_staged", AsyncMock(return_value=False))
    monkeypatch.setattr(git_push, "get_head_sha", AsyncMock(return_value="remote-already-pushed"))
    monkeypatch.setattr(git_push, "check_before_push", check_before_push)
    monkeypatch.setattr(git_push, "push_head", push_head)

    response = await git_push.push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")

    assert response["ok"] is True
    assert response["base_sha"] == "base123"
    assert response["remote_head_sha"] == "remote-already-pushed"
    assert response["pushed_sha"] == "remote-already-pushed"
    check_before_push.assert_not_awaited()
    push_head.assert_not_awaited()

    await db_session.refresh(flow)
    assert flow.last_synced_sha == "remote-already-pushed"

    hist_result = await db_session.execute(
        select(GitSyncHistory)
        .where(GitSyncHistory.flow_id == flow.id, GitSyncHistory.operation == "push")
        .order_by(GitSyncHistory.started_at.desc())
        .limit(1)
    )
    history = hist_result.scalar_one()
    assert history.status == "skipped"
    assert history.result_sha == "remote-already-pushed"


@pytest.mark.asyncio
async def test_push_flow_rejected_push_maps_to_conflict_without_advancing_markers(
    db_session,
    synced_flow,
    monkeypatch,
):
    flow, _repo = await synced_flow(committed_version=None, last_synced_sha="base123")
    original_synced_at = flow.last_synced_at

    from fastapi import HTTPException
    from sqlalchemy import select

    from apps.api.models import GitSyncHistory
    from apps.api.services.sync._shared.errors import GitPushConflictError
    from apps.api.services.sync.flow_git import push as git_push

    monkeypatch.setattr(git_push, "resolve_auth_env", AsyncMock(return_value=({}, lambda: None)))

    @asynccontextmanager
    async def _lock_true(*_args, **_kwargs):
        yield True

    monkeypatch.setattr(git_push, "operation_lock", _lock_true)
    monkeypatch.setattr(git_push, "check_before_push", AsyncMock(return_value="remote789"))
    monkeypatch.setattr(git_push, "clone_repo", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "write_flow_exploded", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git_push, "stage_all", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "commit_staged", AsyncMock(return_value=True))
    monkeypatch.setattr(git_push, "get_head_sha", AsyncMock(return_value="abc123"))
    monkeypatch.setattr(
        git_push,
        "push_head",
        AsyncMock(side_effect=GitPushConflictError("rejected non-fast-forward; fetch first")),
    )

    with pytest.raises(HTTPException) as exc:
        await git_push.push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")

    assert exc.value.status_code == 409

    await db_session.refresh(flow)
    assert flow.last_synced_sha == "base123"
    assert flow.last_synced_at is not None
    assert original_synced_at is not None
    assert flow.last_synced_at.replace(tzinfo=UTC) == original_synced_at

    hist_result = await db_session.execute(
        select(GitSyncHistory)
        .where(GitSyncHistory.flow_id == flow.id, GitSyncHistory.operation == "push")
        .order_by(GitSyncHistory.started_at.desc())
        .limit(1)
    )
    history = hist_result.scalar_one()
    assert history.status == "conflict"
    assert history.result_sha is None


@pytest.mark.asyncio
async def test_push_flow_records_an_audit_entry(db_session, synced_flow, monkeypatch):
    """A push is recorded against the flow with its SHAs, even a no-op one."""
    flow, repo = await synced_flow(committed_version=None, last_synced_sha="base123")

    from sqlalchemy import select

    from apps.api.models import AuditLog
    from apps.api.services.sync.flow_git import push as git_push

    monkeypatch.setattr(git_push, "resolve_auth_env", AsyncMock(return_value=({}, lambda: None)))

    @asynccontextmanager
    async def _lock_true(*_args, **_kwargs):
        yield True

    monkeypatch.setattr(git_push, "operation_lock", _lock_true)
    monkeypatch.setattr(git_push, "clone_repo", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "write_flow_exploded", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git_push, "stage_all", AsyncMock(return_value=None))
    monkeypatch.setattr(git_push, "commit_staged", AsyncMock(return_value=False))
    monkeypatch.setattr(git_push, "get_head_sha", AsyncMock(return_value="remote-already-pushed"))
    monkeypatch.setattr(
        git_push, "check_before_push", AsyncMock(return_value="remote-already-pushed")
    )
    monkeypatch.setattr(git_push, "push_head", AsyncMock(return_value=None))

    response = await git_push.push_flow_to_git(db_session, flow_id=flow.id, requested_by="user1")
    assert response["ok"] is True

    rows = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.event_type == "entity.git_pushed")
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.action == "export"
    assert row.outcome == "success"
    assert row.resource_type == "flow"
    assert row.resource_id == str(flow.id)
    assert row.resource_name == flow.name
    assert row.actor_sub == "user1"
    details = row.details_json
    assert details["operation"] == "push"
    assert details["status"] == "skipped"
    assert details["base_sha"] == "base123"
    assert details["result_sha"] == "remote-already-pushed"
    assert details["git_repo_id"] == str(repo.id)
