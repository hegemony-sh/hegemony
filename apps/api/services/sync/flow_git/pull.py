# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pull sync orchestration: Git → Hegemony.

Fetches content from a cached shallow clone, reads the exploded layout,
detects conflicts, updates flow drafts + attachments, and optionally
auto-commits new flow versions.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    ConflictPolicy,
    PlatformSyncChangeKind,
    PlatformSyncResourceFamily,
    SyncMode,
)

from ....models import (
    FlowAttachment as FlowAttachmentModel,
    FlowAttachmentVersion as FlowAttachmentVersionModel,
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
    GitRepository as GitRepositoryModel,
    GitSyncHistory,
)
from ...egress_admission import (
    clamp_container_egress_for_import,
    refuse_host_access_additions_for_import,
    refuse_host_access_attachment_changes_for_import,
)
from ...flow_serializer import normalize_for_comparison
from ...flow_versioning import host_access_attachment_publication_steps
from ...git_ops import resolve_auth_env
from ..serialization.adapters.common import reject_env_file_refs
from ..serialization.adapters.flow import FlowAdapter
from ..serialization.layouts.exploded import read_flow_at_git_path
from ..transport.git import get_cache
from ._lifecycle import load_linked_flow_target
from .audit import record_git_sync_audit

logger = logging.getLogger(__name__)


def _noop_cleanup() -> None:
    return None


@dataclass(slots=True)
class _PullTarget:
    """Backwards-compatible alias for tests; same shape as LinkedFlowTarget."""

    flow: FlowDefinitionModel
    repo: GitRepositoryModel
    git_branch: str
    git_path: str


def _canonical_model_dump(model: Any) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="python", exclude_none=True)
    if isinstance(model, dict):
        return model
    raise TypeError("Expected pydantic model or dict payload")


async def _load_pull_target(db: AsyncSession, flow_id: UUID) -> _PullTarget:
    target = await load_linked_flow_target(db, flow_id, reject_readonly=False)
    return _PullTarget(
        flow=target.flow,
        repo=target.repo,
        git_branch=target.git_branch,
        git_path=target.git_path,
    )


def _empty_changes() -> dict[str, Any]:
    return {
        "definition_changed": False,
        "attachments_added": 0,
        "attachments_updated": 0,
        "attachments_deleted": 0,
        "auto_committed": False,
        "new_flow_version": None,
    }


@dataclass
class _AttachmentPlan:
    """What a pull would write for a flow's attachments, worked out before any write."""

    upserts: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    deletions: list[str] = field(default_factory=list)
    changed_filenames: list[str] = field(default_factory=list)
    added: int = 0
    updated: int = 0


def _plan_attachment_diff(
    *,
    flow: FlowDefinitionModel,
    repo: GitRepositoryModel,
    git_path: str,
    att_bundles: list[Any],
    live_payloads: dict[str, Any],
    flow_adapter: Any,
    remote_head_sha: str,
    now: datetime,
) -> _AttachmentPlan:
    """Validate and diff the repository's attachments for ``flow``, writing nothing."""
    attachment_key_prefix = f"{flow.name}/attachments/"
    git_attachment_keys: set[str] = set()
    managed_live_attachment_keys = {
        natural_key
        for natural_key, payload in live_payloads.items()
        if natural_key.startswith(attachment_key_prefix)
        and isinstance(payload, dict)
        and payload.get("kind") == "attachment"
        and payload.get("git_repository") == repo.name
    }

    plan = _AttachmentPlan()
    for att_bundle in att_bundles:
        fname = att_bundle.filename
        natural_key = f"{flow.name}/attachments/{fname}"
        git_attachment_keys.add(natural_key)
        content_bytes = att_bundle.content.encode("utf-8")
        desired_payload: dict[str, Any] = {
            "kind": "attachment",
            "flow": flow.name,
            "filename": fname,
            "content": att_bundle.content,
            "git_repository": repo.name,
            "git_file_path": f"{git_path}/attachments/{fname}",
            "content_hash": hashlib.sha256(content_bytes).hexdigest(),
            "size_bytes": len(content_bytes),
        }
        validated = flow_adapter.validate(desired_payload)
        live = live_payloads.get(natural_key)
        change_kind = flow_adapter.diff(validated, live)
        if change_kind == PlatformSyncChangeKind.CREATE:
            plan.added += 1
            plan.changed_filenames.append(fname)
        elif change_kind == PlatformSyncChangeKind.UPDATE:
            plan.updated += 1
            plan.changed_filenames.append(fname)
        apply_payload = dict(_canonical_model_dump(validated))
        apply_payload["last_synced_sha"] = remote_head_sha
        apply_payload["last_synced_at"] = now
        plan.upserts.append((natural_key, apply_payload))

    plan.deletions = sorted(managed_live_attachment_keys - git_attachment_keys)
    plan.changed_filenames.extend(key[len(attachment_key_prefix) :] for key in plan.deletions)
    return plan


async def _apply_attachment_plan(
    db: AsyncSession, plan: _AttachmentPlan, *, flow_adapter: Any, allow_host_access: bool
) -> tuple[int, int, int]:
    """Write a :func:`_plan_attachment_diff` plan; returns (added, updated, deleted)."""
    for natural_key, apply_payload in plan.upserts:
        await flow_adapter.apply_upsert(
            db, natural_key, apply_payload, allow_host_access=allow_host_access
        )
    for natural_key in plan.deletions:
        await flow_adapter.apply_delete(db, natural_key)
    return plan.added, plan.updated, len(plan.deletions)


async def _auto_commit_version_snapshot(
    db: AsyncSession,
    *,
    flow: FlowDefinitionModel,
    remote_head_sha: str,
    now: datetime,
    requested_by: str | None,
) -> int:
    new_version = (flow.committed_version or 0) + 1
    version_record = FlowDefinitionVersionModel(
        id=uuid4(),
        flow_id=flow.id,
        version=new_version,
        definition_json=flow.definition_json,
        schema_version=2,
        message=f"Auto-synced from git {remote_head_sha[:8]}",
        created_at=now,
        created_by=requested_by,
    )
    db.add(version_record)
    await db.flush()

    refreshed_atts = await db.execute(
        select(FlowAttachmentModel).where(FlowAttachmentModel.flow_id == flow.id)
    )
    for att in refreshed_atts.scalars().all():
        db.add(
            FlowAttachmentVersionModel(
                id=uuid4(),
                flow_definition_version_id=version_record.id,
                flow_id=flow.id,
                version=new_version,
                flow_attachment_id=att.id,
                filename=att.filename,
                content=att.content,
                content_hash=att.content_hash,
                size_bytes=att.size_bytes,
                created_at=now,
                created_by=requested_by,
            )
        )

    flow.committed_version = new_version
    return new_version


async def sync_flow_from_git(
    db: AsyncSession,
    *,
    flow_id: UUID,
    conflict_policy: str = "reject_dirty",
    force: bool = False,
    trigger_source: str = "manual",
    requested_by: str | None = None,
    allow_host_access: bool = False,
) -> dict[str, Any]:
    """Pull sync a single linked flow from Git → Hegemony.

    ``allow_host_access``: the requester is an admin, so the pull may add or
    change container host-access options. Otherwise it may only keep the ones
    the flow's steps already hold, as for a non-admin saving the flow.
    """
    effective_policy = ConflictPolicy.FORCE if force else ConflictPolicy(conflict_policy)
    target = await _load_pull_target(db, flow_id)
    flow, repo, git_branch, git_path = target.flow, target.repo, target.git_branch, target.git_path

    previous_sha = flow.last_synced_sha
    now = datetime.now(UTC)

    history = GitSyncHistory(
        id=uuid4(),
        git_repo_id=repo.id,
        flow_id=flow.id,
        operation="pull",
        status="running",
        requested_by=requested_by,
        trigger_source=trigger_source,
        git_branch=git_branch,
        git_path=git_path,
        base_sha=previous_sha,
        started_at=now,
        changes_json={},
    )
    db.add(history)
    await db.flush()

    started_at_monotonic = time.monotonic()
    log_extras = {
        "operation": "pull",
        "flow_id": str(flow.id),
        "git_repo_id": str(repo.id),
        "git_branch": git_branch,
        "git_path": git_path,
        "trigger_source": trigger_source,
        "history_id": str(history.id),
    }
    logger.info("flow_git_pull_started", extra=log_extras)

    cleanup = _noop_cleanup
    try:
        auth_env, cleanup = await resolve_auth_env(repo, db=db)
        cache = get_cache()
        entry = await cache.get_or_create_workdir(
            repo_id=str(repo.id),
            url=repo.url,
            branch=git_branch,
            auth_env=auth_env,
            allow_insecure=repo.allow_insecure_url,
        )
        async with entry.lock():
            from ...git_ops import fetch_and_reset

            remote_head_sha = await fetch_and_reset(
                entry.path, git_branch, url=repo.url, auth_env=auth_env
            )
            history.remote_head_sha = remote_head_sha
            flow_bundle, att_bundles = read_flow_at_git_path(entry.path, git_path=git_path)

        # Idempotency short-circuit
        if remote_head_sha == previous_sha:
            history.status = "skipped"
            history.result_sha = remote_head_sha
            history.finished_at = datetime.now(UTC)
            history.changes_json = _empty_changes()
            await db.commit()
            return _build_response(flow, history, changed=False)

        # Conflict detection
        draft_is_dirty = (
            flow.last_synced_at is not None
            and flow.draft_updated_at is not None
            and flow.draft_updated_at > flow.last_synced_at
        )
        if draft_is_dirty and effective_policy == ConflictPolicy.REJECT_DIRTY:
            history.status = "conflict"
            history.finished_at = datetime.now(UTC)
            history.error_message = "Dirty draft: local edits since last sync"
            await db.commit()
            raise HTTPException(
                status_code=409,
                detail={
                    "detail": (
                        "Dirty draft: local edits exist since last sync. "
                        "Use force=true or resolve manually."
                    ),
                    "flow_id": str(flow.id),
                    "last_synced_at": (
                        flow.last_synced_at.isoformat() if flow.last_synced_at else None
                    ),
                    "draft_updated_at": (
                        flow.draft_updated_at.isoformat() if flow.draft_updated_at else None
                    ),
                    "conflict_policy": effective_policy.value,
                    "remote_head_sha": remote_head_sha,
                },
            )
        if draft_is_dirty and effective_policy == ConflictPolicy.SKIP:
            history.status = "skipped"
            history.finished_at = datetime.now(UTC)
            history.changes_json = {**_empty_changes(), "skip_reason": "dirty_draft"}
            await db.commit()
            return _build_response(flow, history, changed=False)

        # Apply import via Flow adapter
        flow_adapter = FlowAdapter()
        live_payloads = await flow_adapter.load_live_payloads(db)
        live_flow_payload = live_payloads.get(flow.name)

        desired_flow_payload: dict[str, Any] = (
            dict(live_flow_payload)
            if isinstance(live_flow_payload, dict)
            else {
                "kind": "definition",
                "name": flow.name,
                "description": flow.description,
                "definition": flow.definition_json,
                "git_repository": repo.name,
                "git_path": flow.git_path,
                "git_branch": flow.git_branch,
                "sync_mode": flow.sync_mode,
                "auto_commit": flow.auto_commit,
            }
        )
        # Preserve linked-flow identity; only import definition payload from Git.
        desired_flow_payload["kind"] = "definition"
        desired_flow_payload["name"] = flow.name
        desired_flow_payload["description"] = flow.description
        # Tags are local metadata like the name and description: a pull brings
        # the definition, not the org's own grouping of it.
        desired_flow_payload["tags"] = dict(flow.tags or {}) or None
        # And the pin, for the same reason: it is this organization's ordering
        # of its own list, not something the repository gets to set on a flow
        # that is already linked here.
        desired_flow_payload["pinned"] = True if flow.pinned else None
        # Likewise the manual-run switch. A push writes it, and a bundle
        # importing a *new* flow honours it, but a pull must not reach into a
        # flow already linked here and re-open a trigger this organization
        # closed. Absent would import as "manual runs allowed", so it is set
        # explicitly rather than left out.
        desired_flow_payload["manual_runs_enabled"] = (
            False if not flow.manual_runs_enabled else None
        )
        # Egress admission before the diff, not only inside the adapter's
        # apply: the clamp must shape what gets *compared*, or a repository
        # carrying a widened step would show a phantom definition change on
        # every pull. EgressImportError (bad grammar, host-access conflicts)
        # propagates as a failed pull — those are invalid for every principal,
        # so the pull fails closed with the reason in the history row.
        clamped_definition, egress_clamped = clamp_container_egress_for_import(
            flow_bundle.definition if isinstance(flow_bundle.definition, dict) else {}
        )
        # Compared in the shape the platform exports, for the same reason as
        # the clamp: import upgrades a file written by an older version
        # (retired node keys such as ``phase``/``kind``, legacy edge ids, the
        # ``ui`` sub-dict) into the current form, so the raw file differs
        # textually from the live export of the very same flow and would read
        # as a definition change — and an auto-commit version — on every
        # pull. A file the importer refuses fails the pull here, with the
        # importer's reason in the history row, exactly as the apply would.
        normalized_definition = normalize_for_comparison(
            clamped_definition, flow_name=flow.name, flow_description=flow.description
        )
        # Host-access options (privileged, the docker socket, host network or
        # pid, extra mounts) are admin-only when a flow is saved, and a pull is
        # started by an operator or by a run of a stale flow. It may bring back
        # what an admin already stored on a step, but adding or changing them
        # fails the pull with the reason in the history row. Checked after
        # normalization, which expands the file's ``flow_defaults`` onto every
        # node: an option set there instead of on the step is still stored.
        stored_definition = flow.definition_json if isinstance(flow.definition_json, dict) else None
        if not allow_host_access:
            refuse_host_access_additions_for_import(normalized_definition, stored_definition)
        desired_flow_payload["definition"] = normalized_definition

        # Attachments are worked out, and the files host-access steps mount are
        # checked, before anything is written: a refused pull then leaves the
        # flow's definition as it was, not half applied.
        attachment_plan = _plan_attachment_diff(
            flow=flow,
            repo=repo,
            git_path=git_path,
            att_bundles=att_bundles,
            live_payloads=live_payloads,
            flow_adapter=flow_adapter,
            remote_head_sha=remote_head_sha,
            now=now,
        )
        if not allow_host_access:
            for definition in (normalized_definition, stored_definition):
                refuse_host_access_attachment_changes_for_import(
                    definition, attachment_plan.changed_filenames
                )

        reject_env_file_refs(PlatformSyncResourceFamily.FLOW, desired_flow_payload)
        validated_flow_payload = flow_adapter.validate(desired_flow_payload)
        flow_change_kind = flow_adapter.diff(validated_flow_payload, live_flow_payload)
        definition_changed = flow_change_kind != PlatformSyncChangeKind.NOOP
        if definition_changed:
            apply_flow_payload = dict(_canonical_model_dump(validated_flow_payload))
            apply_flow_payload["increment_version"] = False
            await flow_adapter.apply_upsert(
                db, flow.name, apply_flow_payload, allow_host_access=allow_host_access
            )

        atts_added, atts_updated, atts_deleted = await _apply_attachment_plan(
            db, attachment_plan, flow_adapter=flow_adapter, allow_host_access=allow_host_access
        )

        changed = definition_changed or atts_added > 0 or atts_updated > 0 or atts_deleted > 0

        flow.last_synced_sha = remote_head_sha
        flow.last_synced_at = now

        auto_committed = False
        new_flow_version: int | None = None
        # The pulled files were checked above; the draft may still hold an
        # uncommitted attachment change made in Hegemony, which only an admin
        # may publish. Such a draft is left uncommitted for an admin to commit.
        unpublished_steps: list[str] = []
        if flow.auto_commit and changed and not allow_host_access:
            unpublished_steps = await host_access_attachment_publication_steps(db, flow)
            if unpublished_steps:
                logger.warning(
                    "git_pull_auto_commit_needs_admin",
                    extra={"flow_id": str(flow.id), "steps": unpublished_steps},
                )
        if flow.auto_commit and changed and not unpublished_steps:
            new_flow_version = await _auto_commit_version_snapshot(
                db, flow=flow, remote_head_sha=remote_head_sha, now=now, requested_by=requested_by
            )
            auto_committed = True

        history.status = "succeeded"
        history.result_sha = remote_head_sha
        history.finished_at = datetime.now(UTC)
        history.changes_json = {
            "definition_changed": definition_changed,
            "attachments_added": atts_added,
            "attachments_updated": atts_updated,
            "attachments_deleted": atts_deleted,
            "auto_committed": auto_committed,
            "new_flow_version": new_flow_version,
            # Why an auto-commit flow was left uncommitted (see above).
            "auto_commit_needs_admin": unpublished_steps,
            # Rules the non-admin admission dropped from the imported
            # definition. Never silently: a dropped rule changes the resolved
            # policy's digest and thereby the policy network — without this
            # record the step just loses connectivity with nothing saying why.
            "egress_clamped": egress_clamped,
        }
        repo.last_connected_at = history.finished_at
        await db.commit()
        return _build_response(flow, history, changed=changed)

    except HTTPException:
        raise
    except Exception as e:
        history.status = "failed"
        history.error_message = str(e)[:2000]
        history.finished_at = datetime.now(UTC)
        await db.commit()
        logger.exception("git_sync_flow_failed", extra={"flow_id": str(flow_id)})
        raise HTTPException(status_code=502, detail=f"Git sync failed: {e}") from e
    finally:
        await record_git_sync_audit(
            db,
            flow=flow,
            history=history,
            requested_by=requested_by,
            trigger_source=trigger_source,
        )
        cleanup()
        logger.info(
            "flow_git_pull_completed",
            extra={
                **log_extras,
                "status": history.status,
                "duration_ms": int((time.monotonic() - started_at_monotonic) * 1000),
                "changes_summary": history.changes_json,
                "result_sha": history.result_sha,
            },
        )


def _build_response(
    flow: FlowDefinitionModel, history: GitSyncHistory, *, changed: bool
) -> dict[str, Any]:
    changes = history.changes_json or {}
    return {
        "ok": history.status in ("succeeded", "skipped"),
        "flow_id": flow.id,
        "git_repo_id": flow.git_repo_id,
        "git_branch": history.git_branch,
        "git_path": history.git_path or "",
        "remote_head_sha": history.remote_head_sha or "",
        "previous_last_synced_sha": history.base_sha,
        "synced_sha": history.result_sha or "",
        "synced_at": history.finished_at or datetime.now(UTC),
        "changed": changed,
        "definition_changed": changes.get("definition_changed", False),
        "attachments_added": changes.get("attachments_added", 0),
        "attachments_updated": changes.get("attachments_updated", 0),
        "attachments_deleted": changes.get("attachments_deleted", 0),
        "auto_committed": changes.get("auto_committed", False),
        "new_flow_version": changes.get("new_flow_version"),
        "history_id": history.id,
    }


async def sync_repo_from_git(
    db: AsyncSession,
    *,
    repo_id: UUID,
    flow_ids: list[UUID] | None = None,
    conflict_policy: str = "reject_dirty",
    force: bool = False,
    trigger_source: str = "manual",
    requested_by: str | None = None,
    allow_host_access: bool = False,
) -> dict[str, Any]:
    """Pull sync all flows linked to a repository (see :func:`sync_flow_from_git`)."""
    query = select(FlowDefinitionModel).where(
        FlowDefinitionModel.git_repo_id == repo_id,
        FlowDefinitionModel.deleted_at.is_(None),
        FlowDefinitionModel.sync_mode != SyncMode.DETACHED,
    )
    if flow_ids:
        query = query.where(FlowDefinitionModel.id.in_(flow_ids))

    flows = (await db.execute(query)).scalars().all()
    results: list[dict[str, Any]] = []
    summary = {"total": len(flows), "succeeded": 0, "failed": 0, "conflicts": 0, "skipped": 0}

    for flow in flows:
        try:
            sync_result = await sync_flow_from_git(
                db,
                flow_id=flow.id,
                conflict_policy=conflict_policy,
                force=force,
                trigger_source=trigger_source,
                requested_by=requested_by,
                allow_host_access=allow_host_access,
            )
            results.append(sync_result)
            if sync_result.get("changed"):
                summary["succeeded"] += 1
            else:
                summary["skipped"] += 1
        except HTTPException as e:
            summary["conflicts" if e.status_code == 409 else "failed"] += 1
            results.append(
                {
                    "ok": False,
                    "flow_id": flow.id,
                    "git_repo_id": repo_id,
                    "git_branch": flow.git_branch or "",
                    "git_path": flow.git_path or "",
                    "remote_head_sha": "",
                    "previous_last_synced_sha": flow.last_synced_sha,
                    "synced_sha": "",
                    "synced_at": datetime.now(UTC),
                    "changed": False,
                    "definition_changed": False,
                    "attachments_added": 0,
                    "attachments_updated": 0,
                    "attachments_deleted": 0,
                    "auto_committed": False,
                    "new_flow_version": None,
                    "history_id": None,
                }
            )

    return {
        "ok": summary["failed"] == 0 and summary["conflicts"] == 0,
        "git_repo_id": repo_id,
        "results": results,
        "summary": summary,
    }


async def ensure_flow_fresh_for_run(
    db: AsyncSession,
    *,
    flow: FlowDefinitionModel,
    requested_by: str | None = None,
    version_pinned: bool = False,
) -> None:
    """On-run freshness check. Triggers pull sync if stale."""
    if version_pinned:
        return
    if not flow.git_repo_id or flow.sync_mode == SyncMode.DETACHED:
        return

    repo = (
        await db.execute(
            select(GitRepositoryModel).where(GitRepositoryModel.id == flow.git_repo_id)
        )
    ).scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        return

    stale_seconds = repo.sync_stale_seconds
    now = datetime.now(UTC)
    needs_sync = (
        stale_seconds == 0
        or flow.last_synced_at is None
        or (now - flow.last_synced_at).total_seconds() > stale_seconds
    )
    if not needs_sync:
        return

    logger.info(
        "on_run_freshness_sync",
        extra={"flow_id": str(flow.id), "stale_seconds": stale_seconds},
    )
    await sync_flow_from_git(
        db,
        flow_id=flow.id,
        conflict_policy="reject_dirty",
        force=False,
        trigger_source="on_run",
        requested_by=requested_by,
    )
