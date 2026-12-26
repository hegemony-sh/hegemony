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
:func:`invalidate_dependent_backend_clients`. :func:`get_backend_clients` (git, storage,
inventory and audit-sink credentials) also compares the resolved config on each use, so a
credential rotated outside this process (a mounted file, a secret written through another
API replica or straight to the store) replaces the client there without an invalidation.
A sign-in can also die early without any credential changing (a Vault token revoked, a
store restored from backup), so there a read a cached client fails is tried once more
with a new one (:class:`_ReusedClient`). A connection test does the same
(:func:`check_backend_client`).

Lives in services (not a router) because routers, the platform-sync adapters, and
internal jobs all need it; importing a router from a service would be circular.
"""

import asyncio
import hashlib
import json
import logging
import re
import threading
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import SecretBackend as SecretBackendModel

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _CachedClient:
    """A built client and what it was built from."""

    config_fingerprint: str
    #: Digest of the resolved config: it changes with a credential the config only names.
    resolved_fingerprint: str
    client: Any


@dataclass(frozen=True, slots=True)
class _BackendRow:
    """The columns of a ``SecretBackend`` row the builder needs, detached from the session."""

    id: UUID
    tag: str
    scheme: str
    type: str
    enabled: bool
    config: dict[str, Any]


# Module-level cache for backend clients (keyed by backend ID). Clients are built on
# worker threads too, so every access holds the lock; building never does.
_cached_backend_clients: dict[str, _CachedClient] = {}
_cache_lock = threading.Lock()
# Counts invalidations: a client whose build one overtook may hold the credential
# that was just replaced, so it is not cached.
_cache_generation = 0


def _backend_cache_fingerprint(
    backend: SecretBackendModel | _BackendRow, *, secrets_dir: str
) -> str:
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
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        if backend_id is None:
            _cached_backend_clients.clear()
        else:
            _cached_backend_clients.pop(str(backend_id), None)


def _cached_client(backend_id: UUID) -> Any:
    """The client cached for ``backend_id``, or None."""
    with _cache_lock:
        cached = _cached_backend_clients.get(str(backend_id))
    return None if cached is None else cached.client


def _drop_cached_client(backend_id: UUID, client: Any) -> None:
    """Take ``client`` out of the cache, unless another one has replaced it there."""
    key = str(backend_id)
    with _cache_lock:
        cached = _cached_backend_clients.get(key)
        if cached is not None and cached.client is client:
            del _cached_backend_clients[key]


def get_backend_client(
    backend: SecretBackendModel | _BackendRow,
    *,
    dependency_clients: dict[str, Any] | None = None,
    recheck_credentials: bool = False,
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
        recheck_credentials: Resolve the config even when a client is cached, and build
            a new one if a credential it names has changed. A config with secret() refs
            reads them from their backend, so call this off the event loop.

    Returns:
        Backend client instance or None if not configured properly
    """
    # Return cached backend if available and backend config hasn't changed
    from packages.core import get_settings

    settings = get_settings()
    backend_id_str = str(backend.id)
    current_fingerprint = _backend_cache_fingerprint(
        backend,
        secrets_dir=settings.secrets_dir,
    )
    with _cache_lock:
        generation = _cache_generation
        cached = _cached_backend_clients.get(backend_id_str)
        if cached is not None and cached.config_fingerprint != current_fingerprint:
            # Backend config changed - invalidate this entry and recreate client
            del _cached_backend_clients[backend_id_str]
            cached = None
    if cached is not None and not recheck_credentials:
        return cached.client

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

        resolved_fingerprint = hashlib.sha256(
            json.dumps(config_for_api, sort_keys=True, default=str).encode()
        ).hexdigest()
        if cached is not None and cached.resolved_fingerprint == resolved_fingerprint:
            return cached.client

        built = _CachedClient(
            config_fingerprint=current_fingerprint,
            resolved_fingerprint=resolved_fingerprint,
            client=build_backend(backend.type, config_for_api),
        )
        with _cache_lock:
            if _cache_generation != generation:
                return built.client
            # Two threads can build the same client; both use the first one stored, so
            # a backend that runs a process of its own (Bitwarden) never runs two.
            current = _cached_backend_clients.get(backend_id_str)
            if (
                current is not None
                and current.config_fingerprint == built.config_fingerprint
                and current.resolved_fingerprint == built.resolved_fingerprint
            ):
                return current.client
            # A replaced client is not closed here: another thread may still be reading
            # with it. It ends when its last user lets go of it.
            _cached_backend_clients[backend_id_str] = built
        return built.client

    except Exception as e:
        logger.error("Backend initialization failed for '%s': %s", backend.tag, e)
        return None


def _detached(backend: SecretBackendModel) -> _BackendRow:
    """``backend``'s columns, readable on another thread."""
    return _BackendRow(
        id=backend.id,
        tag=backend.tag,
        scheme=backend.scheme,
        type=backend.type,
        enabled=backend.enabled,
        config=dict(backend.config or {}),
    )


async def backend_client_builder(
    db: AsyncSession, backend: SecretBackendModel
) -> Callable[[], Any]:
    """What builds ``backend``'s client, first building any tier-0 backends its config references.

    A backend config may embed ``{{ secret('scheme://path/key') }}`` refs targeting
    bootstrap (env/file-only) backends — e.g. a 1Password token stored in the
    bundled backend. Those tier-0 clients are built first and handed to the
    resolver.

    This is the half that uses the session. The returned function does not, and it
    blocks (reading such a ref is a network call), so run it on a thread. It returns
    the client, or None if the backend is not configured properly.
    """
    from packages.core.templates import find_secret_ref_schemes

    row = _detached(backend)
    dependencies: list[_BackendRow] = []
    ref_schemes = find_secret_ref_schemes(row.config)
    if ref_schemes:
        result = await db.execute(
            select(SecretBackendModel).where(
                SecretBackendModel.scheme.in_(ref_schemes),
                SecretBackendModel.enabled.is_(True),
            )
        )
        dependencies = [_detached(dependency) for dependency in result.scalars()]

    def build() -> Any:
        clients = {
            dependency.scheme: _client_for_lookup(dependency, {}) for dependency in dependencies
        }
        return get_backend_client(
            row,
            dependency_clients={k: v for k, v in clients.items() if v is not None},
        )

    return build


async def get_backend_client_for(db: AsyncSession, backend: SecretBackendModel):
    """The client of ``backend`` (see :func:`backend_client_builder`), built off the event loop.

    Returns:
        Backend client instance or None if not configured properly
    """
    return await asyncio.to_thread(await backend_client_builder(db, backend))


async def check_backend_client(
    backend_id: UUID,
    build: Callable[[], Awaitable[Any]],
    check: Callable[[Any], Awaitable[None]],
) -> bool:
    """Run ``check`` on the client ``build`` returns; False if there is none.

    A client that fails its check leaves the cache. When it came from there, its
    sign-in may only have ended early, so a new one, which signs in again, gets the
    same check: what a read does too (:class:`_ReusedClient`). A check that times out
    is not repeated, and its client stays: the check may still be running on it.

    Raises:
        Exception: Whatever the last check raised.
    """
    reused = _cached_client(backend_id)
    while True:
        client = await build()
        if client is None:
            return False
        try:
            await check(client)
        except TimeoutError:
            raise
        except Exception as exc:
            _drop_cached_client(backend_id, client)
            if client is not reused:
                raise
            reused = None
            # Semgrep FP: logs the backend's id and the error's class name, never a value.
            logger.info(  # nosemgrep: python-logger-credential-disclosure
                "Secret backend %s failed its check with its cached client (%s); "
                "checking again with a new one",
                backend_id,
                type(exc).__name__,
            )
        else:
            return True


class _ReusedClient:
    """A client from the cache, whose sign-in the backend may have ended meanwhile.

    A client only learns that from a failed read, and a plugin keeps using its token
    until the lease it was given ends. So the first failed read drops the client from
    the cache, and a new one, which signs in again, gets the same read.
    """

    def __init__(self, client: Any, row: _BackendRow, dependencies: dict[str, Any]) -> None:
        self.client = client
        self._row = row
        self._dependencies = dependencies
        self._replaced = False

    def read(self, path: str) -> Any:
        """Read ``path``, signing in again once if the cached client cannot."""
        try:
            return self.client.read(path)
        except Exception as exc:
            if self._replaced:
                raise
            self._replaced = True
            fresh = self._sign_in_again()
            if fresh is None:
                raise
            # Semgrep FP: logs the backend's tag and the error's class name, never a value.
            logger.info(  # nosemgrep: python-logger-credential-disclosure
                "Secret backend '%s' failed a read with its cached client (%s); "
                "reading again with a new one",
                self._row.tag,
                type(exc).__name__,
            )
            self.client = fresh
        return self.client.read(path)

    def _sign_in_again(self) -> Any:
        _drop_cached_client(self._row.id, self.client)
        return get_backend_client(self._row, dependency_clients=self._dependencies)


def _client_for_lookup(row: _BackendRow, dependencies: dict[str, Any]) -> Any:
    """The client of ``row`` for resolving a reference; one from the cache can sign in again."""
    before = _cached_client(row.id)
    client = get_backend_client(row, dependency_clients=dependencies, recheck_credentials=True)
    if client is not None and before is client:
        return _ReusedClient(client, row, dependencies)
    return client


_SECRET_CALL = re.compile(r"\bsecret\s*\(")


def _rows_for_refs(rows: list[_BackendRow], refs: list[str]) -> list[_BackendRow]:
    """The backends ``refs`` can read from.

    A backend counts when a reference contains ``<its scheme>://``, however the template
    spells the call. When none matches (a typo) all of them count, so the resolver's
    error still lists the backends there are.
    """
    return [
        row for row in rows if any(re.search(rf"\b{re.escape(row.scheme)}://", ref) for ref in refs)
    ] or rows


def _clients_from_rows(rows: list[_BackendRow], wanted: list[_BackendRow]) -> dict[str, Any]:
    """The clients of ``wanted`` by scheme; blocking, so run in a thread.

    A config may take credentials from another enabled backend, as long as that one's
    own config does not (see :func:`get_backend_client_for`).
    """
    from packages.core.secret_backends.registry import is_known_backend_type
    from packages.core.templates import find_secret_ref_schemes

    bootstrap = {row.scheme: row for row in rows if not find_secret_ref_schemes(row.config)}
    clients: dict[str, Any] = {}

    def client_for(row: _BackendRow, dependencies: dict[str, Any]) -> Any:
        if row.scheme not in clients:
            clients[row.scheme] = (
                _client_for_lookup(row, dependencies) if is_known_backend_type(row.type) else None
            )
        return clients[row.scheme]

    found: dict[str, Any] = {}
    for row in wanted:
        dependencies = {
            scheme: client_for(bootstrap[scheme], {})
            for scheme in find_secret_ref_schemes(row.config)
            if scheme in bootstrap
        }
        dependencies = {k: v for k, v in dependencies.items() if v is not None}
        client = client_for(row, dependencies)
        if client is not None:
            found[row.scheme] = client
    return found


async def get_backend_clients(
    db: AsyncSession, refs: Iterable[object], *, timeout: float | None = None
) -> dict[str, Any]:
    """Clients of the enabled backends that the secret references ``refs`` read from.

    For resolving a credential reference on the API side: pass the result to a
    ``TemplateResolver``. Cached clients are reused, but every call resolves the
    configs again and replaces a client whose credentials have changed, and a read that
    fails with a cached client is tried once more with a new one. Only the query
    runs on the event loop: resolving a config can read another backend's secrets over
    a blocking client. ``timeout`` bounds that part, in seconds; it is not the whole
    call's, because cancelling a query could break the session.

    Raises:
        TimeoutError: If the clients were not built within ``timeout``.

    Returns:
        Dict mapping scheme (e.g. "vault") to backend client; a backend that could not
        be built is left out.
    """
    secret_refs = [ref for ref in refs if isinstance(ref, str) and _SECRET_CALL.search(ref)]
    if not secret_refs:
        return {}
    result = await db.execute(
        select(SecretBackendModel).where(SecretBackendModel.enabled.is_(True))
    )
    rows = [_detached(row) for row in result.scalars().all()]
    wanted = _rows_for_refs(rows, secret_refs)
    if not wanted:
        return {}
    return await asyncio.wait_for(
        asyncio.to_thread(_clients_from_rows, rows, wanted), timeout=timeout
    )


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
