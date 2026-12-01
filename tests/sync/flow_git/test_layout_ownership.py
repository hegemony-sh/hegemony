# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.auth.principal import Principal
from apps.api.models import AuditLog, ConfigExchangeLock, FlowAttachment, GitRepository
from apps.api.routers.flows import detach_flow_from_git, update_flow_git_config
from apps.api.routers.flows.git import _build_flow_git_audit_action
from apps.api.schemas import FlowGitConfigUpdate
from apps.api.services.sync._shared.layout_ownership import (
    OWNER_KIND_FLOW,
    OWNER_KIND_PLATFORM_PROFILE,
)
from packages.core.enums import SyncMode
from tests.tenancy_helpers import DEFAULT_ORG_CTX


@pytest.fixture
def mock_principal() -> Principal:
    return Principal(
        sub="admin-user-1",
        username="admin",
        email="admin@example.com",
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


def test_build_flow_git_audit_action_only_uses_detach_for_actual_transition() -> None:
    assert (
        _build_flow_git_audit_action(
            {
                "git_repo_id": uuid4(),
                "sync_mode": SyncMode.DETACHED,
            },
            {
                "git_repo_id": uuid4(),
                "sync_mode": SyncMode.DETACHED,
            },
        )
        == "update_git"
    )

    assert (
        _build_flow_git_audit_action(
            {
                "git_repo_id": uuid4(),
                "sync_mode": SyncMode.SYNCED,
            },
            {
                "git_repo_id": uuid4(),
                "sync_mode": SyncMode.DETACHED,
            },
        )
        == "detach_git"
    )


async def _create_git_repo(db_session, *, branch: str = "main") -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name=f"flow-layout-{uuid4().hex}",
        url="https://example.com/flow-layout.git",
        branch=branch,
    )
    db_session.add(repo)
    await db_session.commit()
    await db_session.refresh(repo)
    return repo


@pytest.mark.asyncio
async def test_update_flow_git_config_rejects_platform_profile_overlap(
    db_session, mock_principal, sample_flow
) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id
    db_session.add(
        ConfigExchangeLock(
            git_repo_id=repo.id,
            branch="main",
            base_path="platform/",
            owner_kind=OWNER_KIND_PLATFORM_PROFILE,
            owner_id=uuid4(),
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await update_flow_git_config(
            flow_id=flow_id,
            request=FlowGitConfigUpdate(
                git_repo_id=repo.id,
                git_path="platform/flows/test-flow.yaml",
                git_branch="main",
                sync_mode=SyncMode.SYNCED,
            ),
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 409
    detail = excinfo.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "LAYOUT_OVERLAP"
    conflict = detail["conflict"]
    assert isinstance(conflict, dict)
    assert conflict["owner_kind"] == OWNER_KIND_PLATFORM_PROFILE

    flow_after = await db_session.get(type(sample_flow), flow_id)
    assert flow_after is not None
    assert flow_after.git_repo_id is None


@pytest.mark.asyncio
async def test_update_flow_git_config_rejects_trailing_slash_file_owner_path(
    db_session, mock_principal, sample_flow
) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id

    with pytest.raises(HTTPException) as excinfo:
        await update_flow_git_config(
            flow_id=flow_id,
            request=FlowGitConfigUpdate(
                git_repo_id=repo.id,
                git_path="flows/test-flow/",
                git_branch="main",
                sync_mode=SyncMode.SYNCED,
            ),
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 400
    detail = excinfo.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "LAYOUT_PATH_INVALID"

    owner = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_FLOW,
                ConfigExchangeLock.owner_id == flow_id,
            )
        )
    ).scalar_one_or_none()
    assert owner is None


@pytest.mark.asyncio
async def test_detach_flow_from_git_removes_layout_owner(
    db_session, mock_principal, sample_flow
) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id

    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    owner_before = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_FLOW,
                ConfigExchangeLock.owner_id == flow_id,
            )
        )
    ).scalar_one()
    assert owner_before.base_path == "flows/test-flow.yaml"

    detached = await detach_flow_from_git(
        flow_id=flow_id,
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert detached.git is not None
    assert detached.git.sync_mode == SyncMode.DETACHED
    owner_after = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_FLOW,
                ConfigExchangeLock.owner_id == flow_id,
            )
        )
    ).scalar_one_or_none()
    assert owner_after is None


@pytest.mark.asyncio
async def test_update_flow_git_config_rejects_clearing_active_link(
    db_session, mock_principal, sample_flow
) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id

    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as excinfo:
        await update_flow_git_config(
            flow_id=flow_id,
            request=FlowGitConfigUpdate(git_repo_id=None),
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 400
    assert "Detach" in excinfo.value.detail

    flow_after = await db_session.get(type(sample_flow), flow_id)
    assert flow_after is not None
    assert flow_after.git_repo_id == repo.id
    assert flow_after.sync_mode == SyncMode.SYNCED


@pytest.mark.asyncio
async def test_update_flow_git_config_clears_detached_link(
    db_session, mock_principal, sample_flow
) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id

    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    await detach_flow_from_git(
        flow_id=flow_id, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
    )

    cleared = await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(git_repo_id=None),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert cleared.git is not None
    assert cleared.git.git_repo_id is None
    assert cleared.git.sync_mode is None

    flow_after = await db_session.get(type(sample_flow), flow_id)
    assert flow_after is not None
    assert flow_after.git_repo_id is None
    assert flow_after.git_path is None
    assert flow_after.git_branch is None
    assert flow_after.sync_mode is None


@pytest.mark.asyncio
async def test_update_flow_git_config_clears_attachment_git_metadata_when_repointing_repo(
    db_session, mock_principal, sample_flow
) -> None:
    original_repo = await _create_git_repo(db_session, branch="main")
    replacement_repo = await _create_git_repo(db_session, branch="release")
    flow_id = sample_flow.id

    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=original_repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=flow_id,
        filename="scripts/deploy.sh",
        content="echo test",
        content_hash="0" * 64,
        size_bytes=9,
        git_repo_id=original_repo.id,
        git_file_path="flows/attachments/scripts/deploy.sh",
        last_synced_sha="a" * 40,
        last_synced_at=datetime.now(UTC),
    )
    db_session.add(attachment)
    await db_session.commit()

    updated = await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=replacement_repo.id,
            git_path="flows/test-flow-v2.yaml",
            git_branch="release",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    assert updated.git is not None
    assert updated.git.git_repo_id == replacement_repo.id

    attachment_after = await db_session.get(FlowAttachment, attachment.id)
    assert attachment_after is not None
    assert attachment_after.git_repo_id is None
    assert attachment_after.git_file_path is None
    assert attachment_after.last_synced_sha is None
    assert attachment_after.last_synced_at is None


@pytest.mark.asyncio
async def test_flow_git_mutations_emit_audit_logs(db_session, mock_principal, sample_flow) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id

    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )
    await detach_flow_from_git(
        flow_id=flow_id, principal=mock_principal, org=DEFAULT_ORG_CTX, db=db_session
    )

    audit_rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(
                    AuditLog.resource_type == "flow",
                    AuditLog.resource_id == str(flow_id),
                    AuditLog.action.in_(["link_git", "detach_git"]),
                )
                .order_by(AuditLog.ts.asc())
            )
        )
        .scalars()
        .all()
    )

    assert [row.action for row in audit_rows] == ["link_git", "detach_git"]
    assert audit_rows[0].details_json["before"]["git_repo_id"] is None
    assert audit_rows[0].details_json["after"]["git_repo_id"] == str(repo.id)
    assert audit_rows[1].details_json["before"]["sync_mode"] == SyncMode.SYNCED.value
    assert audit_rows[1].details_json["after"]["sync_mode"] == SyncMode.DETACHED.value


@pytest.mark.asyncio
async def test_update_flow_git_config_rejects_an_empty_path_on_a_linked_flow(
    db_session, mock_principal, sample_flow
) -> None:
    """A new link already refuses an empty path; a partial update must too."""
    repo = await _create_git_repo(db_session)
    flow_id = sample_flow.id
    await update_flow_git_config(
        flow_id=flow_id,
        request=FlowGitConfigUpdate(
            git_repo_id=repo.id,
            git_path="flows/test-flow.yaml",
            git_branch="main",
            sync_mode=SyncMode.SYNCED,
        ),
        principal=mock_principal,
        org=DEFAULT_ORG_CTX,
        db=db_session,
    )

    with pytest.raises(HTTPException) as excinfo:
        await update_flow_git_config(
            flow_id=flow_id,
            request=FlowGitConfigUpdate(git_path=""),
            principal=mock_principal,
            org=DEFAULT_ORG_CTX,
            db=db_session,
        )

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "path is required"
    await db_session.rollback()
    flow_after = await db_session.get(type(sample_flow), flow_id)
    assert flow_after is not None
    assert flow_after.git_path == "flows/test-flow.yaml"
