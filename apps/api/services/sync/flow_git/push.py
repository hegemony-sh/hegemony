# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Push sync orchestration: Hegemony → Git.

Serializes the committed flow version into exploded format, detects
stale-remote conflicts, commits, and pushes to the tracked branch.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import SyncMode

from ....models import (
    FlowAttachment as FlowAttachmentModel,
    FlowAttachmentVersion as FlowAttachmentVersionModel,
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
    GitRepository as GitRepositoryModel,
    GitSyncHistory,
)
from ...flow_serializer import FLOW_DEFAULTS
from ...git_ops import resolve_auth_env
from .._shared.errors import GitPushConflictError, StaleRemoteError
from .._shared.freshness import check_before_push
from .._shared.locks import operation_lock
from ..serialization.adapters.flow import FlowAttachmentSnapshot, build_flow_exploded_payload
from ..serialization.layouts.exploded import write_flow_exploded
from ..transport.git import (
    clone_repo,
    commit_staged,
    get_head_sha,
    push_head,
    stage_all,
)
from ._lifecycle import load_linked_flow_target
from .audit import record_git_sync_audit

logger = logging.getLogger(__name__)


def _noop_cleanup() -> None:
    return None


@dataclass(slots=True)
class _PushTarget:
    flow: FlowDefinitionModel
    repo: GitRepositoryModel
    git_branch: str
    git_path: str


@dataclass(slots=True)
class _PushContent:
    definition: dict[str, Any]
    attachments: Sequence[FlowAttachmentModel | FlowAttachmentVersionModel]
    version_label: str


async def _load_push_target(db: AsyncSession, flow_id: UUID) -> _PushTarget:
    target = await load_linked_flow_target(db, flow_id, reject_readonly=True)
    return _PushTarget(
        flow=target.flow,
        repo=target.repo,
        git_branch=target.git_branch,
        git_path=target.git_path,
    )


async def _load_push_content(db: AsyncSession, flow: FlowDefinitionModel) -> _PushContent:
    version_record: FlowDefinitionVersionModel | None = None
    if flow.committed_version:
        ver_result = await db.execute(
            select(FlowDefinitionVersionModel).where(
                FlowDefinitionVersionModel.flow_id == flow.id,
                FlowDefinitionVersionModel.version == flow.committed_version,
            )
        )
        version_record = ver_result.scalar_one_or_none()
        if not version_record:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Committed version {flow.committed_version} record not found "
                    "— cannot push stale state"
                ),
            )
        definition = version_record.definition_json
    else:
        definition = flow.definition_json

    if not definition:
        raise HTTPException(status_code=400, detail="Flow has no definition to push")

    if version_record:
        att_result = await db.execute(
            select(FlowAttachmentVersionModel).where(
                FlowAttachmentVersionModel.flow_definition_version_id == version_record.id,
            )
        )
        attachments: Sequence[Any] = att_result.scalars().all()
    else:
        att_result = await db.execute(
            select(FlowAttachmentModel).where(FlowAttachmentModel.flow_id == flow.id)
        )
        attachments = att_result.scalars().all()

    return _PushContent(
        definition=definition,
        attachments=attachments,
        version_label=str(flow.committed_version or "draft"),
    )


async def _init_push_history(
    db: AsyncSession,
    *,
    target: _PushTarget,
    requested_by: str | None,
    trigger_source: str,
    existing_history_id: UUID | None,
) -> GitSyncHistory:
    base_sha = target.flow.last_synced_sha
    now = datetime.now(UTC)
    if existing_history_id:
        hist_result = await db.execute(
            select(GitSyncHistory).where(GitSyncHistory.id == existing_history_id)
        )
        history = hist_result.scalar_one()
        history.status = "running"
        history.git_branch = target.git_branch
        history.git_path = target.git_path
        history.base_sha = base_sha
        history.started_at = now
    else:
        history = GitSyncHistory(
            id=uuid4(),
            git_repo_id=target.repo.id,
            flow_id=target.flow.id,
            operation="push",
            status="running",
            requested_by=requested_by,
            trigger_source=trigger_source,
            git_branch=target.git_branch,
            git_path=target.git_path,
            base_sha=base_sha,
            started_at=now,
            changes_json={},
        )
        db.add(history)
    await db.flush()
    return history


def _extract_remote_head_from_stale_error(stale_error: StaleRemoteError) -> str | None:
    context = getattr(stale_error, "context", None)
    if context is not None:
        remote_head = getattr(context, "remote_head", None)
        if remote_head:
            return str(remote_head)
    remote_head = getattr(stale_error, "remote_head", None)
    return str(remote_head) if remote_head else None


async def _verify_remote_fresh(
    history: GitSyncHistory,
    db: AsyncSession,
    *,
    target: _PushTarget,
    base_sha: str | None,
    force: bool,
    auth_env: dict[str, str] | None,
) -> str | None:
    try:
        remote_head = await check_before_push(
            repo_url=target.repo.url,
            allow_insecure=target.repo.allow_insecure_url,
            branch=target.git_branch,
            base_sha=base_sha,
            owner_kind="flow",
            owner_id=target.flow.id,
            force=force,
            auth_env=auth_env,
        )
        history.remote_head_sha = remote_head
        return remote_head
    except StaleRemoteError as stale_error:
        history.remote_head_sha = _extract_remote_head_from_stale_error(stale_error)
        history.status = "conflict"
        history.error_message = str(stale_error)
        history.finished_at = datetime.now(UTC)
        raise HTTPException(status_code=409, detail=history.error_message) from stale_error


async def _materialize_flow_in_workdir(
    db: AsyncSession,
    *,
    target: _PushTarget,
    content: _PushContent,
    workdir: Path,
) -> list[str]:
    push_git_settings: dict[str, Any] = {
        "repository": target.repo.name,
        "path": target.git_path,
        "branch": target.git_branch,
        "sync_mode": target.flow.sync_mode.value if target.flow.sync_mode else "synced",
        "auto_commit": target.flow.auto_commit if target.flow.auto_commit is not None else True,
    }
    exploded_payload = await build_flow_exploded_payload(
        db,
        flow_name=target.flow.name,
        flow_description=target.flow.description,
        flow_tags=target.flow.tags,
        flow_pinned=target.flow.pinned,
        flow_manual_runs_enabled=target.flow.manual_runs_enabled,
        definition=content.definition,
        attachments=[
            FlowAttachmentSnapshot(filename=a.filename, content=a.content)
            for a in content.attachments
        ],
        git_settings=push_git_settings,
    )
    return write_flow_exploded(
        workdir,
        flow_name=target.flow.name,
        flow_description=target.flow.description,
        flow_tags=target.flow.tags,
        flow_pinned=target.flow.pinned,
        flow_manual_runs_enabled=target.flow.manual_runs_enabled,
        flow_definition=exploded_payload.flow_definition,
        attachments=exploded_payload.attachments,
        git_path=target.git_path,
        git_settings=exploded_payload.git_settings,
        notification_subscriptions=exploded_payload.notification_subscriptions,
        flow_defaults=FLOW_DEFAULTS,
    )


def _build_push_response(
    *,
    target: _PushTarget,
    history: GitSyncHistory,
    base_sha: str | None,
    remote_head: str | None,
    pushed_sha: str | None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "flow_id": target.flow.id,
        "git_repo_id": target.repo.id,
        "git_branch": target.git_branch,
        "git_path": target.git_path,
        "base_sha": base_sha,
        "remote_head_sha": remote_head,
        "pushed_sha": pushed_sha,
        "pushed_at": history.finished_at,
        "history_id": history.id,
    }


async def push_flow_to_git(
    db: AsyncSession,
    *,
    flow_id: UUID,
    force: bool = False,
    requested_by: str | None = None,
    trigger_source: str = "manual",
    existing_history_id: UUID | None = None,
) -> dict[str, Any]:
    """Push a flow's committed version to its linked Git repository.

    If existing_history_id is provided, reuse that GitSyncHistory row instead
    of creating a new one (used by the async push dispatcher).
    """
    target = await _load_push_target(db, flow_id)
    content = await _load_push_content(db, target.flow)
    history = await _init_push_history(
        db,
        target=target,
        requested_by=requested_by,
        trigger_source=trigger_source,
        existing_history_id=existing_history_id,
    )
    base_sha = target.flow.last_synced_sha

    started_at_monotonic = time.monotonic()
    log_extras = {
        "operation": "push",
        "flow_id": str(target.flow.id),
        "git_repo_id": str(target.repo.id),
        "git_branch": target.git_branch,
        "git_path": target.git_path,
        "trigger_source": trigger_source,
        "history_id": str(history.id),
        "force": force,
    }
    logger.info("flow_git_push_started", extra=log_extras)

    tempdir: Path | None = None
    cleanup = _noop_cleanup
    remote_head: str | None = None
    pushed_sha: str | None = None
    skipped = False
    try:
        async with operation_lock(db, f"cx:repo:{target.repo.id}:{target.git_branch}") as acquired:
            if not acquired:
                history.status = "failed"
                history.error_message = "OPERATION_IN_PROGRESS: repository branch is currently busy"
                history.finished_at = datetime.now(UTC)
                await db.commit()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "OPERATION_IN_PROGRESS",
                        "message": "Git operation in progress for this repository branch",
                    },
                )

            auth_env, cleanup = await resolve_auth_env(target.repo, db=db)
            tempdir = Path(tempfile.mkdtemp(prefix="hegemony_git_push_"))

            await clone_repo(
                target.repo.url,
                target.git_branch,
                tempdir,
                auth_env=auth_env,
                allow_insecure=target.repo.allow_insecure_url,
            )
            remote_head = await get_head_sha(tempdir, auth_env=auth_env)
            history.remote_head_sha = remote_head
            written_paths = await _materialize_flow_in_workdir(
                db, target=target, content=content, workdir=tempdir
            )

            commit_msg = f"Hegemony: push flow '{target.flow.name}' v{content.version_label}"
            await stage_all(tempdir, written_paths=written_paths, auth_env=auth_env)
            committed = await commit_staged(tempdir, commit_msg, auth_env=auth_env)

            if not committed:
                pushed_sha = await get_head_sha(tempdir, auth_env=auth_env)
                history.status = "skipped"
                history.result_sha = pushed_sha
                history.finished_at = datetime.now(UTC)
                history.changes_json = {}
                target.flow.last_synced_sha = pushed_sha
                target.flow.last_synced_at = history.finished_at
                target.repo.last_connected_at = history.finished_at
                skipped = True
            else:
                # Re-check remote freshness right before the push to catch races
                # between our preflight check and the actual push.
                remote_head = await _verify_remote_fresh(
                    history, db, target=target, base_sha=base_sha, force=force, auth_env=auth_env
                )

                try:
                    await push_head(tempdir, target.git_branch, auth_env=auth_env)
                except GitPushConflictError as push_conflict:
                    history.status = "conflict"
                    history.error_message = str(push_conflict)
                    history.finished_at = datetime.now(UTC)
                    raise HTTPException(
                        status_code=409, detail=history.error_message
                    ) from push_conflict

                pushed_sha = await get_head_sha(tempdir, auth_env=auth_env)

        if skipped:
            await db.commit()
            return _build_push_response(
                target=target,
                history=history,
                base_sha=base_sha,
                remote_head=remote_head,
                pushed_sha=pushed_sha,
            )

        target.flow.last_synced_sha = pushed_sha
        target.flow.last_synced_at = datetime.now(UTC)
        history.status = "succeeded"
        history.result_sha = pushed_sha
        history.finished_at = datetime.now(UTC)
        history.changes_json = {"definition_changed": True}
        target.repo.last_connected_at = history.finished_at
        await db.commit()

        return _build_push_response(
            target=target,
            history=history,
            base_sha=base_sha,
            remote_head=remote_head,
            pushed_sha=pushed_sha,
        )

    except HTTPException:
        await db.commit()
        raise
    except Exception as e:
        history.status = "failed"
        history.error_message = str(e)[:2000]
        history.finished_at = datetime.now(UTC)
        await db.commit()
        logger.exception("git_push_flow_failed", extra={"flow_id": str(flow_id)})
        raise HTTPException(status_code=502, detail=f"Git push failed: {e}") from e
    finally:
        await record_git_sync_audit(
            db,
            flow=target.flow,
            history=history,
            requested_by=requested_by,
            trigger_source=trigger_source,
        )
        cleanup()
        if tempdir is not None:
            shutil.rmtree(tempdir, ignore_errors=True)
        logger.info(
            "flow_git_push_completed",
            extra={
                **log_extras,
                "status": history.status,
                "duration_ms": int((time.monotonic() - started_at_monotonic) * 1000),
                "result_sha": history.result_sha,
                "changes_summary": history.changes_json,
            },
        )


async def enqueue_async_push(
    db: AsyncSession,
    *,
    flow: FlowDefinitionModel,
    requested_by: str | None = None,
) -> GitSyncHistory | None:
    """Enqueue an async push. Returns the history row or None if not applicable."""
    if not flow.git_repo_id or flow.sync_mode != SyncMode.SYNCED:
        return None

    repo_result = await db.execute(
        select(GitRepositoryModel).where(GitRepositoryModel.id == flow.git_repo_id)
    )
    repo = repo_result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        return None

    existing = await db.execute(
        select(GitSyncHistory).where(
            GitSyncHistory.flow_id == flow.id,
            GitSyncHistory.operation == "push",
            GitSyncHistory.status.in_(["queued", "running"]),
        )
    )
    if existing.scalar_one_or_none():
        logger.info(
            "async_push_deduplicated",
            extra={"flow_id": str(flow.id), "git_repo_id": str(repo.id)},
        )
        return None

    history = GitSyncHistory(
        id=uuid4(),
        git_repo_id=repo.id,
        flow_id=flow.id,
        operation="push",
        status="queued",
        requested_by=requested_by,
        trigger_source="system",
        git_branch=flow.git_branch or repo.branch,
        git_path=flow.git_path or "",
        base_sha=flow.last_synced_sha,
        changes_json={},
        attempt_count=0,
        next_retry_at=datetime.now(UTC),
    )
    db.add(history)
    return history
