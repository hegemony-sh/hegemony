# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The shared machinery a sync export runs inside.

An export needs the profile and its repository loaded, an advisory lock so two
runs cannot touch one profile at once, a run row opened and finalized whatever
happens, and Git failures classified into the platform's error codes.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    PlatformSyncOperation,
    PlatformSyncResourceFamily,
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
)

from .....models import (
    GitRepository,
    PlatformSyncProfile,
    PlatformSyncRun,
)
from .....tenancy import current_org_id
from ....git_ops import (
    GitAuthError,
    GitBranchNotFoundError,
    GitNetworkError,
    GitOperationError,
)
from ..._shared.errors import GitPushConflictError, StaleRemoteError
from ..._shared.locks import operation_lock
from ...serialization.adapters import get_supported_families
from ..errors import PlatformSyncError

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class OperationResult:
    """How one sync operation ended: its run, status and message."""

    run_id: UUID
    status: PlatformSyncRunStatus
    message: str


def _now() -> datetime:
    return datetime.now(UTC)


def _duration_ms(started_at: datetime, finished_at: datetime) -> int:
    return max(0, int((finished_at - started_at).total_seconds() * 1000))


def _error_text(value: object) -> str:
    return str(value)


def _audit_error_message(exc: BaseException) -> str:
    """A failure message safe to store on an audit entry.

    A :class:`PlatformSyncError` carries a classified ``detail`` written to be
    read by a person, and those paths pass it directly. This is for the
    unexpected ones, whose ``str()`` is whatever the failing library put there
    — a connection string, a URL with a token, an internal path — and audit
    entries outlive the incident and travel to wherever the log ships. The
    entry names the failure; the full text stays on the run row and in the
    structured log, which is where an operator debugging it looks.
    """
    return f"Unexpected {type(exc).__name__}; see the run's error and the service log"


def _effective_families(profile: PlatformSyncProfile) -> list[PlatformSyncResourceFamily]:
    supported = get_supported_families()
    if profile.included_families:
        included = _parse_profile_families(
            profile.included_families,
            field_name="included_families",
        )
        unsupported = sorted(f.value for f in included if f not in supported)
        if unsupported:
            raise PlatformSyncError(
                "MODE_NOT_SUPPORTED",
                detail=(
                    "Profile includes resource families that are not currently supported: "
                    + ", ".join(unsupported)
                ),
            )
        base = included
    else:
        base = set(supported)

    excluded = _parse_profile_families(
        profile.excluded_families or [],
        field_name="excluded_families",
    )
    selected = [
        family for family in PlatformSyncResourceFamily if family in base and family not in excluded
    ]
    return selected


def _parse_profile_families(
    values: list[str],
    *,
    field_name: str,
) -> set[PlatformSyncResourceFamily]:
    families: set[PlatformSyncResourceFamily] = set()
    invalid: list[str] = []
    for value in values:
        try:
            families.add(PlatformSyncResourceFamily(value))
        except ValueError:
            invalid.append(str(value))
    if invalid:
        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Profile {field_name} contains unknown resource families: "
            + ", ".join(sorted(invalid)),
        )
    return families


def _classify_git_error(exc: Exception) -> PlatformSyncError:
    if isinstance(exc, GitPushConflictError):
        return PlatformSyncError(
            "GIT_PUSH_CONFLICT",
            detail=f"Remote rejected push (non-fast-forward): {exc}",
        )
    if isinstance(exc, StaleRemoteError):
        return PlatformSyncError(
            "STALE_REMOTE",
            detail=f"Remote branch advanced before push could complete: {exc}",
        )
    if isinstance(exc, GitAuthError):
        return PlatformSyncError("GIT_AUTH_ERROR", detail="Git authentication failed")
    if isinstance(exc, GitNetworkError):
        return PlatformSyncError("GIT_NETWORK_ERROR", detail="Git network operation failed")
    if isinstance(exc, GitBranchNotFoundError):
        return PlatformSyncError("GIT_BRANCH_NOT_FOUND", detail="Git branch was not found")
    if isinstance(exc, GitOperationError):
        return PlatformSyncError("GIT_ERROR", detail="Git operation failed")
    return PlatformSyncError("INTERNAL_ERROR", detail="Unexpected platform sync failure")


_GIT_BLOCKED_CODES = frozenset({"GIT_AUTH_ERROR", "GIT_BRANCH_NOT_FOUND", "GIT_REPO_NOT_FOUND"})
_GIT_CONFLICT_CODES = frozenset({"GIT_PUSH_CONFLICT", "STALE_REMOTE"})


def _run_status_for_code(code: str) -> PlatformSyncRunStatus:
    """Map a PlatformSyncError code originating from `_classify_git_error` to a run status."""
    if code in _GIT_CONFLICT_CODES:
        return PlatformSyncRunStatus.CONFLICT
    if code in _GIT_BLOCKED_CODES:
        return PlatformSyncRunStatus.BLOCKED
    return PlatformSyncRunStatus.FAILED


async def _load_profile_and_repo(
    db: AsyncSession,
    profile_id: UUID,
) -> tuple[PlatformSyncProfile, GitRepository]:
    profile = await db.get(PlatformSyncProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise PlatformSyncError("PROFILE_NOT_FOUND", detail="Platform sync profile not found")
    repo = await db.get(GitRepository, profile.git_repo_id)
    if repo is None or repo.deleted_at is not None:
        raise PlatformSyncError(
            "GIT_REPO_NOT_FOUND",
            detail="Git repository for profile is not available",
        )
    return profile, repo


async def _create_run(
    db: AsyncSession,
    *,
    profile: PlatformSyncProfile,
    operation: PlatformSyncOperation,
    trigger_source: PlatformSyncTriggerSource,
    actor_user_id: UUID | None,
    requested_by: str | None,
    source_sha: str | None = None,
) -> PlatformSyncRun:
    run = PlatformSyncRun(
        id=uuid4(),
        profile_id=profile.id,
        git_repo_id=profile.git_repo_id,
        operation=operation,
        trigger_source=trigger_source,
        actor_user_id=actor_user_id,
        requested_by=requested_by,
        status=PlatformSyncRunStatus.RUNNING,
        started_at=_now(),
        git_branch=profile.branch,
        git_path=profile.base_path,
        source_sha=source_sha,
        counts={},
        summary_json={},
    )
    db.add(run)
    await db.flush()
    return run


async def _finalize_and_commit_run(
    db: AsyncSession,
    *,
    profile: PlatformSyncProfile,
    run: PlatformSyncRun,
    status: PlatformSyncRunStatus,
    counts: dict[str, int],
    summary: dict[str, Any],
    error_message: str | None = None,
    result_sha: str | None = None,
    source_sha: str | None = None,
) -> None:
    """Finalize run/profile state and commit the transaction.

    This helper intentionally commits because platform sync run finalization is
    the durability boundary for operation state. Transaction-neutral helpers in
    this module leave commits to their callers.
    """
    finished_at = _now()
    run.status = status
    run.finished_at = finished_at
    run.duration_ms = _duration_ms(run.started_at, finished_at)
    run.counts = counts
    run.summary_json = summary
    run.error_message = _error_text(error_message) if error_message else None
    if result_sha:
        run.result_sha = result_sha
    if source_sha:
        run.source_sha = source_sha

    profile.last_run_id = run.id
    profile.last_run_status = status
    profile.last_run_at = finished_at
    profile.last_error = run.error_message

    await db.commit()


@asynccontextmanager
async def _profile_org_scope(profile: PlatformSyncProfile):
    """Confine the tenancy net to the profile's organization for one operation.

    Platform-sync engine operations run both in-request (platform admins, whose
    active org may differ from the profile's) and from background maintenance
    jobs (which run entirely unscoped). Without an explicit binding, the
    org-scoped adapter reads below would span *every* organization — exporting
    one tenant's resources into another tenant's Git repo. Binding
    ``current_org_id`` to ``profile.org_id`` fails closed: each adapter SELECT is
    scoped to the profile's own tenant regardless of the caller's ambient context.
    """
    token = current_org_id.set(profile.org_id)
    try:
        yield
    finally:
        current_org_id.reset(token)


@asynccontextmanager
async def _advisory_lock(db: AsyncSession, *, key: str):
    async with operation_lock(db, key) as acquired:
        if not acquired:
            raise PlatformSyncError("OPERATION_IN_PROGRESS")
        yield
