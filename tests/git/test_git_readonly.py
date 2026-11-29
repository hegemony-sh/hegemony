# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for read-only Git sync mode enforcement (GAP 5)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.auth.principal import Principal
from apps.api.models import FlowDefinition, GitRepository
from apps.api.routers.flows import commit_flow, update_flow
from apps.api.schemas import (
    FlowDefinitionCreate,
    FlowGraphDefinition,
    FlowGraphEdge,
    FlowGraphNode,
    FlowGraphNodeType,
)
from packages.core.enums import SyncMode


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="test-user-123",
        username="testuser",
        email="test@example.com",
        realm_roles=["operator"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


@pytest.fixture
def _minimal_flow_create() -> FlowDefinitionCreate:
    """Minimal valid FlowDefinitionCreate for update calls."""
    return FlowDefinitionCreate(
        name="Updated Flow",
        description="Updated",
        graph=FlowGraphDefinition(
            nodes=[
                FlowGraphNode(
                    id="start",
                    type=FlowGraphNodeType.START,
                    name="Start",
                ),
                FlowGraphNode(
                    id="end",
                    type=FlowGraphNodeType.TERMINAL,
                    name="End",
                ),
            ],
            edges=[FlowGraphEdge(source="start", source_outcome="start", target="end")],
        ),
    )


async def _create_readonly_flow(db_session) -> FlowDefinition:
    """Create a git-linked flow in readonly mode."""
    repo = GitRepository(
        id=uuid4(),
        name="test-repo",
        url="git@github.com:org/repo.git",
        branch="main",
        sync_stale_seconds=300,
        created_at=datetime.now(UTC),
    )
    db_session.add(repo)
    await db_session.flush()

    flow = FlowDefinition(
        id=uuid4(),
        name="readonly-flow",
        version=1,
        committed_version=1,
        description="A readonly flow",
        definition_json={
            "schema_version": 2,
            "inputs": {},
            "target_roles": [],
            "graph": {
                "nodes": [
                    {"id": "start", "type": "start", "position": {"x": 0, "y": 0}},
                    {"id": "end", "type": "terminal", "position": {"x": 200, "y": 0}},
                ],
                "edges": [{"source": "start", "target": "end"}],
            },
        },
        git_repo_id=repo.id,
        git_path="flows/readonly-flow",
        git_branch="main",
        sync_mode=SyncMode.READONLY,
        auto_commit=True,
        last_synced_sha="abc123",
        last_synced_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    db_session.add(flow)
    await db_session.flush()
    return flow


@pytest.mark.asyncio
async def test_readonly_flow_blocks_update(db_session, mock_principal, _minimal_flow_create):
    """PUT /flows/{id} must return 403 for readonly flows."""
    flow = await _create_readonly_flow(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await update_flow(
            flow_id=flow.id,
            request=_minimal_flow_create,
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 403
    assert "read-only" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_readonly_flow_blocks_commit(db_session, mock_principal):
    """POST /flows/{id}/commit must return 403 for readonly flows."""
    flow = await _create_readonly_flow(db_session)

    with pytest.raises(HTTPException) as exc_info:
        await commit_flow(
            flow_id=flow.id,
            principal=mock_principal,
            db=db_session,
        )
    assert exc_info.value.status_code == 403
    assert "read-only" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_synced_flow_allows_update(db_session, mock_principal, _minimal_flow_create):
    """PUT /flows/{id} must succeed for synced (non-readonly) flows."""
    flow = await _create_readonly_flow(db_session)
    # Switch to synced mode
    flow.sync_mode = SyncMode.SYNCED
    await db_session.flush()

    # Should not raise
    result = await update_flow(
        flow_id=flow.id,
        request=_minimal_flow_create,
        principal=mock_principal,
        db=db_session,
    )
    assert result.name == "Updated Flow"
