# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for internal maintenance API endpoint."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import apps.api.routers.internal as internal
from apps.api.services.maintenance import JobRunSummary, JobSkipSummary, MaintenanceTickResult
from packages.core.enums import MaintenanceJobStatus


@pytest.mark.asyncio
async def test_internal_maintenance_tick_returns_ran_and_skipped_shape(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run_due_jobs(_db: AsyncSession, *, now: datetime) -> MaintenanceTickResult:
        return MaintenanceTickResult(
            ran=[
                JobRunSummary(
                    name="run_status_sync",
                    status=MaintenanceJobStatus.SUCCESS,
                    scanned=2,
                    affected=1,
                    duration_ms=12,
                    notes={},
                )
            ],
            skipped=[
                JobSkipSummary(
                    name="run_event_pruning",
                    reason="disabled",
                    next_run_at=now + timedelta(hours=1),
                )
            ],
        )

    monkeypatch.setattr(internal, "run_due_jobs", fake_run_due_jobs)

    response = await internal.run_maintenance_tick(db=db_session)
    payload = response.model_dump(mode="json")

    assert payload["ran"] == [
        {
            "name": "run_status_sync",
            "status": "SUCCESS",
            "scanned": 2,
            "affected": 1,
            "duration_ms": 12,
            "error": None,
            "notes": {},
        }
    ]
    assert payload["skipped"][0]["name"] == "run_event_pruning"
    assert payload["skipped"][0]["reason"] == "disabled"
    parsed = datetime.fromisoformat(payload["skipped"][0]["next_run_at"].replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
