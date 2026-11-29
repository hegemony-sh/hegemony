# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secret-backend client construction and caching.

Builds live backend clients from ``SecretBackend`` DB rows via the secret-backend
registry, resolving ``{{ env() }}``/``{{ file() }}`` placeholders — and, for tier-1
configs, ``{{ secret('scheme://...') }}`` refs against already-built tier-0 clients.
Clients are cached per backend id with a config fingerprint, so rotation/update flows
must invalidate through :func:`clear_backend_client_cache` /
:func:`invalidate_dependent_backend_clients`.

Lives in services (not a router) because routers, the platform-sync adapters, and
internal jobs all need it; importing a router from a service would be circular.
"""

import json
import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import SecretBackend as SecretBackendModel

logger = logging.getLogger(__name__)

# Module-level cache for backend clients (keyed by backend ID)
# Value is (config fingerprint, backend client)
_cached_backend_clients: dict[str, tuple[str, Any]] = {}


def _backend_cache_fingerprint(backend: SecretBackendModel, *, secrets_dir: str) -> str:
    """Build a stable fingerprint for backend client cache invalidation.

    Includes backend fields that impact client initialization.
    """
    payload = {
        "type": backend.type,
        "config": backend.config or {},
        "scheme": backend.scheme,
        "enabled": backend.enabled,
        "secrets_dir": secrets_dir,
    }
    return json.dumps(payload, sort_keys=True, default=str)


def clear_backend_client_cache(backend_id: UUID | str | None = None) -> None:
    """Clear cached backend clients.

    Args:
        backend_id: Optional specific backend ID to invalidate. If omitted,
            clears all cached backend clients.
    """
    global _cached_backend_clients
    if backend_id is None:
        _cached_backend_clients = {}
        return
    _cached_backend_clients.pop(str(backend_id), None)


def get_backend_client(
    backend: SecretBackendModel,
    *,
    dependency_clients: dict[str, Any] | None = None,
):
    """Get a secrets backend client from a DB model.

    Resolves placeholder references in config and builds a client for any backend type
    recognized by ``is_known_backend_type`` via the secret-backend registry's
    ``build_backend``. Without ``dependency_clients`` only the builtin env/file
    resolvers apply (tier-0 configs); pass the already-built clients of the tier-0
    backends a config's ``{{ secret('scheme://...') }}`` refs target to resolve tier-1
    configs — :func:`get_backend_client_for` assembles that automatically.

    Args:
        backend: SecretBackend model from database
        dependency_clients: ``{scheme: client}`` for resolving secret() refs in config

    Returns:
        Backend client instance or None if not configured properly
    """
    global _cached_backend_clients

    # Return cached backend if available and backend config hasn't changed
    from packages.core import get_settings

    settings = get_settings()
    backend_id_str = str(backend.id)
    cached = _cached_backend_clients.get(backend_id_str)
    current_fingerprint = _backend_cache_fingerprint(
        backend,
        secrets_dir=settings.secrets_dir,
    )
    if cached is not None:
        cached_fingerprint, cached_client = cached
        if cached_fingerprint == current_fingerprint:
            return cached_client
        # Backend config changed - invalidate this entry and recreate client
        _cached_backend_clients.pop(backend_id_str, None)

    try:
        from packages.core.secret_backends.registry import (
            apply_component_overrides,
            build_backend,
            is_known_backend_type,
        )
        from packages.core.templates import TemplateResolver

        if not is_known_backend_type(backend.type):
            logger.warning(
                "Unsupported backend type '%s' for backend '%s'", backend.type, backend.tag
            )
            return None

        # Resolve placeholder references in config. Tier-0 backends resolve with the
        # builtin env/file resolvers alone; tier-1 configs additionally resolve
        # secret() refs against the supplied tier-0 dependency clients.
        config = backend.config or {}
        # Backend configs are platform-admin managed, so env()/file() stay allowed.
        resolver = TemplateResolver(
            backends=dependency_clients or {},
            secrets_dir=settings.secrets_dir,
            allow_env_and_file=True,
        )
        resolved_config = resolver.resolve_value(config)

        config_for_api = apply_component_overrides(backend.type, resolved_config, component="api")

        backend_client = build_backend(backend.type, config_for_api)
        _cached_backend_clients[backend_id_str] = (current_fingerprint, backend_client)
        return backend_client

    except Exception as e:
        logger.error("Backend initialization failed for '%s': %s", backend.tag, e)
        return None


async def get_backend_client_for(db: AsyncSession, backend: SecretBackendModel):
    """Build the backend client, first building any tier-0 backends its config references.

    A backend config may embed ``{{ secret('scheme://path/key') }}`` refs targeting
    bootstrap (env/file-only) backends — e.g. a 1Password token stored in the internal
    the bundled backend. Those tier-0 clients are built first and handed to the
    resolver.

    Args:
        backend: SecretBackend model from database

    Returns:
        Backend client instance or None if not configured properly
    """
    from packages.core.templates import find_secret_ref_schemes

    ref_schemes = find_secret_ref_schemes(backend.config or {})
    if not ref_schemes:
        return get_backend_client(backend)

    result = await db.execute(
        select(SecretBackendModel).where(
            SecretBackendModel.scheme.in_(ref_schemes),
            SecretBackendModel.enabled.is_(True),
        )
    )
    dependency_clients: dict[str, Any] = {}
    for dependency in result.scalars():
        client = get_backend_client(dependency)
        if client is not None:
            dependency_clients[dependency.scheme] = client
    return get_backend_client(backend, dependency_clients=dependency_clients)


async def lock_backend_path(db: AsyncSession, backend_id: UUID, folder: str) -> None:
    """Hold the backend path ``folder`` until the transaction of ``db`` ends.

    Every API code path that reads and then replaces, merges or deletes the
    values at a path takes this first, so two writers of one path (two steps,
    or a step and the Secrets page) run one after the other, also across API
    processes. A step's replacing write deletes the path and then writes it:
    another write between the two would stay behind in a versioned store's
    history. Nothing to hold off PostgreSQL (the tests' SQLite).
    """
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"secret-path:{backend_id}:{folder}"},
    )


def _config_contains_pattern(value: Any, pattern: re.Pattern[str]) -> bool:
    """Whether any string in a nested JSON-compatible value matches ``pattern``."""
    if isinstance(value, str):
        return pattern.search(value) is not None
    if isinstance(value, dict):
        return any(_config_contains_pattern(item, pattern) for item in value.values())
    if isinstance(value, list):
        return any(_config_contains_pattern(item, pattern) for item in value)
    return False


async def invalidate_dependent_backend_clients(
    db: AsyncSession, backend: SecretBackendModel, folder: str
) -> None:
    """Drop cached clients after rotating a secret that backend configs may embed.

    Tier-1 clients resolve ``{{ secret('scheme://folder/key') }}`` refs from their
    config at build time, and the client cache has no TTL — without this, a rotated
    credential (e.g. a new 1Password token stored in the internal backend) would keep
    being used until an unrelated backend update or an API restart.

    Best-effort: runs after a successful backend write, so its own failure must never
    turn the rotation into an error response.
    """
    try:
        scheme = (backend.scheme or "").strip()
        if not scheme:
            return
        pattern = re.compile(r"secret\(\s*['\"]" + re.escape(f"{scheme}://{folder}/"))
        result = await db.execute(
            select(SecretBackendModel).where(
                SecretBackendModel.enabled.is_(True),
                SecretBackendModel.id != backend.id,
            )
        )
        for other in result.scalars():
            if _config_contains_pattern(other.config or {}, pattern):
                # Semgrep FP: logs backend scheme/type, secret name, or error text — never secret values.
                logger.info(  # nosemgrep
                    "Secret rotation at '%s://%s/*' invalidates cached backend clients "
                    "(referenced by backend '%s')",
                    scheme,
                    folder,
                    other.tag,
                )
                clear_backend_client_cache()
                return
    except Exception:  # noqa: BLE001 - the rotation itself already succeeded
        logger.exception("Failed to invalidate dependent backend clients (continuing)")
        clear_backend_client_cache()
