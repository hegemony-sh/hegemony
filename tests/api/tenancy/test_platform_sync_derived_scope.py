# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform Sync runs stay inside their profile's org.

``platform_sync_runs`` is ORG_SCOPED_DERIVED: no ``org_id`` column, so the
session scoping guard has nothing to filter on and a by-id load reaches any
org's row. A run carries the branch, path and summary of what an export wrote,
so the endpoints that take a plain run or profile id must re-derive the tenant
boundary through the owning profile.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    GitRepository,
    PlatformSyncProfile,
    PlatformSyncRun,
)
from apps.api.routers.platform_sync import (
    get_platform_sync_run,
    list_platform_sync_profile_runs,
)
from tests.tenancy_helpers import org_context_vars

ORG_B_CHANGED_FILE = "platform/org-b/variables/org-b-prod-db-host.yaml"


@pytest.fixture
async def org_b_profile_and_run(db_session: AsyncSession, second_org):
    """A profile in org B with one export run hanging off it."""
    repo = GitRepository(
        id=uuid4(), name="platform-repo", url="https://example.com/platform.git", branch="main"
    )
    db_session.add(repo)
    await db_session.flush()

    profile = PlatformSyncProfile(
        id=uuid4(),
        name="org-b-profile",
        git_repo_id=repo.id,
        branch="main",
        base_path="platform/org-b",
        enabled=True,
        schedule_enabled=False,
        schedule_interval_seconds=None,
        included_families=[],
        excluded_families=[],
        org_id=second_org.id,
    )
    db_session.add(profile)
    await db_session.flush()

    run = PlatformSyncRun(
        id=uuid4(),
        profile_id=profile.id,
        git_repo_id=repo.id,
        operation="export",
        status="success",
        started_at=datetime.now(UTC),
        git_branch="main",
        git_path="platform/org-b",
        summary_json={"changed_files": [ORG_B_CHANGED_FILE]},
    )
    db_session.add(run)
    await db_session.commit()
    db_session.expunge_all()
    return profile, run


@pytest.mark.asyncio
async def test_run_read_is_scoped_to_the_owning_org(
    db_session: AsyncSession, org_b_profile_and_run, default_org
) -> None:
    """Org A holding org B's run id learns nothing from it."""
    _profile, run = org_b_profile_and_run

    with org_context_vars(default_org.id):
        with pytest.raises(HTTPException) as exc:
            await get_platform_sync_run(run.id, db=db_session)

    assert exc.value.status_code == 404
    # Identical to the answer for a run id that never existed, so the id
    # cannot be probed for existence.
    assert exc.value.detail == "Platform sync run not found"


@pytest.mark.asyncio
async def test_run_list_is_scoped_to_the_owning_org(
    db_session: AsyncSession, org_b_profile_and_run, default_org
) -> None:
    """The run history of another org's profile reads as a profile that does not exist."""
    profile, _run = org_b_profile_and_run

    with org_context_vars(default_org.id):
        with pytest.raises(HTTPException) as exc:
            await list_platform_sync_profile_runs(profile.id, limit=50, offset=0, db=db_session)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Platform sync profile not found"


@pytest.mark.asyncio
async def test_unknown_ids_answer_the_same_way(db_session: AsyncSession, default_org) -> None:
    """Parity check: the cross-org 404s above must match the never-existed 404s."""
    with org_context_vars(default_org.id):
        with pytest.raises(HTTPException) as run_exc:
            await get_platform_sync_run(uuid4(), db=db_session)
        with pytest.raises(HTTPException) as runs_exc:
            await list_platform_sync_profile_runs(uuid4(), limit=50, offset=0, db=db_session)

    assert run_exc.value.detail == "Platform sync run not found"
    assert runs_exc.value.detail == "Platform sync profile not found"


@pytest.mark.asyncio
async def test_owning_org_still_reads_its_own_runs(
    db_session: AsyncSession, org_b_profile_and_run, second_org
) -> None:
    """Scoping must not break the legitimate read."""
    profile, run = org_b_profile_and_run

    with org_context_vars(second_org.id):
        run_read = await get_platform_sync_run(run.id, db=db_session)
        runs = await list_platform_sync_profile_runs(profile.id, limit=50, offset=0, db=db_session)

    assert run_read.id == run.id
    assert run_read.summary_json["changed_files"] == [ORG_B_CHANGED_FILE]
    assert [item.id for item in runs] == [run.id]
