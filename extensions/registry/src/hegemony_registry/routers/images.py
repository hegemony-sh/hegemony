# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Container Images: the platform registry's namespaces, repositories and tags.

What a step may do with the registry is decided by the token endpoint
(``registry.py``); what a person sees and deletes is decided here. A caller
sees three namespaces at most: the active organization's (``orgs/<slug>``),
the shared organization's and ``global``. Deleting inside the organization's
namespace is the organization admin's (``image:manage``); the ``global``
namespace belongs to platform admins, through routes under ``/platform``
(``image:manage_global``), where the ``admin`` policy means the realm role
rather than an organization membership.

Repository names carry slashes, so they travel as query parameters: the
permission registry matches a path parameter up to the next slash only.

The answers carry what the extension's pages (described as data, see
:mod:`hegemony_registry.pages`) need to decide which buttons to show: whether
the caller may manage the namespace, and which namespace a repository or a
tag is in.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit import emit_audit_log, get_actor_info
from apps.api.auth import CurrentOrg, CurrentPrincipal, effective_org_roles
from apps.api.db import get_db
from apps.api.models import Organization
from apps.api.schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from packages.core.enums import AuditAction, AuditOutcome
from packages.core.settings import get_settings

from ..permissions import CONTAINER_IMAGE
from ..services.container_images import (
    ImageTag,
    RegistryBackendError,
    RegistryBackendUnavailable,
    RepositorySummary,
    ZotClient,
)
from ..services.registry_tokens import (
    _NAME_RE,
    GLOBAL_NAMESPACE,
    ORG_NAMESPACE_ROOT,
    RegistryTokenKeyError,
    looks_like_host,
    org_namespace,
    signer_for,
)
from ..settings import registry_settings
from .registry import shared_org_slug

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/images", tags=["images"])
# Platform admins' routes: outside the org-classified prefix on purpose, so
# the "admin" policy is the realm role, never an organization admin's.
platform_router = APIRouter(prefix="/platform/images", tags=["images"])

_REGISTRY_ERRORS = {
    404: {"description": "Not Found", "model": ErrorDetail},
    502: {"description": "The registry answered with an error", "model": ErrorDetail},
    503: {"description": "The registry is not reachable", "model": ErrorDetail},
    **AUTH_ERROR_RESPONSES,
}


# ---------------------------------------------------------------------------
# Response shapes
# ---------------------------------------------------------------------------


class ImageNamespace(BaseModel):
    """A repository prefix the caller may look into."""

    namespace: str = Field(description="Repository prefix: `orgs/<slug>` or `global`.")
    kind: str = Field(description="`organization` (the active one), `shared` or `global`.")
    label: str = Field(description="Display name: the organization's name, or Global.")
    repository_count: int
    size_bytes: int = Field(description="Sum of the repositories' sizes as zot counts them.")
    can_manage: bool = Field(
        description=(
            "Whether the caller may delete here: an organization admin in the active "
            "organization's namespace, a platform admin in `global`. The shared "
            "organization's images are managed from within that organization."
        )
    )


class ImageNamespaces(BaseModel):
    """The namespaces the caller sees."""

    registry_host: str = Field(description="Host name image references use for the registry.")
    namespaces: list[ImageNamespace]


class ImageOrigin(BaseModel):
    """Where an image came from, read from its path."""

    kind: str = Field(description="`cache` (a copy of an upstream image) or `image`.")
    upstream: str | None = Field(
        default=None,
        description="For a cached copy, the upstream repository it was copied from.",
    )


class ImageRepository(BaseModel):
    """A repository in a namespace listing."""

    name: str = Field(description="Full repository name, namespace included.")
    namespace: str
    path: str = Field(description="The name within its namespace.")
    origin: ImageOrigin
    tag_count: int
    size_bytes: int | None
    last_updated: datetime | None
    pull_count: int


class ImageRepositories(BaseModel):
    """One namespace's repositories, with the namespace itself."""

    namespace: str
    kind: str = Field(description="`organization` (the active one), `shared` or `global`.")
    label: str
    can_manage: bool = Field(description="Whether the caller may import into the namespace.")
    items: list[ImageRepository]


class ImageTagInfo(BaseModel):
    """One tag of a repository."""

    repository: str = Field(description="Full repository name, namespace included.")
    namespace: str
    can_manage: bool = Field(description="Whether the caller may delete or download the tag.")
    tag: str
    digest: str
    media_type: str | None
    size_bytes: int | None
    platforms: list[str]
    pushed_at: datetime | None
    last_pulled_at: datetime | None
    pull_count: int
    is_cache_key: bool = Field(
        description="The cache's key tag, named after the upstream digest (`sha256_…`)."
    )


class ImageRepositoryDetail(BaseModel):
    """A repository with its tags."""

    name: str
    namespace: str
    path: str
    origin: ImageOrigin
    size_bytes: int | None
    last_updated: datetime | None
    pull_count: int
    can_manage: bool
    tags: list[ImageTagInfo]


class ImageNamespaceUsage(BaseModel):
    """One namespace's share of the registry's store."""

    namespace: str
    kind: str = Field(description="`organization`, `shared`, `global` or `other`.")
    label: str
    repository_count: int
    size_bytes: int


# ---------------------------------------------------------------------------
# Names and namespaces
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Namespace:
    """A namespace as seen from the active organization."""

    namespace: str
    kind: str
    label: str
    can_manage: bool


def split_namespace(name: str) -> tuple[str, str] | None:
    """``(namespace, path)`` of a repository name, None when it is in no namespace."""
    parts = name.split("/")
    if parts[0] == GLOBAL_NAMESPACE and len(parts) >= 2:
        return GLOBAL_NAMESPACE, "/".join(parts[1:])
    if parts[0] == ORG_NAMESPACE_ROOT and len(parts) >= 3:
        return f"{ORG_NAMESPACE_ROOT}/{parts[1]}", "/".join(parts[2:])
    return None


def origin_of(path: str) -> ImageOrigin:
    """Where an image under a namespace came from, read from its path."""
    host, separator, rest = path.partition("/")
    if separator and rest and looks_like_host(host):
        # A registry port is written as host_5000 in the path (names take no colon).
        upstream_host = host
        base, underscore, port = host.rpartition("_")
        if underscore and port.isdigit():
            upstream_host = f"{base}:{port}"
        return ImageOrigin(kind="cache", upstream=f"{upstream_host}/{rest}")
    return ImageOrigin(kind="image")


def backend_client() -> ZotClient:
    """zot, with the tokens the API signs for itself (a test seam)."""
    settings = registry_settings()
    try:
        signer = signer_for(settings.token_key)
    except RegistryTokenKeyError as exc:
        logger.error("Platform registry: no token signing key; set HEGEMONY_REGISTRY_TOKEN_KEY")
        raise HTTPException(
            status_code=503, detail="The registry's token signing key is not set up"
        ) from exc
    return ZotClient(settings.zot_url, signer=signer)


def _valid_name(name: str) -> str:
    name = name.strip().strip("/")
    if not name or len(name) > 255 or not _NAME_RE.match(name) or split_namespace(name) is None:
        raise HTTPException(status_code=404, detail="No such repository")
    return name


async def _visible_namespaces(
    db: AsyncSession, org: CurrentOrg, principal: CurrentPrincipal
) -> list[Namespace]:
    """The namespaces the caller sees from the active organization, in display order."""
    roles = effective_org_roles(principal, org)
    found = [
        Namespace(
            namespace=org_namespace(org.org_slug),
            kind="organization",
            label=org.org_name,
            can_manage="admin" in roles,
        )
    ]
    shared = await shared_org_slug(db)
    if shared and shared != org.org_slug:
        shared_name = await db.scalar(select(Organization.name).where(Organization.slug == shared))
        found.append(
            Namespace(
                namespace=org_namespace(shared),
                kind="shared",
                label=shared_name or shared,
                can_manage=False,
            )
        )
    found.append(
        Namespace(
            namespace=GLOBAL_NAMESPACE,
            kind="global",
            label="Global",
            can_manage=org.is_platform_admin,
        )
    )
    return found


def _namespace_or_403(namespaces: list[Namespace], namespace: str) -> Namespace:
    for candidate in namespaces:
        if candidate.namespace == namespace:
            return candidate
    raise HTTPException(
        status_code=403, detail="That namespace is not visible from the active organization"
    )


def _repositories_under(
    repositories: list[RepositorySummary], namespace: str
) -> list[RepositorySummary]:
    prefix = f"{namespace}/"
    return [repo for repo in repositories if repo.name.startswith(prefix) and repo.has_images]


def _to_repository(summary: RepositorySummary, namespace: str, tag_count: int) -> ImageRepository:
    path = summary.name[len(namespace) + 1 :]
    return ImageRepository(
        name=summary.name,
        namespace=namespace,
        path=path,
        origin=origin_of(path),
        tag_count=tag_count,
        size_bytes=summary.size_bytes,
        last_updated=summary.last_updated,
        pull_count=summary.pull_count,
    )


def _to_tag(tag: ImageTag, repository: str, namespace: Namespace) -> ImageTagInfo:
    return ImageTagInfo(
        repository=repository,
        namespace=namespace.namespace,
        can_manage=namespace.can_manage,
        tag=tag.tag,
        digest=tag.digest,
        media_type=tag.media_type,
        size_bytes=tag.size_bytes,
        platforms=tag.platforms,
        pushed_at=tag.pushed_at,
        last_pulled_at=tag.last_pulled_at,
        pull_count=tag.pull_count,
        is_cache_key=tag.is_cache_key,
    )


async def _list_or_raise(client: ZotClient) -> list[RepositorySummary]:
    try:
        return await client.list_repositories()
    except RegistryBackendUnavailable as exc:
        raise _unavailable(exc) from exc
    except RegistryBackendError as exc:
        raise _bad_gateway(exc) from exc


def _unavailable(exc: Exception) -> HTTPException:
    logger.warning("Platform registry not reachable: %s", exc)
    return HTTPException(status_code=503, detail="The platform registry is not reachable")


def _bad_gateway(exc: Exception) -> HTTPException:
    logger.warning("Platform registry answered with an error: %s", exc)
    return HTTPException(
        status_code=502, detail=f"The platform registry answered with an error: {exc}"
    )


# ---------------------------------------------------------------------------
# Reading, from the active organization
# ---------------------------------------------------------------------------


@router.get("/namespaces", response_model=ImageNamespaces, responses=_REGISTRY_ERRORS)
async def list_image_namespaces(
    org: CurrentOrg, principal: CurrentPrincipal, db: AsyncSession = Depends(get_db)
) -> ImageNamespaces:
    """The namespaces the caller may look into, with their repository counts and sizes."""
    namespaces = await _visible_namespaces(db, org, principal)
    repositories = await _list_or_raise(backend_client())
    answer: list[ImageNamespace] = []
    for namespace in namespaces:
        under = _repositories_under(repositories, namespace.namespace)
        answer.append(
            ImageNamespace(
                namespace=namespace.namespace,
                kind=namespace.kind,
                label=namespace.label,
                repository_count=len(under),
                size_bytes=sum(repo.size_bytes or 0 for repo in under),
                can_manage=namespace.can_manage,
            )
        )
    return ImageNamespaces(registry_host=get_settings().registry_host, namespaces=answer)


@router.get("/repositories", response_model=ImageRepositories, responses=_REGISTRY_ERRORS)
async def list_image_repositories(
    org: CurrentOrg,
    principal: CurrentPrincipal,
    namespace: str = Query(..., max_length=200, description="`orgs/<slug>` or `global`."),
    db: AsyncSession = Depends(get_db),
) -> ImageRepositories:
    """The repositories of one visible namespace, with tag counts and sizes."""
    namespaces = await _visible_namespaces(db, org, principal)
    chosen = _namespace_or_403(namespaces, namespace.strip().strip("/"))
    client = backend_client()
    under = _repositories_under(await _list_or_raise(client), chosen.namespace)
    try:
        counts = await client.tag_counts([repo.name for repo in under])
    except RegistryBackendUnavailable as exc:
        raise _unavailable(exc) from exc
    except RegistryBackendError as exc:
        raise _bad_gateway(exc) from exc
    return ImageRepositories(
        namespace=chosen.namespace,
        kind=chosen.kind,
        label=chosen.label,
        can_manage=chosen.can_manage,
        items=[
            _to_repository(repo, chosen.namespace, counts.get(repo.name, 0))
            for repo in sorted(under, key=lambda repo: repo.name)
        ],
    )


@router.get("/repository", response_model=ImageRepositoryDetail, responses=_REGISTRY_ERRORS)
async def get_image_repository(
    org: CurrentOrg,
    principal: CurrentPrincipal,
    name: str = Query(..., max_length=512, description="Full repository name."),
    db: AsyncSession = Depends(get_db),
) -> ImageRepositoryDetail:
    """One repository with its tags, digests, sizes and pull statistics."""
    name = _valid_name(name)
    namespace, path = split_namespace(name) or ("", name)
    chosen = _namespace_or_403(await _visible_namespaces(db, org, principal), namespace)
    try:
        detail = await backend_client().repository(name)
    except RegistryBackendUnavailable as exc:
        raise _unavailable(exc) from exc
    except RegistryBackendError as exc:
        raise _bad_gateway(exc) from exc
    if detail is None or not detail.tags:
        raise HTTPException(status_code=404, detail="No such repository")
    return ImageRepositoryDetail(
        name=name,
        namespace=namespace,
        path=path,
        origin=origin_of(path),
        size_bytes=detail.size_bytes,
        last_updated=detail.last_updated,
        pull_count=detail.pull_count,
        can_manage=chosen.can_manage,
        tags=[_to_tag(tag, name, chosen) for tag in detail.tags],
    )


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


async def _delete_repository(
    db: AsyncSession, principal: CurrentPrincipal, name: str, org_id
) -> None:
    client = backend_client()
    try:
        detail = await client.repository(name)
        if detail is None or not detail.tags:
            raise HTTPException(status_code=404, detail="No such repository")
        # Deleting by digest removes the manifest with every tag that points at
        # it; the repository is gone once no manifest is left. Nothing removed
        # (a concurrent delete got there first) is a 404, as for a tag.
        removed = False
        for digest in sorted({tag.digest for tag in detail.tags}):
            removed = await client.delete_reference(name, digest) or removed
        if not removed:
            raise HTTPException(status_code=404, detail="No such repository")
    except RegistryBackendUnavailable as exc:
        raise _unavailable(exc) from exc
    except RegistryBackendError as exc:
        raise _bad_gateway(exc) from exc
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE,
        resource_id=name,
        resource_name=name,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={
            "repository": name,
            "tags": [tag.tag for tag in detail.tags],
            "size_bytes": detail.size_bytes,
        },
        org_id=org_id,
    )
    await db.commit()


async def _delete_tag(
    db: AsyncSession, principal: CurrentPrincipal, name: str, tag: str, org_id
) -> None:
    client = backend_client()
    try:
        detail = await client.repository(name)
        found = next((entry for entry in (detail.tags if detail else []) if entry.tag == tag), None)
        if found is None:
            raise HTTPException(status_code=404, detail="No such tag")
        if not await client.delete_reference(name, tag):
            raise HTTPException(status_code=404, detail="No such tag")
    except RegistryBackendUnavailable as exc:
        raise _unavailable(exc) from exc
    except RegistryBackendError as exc:
        raise _bad_gateway(exc) from exc
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action=AuditAction.DELETE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE,
        resource_id=name,
        resource_name=f"{name}:{tag}",
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={
            "repository": name,
            "tag": tag,
            "digest": found.digest,
            "size_bytes": found.size_bytes,
        },
        org_id=org_id,
    )
    await db.commit()


def _own_namespace_or_403(org: CurrentOrg, name: str) -> None:
    namespace, _path = split_namespace(name) or ("", name)
    if namespace != org_namespace(org.org_slug):
        if namespace == GLOBAL_NAMESPACE:
            detail = "Global images are managed by platform admins"
        else:
            detail = "Only the active organization's images can be deleted from here"
        raise HTTPException(status_code=403, detail=detail)


def _global_namespace_or_403(name: str) -> None:
    namespace, _path = split_namespace(name) or ("", name)
    if namespace != GLOBAL_NAMESPACE:
        raise HTTPException(
            status_code=403,
            detail="Only global images are deleted from here; an organization's are deleted "
            "from within that organization",
        )


_TAG_QUERY = Query(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


@router.delete(
    "/repository",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_REGISTRY_ERRORS,
)
async def delete_image_repository(
    org: CurrentOrg,
    principal: CurrentPrincipal,
    name: str = Query(..., max_length=512),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a repository of the active organization, every tag of it included."""
    name = _valid_name(name)
    _own_namespace_or_403(org, name)
    await _delete_repository(db, principal, name, org.org_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/repository/tag",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_REGISTRY_ERRORS,
)
async def delete_image_tag(
    org: CurrentOrg,
    principal: CurrentPrincipal,
    name: str = Query(..., max_length=512),
    tag: str = _TAG_QUERY,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete one tag of a repository of the active organization.

    The image stays while another tag points at it; a cached copy keeps its
    key tag (`sha256_…`) until that is deleted too.
    """
    name = _valid_name(name)
    _own_namespace_or_403(org, name)
    await _delete_tag(db, principal, name, tag, org.org_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Platform admins: the global namespace and everyone's usage
# ---------------------------------------------------------------------------


@platform_router.get("/usage", response_model=list[ImageNamespaceUsage], responses=_REGISTRY_ERRORS)
async def list_image_usage(db: AsyncSession = Depends(get_db)) -> list[ImageNamespaceUsage]:
    """Every namespace's repository count and size, for the platform's view of the store."""
    repositories = await _list_or_raise(backend_client())
    rows = (
        await db.execute(
            select(Organization.slug, Organization.name, Organization.is_shared).where(
                Organization.is_active.is_(True)
            )
        )
    ).all()
    organizations = {slug: (name, is_shared) for slug, name, is_shared in rows}
    totals: dict[str, ImageNamespaceUsage] = {}
    for repo in repositories:
        if not repo.has_images:
            continue
        split = split_namespace(repo.name)
        namespace = split[0] if split else repo.name.split("/", 1)[0]
        entry = totals.get(namespace)
        if entry is None:
            if namespace == GLOBAL_NAMESPACE:
                kind, label = "global", "Global"
            elif split and namespace.startswith(f"{ORG_NAMESPACE_ROOT}/"):
                slug = namespace.split("/", 1)[1]
                name, is_shared = organizations.get(slug, (slug, False))
                kind, label = ("shared" if is_shared else "organization"), name
            else:
                kind, label = "other", namespace
            entry = totals[namespace] = ImageNamespaceUsage(
                namespace=namespace, kind=kind, label=label, repository_count=0, size_bytes=0
            )
        entry.repository_count += 1
        entry.size_bytes += repo.size_bytes or 0
    return sorted(totals.values(), key=lambda entry: (entry.kind != "global", entry.namespace))


@platform_router.delete(
    "/repository",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_REGISTRY_ERRORS,
)
async def delete_global_image_repository(
    principal: CurrentPrincipal,
    name: str = Query(..., max_length=512),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a repository of the global namespace, every tag of it included."""
    name = _valid_name(name)
    _global_namespace_or_403(name)
    await _delete_repository(db, principal, name, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@platform_router.delete(
    "/repository/tag",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_REGISTRY_ERRORS,
)
async def delete_global_image_tag(
    principal: CurrentPrincipal,
    name: str = Query(..., max_length=512),
    tag: str = _TAG_QUERY,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete one tag of a repository of the global namespace."""
    name = _valid_name(name)
    _global_namespace_or_403(name)
    await _delete_tag(db, principal, name, tag, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
