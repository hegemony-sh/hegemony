# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for platform sync maintenance job handlers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    AuditLog,
    GitRepository,
    PlatformSyncProfile,
    PlatformSyncRun,
    Variable,
)
from apps.api.services.maintenance.jobs import platform_sync_export
from apps.api.services.sync.platform.engine.lease import OperationResult
from apps.api.services.sync.platform.errors import PlatformSyncError
from packages.core.enums import (
    PlatformSyncOperation,
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
)


async def _create_repo(db_session: AsyncSession) -> GitRepository:
    repo = GitRepository(
        id=uuid4(),
        name=f"platform-sync-{uuid4()}",
        url="git@example.invalid:org/platform-sync.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()
    return repo


async def _create_profile(
    db_session: AsyncSession,
    *,
    repo_id,
    enabled: bool = True,
    schedule_enabled: bool = True,
    schedule_interval_seconds: int | None = 300,
    last_run_at: datetime | None = None,
    deleted: bool = False,
    base_path: str | None = None,
) -> PlatformSyncProfile:
    effective_base_path = base_path or f"platform/sync/{uuid4()}"
    profile = PlatformSyncProfile(
        id=uuid4(),
        name=f"profile-{uuid4()}",
        git_repo_id=repo_id,
        branch="main",
        base_path=effective_base_path,
        enabled=enabled,
        schedule_enabled=schedule_enabled,
        schedule_interval_seconds=schedule_interval_seconds,
        included_families=["variable"],
        excluded_families=[],
        last_run_at=last_run_at,
        deleted_at=(datetime.now(UTC) if deleted else None),
    )
    db_session.add(profile)
    await db_session.flush()
    return profile


def _use_batch_size(monkeypatch: pytest.MonkeyPatch, batch_size: int) -> None:
    monkeypatch.setattr(
        platform_sync_export,
        "get_settings",
        lambda: SimpleNamespace(maintenance_platform_sync_batch_size=batch_size),
    )


@pytest.mark.asyncio
async def test_platform_sync_export_job_selects_due_profiles_and_isolates_failures(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 28, 12, 0, tzinfo=UTC)
    repo = await _create_repo(db_session)
    due_noop = await _create_profile(
        db_session,
        repo_id=repo.id,
        last_run_at=None,
    )
    due_fail = await _create_profile(
        db_session,
        repo_id=repo.id,
        last_run_at=now - timedelta(minutes=20),
    )
    due_success = await _create_profile(
        db_session,
        repo_id=repo.id,
        last_run_at=now - timedelta(minutes=10),
    )
    # Ran 30 seconds ago on a five-minute interval: not due yet.
    await _create_profile(
        db_session,
        repo_id=repo.id,
        last_run_at=now - timedelta(seconds=30),
        schedule_interval_seconds=300,
    )
    await _create_profile(
        db_session,
        repo_id=repo.id,
        enabled=False,
        last_run_at=None,
    )
    await _create_profile(
        db_session,
        repo_id=repo.id,
        schedule_enabled=False,
        schedule_interval_seconds=None,
        last_run_at=None,
    )
    await _create_profile(
        db_session,
        repo_id=repo.id,
        deleted=True,
        last_run_at=None,
    )
    await db_session.commit()

    due_noop_id = due_noop.id
    due_fail_id = due_fail.id
    due_success_id = due_success.id

    _use_batch_size(monkeypatch, 10)

    calls: list[str] = []

    async def fake_export_profile(db, *, profile_id, trigger_source, actor_user_id, requested_by):
        assert trigger_source == PlatformSyncTriggerSource.SCHEDULE
        assert actor_user_id is None
        assert requested_by == "system:scheduler"
        calls.append(str(profile_id))
        if profile_id == due_fail_id:
            raise PlatformSyncError("INTERNAL_ERROR", detail="boom")
        return OperationResult(
            run_id=uuid4(),
            status=(
                PlatformSyncRunStatus.SUCCESS
                if profile_id == due_success_id
                else PlatformSyncRunStatus.NOOP
            ),
            message="done",
        )

    monkeypatch.setattr(platform_sync_export, "export_profile", fake_export_profile)

    rollback_count = 0
    original_rollback = db_session.rollback

    async def counting_rollback() -> None:
        nonlocal rollback_count
        rollback_count += 1
        await original_rollback()

    monkeypatch.setattr(db_session, "rollback", counting_rollback)

    result = await platform_sync_export.run(db_session, now)

    assert result.scanned == 3
    assert result.affected == 2
    assert result.notes["success"] == 1
    assert result.notes["noop"] == 1
    assert result.notes["failed"] == 1
    assert result.notes["failed_profiles"] == [str(due_fail_id)]
    assert set(calls) == {str(due_noop_id), str(due_fail_id), str(due_success_id)}
    assert rollback_count >= 1


@pytest.mark.asyncio
async def test_platform_sync_export_job_takes_the_longest_waiting_profiles_up_to_the_batch_size(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 28, 12, 0, tzinfo=UTC)
    repo = await _create_repo(db_session)
    recently_run = await _create_profile(
        db_session, repo_id=repo.id, last_run_at=now - timedelta(minutes=10)
    )
    long_ago = await _create_profile(
        db_session, repo_id=repo.id, last_run_at=now - timedelta(hours=1)
    )
    never_run = await _create_profile(db_session, repo_id=repo.id, last_run_at=None)
    await db_session.commit()
    expected = [str(never_run.id), str(long_ago.id)]
    left_for_later = str(recently_run.id)

    _use_batch_size(monkeypatch, 2)
    calls: list[str] = []

    async def fake_export_profile(db, *, profile_id, **_kwargs):
        calls.append(str(profile_id))
        return OperationResult(run_id=uuid4(), status=PlatformSyncRunStatus.NOOP, message="noop")

    monkeypatch.setattr(platform_sync_export, "export_profile", fake_export_profile)

    result = await platform_sync_export.run(db_session, now)

    assert calls == expected
    assert left_for_later not in calls
    assert result.scanned == 2


@pytest.mark.asyncio
async def test_platform_sync_export_job_runs_a_real_export_audited_as_the_scheduler(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A due profile is exported end to end, and the run and its audit name the scheduler."""
    from apps.api.services.sync.platform.engine import export as engine_export

    now = datetime.now(UTC)
    repo = await _create_repo(db_session)
    profile = await _create_profile(db_session, repo_id=repo.id, base_path="platform/scheduled")
    db_session.add(Variable(id=uuid4(), name="SCHEDULED_VAR", value={"v": 1}, description=None))
    await db_session.commit()

    _use_batch_size(monkeypatch, 10)

    source_sha = "sha-maint-export"

    class _FakeCache:
        async def get_or_create_workdir(self, *args, **kwargs):
            return SimpleNamespace(path=tmp_path, head_sha=source_sha)

    async def _fake_resolve_auth_env(repo_model, db=None):
        return {}, lambda: None

    async def _fake_check_before_push(**_kwargs):
        return source_sha

    pushed: dict[str, bytes] = {}

    async def _fake_write_files_and_push(
        workdir, files, message, branch, *, auth_env=None, delete_paths=None
    ):
        pushed.update(files)
        return "sha-after-scheduled-export"

    monkeypatch.setattr(engine_export, "get_cache", lambda: _FakeCache())
    monkeypatch.setattr(engine_export, "resolve_auth_env", _fake_resolve_auth_env)
    monkeypatch.setattr(engine_export, "check_before_push", _fake_check_before_push)
    monkeypatch.setattr(engine_export, "write_files_and_push", _fake_write_files_and_push)

    result = await platform_sync_export.run(db_session, now)

    assert result.scanned == 1
    assert result.notes["success"] == 1
    assert result.notes["failed_profiles"] == []
    assert "platform/scheduled/manifest.yaml" in pushed
    assert any(path.startswith("platform/scheduled/variables/") for path in pushed)

    export_run = (
        await db_session.execute(
            select(PlatformSyncRun).where(PlatformSyncRun.profile_id == profile.id)
        )
    ).scalar_one()
    assert export_run.operation == PlatformSyncOperation.EXPORT
    assert export_run.trigger_source == PlatformSyncTriggerSource.SCHEDULE
    assert export_run.status == PlatformSyncRunStatus.SUCCESS
    assert export_run.requested_by == "system:scheduler"
    assert export_run.result_sha == "sha-after-scheduled-export"

    # The scheduled export is audited like a manual one, attributed to the scheduler.
    audit_rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.event_type == "platform_sync.operation")
                .where(AuditLog.resource_id == str(profile.id))
                .order_by(AuditLog.ts.asc())
            )
        )
        .scalars()
        .all()
    )
    assert [row.outcome for row in audit_rows] == ["attempt", "success"]
    assert {row.action for row in audit_rows} == {"export"}
    assert {row.actor_sub for row in audit_rows} == {"system:scheduler"}
    assert {row.actor_auth_method for row in audit_rows} == {"system"}
    assert {row.details_json["trigger_source"] for row in audit_rows} == {"schedule"}
    assert audit_rows[-1].details_json["run_id"] == str(export_run.id)
