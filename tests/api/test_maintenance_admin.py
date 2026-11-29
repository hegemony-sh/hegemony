# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the read-only maintenance jobs admin endpoint."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.permissions import lookup_permission
from apps.api.routers import settings as settings_router
from apps.api.services.maintenance import JobState
from packages.core.enums import MaintenanceJobHealth, MaintenanceJobStatus


@pytest.mark.asyncio
async def test_list_maintenance_jobs_endpoint_maps_job_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)
    expected_state = JobState(
        name="run_status_sync",
        description="Reconciles stale runs.",
        enabled=True,
        interval_seconds=300,
        lease_seconds=600,
        last_status=MaintenanceJobStatus.SUCCESS,
        last_started_at=now - timedelta(seconds=3),
        last_finished_at=now,
        next_run_at=now + timedelta(seconds=300),
        last_duration_ms=42,
        last_scanned=5,
        last_affected=1,
        last_error=None,
        notes={"completed": True},
        is_overdue=False,
        is_running_stale=False,
        health=MaintenanceJobHealth.HEALTHY,
    )

    async def fake_list_job_states(_db: AsyncSession, *, now: datetime) -> list[JobState]:
        assert now.tzinfo is not None
        return [expected_state]

    monkeypatch.setattr(settings_router, "list_maintenance_job_states", fake_list_job_states)

    response = await settings_router.list_maintenance_jobs(db_session)

    assert len(response.jobs) == 1
    job = response.jobs[0]
    assert job.name == "run_status_sync"
    assert job.health == MaintenanceJobHealth.HEALTHY
    assert job.last_status == MaintenanceJobStatus.SUCCESS
    assert job.notes == {"completed": True}


def test_maintenance_jobs_endpoint_is_admin_only() -> None:
    rule = lookup_permission("GET", "/settings/maintenance/jobs")

    assert rule is not None, "GET /settings/maintenance/jobs must be in routes.yaml"
    assert rule.policy == "roles"
    assert rule.required_roles == frozenset({"admin"})
