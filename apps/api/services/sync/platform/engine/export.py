# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Export: writing the platform's current state into a bundle.

Files that no longer correspond to anything in the platform are removed as part of
the export, so a deleted record disappears from the bundle instead of lingering as a
file nothing owns.
"""

from __future__ import annotations

import logging
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    AuditOutcome,
    PlatformSyncOperation,
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
)

from .....models import GitRepository, PlatformSyncProfile
from ....git_ops import resolve_auth_env
from ..._shared.errors import GitPushConflictError, StaleRemoteError
from ..._shared.freshness import check_before_push
from ...serialization.adapters import get_adapter
from ...transport.git import get_cache, write_files_and_push
from ..errors import PlatformSyncError, ensure
from ..manifest import (
    ResourceFile,
    manifest_for_resources,
    normalize_relative_path,
    read_manifest,
    write_bundle_files,
)
from .audit import _emit_sync_operation_audit
from .lease import (
    OperationResult,
    _advisory_lock,
    _audit_error_message,
    _classify_git_error,
    _create_run,
    _effective_families,
    _error_text,
    _finalize_and_commit_run,
    _load_profile_and_repo,
    _now,
    _profile_org_scope,
    _run_status_for_code,
)

logger = logging.getLogger(__name__)

# How many times an export fetches, rebuilds and pushes before a branch that keeps
# moving under it is reported as a conflict.
EXPORT_PUSH_ATTEMPTS = 3


def _stale_bundle_files(
    *,
    workdir: Path,
    base_path: str,
    current_paths: set[str],
) -> list[str]:
    """Return the bundle paths the previous manifest listed that this export no longer writes."""
    manifest = read_manifest(workdir, base_path)
    if manifest is None:
        return []
    files = manifest.get("files")
    if not isinstance(files, list):
        return []

    normalized_base = normalize_relative_path(base_path)
    stale: list[str] = []
    for entry in files:
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        relative_path = f"{normalized_base}/{normalize_relative_path(raw_path)}"
        if relative_path in current_paths:
            continue
        stale.append(relative_path)
    return stale


async def export_profile(
    db: AsyncSession,
    *,
    profile_id: UUID,
    trigger_source: PlatformSyncTriggerSource,
    actor_user_id: UUID | None,
    requested_by: str | None,
    actor_sub: str | None = None,
    actor_username: str | None = None,
) -> OperationResult:
    """Export live platform state into the profile's git bundle and push it.

    Resolves the profile and repository, then works inside the profile's org
    scope: resources of the effective families are serialized under
    ``base_path``, only files whose content changed are written, stale files
    from earlier exports are deleted, and the result is committed and pushed
    to the profile's branch. A no-diff export skips the push and finishes as a
    NOOP run.

    Raises:
        PlatformSyncError: When the export is blocked or fails (disabled
            profile, stale remote, git errors); the run is finalized with a
            matching status before the error propagates.
    """
    profile, repo = await _load_profile_and_repo(db, profile_id)
    async with _profile_org_scope(profile):
        return await _export_profile_scoped(
            db,
            profile=profile,
            repo=repo,
            trigger_source=trigger_source,
            actor_user_id=actor_user_id,
            requested_by=requested_by,
            actor_sub=actor_sub,
            actor_username=actor_username,
        )


async def _export_profile_scoped(
    db: AsyncSession,
    *,
    profile: PlatformSyncProfile,
    repo: GitRepository,
    trigger_source: PlatformSyncTriggerSource,
    actor_user_id: UUID | None,
    requested_by: str | None,
    actor_sub: str | None = None,
    actor_username: str | None = None,
) -> OperationResult:
    ensure(profile.enabled, "PROFILE_DISABLED")

    run = await _create_run(
        db,
        profile=profile,
        operation=PlatformSyncOperation.EXPORT,
        trigger_source=trigger_source,
        actor_user_id=actor_user_id,
        requested_by=requested_by,
    )

    logger.info(
        "platform_sync_export_started",
        extra={
            "profile_id": str(profile.id),
            "run_id": str(run.id),
            "operation": PlatformSyncOperation.EXPORT.value,
            "trigger_source": trigger_source.value,
            "git_repo_id": str(profile.git_repo_id),
            "git_branch": profile.branch,
        },
    )

    await _emit_sync_operation_audit(
        db,
        action=PlatformSyncOperation.EXPORT.value,
        outcome="attempt",
        profile=profile,
        run=run,
        trigger_source=trigger_source,
        actor_sub=actor_sub,
        actor_username=actor_username,
        message=f"{trigger_source.value} export requested",
        commit=False,
    )

    try:
        families = _effective_families(profile)
        auth_env, cleanup = await resolve_auth_env(repo, db=db)
        try:
            async with (
                _advisory_lock(db, key=f"cx:profile:{profile.id}"),
                _advisory_lock(db, key=f"cx:repo:{profile.git_repo_id}:{profile.branch}"),
            ):
                # Serialize once: the platform state does not change between
                # attempts, only the remote branch the bundle is written onto.
                export_items: list[ResourceFile] = []
                for family in families:
                    adapter = get_adapter(family)
                    for item in await adapter.export_items(db):
                        export_items.append(
                            ResourceFile(
                                family=item.family.value,
                                natural_key=item.natural_key,
                                relative_path=item.relative_path,
                                payload=item.payload,
                            )
                        )
                file_map = write_bundle_files(profile.base_path, export_items)
                current_bundle_hash = manifest_for_resources(export_items)["bundle_hash"]

                commit_sha: str | None = None
                attempt = 0
                while True:
                    attempt += 1
                    # Always fetch: a cached tree may lag the remote (someone
                    # pushed, or this platform's own previous export moved the
                    # branch past the cached head), and building on it would
                    # only end in a stale-remote conflict.
                    cache_entry = await get_cache().get_or_create_workdir(
                        str(profile.git_repo_id),
                        repo.url,
                        profile.branch,
                        auth_env=auth_env,
                        allow_insecure=repo.allow_insecure_url,
                        refresh=True,
                    )

                    changed: dict[str, bytes] = {}
                    for rel_path, content in file_map.items():
                        absolute = cache_entry.path.joinpath(rel_path)
                        if not absolute.exists() or absolute.read_bytes() != content:
                            changed[rel_path] = content
                    delete_paths = _stale_bundle_files(
                        workdir=cache_entry.path,
                        base_path=profile.base_path,
                        current_paths=set(file_map),
                    )

                    if not changed and not delete_paths:
                        break

                    try:
                        await check_before_push(
                            repo_url=repo.url,
                            allow_insecure=repo.allow_insecure_url,
                            branch=profile.branch,
                            base_sha=cache_entry.head_sha,
                            owner_kind="platform_sync_profile",
                            owner_id=profile.id,
                            auth_env=auth_env,
                        )
                        commit_sha = await write_files_and_push(
                            cache_entry.path,
                            changed,
                            f"platform-sync export {profile.name} {_now().isoformat()}",
                            profile.branch,
                            auth_env=auth_env,
                            delete_paths=delete_paths,
                        )
                    except (StaleRemoteError, GitPushConflictError) as exc:
                        # The branch moved between our fetch and our push. The
                        # bundle is rebuilt from platform state, so redoing it on
                        # the new remote head is safe; the refetch also discards
                        # the local commit the rejected push left behind.
                        if attempt >= EXPORT_PUSH_ATTEMPTS:
                            raise
                        logger.info(
                            "platform_sync_export_retry",
                            extra={
                                "profile_id": str(profile.id),
                                "run_id": str(run.id),
                                "attempt": attempt,
                                "reason": type(exc).__name__,
                            },
                        )
                        continue
                    break

                if not changed and not delete_paths:
                    profile.last_export_sha = cache_entry.head_sha
                    profile.last_bundle_hash = current_bundle_hash
                    # The audit entry records run.status, so set the outcome
                    # before emitting or the entry says this noop was "running".
                    run.status = PlatformSyncRunStatus.NOOP
                    await _emit_sync_operation_audit(
                        db,
                        action=PlatformSyncOperation.EXPORT.value,
                        outcome="success",
                        profile=profile,
                        run=run,
                        trigger_source=trigger_source,
                        actor_sub=actor_sub,
                        actor_username=actor_username,
                        message=f"{trigger_source.value} export completed (noop)",
                        commit=False,
                    )
                    await _finalize_and_commit_run(
                        db,
                        profile=profile,
                        run=run,
                        status=PlatformSyncRunStatus.NOOP,
                        counts={"noop": len(export_items)},
                        summary={"message": "No export diff", "resources": len(export_items)},
                        result_sha=cache_entry.head_sha,
                        source_sha=cache_entry.head_sha,
                    )
                    return OperationResult(
                        run_id=run.id,
                        status=PlatformSyncRunStatus.NOOP,
                        message="Export completed with no changes",
                    )

                # Only a no-diff export leaves the loop without pushing, and it
                # returned above.
                assert commit_sha is not None
                profile.last_export_sha = commit_sha
                profile.last_bundle_hash = current_bundle_hash

                await _finalize_and_commit_run(
                    db,
                    profile=profile,
                    run=run,
                    status=PlatformSyncRunStatus.SUCCESS,
                    counts={
                        "create": len(changed),
                        "delete": len(delete_paths),
                        "noop": max(0, len(export_items) - len(changed)),
                    },
                    summary={
                        "message": "Export pushed",
                        "changed_files": sorted(changed.keys()),
                        "deleted_files": sorted(delete_paths),
                        "resource_count": len(export_items),
                    },
                    result_sha=commit_sha,
                    source_sha=cache_entry.head_sha,
                )

                logger.info(
                    "platform_sync_operation",
                    extra={
                        "profile_id": str(profile.id),
                        "run_id": str(run.id),
                        "operation": PlatformSyncOperation.EXPORT.value,
                        "trigger_source": trigger_source.value,
                        "git_repo_id": str(profile.git_repo_id),
                        "status": PlatformSyncRunStatus.SUCCESS.value,
                        "counts": run.counts,
                    },
                )
        finally:
            cleanup()

        await _emit_sync_operation_audit(
            db,
            action=PlatformSyncOperation.EXPORT.value,
            outcome="success",
            profile=profile,
            run=run,
            trigger_source=trigger_source,
            actor_sub=actor_sub,
            actor_username=actor_username,
            message=f"{trigger_source.value} export completed",
        )

        return OperationResult(
            run_id=run.id,
            status=PlatformSyncRunStatus.SUCCESS,
            message="Export completed",
        )
    except PlatformSyncError as exc:
        if exc.code in {"GIT_PUSH_CONFLICT", "STALE_REMOTE"}:
            status = PlatformSyncRunStatus.CONFLICT
        elif exc.code in {
            "PROFILE_DISABLED",
            "MODE_NOT_SUPPORTED",
            "OPERATION_IN_PROGRESS",
            "OPERATOR_ACTION_REQUIRED",
            "GIT_REPO_NOT_FOUND",
            "GIT_AUTH_ERROR",
            "GIT_BRANCH_NOT_FOUND",
            "SECRET_BACKEND_UNAVAILABLE",
        }:
            status = PlatformSyncRunStatus.BLOCKED
        else:
            status = PlatformSyncRunStatus.FAILED
        await _finalize_and_commit_run(
            db,
            profile=profile,
            run=run,
            status=status,
            counts={},
            summary={"code": exc.code},
            error_message=exc.detail,
        )
        await _emit_sync_operation_audit(
            db,
            action=PlatformSyncOperation.EXPORT.value,
            outcome=AuditOutcome.FAILURE.value,
            profile=profile,
            run=run,
            trigger_source=trigger_source,
            actor_sub=actor_sub,
            actor_username=actor_username,
            message=exc.detail,
        )
        raise
    except Exception as exc:
        mapped = _classify_git_error(exc)
        await _finalize_and_commit_run(
            db,
            profile=profile,
            run=run,
            status=_run_status_for_code(mapped.code),
            counts={},
            summary={"code": mapped.code},
            error_message=_error_text(exc),
        )
        await _emit_sync_operation_audit(
            db,
            action=PlatformSyncOperation.EXPORT.value,
            outcome=AuditOutcome.FAILURE.value,
            profile=profile,
            run=run,
            trigger_source=trigger_source,
            actor_sub=actor_sub,
            actor_username=actor_username,
            message=_audit_error_message(exc),
        )
        raise mapped from exc
