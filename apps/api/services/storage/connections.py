# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-repository storage connection resolution.

The single entry point is :func:`resolve_repository_connection`: it dispatches
to the repository kind's registered resolver and normalizes every failure into
:class:`StorageConnectionError` with a tenant-safe message. Callers on request
paths map that error to HTTP 503 (or a failed test-connection outcome).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select

from packages.core.settings import get_settings
from packages.core.templates.resolver import TemplateResolver
from packages.core.tenancy import is_default_org

from ...models import Organization
from ..secret_clients import get_backend_clients
from ..shared_org import SHARED_SECRET_SCOPE_ALWAYS, resolve_shared_org
from .registry import get_storage_kind

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ...models import FileRepository

logger = logging.getLogger(__name__)


class StorageConnectionError(Exception):
    """A repository's storage connection could not be resolved.

    The message carries the repository name and exception class name only —
    never refs, secret paths, or resolved values. Tenants reading through the
    shared org see these messages, and the owning org's secret layout must not
    leak to them.
    """

    def __init__(self, message: str, *, error_kind: str = "auth") -> None:
        super().__init__(message)
        self.error_kind = error_kind


async def build_owning_org_resolver(
    db: AsyncSession, repo: FileRepository, *, timeout: float | None = None
) -> TemplateResolver:
    """Template resolver confined to the repository's OWNING org's namespace.

    The scope comes from ``repo.org_id`` — deliberately not the request's org
    context: a tenant reading through the shared org triggers use of the shared
    org's credentials without ever being able to address another namespace,
    matching the worker's policy for shared flows. ``secrets_backends`` rows
    are platform-global, so the tenant session guard cannot filter them away.

    The shared org's namespace is admitted on top of the owner's only for the
    shared org's own repositories, or under the legacy
    ``HEGEMONY_SHARED_ORG_SECRET_SCOPE=always``: otherwise a tenant could point
    per-repository credential refs at ``orgs/<shared-slug>/…`` and run the
    shared org's keys (in custom-credential mode, against any bucket).
    """
    return await build_org_scoped_resolver(
        db, repo.org_id, (repo.config or {}).values(), timeout=timeout
    )


async def build_org_scoped_resolver(
    db: AsyncSession, org_id: UUID, refs: Iterable[object], *, timeout: float | None = None
) -> TemplateResolver:
    """Template resolver confined to organization ``org_id``'s secret namespace.

    The organization-content resolver every API-side credential reference
    goes through (file repository credentials, registry logins): the shared
    organization's namespace is admitted on top only for the shared
    organization's own rows, or under ``HEGEMONY_SHARED_ORG_SECRET_SCOPE=always``.
    Paths outside ``orgs/`` resolve for the default organization only.

    ``refs`` holds the references the caller will resolve (other values are ignored):
    the resolver reaches only the backends they name. ``timeout`` bounds building
    their clients (see :func:`get_backend_clients`).
    """
    owning_slug = await db.scalar(select(Organization.slug).where(Organization.id == org_id))
    shared_slug: str | None = None
    shared = await resolve_shared_org(db)
    if shared is not None:
        shared_id, slug = shared
        if (
            org_id == shared_id
            or get_settings().shared_org_secret_scope == SHARED_SECRET_SCOPE_ALWAYS
        ):
            shared_slug = slug
    backends = await get_backend_clients(db, refs, timeout=timeout)
    return TemplateResolver(
        backends=backends,
        secret_org_scope=owning_slug,
        secret_shared_org_scope=shared_slug,
        enforce_org_scope=True,
        allow_unscoped_secret_paths=is_default_org(org_id),
    )


async def resolve_repository_connection(db: AsyncSession, repo: FileRepository) -> Any:
    """Resolve ``repo``'s connection via its kind's registered resolver.

    Returns the kind-typed connection object (``S3Connection`` for ``s3``).

    Raises:
        StorageConnectionError: If the kind is unregistered or resolution
            fails for any reason (message is tenant-safe).
    """
    info = get_storage_kind(repo.kind)
    if info is None:
        raise StorageConnectionError(
            f"File repository '{repo.name}' has unregistered kind '{repo.kind}'",
            error_kind="unknown",
        )
    try:
        return await info.resolve_connection(db, repo)
    except StorageConnectionError:
        raise
    except Exception as exc:
        logger.warning(
            "File repository connection resolution failed",
            extra={
                "action": "resolve_repository_connection",
                "file_repository_id": str(repo.id),
                "error_type": type(exc).__name__,
            },
        )
        raise StorageConnectionError(
            f"File repository '{repo.name}' connection failed ({type(exc).__name__})"
        ) from exc
