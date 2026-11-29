# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from ... import git_ops
from .errors import StaleRemoteError

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class BranchDivergence:
    source_head: str | None
    current_head: str | None
    intersecting_paths: tuple[str, ...]


def check_branch_diverged(
    *,
    source_head: str | None,
    current_head: str | None,
    branch: str,
    intersecting_paths: list[str] | tuple[str, ...] | set[str],
) -> BranchDivergence:
    """Raise stale-remote only when caller-provided intersecting paths are non-empty.

    This helper does not compute path intersections itself; callers must pre-filter and
    pass only intersecting paths. If branch heads differ and that set is non-empty,
    a stale error is raised.
    """
    paths = tuple(sorted({path for path in intersecting_paths if path}))
    divergence = BranchDivergence(
        source_head=source_head,
        current_head=current_head,
        intersecting_paths=paths,
    )

    if source_head and current_head and source_head != current_head and paths:
        raise StaleRemoteError(
            base_sha=source_head,
            remote_head=current_head,
            branch=branch,
            intersecting_paths=paths,
        )
    return divergence


async def check_before_push(
    *,
    repo_url: str,
    branch: str,
    base_sha: str | None,
    owner_kind: str,
    owner_id: uuid.UUID | str,
    force: bool = False,
    auth_env: dict[str, str] | None = None,
    allow_insecure: bool = False,
) -> str | None:
    """Check branch freshness before push.

    `force` is intentionally supported for flow push semantics where callers may opt to
    continue despite a stale remote head. Return value is `str | None` because remote
    head lookup may produce no SHA.
    """
    remote_head = await git_ops.ls_remote_head(
        repo_url, branch, auth_env=auth_env, allow_insecure=allow_insecure
    )
    stale = base_sha is not None and remote_head is not None and remote_head != base_sha
    logger.info(
        "config_exchange_freshness_checked",
        extra={
            "owner_kind": owner_kind,
            "owner_id": str(owner_id),
            "branch": branch,
            "base_sha": base_sha,
            "remote_head": remote_head,
            "force": force,
            "stale": stale,
        },
    )
    if stale and not force:
        # base_sha and remote_head are non-None whenever stale is True.
        assert base_sha is not None
        assert remote_head is not None
        raise StaleRemoteError(base_sha=base_sha, remote_head=remote_head, branch=branch)
    return remote_head
