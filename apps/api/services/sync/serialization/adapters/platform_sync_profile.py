# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for the sync profiles themselves.

A bundle can carry the profiles that produced it, which is what makes a restored
instance able to keep exporting without being reconfigured by hand.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily

from .....models import GitRepository, PlatformSyncProfile
from .....schemas_config_exchange import PlatformSyncProfileBundle
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import _slug


def _families_to_str_list(value: object) -> list[str]:
    """Normalize a stored/incoming families list to plain enum-value strings."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        out.append(item.value if isinstance(item, PlatformSyncResourceFamily) else str(item))
    return out


class PlatformSyncProfileAdapter(PlatformSyncAdapter):
    """Config Exchange adapter for platform sync profiles.

    Profiles reference their git repository by name (portable across
    instances) and carry only configuration — never the runtime sync state
    (last_*_sha, last_run_*). They are a normal supported family, including
    when a profile leaves ``included_families`` empty to back up all platform
    configuration. This makes the backup definition itself restorable along
    with the rest of the platform. Operators can still exclude the family
    explicitly when they do not want profile definitions in a bundle.
    """

    family = PlatformSyncResourceFamily.PLATFORM_SYNC_PROFILE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`PlatformSyncProfileBundle`."""
        return PlatformSyncProfileBundle

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted profile, referencing its git repository by name."""
        rows = (
            await db.execute(
                select(PlatformSyncProfile, GitRepository.name)
                .join(GitRepository, GitRepository.id == PlatformSyncProfile.git_repo_id)
                .where(PlatformSyncProfile.deleted_at.is_(None))
                .order_by(PlatformSyncProfile.name.asc())
            )
        ).all()
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=profile.name,
                relative_path=f"platform_sync_profiles/{_slug(profile.name)}.yaml",
                payload=self._to_payload(profile, repo_name),
            )
            for profile, repo_name in rows
        ]

    @staticmethod
    def _to_payload(profile: PlatformSyncProfile, repo_name: str) -> dict[str, object]:
        return {
            "name": profile.name,
            "description": profile.description,
            "git_repository": repo_name,
            "branch": profile.branch,
            "base_path": profile.base_path,
            "enabled": bool(profile.enabled),
            "schedule_enabled": bool(profile.schedule_enabled),
            "schedule_interval_seconds": profile.schedule_interval_seconds,
            "included_families": _families_to_str_list(profile.included_families),
            "excluded_families": _families_to_str_list(profile.excluded_families),
        }

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return live profile payloads keyed by name, delegating to :meth:`export_items`."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def _resolve_git_repo_id(self, db: AsyncSession, name: str, *, profile_name: str):
        repo = (
            await db.execute(
                select(GitRepository).where(
                    GitRepository.name == name.strip(),
                    GitRepository.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if repo is None:
            raise PlatformSyncError(
                "OPERATOR_ACTION_REQUIRED",
                detail=(
                    "Platform sync profile references missing git repository "
                    f"'{name.strip()}' (profile='{profile_name}')"
                ),
            )
        return repo.id

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, object]
    ) -> None:
        """Create or update the profile named ``natural_key``.

        Resolves the payload's ``git_repository`` name to a live repository row and
        keeps ``schedule_interval_seconds`` only while scheduling is enabled.

        Raises:
            PlatformSyncError: ``BUNDLE_INVALID`` when ``git_repository`` is missing,
                or ``OPERATOR_ACTION_REQUIRED`` when it names no live repository.
        """
        name = str(payload.get("name") or natural_key)
        git_repository = str(payload.get("git_repository") or "").strip()
        if not git_repository:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Platform sync profile '{name}' must reference a git_repository",
            )
        git_repo_id = await self._resolve_git_repo_id(db, git_repository, profile_name=name)

        description_raw = payload.get("description")
        description = str(description_raw) if description_raw is not None else None
        included = _families_to_str_list(payload.get("included_families"))
        excluded = _families_to_str_list(payload.get("excluded_families"))
        schedule_enabled = bool(payload.get("schedule_enabled", False))
        interval = payload.get("schedule_interval_seconds")
        schedule_interval_seconds = (
            int(interval) if schedule_enabled and isinstance(interval, int) else None
        )

        existing = (
            await db.execute(
                select(PlatformSyncProfile).where(
                    PlatformSyncProfile.name == name,
                    PlatformSyncProfile.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

        if existing is None:
            db.add(
                PlatformSyncProfile(
                    id=uuid4(),
                    name=name,
                    description=description,
                    git_repo_id=git_repo_id,
                    branch=str(payload.get("branch") or "main"),
                    base_path=str(payload.get("base_path") or ""),
                    enabled=bool(payload.get("enabled", True)),
                    schedule_enabled=schedule_enabled,
                    schedule_interval_seconds=schedule_interval_seconds,
                    included_families=included,
                    excluded_families=excluded,
                )
            )
            return

        existing.description = description
        existing.git_repo_id = git_repo_id
        existing.branch = str(payload.get("branch") or existing.branch)
        existing.base_path = str(payload.get("base_path") or existing.base_path)
        existing.enabled = bool(payload.get("enabled", existing.enabled))
        existing.schedule_enabled = schedule_enabled
        existing.schedule_interval_seconds = schedule_interval_seconds
        existing.included_families = included
        existing.excluded_families = excluded
        existing.updated_at = datetime.now(UTC)
