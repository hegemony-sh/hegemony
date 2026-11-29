# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass


class ConfigExchangeError(Exception):
    """Base error for configuration exchange primitives."""


@dataclass(slots=True, frozen=True)
class StaleRemoteContext:
    base_sha: str
    remote_head: str
    branch: str
    intersecting_paths: tuple[str, ...] = ()


class StaleRemoteError(ConfigExchangeError):
    def __init__(
        self,
        *,
        base_sha: str,
        remote_head: str,
        branch: str,
        intersecting_paths: tuple[str, ...] = (),
    ) -> None:
        self.context = StaleRemoteContext(
            base_sha=base_sha,
            remote_head=remote_head,
            branch=branch,
            intersecting_paths=intersecting_paths,
        )
        detail = (
            f"Remote HEAD ({remote_head[:8]}) advanced beyond base SHA ({base_sha[:8]}) "
            f"for branch '{branch}'."
        )
        if intersecting_paths:
            detail += " Intersecting planned paths: " + ", ".join(intersecting_paths)
        super().__init__(detail)


class UnsafePathError(ConfigExchangeError):
    """Raised when a manifest-relative path is unsafe."""


class LayoutPathError(ConfigExchangeError):
    """Raised when a layout owner path is malformed."""


class GitTransportError(ConfigExchangeError):
    """Base for typed errors raised by the shared git transport layer.

    Note: auth/network/branch-not-found errors are already classified by
    `apps/api/services/git_ops.py` (`GitAuthError`, `GitNetworkError`,
    `GitBranchNotFoundError`) and propagate naturally; the transport layer only
    adds the push-conflict case which git_ops does not classify.
    """


class GitPushConflictError(GitTransportError):
    """Raised when a push is rejected as non-fast-forward / fetch-first."""
