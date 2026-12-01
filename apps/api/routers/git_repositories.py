# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Git repository management endpoints.

CRUD operations for git repository configurations plus browse (tree/file)
and test-connection endpoints backed by safe subprocess git operations.
"""

import logging
import shutil
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditOutcome

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal
from ..db import get_db
from ..models import (
    FlowDefinition as FlowDefinitionModel,
    GitRepository as GitRepositoryModel,
    GitSyncHistory,
)
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    GitFileResponse,
    GitRepositoryCreate,
    GitRepositoryRead,
    GitRepositorySyncRequest,
    GitRepositorySyncResponse,
    GitRepositoryUpdate,
    GitSyncHistoryItem,
    GitSyncHistoryListResponse,
    GitTestConnectionResult,
    GitTreeEntry,
    GitTreeResponse,
)
from ..services.git_ops import (
    GitAuthError,
    GitBranchNotFoundError,
    GitFileTooLargeError,
    GitNetworkError,
    GitOperationError,
    GitPathNotFoundError,
    list_tree as git_list_tree,
    read_file_content as git_read_file_content,
    resolve_auth_env,
    shallow_clone,
    validate_git_url,
)
from ..services.secret_backend_validation import is_reference_template
from ..services.sync.flow_git.pull import sync_repo_from_git
from ..services.sync.transport.git import get_cache, get_head_sha
from ..tenancy_orm import is_shared_org_row

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/git-repositories", tags=["git-repositories"])


def _noop_cleanup() -> None:
    """Default cleanup callback when no auth resources were allocated."""

    return None


def _validate_git_path(p: str | None, *, required: bool = False) -> str:
    """Validate and normalize a git path parameter.

    With ``required``, an empty string is refused like a missing one: git
    rejects an empty pathspec, and a flow linked to "" names no file.
    """
    if not p:
        if required:
            raise HTTPException(status_code=400, detail="path is required")
        return ""
    if "\x00" in p:
        raise HTTPException(status_code=400, detail="Invalid path: null bytes not allowed")
    if "\\" in p:
        raise HTTPException(status_code=400, detail="Invalid path: backslashes not allowed")
    if p.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid path: leading slash not allowed")
    if ".." in p.split("/"):
        raise HTTPException(status_code=400, detail="Invalid path: path traversal not allowed")
    if len(p) > 1024:
        raise HTTPException(status_code=400, detail="Invalid path: too long")
    return p


# Fields to include in audit log snapshots
GIT_REPO_AUDIT_FIELDS = [
    "id",
    "name",
    "url",
    "branch",
    "sync_stale_seconds",
]


def _readable_secret_ref(repo: GitRepositoryModel, field: str) -> str | None:
    """Return the stored ref for ``field`` only when it is a reference.

    Credential fields accept ``{{ secret('…') }}`` references only, but a row
    saved earlier may still hold a plaintext value. It keeps working when git
    runs and is never returned; the ``*_set`` flag still reports it.
    """
    value = getattr(repo, field, None) or None
    if value is None or is_reference_template(value):
        return value
    logger.warning(
        "Git repository credential field holds a plaintext value; it is not returned. "
        "Store it as a secret, reference it with {{ secret('…') }} and rotate it.",
        extra={"repo_id": str(repo.id), "field": field},
    )
    return None


def _git_repo_to_read(repo: GitRepositoryModel) -> GitRepositoryRead:
    """Build GitRepositoryRead with secret ref template expressions."""
    auth_set = bool(getattr(repo, "auth_secret_ref", None))
    ssh_set = bool(getattr(repo, "ssh_key_secret_ref", None))
    auth_ref = _readable_secret_ref(repo, "auth_secret_ref")
    ssh_ref = _readable_secret_ref(repo, "ssh_key_secret_ref")
    return GitRepositoryRead(
        id=repo.id,
        name=repo.name,
        url=repo.url,
        branch=repo.branch,
        sync_stale_seconds=repo.sync_stale_seconds,
        allow_insecure_url=bool(getattr(repo, "allow_insecure_url", False)),
        auth_secret_ref=auth_ref,
        ssh_key_secret_ref=ssh_ref,
        auth_secret_ref_set=auth_set,
        ssh_key_secret_ref_set=ssh_set,
        last_connected_at=getattr(repo, "last_connected_at", None),
        created_at=repo.created_at,
        updated_at=getattr(repo, "updated_at", None),
        created_by=getattr(repo, "created_by", None),
        shared=is_shared_org_row(repo),
    )


@router.get("", response_model=list[GitRepositoryRead], responses=AUTH_ERROR_RESPONSES)
async def list_git_repositories(db: AsyncSession = Depends(get_db)) -> list[GitRepositoryRead]:
    """List all active (non-deleted) git repositories."""
    result = await db.execute(
        select(GitRepositoryModel)
        .where(GitRepositoryModel.deleted_at.is_(None))
        .order_by(GitRepositoryModel.name)
    )
    repos = result.scalars().all()
    return [_git_repo_to_read(r) for r in repos]


@router.get(
    "/{repo_id}",
    response_model=GitRepositoryRead,
    responses=AUTH_ERROR_RESPONSES,
    description="Get a git repository configuration by ID.",
)
async def get_git_repository(
    repo_id: UUID, db: AsyncSession = Depends(get_db)
) -> GitRepositoryRead:
    """Get one active (non-deleted) git repository configuration by ID."""
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")
    return _git_repo_to_read(repo)


@router.post("", response_model=GitRepositoryRead, status_code=201, responses=AUTH_ERROR_RESPONSES)
async def create_git_repository(
    request: GitRepositoryCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> GitRepositoryRead:
    """Create a new Git repository configuration."""
    # Check duplicate name (exclude soft-deleted)
    result = await db.execute(
        select(GitRepositoryModel).where(
            GitRepositoryModel.name == request.name, GitRepositoryModel.deleted_at.is_(None)
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Git repository with this name already exists")

    # SSRF / URL validation
    try:
        await validate_git_url(request.url, allow_insecure=request.allow_insecure_url)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    actor_sub, actor_username = get_actor_info(principal)

    repo = GitRepositoryModel(
        id=uuid4(),
        name=request.name,
        url=request.url,
        branch=request.branch,
        auth_secret_ref=request.auth_secret_ref,
        ssh_key_secret_ref=request.ssh_key_secret_ref,
        sync_stale_seconds=request.sync_stale_seconds,
        allow_insecure_url=request.allow_insecure_url,
        created_at=datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(repo)

    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="git_repository",
        resource_id=str(repo.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(repo, GIT_REPO_AUDIT_FIELDS),
    )

    try:
        await db.commit()
        await db.refresh(repo)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Git repository with this name already exists"
        ) from exc

    logger.info(
        "create_git_repository",
        extra={"repo_id": str(repo.id), "repo_name": repo.name},
    )
    return _git_repo_to_read(repo)


@router.patch(
    "/{repo_id}",
    response_model=GitRepositoryRead,
    responses=AUTH_ERROR_RESPONSES,
    description="Update an existing Git repository configuration.",
)
async def update_git_repository(
    repo_id: UUID,
    request: GitRepositoryUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> GitRepositoryRead:
    """Apply a partial update to a git repository configuration.

    Re-runs URL/SSRF validation whenever the URL or the insecure opt-in
    changes, and rejects a merged state that sets both ``auth_secret_ref``
    and ``ssh_key_secret_ref``.
    """
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    before_state = entity_to_dict(repo, GIT_REPO_AUDIT_FIELDS)

    # Check duplicate name if changing
    update_data = request.model_dump(exclude_unset=True)
    if "name" in update_data and update_data["name"] != repo.name:
        existing = await db.execute(
            select(GitRepositoryModel).where(
                GitRepositoryModel.name == update_data["name"],
                GitRepositoryModel.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=409, detail="Git repository with this name already exists"
            )

    # A NOT NULL boolean column: an explicit null (vs an omitted field) would
    # otherwise reach the setattr loop and fail at commit — reject it up front.
    if "allow_insecure_url" in update_data and update_data["allow_insecure_url"] is None:
        raise HTTPException(status_code=400, detail="allow_insecure_url must not be null")

    # SSRF / URL validation whenever the URL or the insecure opt-in changes:
    # turning the opt-in OFF must re-check the existing URL too.
    new_url = update_data.get("url", repo.url)
    new_allow_insecure = update_data.get("allow_insecure_url", repo.allow_insecure_url)
    if new_url != repo.url or new_allow_insecure != repo.allow_insecure_url:
        try:
            await validate_git_url(new_url, allow_insecure=new_allow_insecure)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    actor_sub, actor_username = get_actor_info(principal)

    for field, value in update_data.items():
        setattr(repo, field, value)

    # Server-side check: ensure merged state does not have both auth methods set
    if repo.auth_secret_ref and repo.ssh_key_secret_ref:
        raise HTTPException(
            status_code=422,
            detail="Only one of auth_secret_ref or ssh_key_secret_ref may be set. "
            "Clear one before setting the other.",
        )

    repo.updated_at = datetime.now(UTC)
    repo.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="git_repository",
        resource_id=str(repo.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(repo, GIT_REPO_AUDIT_FIELDS),
    )

    try:
        await db.commit()
        await db.refresh(repo)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Git repository with this name already exists"
        ) from exc

    logger.info(
        "update_git_repository",
        extra={"repo_id": str(repo.id), "repo_name": repo.name},
    )
    return _git_repo_to_read(repo)


@router.delete(
    "/{repo_id}",
    status_code=204,
    responses=AUTH_ERROR_RESPONSES,
    description="Soft delete a Git repository configuration.",
)
async def delete_git_repository(
    repo_id: UUID, principal: CurrentPrincipal, db: AsyncSession = Depends(get_db)
) -> None:
    """Soft-delete a git repository; rejected while active flows still link to it."""
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    # Reject deletion if active flows are still linked
    linked = await db.execute(
        select(FlowDefinitionModel.id)
        .where(
            FlowDefinitionModel.git_repo_id == repo_id,
            FlowDefinitionModel.deleted_at.is_(None),
        )
        .limit(1)
    )
    if linked.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Cannot delete a Git repository while active flows are still linked",
        )

    actor_sub, actor_username = get_actor_info(principal)
    before_state = entity_to_dict(repo, GIT_REPO_AUDIT_FIELDS)

    repo.deleted_at = datetime.now(UTC)
    repo.deleted_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="git_repository",
        resource_id=str(repo.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()
    logger.info("delete_git_repository", extra={"repo_id": str(repo.id)})
    return None


@router.post(
    "/{repo_id}/test-connection",
    response_model=GitTestConnectionResult,
    responses={
        **AUTH_ERROR_RESPONSES,
    },
)
async def test_git_repository_connection(
    repo_id: UUID, principal: CurrentPrincipal, db: AsyncSession = Depends(get_db)
) -> GitTestConnectionResult:
    """Test connectivity and authentication for a git repository."""
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    auth_env: dict[str, str] = {}
    cleanup = _noop_cleanup

    # Resolve auth env
    try:
        auth_env, cleanup = await resolve_auth_env(repo, db=db)
    except Exception as e:
        return GitTestConnectionResult(
            ok=False, checked_branch=repo.branch, head_sha=None, message=str(e), error_kind="auth"
        )
    try:
        # Validate URL and SSRF protections
        try:
            await validate_git_url(repo.url, allow_insecure=repo.allow_insecure_url)
        except (GitOperationError, GitNetworkError) as e:
            return GitTestConnectionResult(
                ok=False,
                checked_branch=repo.branch,
                head_sha=None,
                message=str(e),
                error_kind="invalid_repo",
            )

        # Try shallow clone into tempdir
        tmp = Path(tempfile.mkdtemp(prefix="hegemony_git_test_"))
        try:
            head = await shallow_clone(
                repo.url,
                repo.branch,
                tmp,
                auth_env=auth_env,
                allow_insecure=repo.allow_insecure_url,
            )
            # success - update last_connected_at
            repo.last_connected_at = datetime.now(UTC)
            await db.commit()
            return GitTestConnectionResult(
                ok=True,
                checked_branch=repo.branch,
                head_sha=head.strip(),
                message="ok",
                error_kind=None,
            )
        except GitAuthError as e:
            return GitTestConnectionResult(
                ok=False,
                checked_branch=repo.branch,
                head_sha=None,
                message=str(e),
                error_kind="auth",
            )
        except GitNetworkError as e:
            return GitTestConnectionResult(
                ok=False,
                checked_branch=repo.branch,
                head_sha=None,
                message=str(e),
                error_kind="network",
            )
        except GitBranchNotFoundError as e:
            return GitTestConnectionResult(
                ok=False,
                checked_branch=repo.branch,
                head_sha=None,
                message=str(e),
                error_kind="branch_not_found",
            )
        except Exception as e:
            return GitTestConnectionResult(
                ok=False,
                checked_branch=repo.branch,
                head_sha=None,
                message=str(e),
                error_kind="unknown",
            )
        finally:
            with suppress(Exception):
                shutil.rmtree(tmp)
    finally:
        cleanup()


@router.get(
    "/{repo_id}/tree",
    responses={**AUTH_ERROR_RESPONSES},
    description="Browse the file tree of a configured git repository.",
)
async def get_git_tree(
    repo_id: UUID,
    path: str = Query("", description="Path within repo"),
    branch: str | None = Query(None, description="Branch override"),
    refresh: bool = Query(
        False,
        description=(
            "Fetch the branch from the remote before listing, instead of reusing "
            "a cached clone that may be up to a few minutes old"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> GitTreeResponse:
    """List one directory level of the repository tree from the cached workdir's HEAD.

    ``branch`` overrides the repository's configured branch for this read;
    ``refresh`` fetches from the remote first. Entries are capped at 1000, with
    ``truncated`` flagging the cut.
    """
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    # validate path
    validated_path = _validate_git_path(path)
    use_branch = branch or repo.branch

    # Resolve auth and fetch cached workdir
    cleanup = _noop_cleanup
    try:
        auth_env, cleanup = await resolve_auth_env(repo, db=db)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Auth resolution failed: {e}") from e

    cache = get_cache()
    try:
        entry = await cache.get_or_create_workdir(
            str(repo.id),
            repo.url,
            use_branch,
            auth_env=auth_env,
            allow_insecure=repo.allow_insecure_url,
            refresh=refresh,
        )
    except GitBranchNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Branch not found: {e}") from e
    except GitOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    finally:
        cleanup()

    try:
        # Resolve the commit once and read at it, so the listing and the
        # reported sha agree even if a concurrent refresh moves HEAD meanwhile.
        head_sha = await get_head_sha(Path(entry.path))
        entries = await git_list_tree(Path(entry.path), validated_path, rev=head_sha)
    except GitPathNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Path not found: {e}") from e
    except GitBranchNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Branch not found: {e}") from e
    except GitOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    truncated = False
    if len(entries) > 1000:
        entries = entries[:1000]
        truncated = True

    return GitTreeResponse(
        repo_id=repo.id,
        branch=use_branch,
        head_sha=head_sha,
        path=validated_path,
        entries=[
            GitTreeEntry(
                name=e["name"],
                path=e["path"],
                type=e["type"],
                size_bytes=e.get("size_bytes"),
            )
            for e in entries
        ],
        truncated=truncated,
    )


@router.get(
    "/{repo_id}/file",
    responses={**AUTH_ERROR_RESPONSES},
    description="Read a file from a configured git repository.",
)
async def get_git_file(
    repo_id: UUID,
    path: str = Query(..., description="File path within repo"),
    branch: str | None = Query(None, description="Branch override"),
    db: AsyncSession = Depends(get_db),
) -> GitFileResponse:
    """Read one file from the cached workdir's HEAD.

    Binary content is returned base64-encoded; a file over the read limit is
    rejected with 413. ``branch`` overrides the configured branch.
    """
    result = await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    repo = result.scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    validated_path = _validate_git_path(path, required=True)
    use_branch = branch or repo.branch

    cleanup = _noop_cleanup
    try:
        auth_env, cleanup = await resolve_auth_env(repo, db=db)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Auth resolution failed: {e}") from e

    cache = get_cache()
    try:
        entry = await cache.get_or_create_workdir(
            str(repo.id),
            repo.url,
            use_branch,
            auth_env=auth_env,
            allow_insecure=repo.allow_insecure_url,
        )
    except GitBranchNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Branch not found: {e}") from e
    except GitOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    finally:
        cleanup()

    try:
        # As for the tree: read at one resolved commit and report that commit.
        head_sha = await get_head_sha(Path(entry.path))
        content = await git_read_file_content(Path(entry.path), validated_path, rev=head_sha)
    except GitFileTooLargeError as e:
        raise HTTPException(status_code=413, detail="File too large") from e
    except GitPathNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Path not found: {e}") from e
    except GitBranchNotFoundError as e:
        raise HTTPException(status_code=404, detail=f"Branch not found: {e}") from e
    except GitOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    return GitFileResponse(
        repo_id=repo.id,
        branch=use_branch,
        head_sha=head_sha,
        path=validated_path,
        size_bytes=content["size_bytes"],
        encoding=content["encoding"],
        content=content["content"],
        is_binary=content["is_binary"],
    )


# ============================================================
# Repo-wide Sync + History (Phases 2–4)
# ============================================================


@router.post(
    "/{repo_id}/sync",
    response_model=GitRepositorySyncResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Repository not found"},
        409: {"description": "Conflict — sync already in progress or merge conflict"},
    },
)
async def sync_git_repository(
    repo_id: UUID,
    request: GitRepositorySyncRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> GitRepositorySyncResponse:
    """Pull-sync all linked flows in a git repository."""
    repo = (
        await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    ).scalar_one_or_none()
    if not repo:
        raise HTTPException(status_code=404, detail="Repository not found")
    if repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Repository not found")

    result = await sync_repo_from_git(
        db,
        repo_id=repo_id,
        flow_ids=request.flow_ids,
        conflict_policy=request.conflict_policy,
        force=request.force,
        trigger_source=request.trigger_source,
        requested_by=principal.sub,
        # Saving container host-access options is admin-only; so is pulling
        # them in. Mirrors _ensure_run_container_host_access_authorized.
        allow_host_access=principal.has_role("admin"),
    )
    # Each flow's pull records its own entry; this one is the summary of
    # the repository-wide request, filed under the repository. The outcome
    # follows the same mapping those entries use: a flow whose draft refused
    # an overwrite is a conflict, not a failure, and a summary that called it
    # one would contradict its own children.
    summary = result["summary"]
    if summary.get("failed"):
        summary_outcome = AuditOutcome.FAILURE
    elif summary.get("conflicts"):
        summary_outcome = AuditOutcome.CONFLICT
    else:
        summary_outcome = AuditOutcome.SUCCESS
    await emit_audit_log(
        db,
        "entity.git_pulled",
        "sync",
        summary_outcome,
        "git_repository",
        extra_details={
            "summary": summary,
            "flow_ids": [str(flow_id) for flow_id in (request.flow_ids or [])],
            "conflict_policy": getattr(request.conflict_policy, "value", request.conflict_policy),
            "force": request.force,
            "trigger_source": request.trigger_source,
        },
        entity=repo,
        actor=principal,
    )
    await db.commit()
    return GitRepositorySyncResponse(**result)


@router.get(
    "/{repo_id}/sync-history",
    response_model=GitSyncHistoryListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_repo_git_sync_history(
    repo_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> GitSyncHistoryListResponse:
    """Get sync history for a git repository.

    Soft-deleted repositories keep their sync history and are served here too.
    """
    # The history rows record what this repository did, so they outlive it.
    # Everything that acts on a repository keeps rejecting a deleted one.
    repo = (
        await db.execute(select(GitRepositoryModel).where(GitRepositoryModel.id == repo_id))
    ).scalar_one_or_none()
    if not repo:
        raise HTTPException(status_code=404, detail="Git repository not found")

    result = await db.execute(
        select(GitSyncHistory)
        .where(GitSyncHistory.git_repo_id == repo_id)
        .order_by(GitSyncHistory.started_at.desc().nulls_last())
        .limit(limit)
    )
    items = [GitSyncHistoryItem.model_validate(row) for row in result.scalars().all()]
    return GitSyncHistoryListResponse(items=items)
