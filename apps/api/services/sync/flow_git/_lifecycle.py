# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared scaffolding for flow_git pull/push/export orchestrators.

These three operations all (a) resolve a linked flow + repo + git path,
(b) emit paired ``<event>_started`` / ``<event>_completed`` structured
logs around their work, and (c) record final status + duration_ms.
This module owns those shared concerns so the operation modules can
focus on their own work.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import SyncMode

from ....models import (
    FlowDefinition as FlowDefinitionModel,
    GitRepository as GitRepositoryModel,
    GitSyncHistory,
)


@dataclass(slots=True)
class LinkedFlowTarget:
    flow: FlowDefinitionModel
    repo: GitRepositoryModel
    git_branch: str
    git_path: str


async def load_linked_flow_target(
    db: AsyncSession,
    flow_id: UUID,
    *,
    reject_readonly: bool = False,
    with_for_update: bool = True,
) -> LinkedFlowTarget:
    """Load a flow + its git repo for an operation that requires git linkage.

    Raises HTTPException for missing/unlinked/detached flows so callers
    don't repeat the same validation block.
    """
    stmt = select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id)
    if with_for_update:
        stmt = stmt.with_for_update()
    flow = (await db.execute(stmt)).scalar_one_or_none()
    if not flow or flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow not found")
    if not flow.git_repo_id:
        raise HTTPException(status_code=400, detail="Flow is not linked to a Git repository")
    if flow.sync_mode == SyncMode.DETACHED:
        raise HTTPException(status_code=400, detail="Flow is detached from Git")
    if reject_readonly and flow.sync_mode == SyncMode.READONLY:
        raise HTTPException(status_code=400, detail="Flow is readonly — push not allowed")

    repo = (
        await db.execute(
            select(GitRepositoryModel).where(GitRepositoryModel.id == flow.git_repo_id)
        )
    ).scalar_one_or_none()
    if not repo or repo.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Git repository not found")

    git_path = flow.git_path
    if not git_path:
        raise HTTPException(status_code=400, detail="Flow has no git_path configured")

    return LinkedFlowTarget(
        flow=flow,
        repo=repo,
        git_branch=flow.git_branch or repo.branch,
        git_path=git_path,
    )


@asynccontextmanager
async def log_operation_lifecycle(
    logger: logging.Logger,
    *,
    event: str,
    history: GitSyncHistory,
    extras: dict[str, Any],
) -> AsyncIterator[None]:
    """Emit paired ``<event>_started`` / ``<event>_completed`` logs.

    ``extras`` is the immutable per-operation context dict; the
    completion log enriches it with the final status, duration_ms,
    result_sha, and changes_summary read from ``history``.
    """
    started_at_monotonic = time.monotonic()
    logger.info(f"{event}_started", extra=extras)
    try:
        yield
    except Exception:
        logger.exception(
            f"{event}_failed",
            extra={
                **extras,
                "status": history.status,
                "duration_ms": int((time.monotonic() - started_at_monotonic) * 1000),
                "result_sha": history.result_sha,
                "changes_summary": history.changes_json,
            },
        )
        raise
    else:
        logger.info(
            f"{event}_completed",
            extra={
                **extras,
                "status": history.status,
                "duration_ms": int((time.monotonic() - started_at_monotonic) * 1000),
                "result_sha": history.result_sha,
                "changes_summary": history.changes_json,
            },
        )
