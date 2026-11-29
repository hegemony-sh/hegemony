# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that runs scheduled platform sync exports."""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncRunStatus, PlatformSyncTriggerSource
from packages.core.settings import get_settings

from ....audit_context import bind_audit_context, system_audit_context
from ....models import PlatformSyncProfile
from ...sync.platform.engine.export import export_profile
from ...sync.platform.errors import PlatformSyncError
from .. import JobResult
from .platform_sync_common import SYSTEM_REQUESTED_BY, profile_is_due

logger = logging.getLogger(__name__)


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Run the job as ``system:scheduler``, the actor its audit entries name."""
    with bind_audit_context(system_audit_context("scheduler")):
        return await _run(db, now)


async def _run(db: AsyncSession, now: datetime) -> JobResult:
    """Export due platform sync profiles."""
    settings = get_settings()
    candidates = (
        (
            await db.execute(
                select(PlatformSyncProfile)
                .where(PlatformSyncProfile.enabled.is_(True))
                .where(PlatformSyncProfile.schedule_enabled.is_(True))
                .where(PlatformSyncProfile.deleted_at.is_(None))
                .order_by(
                    PlatformSyncProfile.last_run_at.is_not(None).asc(),
                    PlatformSyncProfile.last_run_at.asc(),
                    PlatformSyncProfile.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )

    due_profiles: list[PlatformSyncProfile] = []
    for profile in candidates:
        if not profile_is_due(profile, now):
            continue
        due_profiles.append(profile)
        if len(due_profiles) >= settings.maintenance_platform_sync_batch_size:
            break
    due_profile_ids = [profile.id for profile in due_profiles]

    success = 0
    noop = 0
    failed = 0
    failed_profiles: list[str] = []

    for profile_id_uuid in due_profile_ids:
        profile_id = str(profile_id_uuid)
        try:
            result = await export_profile(
                db,
                profile_id=profile_id_uuid,
                trigger_source=PlatformSyncTriggerSource.SCHEDULE,
                actor_user_id=None,
                requested_by=SYSTEM_REQUESTED_BY,
            )
            if result.status == PlatformSyncRunStatus.SUCCESS:
                success += 1
            elif result.status == PlatformSyncRunStatus.NOOP:
                noop += 1
            else:
                failed += 1
                failed_profiles.append(profile_id)
            await db.commit()
            logger.info(
                "platform_sync_maintenance_profile_processed",
                extra={
                    "job": "platform_sync_export",
                    "profile_id": profile_id,
                    "run_id": str(result.run_id),
                    "status": result.status.value,
                },
            )
        except PlatformSyncError as exc:
            await db.rollback()
            failed += 1
            failed_profiles.append(profile_id)
            logger.warning(
                "platform_sync_maintenance_profile_failed",
                extra={
                    "job": "platform_sync_export",
                    "profile_id": profile_id,
                    "run_id": None,
                    "code": exc.code,
                },
            )
        except Exception:
            await db.rollback()
            failed += 1
            failed_profiles.append(profile_id)
            logger.exception(
                "platform_sync_maintenance_profile_failed",
                extra={
                    "job": "platform_sync_export",
                    "profile_id": profile_id,
                    "run_id": None,
                    "code": "INTERNAL_ERROR",
                },
            )

    affected = success + noop
    return JobResult(
        scanned=len(due_profile_ids),
        affected=affected,
        notes={
            "success": success,
            "noop": noop,
            "failed": failed,
            "failed_profiles": failed_profiles,
        },
    )
