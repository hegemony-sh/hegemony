# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Persistence-backed ownership validator for Configuration Exchange layouts."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, delete, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ....models import ConfigExchangeLock
from .errors import LayoutPathError
from .layout_overlap import LayoutOwnerPath, normalize_owner_path, paths_overlap
from .locks import try_xact_lock

OWNER_KIND_PLATFORM_PROFILE = "PLATFORM_PROFILE"
OWNER_KIND_FLOW = "FLOW"


@dataclass(frozen=True)
class LayoutOwnershipConflict:
    """A conflicting layout owner found during validation."""

    owner_kind: str
    owner_id: UUID
    base_path: str


class LayoutOverlapConflictError(Exception):
    """Raised when a candidate layout owner overlaps an existing owner."""

    def __init__(self, *, candidate_path: str, conflict: LayoutOwnershipConflict) -> None:
        super().__init__(
            f"Layout path '{candidate_path}' overlaps {conflict.owner_kind} {conflict.owner_id} at '{conflict.base_path}'"
        )
        self.candidate_path = candidate_path
        self.conflict = conflict


class LayoutOwnershipBusyError(Exception):
    """Raised when another transaction is validating ownership on the same branch."""


def _overlap_lock_key(*, git_repo_id: UUID, branch: str) -> str:
    return f"cx:overlap:{git_repo_id}:{branch}"


def _normalize_branch(branch: str) -> str:
    normalized = branch.strip()
    if not normalized:
        raise LayoutPathError("Branch must not be empty")
    return normalized


def _normalize_owner(
    *,
    owner_id: UUID,
    owner_kind: str,
    path: str,
) -> LayoutOwnerPath:
    if owner_kind == OWNER_KIND_PLATFORM_PROFILE:
        return normalize_owner_path(LayoutOwnerPath(owner_id=str(owner_id), path=path, is_dir=True))
    if owner_kind == OWNER_KIND_FLOW:
        return normalize_owner_path(
            LayoutOwnerPath(owner_id=str(owner_id), path=path, is_dir=False)
        )
    raise ValueError(f"Unsupported layout owner kind: {owner_kind}")


def _lock_to_owner(lock: ConfigExchangeLock) -> LayoutOwnerPath:
    return LayoutOwnerPath(
        owner_id=str(lock.owner_id),
        path=lock.base_path,
        is_dir=lock.owner_kind == OWNER_KIND_PLATFORM_PROFILE,
    )


async def validate_layout_owner_available(
    db: AsyncSession,
    *,
    git_repo_id: UUID,
    branch: str,
    owner_kind: str,
    owner_id: UUID,
    base_path: str,
    acquire_lock: bool = True,
) -> LayoutOwnerPath:
    """Validate that a layout owner does not overlap any other owner."""
    normalized_branch = _normalize_branch(branch)
    candidate = _normalize_owner(owner_id=owner_id, owner_kind=owner_kind, path=base_path)

    if acquire_lock:
        acquired = await try_xact_lock(
            db, _overlap_lock_key(git_repo_id=git_repo_id, branch=normalized_branch)
        )
        if not acquired:
            raise LayoutOwnershipBusyError(
                f"Layout ownership validation in progress for repository {git_repo_id} branch {normalized_branch}"
            )

    result = await db.execute(
        select(ConfigExchangeLock).where(
            ConfigExchangeLock.git_repo_id == git_repo_id,
            ConfigExchangeLock.branch == normalized_branch,
            not_(
                and_(
                    ConfigExchangeLock.owner_kind == owner_kind,
                    ConfigExchangeLock.owner_id == owner_id,
                )
            ),
        )
    )
    for lock in result.scalars().all():
        owner = _lock_to_owner(lock)
        if paths_overlap(candidate, owner):
            raise LayoutOverlapConflictError(
                candidate_path=candidate.path,
                conflict=LayoutOwnershipConflict(
                    owner_kind=lock.owner_kind,
                    owner_id=lock.owner_id,
                    base_path=lock.base_path,
                ),
            )

    return candidate


async def validate_and_upsert_layout_owner(
    db: AsyncSession,
    *,
    git_repo_id: UUID,
    branch: str,
    owner_kind: str,
    owner_id: UUID,
    base_path: str,
) -> ConfigExchangeLock:
    """Validate and persist one layout owner row inside the current transaction.

    The caller owns commit/rollback. A transaction-scoped advisory lock serializes
    the validate-then-upsert window for a repository branch.
    """
    normalized_branch = _normalize_branch(branch)
    candidate = await validate_layout_owner_available(
        db,
        git_repo_id=git_repo_id,
        branch=normalized_branch,
        owner_kind=owner_kind,
        owner_id=owner_id,
        base_path=base_path,
    )

    existing_result = await db.execute(
        select(ConfigExchangeLock).where(
            ConfigExchangeLock.owner_kind == owner_kind,
            ConfigExchangeLock.owner_id == owner_id,
        )
    )
    row = existing_result.scalar_one_or_none()
    if row is None:
        row = ConfigExchangeLock(
            git_repo_id=git_repo_id,
            branch=normalized_branch,
            base_path=candidate.path,
            owner_kind=owner_kind,
            owner_id=owner_id,
        )
        db.add(row)
    else:
        row.git_repo_id = git_repo_id
        row.branch = normalized_branch
        row.base_path = candidate.path

    await db.flush()
    return row


async def upsert_platform_profile_owner(
    db: AsyncSession,
    *,
    profile_id: UUID,
    git_repo_id: UUID,
    branch: str,
    base_path: str,
) -> ConfigExchangeLock:
    """Validate and persist ownership for a Platform Sync profile directory."""
    return await validate_and_upsert_layout_owner(
        db,
        git_repo_id=git_repo_id,
        branch=branch,
        owner_kind=OWNER_KIND_PLATFORM_PROFILE,
        owner_id=profile_id,
        base_path=base_path,
    )


async def upsert_flow_owner(
    db: AsyncSession,
    *,
    flow_id: UUID,
    git_repo_id: UUID,
    branch: str,
    git_path: str,
) -> ConfigExchangeLock:
    """Validate and persist ownership for a flow git file path."""
    return await validate_and_upsert_layout_owner(
        db,
        git_repo_id=git_repo_id,
        branch=branch,
        owner_kind=OWNER_KIND_FLOW,
        owner_id=flow_id,
        base_path=git_path,
    )


async def delete_layout_owner(db: AsyncSession, *, owner_kind: str, owner_id: UUID) -> None:
    """Delete an ownership row for a detached/deleted owner."""
    await db.execute(
        delete(ConfigExchangeLock).where(
            ConfigExchangeLock.owner_kind == owner_kind,
            ConfigExchangeLock.owner_id == owner_id,
        )
    )
    await db.flush()


async def delete_platform_profile_owner(db: AsyncSession, *, profile_id: UUID) -> None:
    """Delete ownership for a soft-deleted Platform Sync profile."""
    await delete_layout_owner(db, owner_kind=OWNER_KIND_PLATFORM_PROFILE, owner_id=profile_id)


async def delete_flow_owner(db: AsyncSession, *, flow_id: UUID) -> None:
    """Delete ownership for a detached/deleted flow git linkage."""
    await delete_layout_owner(db, owner_kind=OWNER_KIND_FLOW, owner_id=flow_id)


__all__ = [
    "OWNER_KIND_FLOW",
    "OWNER_KIND_PLATFORM_PROFILE",
    "LayoutOverlapConflictError",
    "LayoutOwnershipBusyError",
    "LayoutOwnershipConflict",
    "delete_flow_owner",
    "delete_layout_owner",
    "delete_platform_profile_owner",
    "upsert_flow_owner",
    "upsert_platform_profile_owner",
    "validate_and_upsert_layout_owner",
    "validate_layout_owner_available",
]
