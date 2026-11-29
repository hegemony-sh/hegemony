# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for Git sync history endpoints (Phase 4)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from apps.api.models import FlowDefinition, GitRepository, GitSyncHistory
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.fixture
async def repo_with_history(db_session):
    """Create a repo with some sync history records."""
    repo = GitRepository(
        id=uuid4(),
        name="history-repo",
        url="git@github.com:org/history.git",
        branch="main",
        sync_stale_seconds=300,
        created_at=datetime.now(UTC),
    )
    db_session.add(repo)

    flow = FlowDefinition(
        id=uuid4(),
        name="history-flow",
        version=1,
        definition_json={},
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()

    for i in range(3):
        h = GitSyncHistory(
            id=uuid4(),
            git_repo_id=repo.id,
            flow_id=flow.id,
            operation="pull" if i % 2 == 0 else "push",
            status="succeeded",
            requested_by="test-user",
            trigger_source="manual",
            git_branch="main",
            git_path="flows/history-flow",
            result_sha=f"sha{i}",
            changes_json={"test": True},
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db_session.add(h)

    await db_session.flush()
    return repo, flow


@pytest.mark.asyncio
async def test_flow_sync_history_returns_items(db_session, repo_with_history):
    """GET /flows/{id}/git-sync-history returns history items."""
    from apps.api.routers.flows import get_flow_git_sync_history

    _, flow = repo_with_history
    result = await get_flow_git_sync_history(
        flow_id=flow.id, org=DEFAULT_ORG_CTX, limit=50, db=db_session
    )
    assert len(result.items) == 3


@pytest.mark.asyncio
async def test_repo_sync_history_returns_items(db_session, repo_with_history):
    """GET /git-repositories/{id}/sync-history returns history items."""
    from apps.api.routers.git_repositories import get_repo_git_sync_history

    repo, _ = repo_with_history
    result = await get_repo_git_sync_history(repo_id=repo.id, limit=50, db=db_session)
    assert len(result.items) == 3


@pytest.mark.asyncio
async def test_sync_history_empty(db_session):
    """Sync history for an unknown flow returns 404."""
    from fastapi import HTTPException

    from apps.api.routers.flows import get_flow_git_sync_history

    with pytest.raises(HTTPException) as exc_info:
        await get_flow_git_sync_history(flow_id=uuid4(), org=DEFAULT_ORG_CTX, db=db_session)
    assert exc_info.value.status_code == 404
