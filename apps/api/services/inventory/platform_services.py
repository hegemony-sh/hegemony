# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Core implementation of the inventory ``PlatformServices`` boundary.

Binds the platform's secret resolution, SSRF validation, access-config policy, Git
transport, and scale limits to one provider id/type and one DB session, so providers
(including out-of-tree wheels) never import these app internals directly.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import GitRepository
from apps.api.services.git_ops import GitOperationError, resolve_auth_env
from apps.api.services.sync.transport.git import CacheEntry, get_head_sha, get_transport
from hegemony_inventory_sdk import (
    GitFetcher,
    GitWorkdir,
    InventoryLimits,
    PlatformServices,
    ProviderErrorCode,
)
from packages.core.settings import get_settings

from .errors import InventoryProviderError, ProviderErrorEnvelope
from .token_resolver import resolved_provider_token
from .validation import validate_access_config, validate_provider_url


class _GitFetcher:
    """Resolves a GitRepository + auth + cache into a pinned working tree."""

    def __init__(self, *, db: AsyncSession, provider_id: str, provider_type: str) -> None:
        self._db = db
        self._provider_id = provider_id
        self._provider_type = provider_type

    async def get_workdir(
        self, *, git_repo_id: str, branch: str | None, operation: str
    ) -> GitWorkdir:
        try:
            repo_uuid = UUID(git_repo_id)
        except (ValueError, TypeError):
            repo_uuid = None
        repo = (
            (
                await self._db.execute(
                    select(GitRepository).where(
                        GitRepository.id == repo_uuid, GitRepository.deleted_at.is_(None)
                    )
                )
            ).scalar_one_or_none()
            if repo_uuid is not None
            else None
        )
        if repo is None:
            raise InventoryProviderError(
                ProviderErrorEnvelope(
                    provider_id=self._provider_id,
                    provider_type=self._provider_type,
                    operation=operation,
                    code=ProviderErrorCode.NOT_FOUND,
                    message="Git repository not found",
                )
            )
        try:
            auth_env, cleanup = await resolve_auth_env(repo, self._db)
            try:
                entry = await get_transport().get_or_create_workdir(
                    str(repo.id),
                    repo.url,
                    branch or repo.branch,
                    auth_env=auth_env,
                    allow_insecure=repo.allow_insecure_url,
                )
                return GitWorkdir(path=str(entry.path), head_sha=entry.head_sha)
            finally:
                cleanup()
        except GitOperationError as exc:
            raise InventoryProviderError.from_exception(
                provider_id=self._provider_id,
                provider_type=self._provider_type,
                operation=operation,
                code=ProviderErrorCode.UNAVAILABLE,
                message="Git inventory repository access failed",
                exc=exc,
                retryable=True,
            ) from exc

    @asynccontextmanager
    async def locked_workdir(
        self, *, git_repo_id: str, branch: str | None, operation: str
    ) -> AsyncIterator[GitWorkdir]:
        """Lend a checkout that cannot be replaced while inventory YAML is read.

        Resolve HEAD under the lock: refresh may have replaced the cached tree
        between get_workdir returning and acquisition of its entry lock.
        """
        try:
            entry = await self.get_workdir(
                git_repo_id=git_repo_id, branch=branch, operation=operation
            )
            async with CacheEntry(path=Path(entry.path), head_sha=entry.head_sha).lock():
                head = await get_head_sha(Path(entry.path))
                yield GitWorkdir(path=entry.path, head_sha=head)
        except (GitOperationError, TimeoutError, OSError) as exc:
            raise InventoryProviderError.from_exception(
                provider_id=self._provider_id,
                provider_type=self._provider_type,
                operation=operation,
                code=ProviderErrorCode.UNAVAILABLE,
                message="Git inventory snapshot access failed",
                exc=exc,
                retryable=True,
            ) from exc


class PlatformServicesImpl:
    """Concrete :class:`PlatformServices` bound to a provider and DB session."""

    def __init__(self, *, db: AsyncSession, provider_id: str, provider_type: str) -> None:
        from .schema_cache import SchemaCache

        self.schema_cache = SchemaCache(db)
        self._db = db
        self._provider_id = provider_id
        self._provider_type = provider_type
        settings = get_settings()
        self.limits = InventoryLimits(
            max_provider_pages=settings.inventory_max_provider_pages,
            max_run_targets=settings.inventory_max_run_targets,
            max_preview_devices=settings.inventory_max_preview_devices,
            max_git_files=settings.inventory_max_git_files,
            max_git_file_bytes=settings.inventory_max_git_file_bytes,
        )
        self.git: GitFetcher = _GitFetcher(
            db=db, provider_id=provider_id, provider_type=provider_type
        )

    async def resolve_secret_ref(self, ref: str | None, *, operation: str) -> str | None:
        """Resolve a secret ref via :func:`resolved_provider_token` for the bound provider.

        Returns the resolved token, or ``None`` when ``ref`` is empty; failures
        raise :class:`InventoryProviderError` envelopes tagged with the
        provider id/type and ``operation``.
        """
        async with resolved_provider_token(
            self._db,
            ref,
            provider_id=self._provider_id,
            provider_type=self._provider_type,
            operation=operation,
        ) as token:
            return token

    async def validate_url(self, url: str, *, operation: str) -> str:
        """Check ``url`` against the platform's SSRF allow-lists and return its hostname.

        Delegates to :func:`validate_provider_url` under the bound provider's
        identity.
        """
        return await validate_provider_url(
            url,
            provider_id=self._provider_id,
            provider_type=self._provider_type,
            operation=operation,
        )

    def validate_access_config(
        self,
        access_config: Mapping[str, Any] | None,
        *,
        operation: str,
        allow_raw_literals: bool = False,
    ) -> dict[str, Any]:
        """Validate that scoped access-config refs are protected templates (fail-closed).

        Delegates to the platform-side validator with the bound provider's
        identity and returns the normalized config dict.
        """
        return validate_access_config(
            access_config,
            provider_id=self._provider_id,
            provider_type=self._provider_type,
            operation=operation,
            allow_raw_literals=allow_raw_literals,
        )


def build_platform_services(
    *, db: AsyncSession, provider_id: str, provider_type: str
) -> PlatformServices:
    """Build the platform services bundle for a provider + request DB session."""
    return PlatformServicesImpl(db=db, provider_id=provider_id, provider_type=provider_type)
