# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secrets management endpoints (backend-stored).

This module provides CRUD endpoints for managing secrets that are stored in
configured backends (e.g., OpenBao). The database stores ONLY metadata - secret
values are stored in the configured backend.

Key security principles:
- Secret values are NEVER stored in the database
- Secret values are NEVER returned in API responses
- Secret references are used for configuration, resolved just-in-time by workers
"""

import asyncio
import logging
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.core.tenancy import is_default_org

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Secret as SecretModel, SecretBackend as SecretBackendModel
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    DiscoveredSecretItem,
    DiscoveredSecretsResponse,
    ErrorDetail,
    SecretCreate,
    SecretRead,
    SecretUpdate,
)
from ..services.secret_backend_validation import (
    SecretBackendValidationError,
    is_foreign_org_secret_namespace,
    is_unscoped_secret_folder,
    validate_folder_security,
)
from ..services.secret_clients import (
    get_backend_client_for,
    invalidate_dependent_backend_clients,
    lock_backend_path,
)
from ..tenancy import UNSCOPED, OrgContext, current_org_id
from ..tenancy_orm import is_shared_org_row, org_filter, org_read_filter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/secrets", tags=["secrets"])

# Fields to include in audit log snapshots (never include values)
SECRET_AUDIT_FIELDS = [
    "id",
    "name",
    "description",
    "backend_id",
    "folder",
    "claimed",
]


# ---------------------------------------------------------------------------
# Secret providers (validation schema for UI)
# ---------------------------------------------------------------------------


@router.get(
    "/providers",
    responses=AUTH_ERROR_RESPONSES,
    summary="Get available secret providers",
    description="Returns one secret reference provider per enabled backend scheme. The "
    "UI uses the scheme list to warn about references targeting schemes with no "
    "configured backend. The env() and file() helpers are not listed: they are only "
    "available in platform configuration, never in organization content.",
)
async def get_providers(
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Get available secret providers with validation schemas.

    Returns one provider per enabled dynamic backend, each with its scheme and a
    ``{{ secret('backend://path/key') }}`` example. ``env()``/``file()`` are
    left out because organization content may not use them.
    """
    providers: list[dict] = []

    # Add dynamic backends from database
    result = await db.execute(
        select(SecretBackendModel).where(SecretBackendModel.enabled.is_(True))
    )
    backends = result.scalars().all()

    for backend in backends:
        # Each dynamic backend becomes a provider using {{ secret('...') }}
        escaped_scheme = re.escape(backend.scheme)
        providers.append(
            {
                "scheme": backend.scheme,
                "pattern": rf"^\{{\{{\s*secret\(\s*['\"]({escaped_scheme}://.+)['\"]\s*\)\s*\}}\}}\s*$",
                "pattern_str": f"{{{{ secret('{backend.scheme}://path/to/key') }}}}",
                "description": backend.description or f"Backend: {backend.name}",
                "type": "dynamic",
                "backend_id": str(backend.id),
            }
        )

    return providers


# Bounds for walking a backend's contents during discovery: enough for the platform's
# orgs/{org}/secrets/{subfolder}/{name} convention plus slack, while keeping a huge or
# deeply nested external store from stalling the request.
_DISCOVERY_MAX_DEPTH = 6
_DISCOVERY_MAX_ENTRIES = 500
# Wall-clock budget per backend: the entry caps above don't help when a single list()
# call hangs on a stalled provider, and discovery feeds interactive views.
_DISCOVERY_TIMEOUT_S = 10.0


def _walk_backend_leaves(
    backend_client: Any,
    *,
    max_depth: int = _DISCOVERY_MAX_DEPTH,
    max_entries: int = _DISCOVERY_MAX_ENTRIES,
) -> list[str]:
    """Breadth-first walk of a listable backend client, returning leaf secret paths.

    Runs synchronously (call via ``asyncio.to_thread``). Containers are entries with
    the backend's trailing ``"/"`` marker; only names are listed, values are never read.
    """
    if not hasattr(backend_client, "list"):
        return []

    leaves: list[str] = []
    queue: list[tuple[str, int]] = [("", 0)]
    seen_entries = 0
    while queue:
        path, depth = queue.pop(0)
        for entry in backend_client.list(path):
            seen_entries += 1
            if seen_entries > max_entries:
                logger.warning(
                    "Backend discovery truncated after %d entries (path '%s')",
                    max_entries,
                    path,
                )
                return leaves
            name = str(entry)
            child = f"{path}/{name.rstrip('/')}" if path else name.rstrip("/")
            if name.endswith("/"):
                if depth + 1 <= max_depth:
                    queue.append((child, depth + 1))
            else:
                leaves.append(child)
    return leaves


# Backend paths are managed deployment-wide: ``ix_secrets_backend_folder_unique`` allows
# one managed secret per backend path across ALL orgs, while the session guard scopes ORM
# selects to the active org — so a path another org manages would look free and then
# fail the insert. Both helpers run UNSCOPED explicitly and return only paths or a flag,
# never a row.


@contextmanager
def _unscoped() -> Iterator[None]:
    token = current_org_id.set(UNSCOPED)
    try:
        yield
    finally:
        current_org_id.reset(token)


async def _managed_backend_paths(
    db: AsyncSession, backend_ids: Sequence[UUID]
) -> set[tuple[UUID | None, str]]:
    """Return the ``(backend_id, folder)`` pairs any org manages on these backends."""
    if not backend_ids:
        return set()
    stmt = select(SecretModel.backend_id, SecretModel.folder).where(
        SecretModel.backend_id.in_(backend_ids)
    )
    with _unscoped():
        result = await db.execute(stmt)
        return {(backend_id, folder) for backend_id, folder in result.all()}


async def _backend_path_is_managed(db: AsyncSession, backend_id: UUID, folder: str) -> bool:
    """True when any org's secret already manages ``folder`` on the backend."""
    stmt = select(
        exists().where(SecretModel.backend_id == backend_id, SecretModel.folder == folder)
    )
    with _unscoped():
        return bool(await db.scalar(stmt))


async def discover_unmanaged_backend_secrets(
    db: AsyncSession,
    *,
    org_slug: str | None = None,
    org_is_default: bool = False,
) -> list[tuple[SecretBackendModel, str]]:
    """Find secrets that exist in listable backends but were not created via Hegemony.

    Returns ``(backend, folder)`` pairs for every leaf path in an enabled, listable
    backend that no registered Secret row points at, in any org: a path another org
    manages cannot be claimed, so it is not offered. Best-effort: backends that cannot
    be built or listed are skipped with a log entry.

    When ``org_slug`` is given, leaves under a *different* org's
    ``orgs/<other-slug>/`` prefix are excluded so a tenant never sees another
    organization's secret paths (backends are shared across tenants). Paths
    outside ``orgs/`` belong to the default organization: they are listed
    only with ``org_is_default``, and no other organization sees or claims them.
    Pass ``None`` only from platform-scoped callers that intend a cross-org view.
    """
    backends_result = await db.execute(
        select(SecretBackendModel).where(SecretBackendModel.enabled.is_(True))
    )
    backends = list(backends_result.scalars().all())
    if not backends:
        return []

    managed = await _managed_backend_paths(db, [backend.id for backend in backends])

    discovered: list[tuple[SecretBackendModel, str]] = []
    for backend in backends:
        client = await get_backend_client_for(db, backend)
        if client is None or not hasattr(client, "list"):
            continue
        try:
            leaves = await asyncio.wait_for(
                asyncio.to_thread(_walk_backend_leaves, client),
                timeout=_DISCOVERY_TIMEOUT_S,
            )
        except TimeoutError:
            logger.warning("Backend discovery timed out for '%s'; skipping it", backend.tag)
            continue
        except Exception as e:  # noqa: BLE001 - best-effort, never break discovery
            logger.warning("Backend discovery failed for '%s': %s", backend.tag, e)
            continue
        for folder in leaves:
            if (backend.id, folder) in managed:
                continue
            if org_slug is not None and is_foreign_org_secret_namespace(
                folder, org_slug, org_is_default=org_is_default
            ):
                # Not this organization's path — never surface it (names included).
                continue
            discovered.append((backend, folder))
    return discovered


async def _get_default_backend(db: AsyncSession) -> SecretBackendModel | None:
    """Get the default secrets backend from database."""
    result = await db.execute(
        select(SecretBackendModel)
        .where(
            SecretBackendModel.is_default == True,  # noqa: E712
            SecretBackendModel.enabled.is_(True),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _get_backend_by_id(db: AsyncSession, backend_id: UUID) -> SecretBackendModel | None:
    """Get a secrets backend by ID from database."""
    result = await db.execute(select(SecretBackendModel).where(SecretBackendModel.id == backend_id))
    return result.scalar_one_or_none()


def _secret_to_read(
    secret: SecretModel,
    *,
    backend: SecretBackendModel | None = None,
    keys: list[str] | None = None,
) -> SecretRead:
    """Build SecretRead with computed backend_scheme.

    `SecretRead.model_validate(secret)` cannot populate backend_scheme because it's
    not a model attribute; we compute it from the backend relation/model.
    """
    backend_scheme = None
    if backend is not None:
        backend_scheme = backend.scheme
    elif getattr(secret, "backend", None) is not None and secret.backend is not None:
        backend_scheme = secret.backend.scheme

    return SecretRead(
        id=secret.id,
        org_id=secret.org_id,
        name=secret.name,
        description=secret.description,
        backend_id=secret.backend_id,
        backend_scheme=backend_scheme,
        folder=secret.folder,
        claimed=secret.claimed,
        keys=keys or [],
        created_at=secret.created_at,
        updated_at=secret.updated_at,
        last_rotated_at=secret.last_rotated_at,
        created_by=secret.created_by,
        updated_by=secret.updated_by,
        shared=is_shared_org_row(secret),
    )


def _ensure_backend_enabled(backend: SecretBackendModel) -> None:
    """Ensure a backend is enabled before use."""
    if not backend.enabled:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Secrets backend '{backend.tag}' is disabled. "
                "Enable it in Settings to use this backend."
            ),
        )


def _backend_error_detail(prefix: str, error: Exception, *, limit: int = 300) -> str:
    """Build an HTTP error detail that includes the backend's own message.

    Backend errors often carry the actionable cause (e.g. 1Password's "not sufficient
    permissions for the item update operation") that would otherwise only reach the
    logs. Values are never part of these messages; length is capped to keep responses
    sane if a backend embeds a payload dump.
    """
    message = str(error).strip() or error.__class__.__name__
    if len(message) > limit:
        message = message[:limit] + "…"
    return f"{prefix}: {message}"


def _ensure_backend_writable(backend: SecretBackendModel) -> None:
    """Reject secret create/update/delete against a backend marked read-only.

    Read-only is an admin-set flag on the backend; reads and listing stay allowed.
    """
    if backend.read_only:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Secrets backend '{backend.tag}' is marked read-only: its secrets can be "
                "read and referenced but not created, updated, or deleted here. Unset "
                "read-only in the backend's settings to allow writes."
            ),
        )


def _validate_secret_name(name: str) -> None:
    """Validate a secret name for security.

    Args:
        name: Secret name to validate

    Raises:
        HTTPException: If name contains path traversal or unsafe patterns
    """
    # URL-decode to catch encoded variants like %2e%2e
    decoded_name = unquote(name)

    # Check for null bytes
    if "\x00" in decoded_name:
        raise HTTPException(status_code=400, detail="Invalid secret name: null bytes not allowed")

    # Check for backslashes
    if "\\" in decoded_name:
        raise HTTPException(status_code=400, detail="Invalid secret name: backslashes not allowed")

    # Check for path traversal patterns
    if ".." in decoded_name:
        raise HTTPException(
            status_code=400, detail="Invalid secret name: path traversal not allowed"
        )

    # Check for absolute paths (leading / or \)
    if decoded_name.startswith("/") or decoded_name.startswith("\\"):
        raise HTTPException(
            status_code=400, detail="Invalid secret name: absolute paths not allowed"
        )


def _generate_folder(org_slug: str, name: str) -> str:
    """Generate a folder path for a secret in the active organization.

    Args:
        org_slug: Active organization slug (secret-path-safe by construction)
        name: Secret name (must be pre-validated)

    Returns:
        Folder path like "orgs/<org_slug>/secrets/my-secret"
    """
    # Sanitize name for path (replace spaces, lowercase)
    safe_name = name.lower().replace(" ", "-").replace("/", "-")
    return f"orgs/{org_slug}/secrets/{safe_name}"


def _reject_foreign_org_namespace(folder: str, org: OrgContext) -> None:
    """Reject a folder that is not the active organization's to use.

    Backends are shared across tenants, so a tenant must not write into or
    claim a path it could not resolve at run time: a path under a different
    org's ``orgs/<other-slug>/`` prefix, or a custom folder outside ``orgs/``,
    which belongs to the default organization. The same predicate guards the
    config-exchange / platform-sync import adapter.
    """
    if not is_foreign_org_secret_namespace(
        folder, org.org_slug, org_is_default=is_default_org(org.org_id)
    ):
        return
    if is_unscoped_secret_folder(folder):
        raise HTTPException(
            status_code=422,
            detail=(
                f"Secret folders outside 'orgs/{org.org_slug}/' belong to the default organization"
            ),
        )
    raise HTTPException(
        status_code=422,
        detail="Secret folder belongs to another organization",
    )


def _validate_existing_folder_path(folder: str) -> None:
    """Validate a folder path that must already exist in a backend (claim flow).

    Existing paths were named by the backend, not by Hegemony, so the strict charset
    and depth rules of :func:`_validate_folder_path` don't apply (a 1Password vault may
    legitimately contain spaces). Only the security-critical patterns are rejected.
    """
    try:
        validate_folder_security(folder)
    except SecretBackendValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _validate_folder_path(folder: str) -> None:
    """Validate a user-provided folder path for security.

    Args:
        folder: Folder path to validate

    Raises:
        HTTPException: If folder contains path traversal, absolute paths, or unsafe patterns
    """
    _validate_existing_folder_path(folder)

    # URL-decode to catch encoded variants like %2e%2e
    decoded = unquote(folder)

    # Limit folder depth to prevent abuse (max 6 levels)
    segments = [s for s in decoded.split("/") if s]
    if len(segments) > 6:
        raise HTTPException(
            status_code=400, detail="Invalid folder: maximum 6 path segments allowed"
        )

    # Check for control characters
    import string

    allowed = set(string.ascii_letters + string.digits + "_-/.")
    for char in decoded:
        if char not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid folder: character '{char}' not allowed. Use letters, numbers, underscores, hyphens, dots, and slashes.",
            )


@router.post(
    "",
    response_model=SecretRead,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_secret(
    request: SecretCreate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> SecretRead:
    """Create a new secret.

    The secret value will be stored in the configured backend, and only metadata
    will be stored in the database. The values field is required on create.
    """
    # Validate secret name for security
    _validate_secret_name(request.name)

    # Check for duplicate name within the active org
    result = await db.execute(
        select(SecretModel).where(
            SecretModel.name == request.name,
            org_filter(SecretModel, org),
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Secret with this name already exists")

    # Get backend from DB
    if request.backend_id:
        backend = await _get_backend_by_id(db, request.backend_id)
        if not backend:
            raise HTTPException(status_code=404, detail="Backend not found")
    else:
        backend = await _get_default_backend(db)
        if not backend:
            raise HTTPException(
                status_code=503,
                detail="No default secrets backend configured. Create a backend in Settings > Secrets Backends first.",
            )
    _ensure_backend_enabled(backend)
    if not request.claim_existing:
        # Claiming only registers metadata for data already in the backend, so it stays
        # available on read-only backends.
        _ensure_backend_writable(backend)

    # Use user-provided folder or generate default path
    if request.claim_existing:
        # The model validator guarantees folder is set on claims.
        _validate_existing_folder_path(request.folder or "")
        folder = (request.folder or "").strip("/")
        _reject_foreign_org_namespace(folder, org)
    elif request.folder:
        _validate_folder_path(request.folder)
        folder = request.folder.strip("/")
        _reject_foreign_org_namespace(folder, org)
    else:
        folder = _generate_folder(org.org_slug, request.name)

    # One managed secret per backend path: generated folders case-fold names, so two
    # distinct names may map to the same folder — reject instead of sharing storage.
    # The check spans every org, like the unique index it mirrors.
    if await _backend_path_is_managed(db, backend.id, folder):
        raise HTTPException(
            status_code=400,
            detail="A secret already manages this backend path (possibly in another organization)",
        )

    # Get backend client
    backend_client = await get_backend_client_for(db, backend)
    if backend_client is None:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to initialize secrets backend '{backend.tag}'. Check backend configuration.",
        )
    # Steps write these paths too (apps.api.services.step_secrets): one writer at a time.
    await lock_backend_path(db, backend.id, folder)

    if request.claim_existing:
        # Verify the path holds data (and learn its keys); nothing is written.
        try:
            existing_data = await asyncio.to_thread(backend_client.read, folder)
        except Exception as e:
            logger.exception("Backend read failed for '%s' while claiming", backend.tag)
            raise HTTPException(
                status_code=503,
                detail=_backend_error_detail("Failed to read secret from backend", e),
            ) from e
        if not existing_data:
            raise HTTPException(
                status_code=404,
                detail="No secret data found at this backend path; it cannot be claimed",
            )
        keys = list(existing_data.keys())
    else:
        # Never clobber data Hegemony does not manage: a write to an occupied,
        # unmanaged path would silently overwrite it (and deleting the new secret
        # would destroy it).
        try:
            preexisting_data = await asyncio.to_thread(backend_client.read, folder)
        except Exception as e:
            logger.exception("Backend read failed for '%s' before create", backend.tag)
            raise HTTPException(
                status_code=503,
                detail=_backend_error_detail("Failed to check backend path before write", e),
            ) from e
        if preexisting_data:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"The backend already stores unmanaged data at '{folder}'. "
                    "Claim it from the discovered secrets view, or choose a different "
                    "name/folder."
                ),
            )
        # Write secret to backend
        try:
            await asyncio.to_thread(backend_client.write, folder, request.values)
            logger.info(
                "Backend write completed for '%s' at path: %s (keys: %s)",
                backend.tag,
                folder,
                list(request.values.keys()),
            )
        except Exception as e:
            logger.exception("Backend write failed for '%s'", backend.tag)
            raise HTTPException(
                status_code=503,
                detail=_backend_error_detail("Failed to store secret in backend", e),
            ) from e
        keys = list(request.values.keys())

    # Create DB record (metadata only)
    actor_sub, actor_username = get_actor_info(principal)
    secret = SecretModel(
        id=uuid4(),
        org_id=org.org_id,
        name=request.name,
        description=request.description,
        backend_id=backend.id,
        folder=folder,
        claimed=request.claim_existing,
        created_at=datetime.now(UTC),
        # Claimed values were not written by Hegemony, so their rotation age is unknown.
        last_rotated_at=None if request.claim_existing else datetime.now(UTC),
        created_by=actor_sub,
    )
    db.add(secret)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="secret",
        resource_id=str(secret.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(secret, SECRET_AUDIT_FIELDS),
        extra_details={"keys": keys, "claimed": request.claim_existing},
    )

    try:
        await db.commit()
    except IntegrityError as e:
        # Concurrent create raced past the pre-checks; the unique constraints on
        # name and (backend_id, folder) are the source of truth.
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="A secret with this name or backend path already exists",
        ) from e
    await db.refresh(secret)

    logger.info(
        "Created item: id=%s, name=%s, backend=%s",
        secret.id,
        secret.name,
        backend.tag,
    )

    return _secret_to_read(secret, backend=backend, keys=keys)


@router.get(
    "",
    response_model=list[SecretRead],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_secrets(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> list[SecretRead]:
    """List secrets in the active organization (metadata only, no values).

    Includes the designated shared org's secrets (flagged ``shared``,
    read-only) when the deployment configures one.
    """
    result = await db.execute(
        select(SecretModel)
        .where(org_read_filter(SecretModel, org))
        .options(selectinload(SecretModel.backend))
        .order_by(SecretModel.name)
    )
    secrets = result.scalars().all()
    return [_secret_to_read(s) for s in secrets]


@router.get(
    "/discovered",
    response_model=DiscoveredSecretsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_discovered_secrets(
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> DiscoveredSecretsResponse:
    """List secrets found in listable backends that were not created via Hegemony.

    Only names/paths are enumerated — values are never read. These secrets can be
    referenced from templates but carry no Hegemony metadata. Scoped to the active
    organization: paths under another org's ``orgs/<slug>/`` prefix are excluded,
    and paths outside ``orgs/`` are listed for the default organization only.
    """
    discovered = await discover_unmanaged_backend_secrets(
        db, org_slug=org.org_slug, org_is_default=is_default_org(org.org_id)
    )
    return DiscoveredSecretsResponse(
        items=[
            DiscoveredSecretItem(
                backend_id=backend.id,
                backend_tag=backend.tag,
                backend_scheme=backend.scheme,
                folder=folder,
            )
            for backend, folder in discovered
        ]
    )


@router.get(
    "/{secret_id}",
    response_model=SecretRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_secret(
    secret_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> SecretRead:
    """Get a secret by ID (metadata only, no values).

    The 'keys' field contains the list of key names stored in this secret.
    Actual values are never returned.
    """
    result = await db.execute(
        select(SecretModel).where(SecretModel.id == secret_id, org_read_filter(SecretModel, org))
    )
    secret = result.scalar_one_or_none()
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")

    # Fetch keys from backend (not values - just the key names)
    keys: list[str] = []
    backend: SecretBackendModel | None = None
    if secret.backend_id:
        backend = await _get_backend_by_id(db, secret.backend_id)
        if backend and backend.enabled:
            backend_client = await get_backend_client_for(db, backend)
            if backend_client:
                try:
                    backend_data = await asyncio.to_thread(backend_client.read, secret.folder)
                    if backend_data:
                        keys = list(backend_data.keys())
                except Exception as e:
                    logger.warning(
                        "Failed to fetch key metadata from backend for item %s: %s", secret.id, e
                    )

    return _secret_to_read(secret, backend=backend, keys=keys)


@router.patch(
    "/{secret_id}",
    response_model=SecretRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_secret(
    secret_id: UUID,
    request: SecretUpdate,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> SecretRead:
    """Update a secret.

    If 'values' is provided, the secret will be rotated in the backend
    and last_rotated_at will be updated. 'delete_keys' removes keys from the
    backend data (a secret must keep at least one key).

    Renaming is metadata-only: the backend folder never moves, so existing
    {{ secret('scheme://folder/key') }} references keep resolving. This also keeps
    renames safe for claimed secrets and custom folders, and needs no backend access.

    Uses Pydantic's model_fields_set to distinguish between "field not provided"
    and "field explicitly set to None/empty".
    """
    result = await db.execute(
        select(SecretModel).where(SecretModel.id == secret_id, org_filter(SecretModel, org))
    )
    secret = result.scalar_one_or_none()
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")

    backend: SecretBackendModel | None = None
    if secret.backend_id:
        backend = await _get_backend_by_id(db, secret.backend_id)
        if not backend:
            raise HTTPException(status_code=404, detail="Backend not found")

    # Capture before state for audit
    before_state = entity_to_dict(secret, SECRET_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    # Get which fields were explicitly set in the request
    fields_set = request.model_fields_set

    # Validate that at least one field is being updated
    # (Early check with clear error message before any processing)
    if not fields_set:
        raise HTTPException(
            status_code=400,
            detail=(
                "No fields to update. Provide at least one of: name, description, "
                "values, delete_keys"
            ),
        )

    has_changes = False

    # Update name if explicitly set (metadata-only: the backend folder stays put)
    if "name" in fields_set:
        new_name = request.name
        if new_name is not None and new_name != secret.name:
            # Validate name for security
            _validate_secret_name(new_name)

            # Check for duplicate name within same org (org-scoped uniqueness)
            existing = await db.execute(
                select(SecretModel).where(
                    SecretModel.name == new_name,
                    SecretModel.org_id == secret.org_id,
                )
            )
            if existing.scalar_one_or_none():
                raise HTTPException(status_code=400, detail="Secret with this name already exists")

            secret.name = new_name
            has_changes = True

    # Update description if explicitly set (allows clearing to None)
    if "description" in fields_set:
        secret.description = request.description
        has_changes = True

    # Update/remove values if explicitly set (values merge with existing keys;
    # delete_keys removes keys — the schema guarantees the two sets are disjoint)
    values_provided = "values" in fields_set and request.values is not None
    keys_to_delete = (
        list(request.delete_keys) if "delete_keys" in fields_set and request.delete_keys else []
    )
    if values_provided or keys_to_delete:
        if values_provided and not request.values:
            raise HTTPException(status_code=400, detail="values must not be empty")
        # Get the backend client for this secret. Only value updates touch the
        # backend, so only they require an enabled, writable one.
        backend_client = None
        if backend:
            _ensure_backend_enabled(backend)
            _ensure_backend_writable(backend)
            backend_client = await get_backend_client_for(db, backend)
            # Read, merge and write under the path's lock: steps write these paths too.
            await lock_backend_path(db, backend.id, secret.folder)
        if backend_client is None:
            backend_name = (
                backend.tag if backend is not None else str(secret.backend_id or "unknown")
            )
            logger.error(
                "Backend '%s' not configured; cannot update item '%s'.",
                backend_name,
                secret.name,
            )
            raise HTTPException(
                status_code=503,
                detail=f"Secrets backend '{backend_name}' not configured; secret cannot be updated.",
            )

        try:
            # Read existing values, merge the new ones, then drop deleted keys
            existing_values = await asyncio.to_thread(backend_client.read, secret.folder) or {}
        except Exception as e:
            logger.error(
                "Backend read failed for '%s': %s",
                backend.tag if backend is not None else secret.backend_id,
                e,
            )
            raise HTTPException(
                status_code=503,
                detail=_backend_error_detail("Failed to read secret from backend", e),
            ) from e

        missing = [key for key in keys_to_delete if key not in existing_values]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot delete keys not present in the secret: {', '.join(sorted(missing))}",
            )
        merged_values = {**existing_values, **(request.values or {})}
        for key in keys_to_delete:
            merged_values.pop(key, None)
        if not merged_values:
            raise HTTPException(
                status_code=400,
                detail="Cannot remove all keys from a secret; delete the secret instead",
            )

        try:
            await asyncio.to_thread(backend_client.write, secret.folder, merged_values)
            if values_provided:
                secret.last_rotated_at = datetime.now(UTC)
            has_changes = True
            if backend is not None:
                await invalidate_dependent_backend_clients(db, backend, secret.folder)
            logger.info(
                "Backend update completed for '%s' at path: %s (keys: %s, deleted: %s)",
                backend.tag if backend is not None else secret.backend_id,
                secret.folder,
                list((request.values or {}).keys()),
                keys_to_delete,
            )
        except Exception as e:
            logger.error(
                "Backend update failed for '%s': %s",
                backend.tag if backend is not None else secret.backend_id,
                e,
            )
            raise HTTPException(
                status_code=503,
                detail=_backend_error_detail("Failed to update secret in backend", e),
            ) from e

    # Only update timestamp if there were actual changes
    if has_changes:
        secret.updated_at = datetime.now(UTC)
        secret.updated_by = actor_sub

    # Recorded whether or not anything changed: an update that touched
    # nothing is still an access to the secret worth a trace.
    #
    # ``has_changes`` says a field was *present* in the request, not that its
    # value differs, so a PATCH repeating the current description would set it.
    # ``no_changes`` has to agree with the snapshots the entry carries, or the
    # record contradicts itself; the stored values never appear in either, so
    # a value-only edit is reported by ``values_updated``.
    after_state = entity_to_dict(secret, SECRET_AUDIT_FIELDS)
    no_changes = before_state == after_state and not values_provided and not keys_to_delete
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="secret",
        resource_id=str(secret.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=after_state,
        extra_details={
            "values_updated": values_provided,
            "keys_updated": list(request.values.keys()) if request.values else [],
            "keys_deleted": keys_to_delete,
            "no_changes": no_changes,
        },
        entity=secret,
    )

    await db.commit()
    await db.refresh(secret)

    logger.info(
        "Record updated: id=%s, name=%s, values_updated=%s, keys_updated=%s, keys_deleted=%s",
        secret.id,
        secret.name,
        values_provided,
        list(request.values.keys()) if request.values else [],
        keys_to_delete,
    )

    return _secret_to_read(secret, backend=backend)


@router.delete(
    "/{secret_id}",
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_secret(
    secret_id: UUID,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a secret.

    For secrets Hegemony created, this deletes both the database record and the
    secret data from the backend. For *claimed* secrets — pre-existing backend data
    merely registered via the claim flow — only the metadata is removed (an
    "unclaim"): Hegemony never destroys data it did not create, and unclaiming
    stays possible on read-only or disabled backends.
    """
    result = await db.execute(
        select(SecretModel).where(SecretModel.id == secret_id, org_filter(SecretModel, org))
    )
    secret = result.scalar_one_or_none()
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")

    backend: SecretBackendModel | None = None
    if secret.backend_id:
        backend = await _get_backend_by_id(db, secret.backend_id)
        if not backend:
            raise HTTPException(status_code=404, detail="Backend not found")
        if not secret.claimed:
            # Metadata-only deletes never touch the backend, so claimed secrets skip
            # the enabled/writable gates (mirroring claim creation on read-only backends).
            _ensure_backend_enabled(backend)
            _ensure_backend_writable(backend)

    # Capture state for audit before deletion
    before_state = entity_to_dict(secret, SECRET_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    # Delete from backend (if configured) - use the secret's backend
    backend_data_deleted = False
    if secret.claimed:
        # Semgrep FP: logs backend scheme/type, secret name, or error text — never secret values.
        logger.info(  # nosemgrep
            "Secret '%s' was claimed; leaving backend data at '%s' untouched",
            secret.name,
            secret.folder,
        )
    else:
        backend_client = None
        if backend:
            backend_client = await get_backend_client_for(db, backend)
            await lock_backend_path(db, backend.id, secret.folder)
        if backend_client is not None:
            try:
                await asyncio.to_thread(backend_client.delete, secret.folder)
                backend_data_deleted = True
                logger.info("Backend delete completed at path: %s", secret.folder)
            except Exception as e:
                logger.warning("Backend delete failed (continuing): %s", e)
                # Continue with DB deletion even if backend delete fails
        else:
            logger.warning("Backend not configured. Only deleting DB record for '%s'.", secret.name)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="delete",
        outcome="success",
        resource_type="secret",
        resource_id=str(secret.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        extra_details={"claimed": secret.claimed, "backend_data_deleted": backend_data_deleted},
    )

    logger.info(
        "Record deleted: id=%s, name=%s, claimed=%s, backend_data_deleted=%s",
        secret.id,
        secret.name,
        secret.claimed,
        backend_data_deleted,
    )

    await db.delete(secret)
    await db.commit()

    return {
        "status": "deleted",
        "id": str(secret_id),
        "backend_data_deleted": backend_data_deleted,
    }


@router.post(
    "/{secret_id}/duplicate",
    response_model=ErrorDetail,
    status_code=501,
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {
            "description": (
                "Compatibility response schema. Current implementation returns 501 "
                "for this operation."
            )
        },
        501: {"description": "Not Implemented - Secret duplication is not supported"},
    },
)
async def duplicate_secret(
    secret_id: UUID,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> ErrorDetail:
    """Duplicate a secret.

    This operation is intentionally not supported because secret values are not
    copied from the backend. Creating a "duplicate" without a value is misleading:
    callers should instead create a new secret and set its value explicitly.
    """
    # Verify the secret exists first
    result = await db.execute(
        select(SecretModel).where(SecretModel.id == secret_id, org_filter(SecretModel, org))
    )
    secret = result.scalar_one_or_none()
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")

    # NOTE: We do not create a metadata-only duplicate here, as that would result
    # in a secret that appears usable but has no value stored in the backend. Instead,
    # we fail explicitly so callers know they must create a new secret and set
    # its value.
    logger.info(
        "Duplicate operation not supported: source_id=%s, reason=%s",
        secret_id,
        "secret_duplication_without_value_copy_disabled",
    )
    return ErrorDetail(
        detail=(
            "Secret duplication is not supported because values are not copied "
            "from the backend. Please create a new secret and set its value explicitly."
        )
    )
