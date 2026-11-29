# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import ConfigExchangeLock, GitRepository
from apps.api.services.sync._shared.errors import LayoutPathError
from apps.api.services.sync._shared.layout_ownership import (
    OWNER_KIND_FLOW,
    OWNER_KIND_PLATFORM_PROFILE,
    LayoutOverlapConflictError,
    delete_flow_owner,
    upsert_flow_owner,
    upsert_platform_profile_owner,
)


async def _create_git_repo(db_session, *, branch: str = "main") -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name=f"layout-ownership-{uuid4().hex}",
        url="https://example.com/layout-ownership.git",
        branch=branch,
    )
    db_session.add(repo)
    await db_session.commit()
    await db_session.refresh(repo)
    return repo


@pytest.mark.asyncio
async def test_upsert_platform_profile_owner_normalizes_directory_path(db_session) -> None:
    repo = await _create_git_repo(db_session)
    profile_id = uuid4()

    await upsert_platform_profile_owner(
        db_session,
        profile_id=profile_id,
        git_repo_id=repo.id,
        branch="main",
        base_path=" platform/state/ ",
    )
    await db_session.commit()

    lock = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_PLATFORM_PROFILE,
                ConfigExchangeLock.owner_id == profile_id,
            )
        )
    ).scalar_one()
    assert lock.git_repo_id == repo.id
    assert lock.branch == "main"
    assert lock.base_path == "platform/state/"


@pytest.mark.asyncio
async def test_upsert_flow_owner_allows_sibling_file_paths(db_session) -> None:
    repo = await _create_git_repo(db_session)
    flow_a_id = uuid4()
    flow_b_id = uuid4()

    await upsert_flow_owner(
        db_session,
        flow_id=flow_a_id,
        git_repo_id=repo.id,
        branch="main",
        git_path="flows/foo.yaml",
    )
    await upsert_flow_owner(
        db_session,
        flow_id=flow_b_id,
        git_repo_id=repo.id,
        branch="main",
        git_path="flows/bar.yaml",
    )
    await db_session.commit()

    locks = (
        (
            await db_session.execute(
                select(ConfigExchangeLock)
                .where(ConfigExchangeLock.owner_kind == OWNER_KIND_FLOW)
                .order_by(ConfigExchangeLock.base_path)
            )
        )
        .scalars()
        .all()
    )
    assert [lock.base_path for lock in locks] == ["flows/bar.yaml", "flows/foo.yaml"]


@pytest.mark.asyncio
async def test_upsert_flow_owner_rejects_profile_directory_overlap(db_session) -> None:
    repo = await _create_git_repo(db_session)

    await upsert_platform_profile_owner(
        db_session,
        profile_id=uuid4(),
        git_repo_id=repo.id,
        branch="main",
        base_path="platform",
    )

    with pytest.raises(LayoutOverlapConflictError) as excinfo:
        await upsert_flow_owner(
            db_session,
            flow_id=uuid4(),
            git_repo_id=repo.id,
            branch="main",
            git_path="platform/flows/foo.yaml",
        )

    assert excinfo.value.candidate_path == "platform/flows/foo.yaml"
    assert excinfo.value.conflict.owner_kind == OWNER_KIND_PLATFORM_PROFILE
    assert excinfo.value.conflict.base_path == "platform/"


@pytest.mark.asyncio
async def test_upsert_platform_profile_owner_rejects_flow_file_overlap(db_session) -> None:
    repo = await _create_git_repo(db_session)

    await upsert_flow_owner(
        db_session,
        flow_id=uuid4(),
        git_repo_id=repo.id,
        branch="main",
        git_path="platform/flows/foo.yaml",
    )

    with pytest.raises(LayoutOverlapConflictError) as excinfo:
        await upsert_platform_profile_owner(
            db_session,
            profile_id=uuid4(),
            git_repo_id=repo.id,
            branch="main",
            base_path="platform",
        )

    assert excinfo.value.candidate_path == "platform/"
    assert excinfo.value.conflict.owner_kind == OWNER_KIND_FLOW
    assert excinfo.value.conflict.base_path == "platform/flows/foo.yaml"


@pytest.mark.asyncio
async def test_upsert_flow_owner_rejects_trailing_slash_file_path(db_session) -> None:
    repo = await _create_git_repo(db_session)

    with pytest.raises(LayoutPathError):
        await upsert_flow_owner(
            db_session,
            flow_id=uuid4(),
            git_repo_id=repo.id,
            branch="main",
            git_path="flows/foo/",
        )


@pytest.mark.asyncio
async def test_delete_flow_owner_removes_persisted_owner(db_session) -> None:
    repo = await _create_git_repo(db_session)
    flow_id = uuid4()

    await upsert_flow_owner(
        db_session,
        flow_id=flow_id,
        git_repo_id=repo.id,
        branch="main",
        git_path="flows/foo.yaml",
    )
    await delete_flow_owner(db_session, flow_id=flow_id)
    await db_session.commit()

    lock = (
        await db_session.execute(
            select(ConfigExchangeLock).where(
                ConfigExchangeLock.owner_kind == OWNER_KIND_FLOW,
                ConfigExchangeLock.owner_id == flow_id,
            )
        )
    ).scalar_one_or_none()
    assert lock is None
