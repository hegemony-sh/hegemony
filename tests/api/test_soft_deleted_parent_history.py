# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Soft-deleting a parent must not take its history with it.

A soft delete retires a thing; it does not rewrite what that thing did. The
run records, sync history and delivery logs hanging off it are the audit trail
of that activity, so every read-only history endpoint keeps serving them after
the parent is soft-deleted. The parent itself still reads as gone, and every
path that *acts* on it still refuses.

``runs`` (``get_run``) and flow versions already behaved this way; this pins the
rest of the platform to the same rule.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    GitRepository,
    GitSyncHistory,
    InventoryProviderConfig,
    InventorySyncHistory,
    PlatformSyncProfile,
    PlatformSyncRun,
    WebhookDelivery,
    WebhookEndpoint,
)
from apps.api.routers.git_repositories import get_git_repository, get_repo_git_sync_history
from apps.api.routers.inventory import get_provider_config, list_provider_sync_history
from apps.api.routers.platform_sync import (
    get_platform_sync_profile,
    get_platform_sync_run,
    list_platform_sync_profile_runs,
)
from apps.api.routers.webhooks import get_webhook, list_deliveries
from tests.tenancy_helpers import org_ctx

pytestmark = pytest.mark.asyncio


# ── Platform Sync profile ─────────────────────────────────────────────────────


@pytest.fixture
async def deleted_profile_with_history(db_session: AsyncSession, default_org):
    """A soft-deleted profile with an export run and a plan run from before export-only.

    Profiles have only exported since Git stopped applying configuration to the
    platform; the plan run is the kind of row that era left, and it stays part
    of the profile's history.
    """
    repo = GitRepository(
        id=uuid4(),
        name=f"history-repo-{uuid4().hex[:8]}",
        url="https://example.com/history.git",
        branch="main",
        org_id=default_org.id,
    )
    db_session.add(repo)
    await db_session.flush()

    now = datetime.now(UTC)
    profile = PlatformSyncProfile(
        id=uuid4(),
        name=f"retired-profile-{uuid4().hex[:8]}",
        git_repo_id=repo.id,
        branch="main",
        base_path=f"platform/{uuid4().hex[:8]}",
        enabled=True,
        schedule_enabled=False,
        schedule_interval_seconds=None,
        included_families=[],
        excluded_families=[],
        deleted_at=now,
        org_id=default_org.id,
    )
    db_session.add(profile)
    await db_session.flush()

    for operation, age in (("export", timedelta(hours=1)), ("plan", timedelta(hours=2))):
        db_session.add(
            PlatformSyncRun(
                id=uuid4(),
                profile_id=profile.id,
                git_repo_id=repo.id,
                operation=operation,
                status="success",
                started_at=now - age,
                git_branch="main",
                git_path=profile.base_path,
            )
        )
    await db_session.commit()
    db_session.expunge_all()
    return profile


async def test_platform_sync_run_history_survives_profile_deletion(
    db_session: AsyncSession, deleted_profile_with_history
) -> None:
    runs = await list_platform_sync_profile_runs(
        deleted_profile_with_history.id, limit=50, offset=0, db=db_session
    )

    assert [run.operation for run in runs] == ["export", "plan"]
    # A run from before export-only still reads on its own.
    plan_run = await get_platform_sync_run(runs[1].id, db=db_session)
    assert plan_run.operation == "plan"
    assert plan_run.profile_id == deleted_profile_with_history.id


async def test_deleted_platform_sync_profile_itself_still_reads_as_gone(
    db_session: AsyncSession, deleted_profile_with_history
) -> None:
    """History outliving the profile must not resurrect the profile."""
    with pytest.raises(HTTPException) as exc:
        await get_platform_sync_profile(deleted_profile_with_history.id, db=db_session)

    assert exc.value.status_code == 404


async def test_unknown_platform_sync_profile_still_404s(db_session: AsyncSession) -> None:
    """Tolerating a deleted parent must not tolerate a missing one."""
    with pytest.raises(HTTPException) as runs_exc:
        await list_platform_sync_profile_runs(uuid4(), limit=50, offset=0, db=db_session)

    assert runs_exc.value.status_code == 404


# ── Git repository ────────────────────────────────────────────────────────────


@pytest.fixture
async def deleted_repo_with_history(db_session: AsyncSession, default_org):
    """A soft-deleted git repository that synced once."""
    now = datetime.now(UTC)
    repo = GitRepository(
        id=uuid4(),
        name=f"retired-repo-{uuid4().hex[:8]}",
        url="https://example.com/retired.git",
        branch="main",
        deleted_at=now,
        org_id=default_org.id,
    )
    db_session.add(repo)
    await db_session.flush()

    db_session.add(
        GitSyncHistory(
            id=uuid4(),
            git_repo_id=repo.id,
            operation="push",
            status="success",
            git_branch="main",
            git_path="flows/",
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(minutes=59),
            changes_json={"added": ["flows/deploy.yaml"]},
        )
    )
    await db_session.commit()
    db_session.expunge_all()
    return repo


async def test_git_sync_history_survives_repository_deletion(
    db_session: AsyncSession, deleted_repo_with_history
) -> None:
    history = await get_repo_git_sync_history(deleted_repo_with_history.id, limit=50, db=db_session)

    assert [item.operation for item in history.items] == ["push"]


async def test_deleted_git_repository_itself_still_reads_as_gone(
    db_session: AsyncSession, deleted_repo_with_history
) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_git_repository(deleted_repo_with_history.id, db=db_session)

    assert exc.value.status_code == 404


async def test_unknown_git_repository_history_still_404s(db_session: AsyncSession) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_repo_git_sync_history(uuid4(), limit=50, db=db_session)

    assert exc.value.status_code == 404


# ── Inventory provider ────────────────────────────────────────────────────────


@pytest.fixture
async def deleted_provider_with_history(db_session: AsyncSession, default_org):
    """A soft-deleted inventory provider that synced once."""
    now = datetime.now(UTC)
    provider = InventoryProviderConfig(
        id=f"retired-provider-{uuid4().hex[:8]}",
        provider_type="netbox",
        name="Retired provider",
        enabled=False,
        config={},
        deleted_at=now,
        org_id=default_org.id,
    )
    db_session.add(provider)
    await db_session.flush()

    db_session.add(
        InventorySyncHistory(
            id=uuid4(),
            provider_config_id=provider.id,
            trigger_source="manual",
            status="ok",
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(minutes=58),
            items_added=3,
            org_id=default_org.id,
        )
    )
    await db_session.commit()
    db_session.expunge_all()
    return provider


async def test_inventory_sync_history_survives_provider_deletion(
    db_session: AsyncSession, deleted_provider_with_history, default_org
) -> None:
    history = await list_provider_sync_history(
        deleted_provider_with_history.id,
        org=org_ctx(default_org),
        db=db_session,
        limit=50,
    )

    assert [item.items_added for item in history.items] == [3]


async def test_deleted_inventory_provider_itself_still_reads_as_gone(
    db_session: AsyncSession, deleted_provider_with_history, default_org
) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_provider_config(
            deleted_provider_with_history.id, org=org_ctx(default_org), db=db_session
        )

    assert exc.value.status_code == 404


async def test_unknown_inventory_provider_history_still_404s(
    db_session: AsyncSession, default_org
) -> None:
    with pytest.raises(HTTPException) as exc:
        await list_provider_sync_history(
            f"missing-{uuid4().hex[:8]}", org=org_ctx(default_org), db=db_session, limit=50
        )

    assert exc.value.status_code == 404


# ── Webhook endpoint ──────────────────────────────────────────────────────────


@pytest.fixture
async def deleted_webhook_with_deliveries(db_session: AsyncSession, default_org):
    """A soft-deleted webhook endpoint that received one delivery."""
    now = datetime.now(UTC)
    endpoint = WebhookEndpoint(
        id=uuid4(),
        name=f"retired-hook-{uuid4().hex[:8]}",
        enabled=False,
        path_token=uuid4().hex,
        deleted_at=now,
        org_id=default_org.id,
    )
    db_session.add(endpoint)
    await db_session.flush()

    db_session.add(
        WebhookDelivery(
            id=uuid4(),
            webhook_endpoint_id=endpoint.id,
            signature_valid=True,
            response_status=202,
            run_ids=[],
            created_at=now - timedelta(minutes=30),
        )
    )
    await db_session.commit()
    db_session.expunge_all()
    return endpoint


async def test_webhook_deliveries_survive_endpoint_deletion(
    db_session: AsyncSession, deleted_webhook_with_deliveries, default_org
) -> None:
    deliveries = await list_deliveries(
        deleted_webhook_with_deliveries.id,
        org=org_ctx(default_org),
        db=db_session,
        limit=50,
        offset=0,
    )

    assert [delivery.response_status for delivery in deliveries] == [202]


async def test_deleted_webhook_itself_still_reads_as_gone(
    db_session: AsyncSession, deleted_webhook_with_deliveries, default_org
) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_webhook(
            deleted_webhook_with_deliveries.id, org=org_ctx(default_org), db=db_session
        )

    assert exc.value.status_code == 404


async def test_unknown_webhook_deliveries_still_404(db_session: AsyncSession, default_org) -> None:
    with pytest.raises(HTTPException) as exc:
        await list_deliveries(uuid4(), org=org_ctx(default_org), db=db_session, limit=50, offset=0)

    assert exc.value.status_code == 404


# ── Cross-org ─────────────────────────────────────────────────────────────────


async def test_history_tolerance_does_not_cross_org_boundaries(
    db_session: AsyncSession,
    deleted_webhook_with_deliveries,
    deleted_provider_with_history,
    second_org,
) -> None:
    """Admitting a deleted parent must not admit another org's parent."""
    other = org_ctx(second_org)

    with pytest.raises(HTTPException) as webhook_exc:
        await list_deliveries(
            deleted_webhook_with_deliveries.id, org=other, db=db_session, limit=50, offset=0
        )
    with pytest.raises(HTTPException) as provider_exc:
        await list_provider_sync_history(
            deleted_provider_with_history.id, org=other, db=db_session, limit=50
        )

    assert webhook_exc.value.status_code == 404
    assert provider_exc.value.status_code == 404
