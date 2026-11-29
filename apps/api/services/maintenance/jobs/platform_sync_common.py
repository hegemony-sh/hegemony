# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers for platform sync maintenance jobs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ....models import PlatformSyncProfile

SYSTEM_REQUESTED_BY = "system:scheduler"


def as_utc(dt: datetime) -> datetime:
    """Normalize datetimes to timezone-aware UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def profile_is_due(profile: PlatformSyncProfile, now: datetime) -> bool:
    """Return True when a scheduled profile is due at the provided timestamp."""
    if not profile.schedule_enabled:
        return False
    interval_seconds = profile.schedule_interval_seconds
    if interval_seconds is None or interval_seconds <= 0:
        return False
    if profile.last_run_at is None:
        return True
    return as_utc(profile.last_run_at) + timedelta(seconds=interval_seconds) <= now
