# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Template and secrets resolution utilities for the worker.

This module provides utilities for resolving **all** template placeholders
just-in-time during step execution — secrets, global variables, flow inputs,
step outputs, and run metadata.  Secret values are resolved from configured
backends (OpenBao, Vault, …) right before handler execution.

Key security principles:
- Secrets are resolved just-in-time, not cached
- Resolved values never appear in Temporal workflow history
- Resolved values are redacted in logs
- Only the worker resolves secrets - they're never stored in DB

Backend configuration is fetched from the API with Jinja placeholder syntax:
- ``{{ env('VAR_NAME') }}`` — resolved from environment variable
- ``{{ file('FILENAME') }}`` — resolved from Docker secrets directory

Those two helpers exist for that platform configuration only. Run templates
belong to an organization, so the run resolver refuses them (see
:func:`_build_resolver_from_backends`).

User-facing templates use ``{{ }}`` Jinja syntax exclusively:
- ``{{ vars.NAME }}`` — global variables
- ``{{ secret('backend://path/key') }}`` — secret backend references
- ``{{ inputs.NAME }}`` — flow input parameters
- ``{{ steps.NODE_ID.field }}`` — completed step outputs
- ``{{ run_id }}``, ``{{ flow_name }}``, etc. — run metadata

The worker resolves these placeholders JIT when initializing backends.

Resolution precedence (highest to lowest):
1. Jinja built-in globals — ``secret()`` (``env()``/``file()`` refuse in runs)
2. Step outputs — ``{{ steps.NODE_ID.field }}``
3. Flow inputs — ``{{ inputs.NAME }}``
4. Device context — ``{{ device.hostname }}``, ``{{ devices }}``
5. Run metadata — ``{{ run_id }}``, ``{{ step_id }}``, ``{{ flow_name }}``, ``{{ run_name }}``
6. Global variables — ``{{ vars.NAME }}``
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx

from packages.core import get_settings
from packages.core.secret_backends.registry import (
    apply_component_overrides,
    build_backend,
    is_known_backend_type,
)
from packages.core.templates import (
    AttrNamespace,
    StepTemplateContext,
    TemplateResolver,
    build_run_namespace,
    contains_jinja,
    create_jinja_env,
    find_secret_ref_schemes,
    is_jinja_expression,
    iter_jinja_blocks,
    redact_secrets_in_dict,
    uses_env_or_file,
    wrap_loops_namespace,
)
from packages.core.tenancy import is_default_org

from .api_utils import internal_auth
from .secret_registry import current_step_secrets, redact_text

if TYPE_CHECKING:
    from .step_secret_refs import StepSecretScope

logger = logging.getLogger(__name__)

# Cached backends - populated on first use (scheme -> backend client)
_cached_backends: dict[str, Any] | None = None
_cached_backends_at: float = 0.0
# Variables are per-organization: cache entries keyed by org_id (None = the
# legacy default-org fallback for pre-tenancy in-flight runs). Each entry
# pairs its refresh timestamp with the fetched variables.
_cached_variables_by_org: dict[str | None, tuple[float, dict[str, Any]]] = {}
# Orgs whose cached entry is the empty stand-in for a failed first fetch.
_failed_variable_orgs: set[str | None] = set()
_cache_lock = asyncio.Lock()

# Refresh backend cache periodically so config updates are picked up without restarts.
_BACKEND_CACHE_TTL_SECONDS = 60

#: Names the runtime owns in every step's template context. A run param of the
#: same name never shadows one, whether or not the step has a value for it: a
#: param named ``steps``, ``device`` or ``targets`` would otherwise replace the
#: real step outputs or target devices, so whoever starts a run could change
#: what an existing flow does without editing it. A declared input of such a
#: name stays reachable as ``{{ inputs.<name> }}``.
RUNTIME_CONTEXT_NAMES: frozenset[str] = frozenset(
    {
        "device",
        "devices",
        "flow_name",
        "inputs",
        "loop",
        "loops",
        "parent_run_name",
        "random_short_hash",
        "run",
        "run_id",
        "run_name",
        "some_random_short_hash",
        "step_id",
        "steps",
        "tags",
        "targets",
        "vars",
    }
)
# Safety bound on per-org cache entries (orgs are few; this only guards
# against a pathological churn of org ids).
_MAX_ORG_CACHE_ENTRIES = 256

# Backend clients reused across TTL refreshes while their effective (resolved) config
# is unchanged. Without this, every refresh rebuilt every client — re-authenticating
# each time (e.g. a fresh AppRole login and token per minute, per worker).
# Keyed by scheme; the value pairs a config fingerprint with the live client.
_backend_clients: dict[str, tuple[str, Any]] = {}
_backend_clients_lock = threading.Lock()

# Sync resolver cache for code paths running in thread pools (e.g., SSH transport).
# Keyed by (secrets_dir, org_id, org_slug, shared_org_slug): resolvers embed
# per-org variables and the org secret scope, so entries must never be shared
# across orgs.
_sync_resolvers: dict[
    tuple[str, str | None, str | None, str | None], tuple[float, TemplateResolver]
] = {}
_sync_cache_lock = threading.Lock()

# The organization the currently-executing activity is serving, as
# (org_id, org_slug, shared_org_slug). Set at activity entry from the workflow
# input and read by the resolver factories so every resolution path — step
# templates, device credentials, notification templates — is confined to the
# run's org without threading parameters through every call chain.
# shared_org_slug is the deployment's designated shared org at run-creation
# time (stamped by the API from the DB — the worker has no configuration of
# its own): its ``orgs/<slug>/…`` secret namespace is additionally readable.
# Secret paths outside ``orgs/`` belong to the default organization, which
# org_id identifies. (None, None, None) means the org is unknown: variable
# resolution then fails closed to an empty set and secret resolution denies
# every path.
_run_org_context: contextvars.ContextVar[tuple[str | None, str | None, str | None]] = (
    contextvars.ContextVar("run_org_context", default=(None, None, None))
)


def set_run_org_context(
    org_id: str | None,
    org_slug: str | None,
    shared_org_slug: str | None = None,
) -> contextvars.Token:
    """Bind the executing activity to its run's organization.

    Call at activity entry with the org fields from the workflow input (empty
    strings from legacy pre-tenancy histories are treated as unknown). Returns
    the token for :func:`reset_run_org_context`.
    """
    return _run_org_context.set((org_id or None, org_slug or None, shared_org_slug or None))


def reset_run_org_context(token: contextvars.Token) -> None:
    """Restore the previous org binding (use in the activity's ``finally``)."""
    _run_org_context.reset(token)


def get_run_org_context() -> tuple[str | None, str | None, str | None]:
    """Return the activity's (org_id, org_slug, shared_org_slug), or Nones."""
    return _run_org_context.get()


_IO_REF_PATTERN = re.compile(r"\b(env|file|secret)\s*\(")
_PROTECTED_REF_PATTERN = re.compile(
    r"\b(env|file|secret)\s*\("
    r"|vars\s*\["
    r"|vars\.",
)
_BLOCKING_RESOLUTION_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="template-resolver",
)


def _safe_template_preview(value: str, *, limit: int = 160) -> str:
    """Return a log-safe preview of a template string.

    We never log resolved secrets. For malformed template source we can usually
    show a short preview safely, but if the raw template contains protected ref
    helpers (env/file/secret/vars) we redact the preview entirely.
    """
    compact = " ".join(value.split())
    if _PROTECTED_REF_PATTERN.search(compact):
        return "[REDACTED TEMPLATE]"
    if len(compact) <= limit:
        return compact
    return f"{compact[:limit]}…"


def _annotate_template_error(exc: Exception, *, path: str, value: str) -> Exception:
    """Attach path/preview metadata to a template-resolution exception once."""
    if getattr(exc, "_hegemony_template_annotated", False):
        return exc

    preview = _safe_template_preview(value)
    setattr(exc, "_hegemony_template_annotated", True)  # noqa: B010
    setattr(exc, "template_path", path)  # noqa: B010
    setattr(exc, "template_preview", preview)  # noqa: B010

    try:
        exc.add_note(f"Template path: {path}")
        exc.add_note(f"Template preview: {preview}")
    except Exception:
        # Best-effort only; some exception types may reject notes.
        pass
    return exc


def _resolve_value_with_path(resolver: TemplateResolver, value: Any, *, path: str) -> Any:
    """Resolve nested values while preserving the failing config/params path.

    This mirrors ``TemplateResolver.resolve_value()`` but annotates exceptions
    from string rendering with the exact nested path (e.g. ``config.args[2]``),
    which makes malformed templates in complex lists/dicts debuggable.
    """
    if isinstance(value, str):
        if not contains_jinja(value):
            return value
        try:
            # Delegate through resolve_value() (not resolve_string()) so the
            # helper stays compatible with lightweight test doubles and mirrors
            # the resolver's public API.
            return resolver.resolve_value(value)
        except Exception as exc:
            raise _annotate_template_error(exc, path=path, value=value) from exc

    if isinstance(value, dict):
        return {
            k: _resolve_value_with_path(resolver, v, path=f"{path}.{k}") for k, v in value.items()
        }

    if isinstance(value, list):
        # `commands` fields are authored in the UI as newline-separated text but
        # persisted as `list[str]` (one line per element). That means a valid
        # multiline Jinja block like `{% if ... %} ... {% endif %}` would be
        # split across multiple list items and fail to parse if we rendered each
        # item independently. Resolve the whole command script as one joined
        # template, then split it back into command lines.
        if path.endswith(".commands") and all(isinstance(item, str) for item in value):
            joined = "\n".join(value)
            if not contains_jinja(joined):
                return value
            try:
                resolved_joined = resolver.resolve_value(joined)
            except Exception as exc:
                raise _annotate_template_error(exc, path=path, value=joined) from exc

            if isinstance(resolved_joined, str):
                # Preserve blank lines verbatim: callers use them to send a bare
                # Enter for interactive prompts. trimEnd matches the UI parser.
                return [line.rstrip() for line in resolved_joined.split("\n")]

            return resolved_joined

        return [
            _resolve_value_with_path(resolver, item, path=f"{path}[{idx}]")
            for idx, item in enumerate(value)
        ]

    return value


def _resolve_value_native_with_path(resolver: TemplateResolver, value: Any, *, path: str) -> Any:
    """Resolve nested templates while preserving native values for whole expressions."""
    if isinstance(value, str):
        if not contains_jinja(value):
            return value
        try:
            jinja_env = resolver.jinja_env or create_jinja_env(resolver)
            if is_jinja_expression(value):
                expression = value.strip()[2:-2].strip()
                compiled = jinja_env.compile_expression(expression, undefined_to_none=False)
                return compiled()
            return jinja_env.from_string(value).render()
        except Exception as exc:
            raise _annotate_template_error(exc, path=path, value=value) from exc

    if isinstance(value, dict):
        return {
            k: _resolve_value_native_with_path(resolver, v, path=f"{path}.{k}")
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [
            _resolve_value_native_with_path(resolver, item, path=f"{path}[{idx}]")
            for idx, item in enumerate(value)
        ]

    return value


def _contains_io_template_ref(value: Any) -> bool:
    """Return True when a template value may perform blocking external I/O."""
    if isinstance(value, str):
        return bool(contains_jinja(value) and _IO_REF_PATTERN.search(value))
    if isinstance(value, dict):
        return any(_contains_io_template_ref(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_io_template_ref(item) for item in value)
    return False


async def _run_blocking_resolution(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking resolution on the dedicated pool, inside the caller's context.

    ``run_in_executor`` does not propagate context variables. Without the
    ``copy_context()`` below the step's secret registry — a contextvar bound by
    ``execute_step`` — is invisible to the pool thread, so every ``secret()``
    and ``file()`` resolved from step config would skip redaction. The copy
    carries the registry's live set object, so values registered in the thread
    are visible to the step's emit closure and artifact redaction.
    """
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    call = partial(fn, *args, **kwargs)
    return await loop.run_in_executor(_BLOCKING_RESOLUTION_EXECUTOR, context.run, call)


async def _resolve_value_async(
    resolver: TemplateResolver,
    value: Any,
    *,
    path: str,
) -> Any:
    resolver_variables = getattr(resolver, "variables", {}) or {}
    if _contains_io_template_ref(value) or _contains_io_template_ref(resolver_variables):
        return await _run_blocking_resolution(_resolve_value_with_path, resolver, value, path=path)
    return _resolve_value_with_path(resolver, value, path=path)


async def _resolve_value_native_async(
    resolver: TemplateResolver,
    value: Any,
    *,
    path: str,
) -> Any:
    resolver_variables = getattr(resolver, "variables", {}) or {}
    if _contains_io_template_ref(value) or _contains_io_template_ref(resolver_variables):
        return await _run_blocking_resolution(
            _resolve_value_native_with_path,
            resolver,
            value,
            path=path,
        )
    return _resolve_value_native_with_path(resolver, value, path=path)


async def _resolve_except_literal(
    resolver: TemplateResolver,
    values: dict[str, Any],
    literal_keys: frozenset[str],
    *,
    path: str,
) -> dict[str, Any]:
    """Render ``values`` as :func:`_resolve_value_async` does, keeping literal keys as they are."""
    rendered = await _resolve_value_async(
        resolver,
        {key: value for key, value in values.items() if key not in literal_keys},
        path=path,
    )
    return {key: value if key in literal_keys else rendered[key] for key, value in values.items()}


def _build_resolver_from_backends(
    backends: dict[str, Any],
    variables: dict[str, Any],
    secrets_dir: str,
    org_slug: str | None = None,
    shared_org_slug: str | None = None,
    org_id: str | None = None,
) -> TemplateResolver:
    """Build TemplateResolver instance from prepared backend clients.

    Org-scope enforcement is always on in the worker: with ``org_slug`` set,
    ``secret()`` refs are confined to that org's ``orgs/<slug>/…`` namespace
    — plus the designated shared org's namespace (``shared_org_slug``,
    stamped into the workflow input by the API at run creation). Paths
    outside ``orgs/`` belong to the default organization and resolve only
    when ``org_id`` names it. With the run's org unknown, every path is
    denied (fail closed).

    ``env()`` and ``file()`` stay refused (the resolver default): run
    templates are organization content, and the worker's environment and
    secrets directory hold platform credentials.
    """
    return TemplateResolver(
        backends=backends,
        variables=variables,
        secrets_dir=secrets_dir,
        secret_org_scope=org_slug,
        secret_shared_org_scope=shared_org_slug or None,
        enforce_org_scope=True,
        allow_unscoped_secret_paths=is_default_org(org_id),
    )


def validate_template_ref(
    value: str | None,
    *,
    field_name: str,
    required: bool = False,
) -> str | None:
    """Validate a secret-reference template field.

    Any non-empty plain string is accepted as a literal. When the value uses
    Jinja syntax, every block must reference ``secret(...)`` or ``vars``.
    This prevents arbitrary template execution in fields that are expected to
    hold protected refs. ``env()``/``file()`` are refused with a clear message:
    these fields belong to organization content.

    Args:
        value: Candidate secret reference string
        field_name: Field name for error messages
        required: Whether value must be present

    Returns:
        The value unchanged, or None when optional and unset.

    Raises:
        ValueError: If required value is missing, or the value uses
            ``env()``/``file()`` or an unprotected template.
    """
    if not value:
        if required:
            raise ValueError(
                f"Missing required secret reference '{field_name}'. "
                "Use {{ secret('backend://path/key') }} format."
            )
        return None

    if uses_env_or_file(value):
        raise ValueError(
            f"Invalid secret reference '{field_name}': env() and file() are only "
            "available in platform configuration (secret backend and inventory "
            "provider settings). Use {{ secret('backend://path/key') }} instead."
        )

    if contains_jinja(value) and not all(
        block.startswith("{{") and _PROTECTED_REF_PATTERN.search(block)
        for block in iter_jinja_blocks(value)
    ):
        raise ValueError(
            f"Invalid secret reference '{field_name}'. "
            "Use {{ secret('backend://path/key') }}, {{ vars['NAME'] }}, or {{ vars.NAME }} format."
        )

    return value


def _client_fingerprint(
    scheme: str,
    backend_type: str,
    resolved_config: dict[str, Any],
    *,
    secrets_dir: str,
) -> str:
    """Hash of everything a backend client is built from.

    Computed over the *resolved* config, so a rotated credential (a new secret value
    behind an unchanged ``{{ secret(...) }}``/``{{ file(...) }}`` ref) changes the
    fingerprint and forces a rebuild with the fresh material. Hashed so the client
    cache never retains resolved secret values.
    """
    payload = json.dumps(
        {
            "scheme": scheme,
            "type": backend_type,
            "config": resolved_config,
            "secrets_dir": secrets_dir,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _build_backends_from_payload(
    backends_data: dict[str, Any],
    *,
    secrets_dir: str,
) -> dict[str, Any]:
    """Build secret-backend clients from the internal API payload.

    Two passes: tier-0 configs (env/file placeholders only) build first, then configs
    embedding ``{{ secret('scheme://...') }}`` refs resolve against those tier-0
    clients (e.g. a 1Password token stored in the internal backend).

    Clients whose resolved config is unchanged since the previous build are reused
    from ``_backend_clients`` instead of rebuilt, so periodic TTL refreshes don't
    re-authenticate against every backend; entries for schemes no longer in the
    payload are dropped.
    """
    backends: dict[str, Any] = {}

    def _build_one(scheme: str, entry: dict[str, Any], resolver: TemplateResolver) -> None:
        backend_type = entry.get("type", "")
        raw_config = entry.get("config", {})
        try:
            cfg = resolver.resolve_value(raw_config)
        except Exception as e:
            # Semgrep FP: logs backend scheme/type or error text, never secret values.
            # nosemgrep
            logger.error("Failed to resolve config for secret backend '%s': %s", scheme, e)
            return

        cfg = apply_component_overrides(backend_type, cfg, component="worker")

        fingerprint = _client_fingerprint(scheme, backend_type, cfg, secrets_dir=secrets_dir)
        with _backend_clients_lock:
            cached = _backend_clients.get(scheme)
        if cached is not None and cached[0] == fingerprint:
            backends[scheme] = cached[1]
            # Semgrep FP: logs backend scheme/type or error text, never secret values.
            # nosemgrep
            logger.debug("Reusing secret backend client: %s (type=%s)", scheme, backend_type)
            return

        try:
            client = build_backend(backend_type, cfg)
        except Exception as e:
            # Semgrep FP: logs backend scheme/type or error text, never secret values.
            # nosemgrep
            logger.error("Failed to initialize secret backend '%s': %s", scheme, e)
            # Continue with other backends
            return

        with _backend_clients_lock:
            _backend_clients[scheme] = (fingerprint, client)
        backends[scheme] = client
        # Semgrep FP: logs backend scheme/type or error text, never secret values.
        # nosemgrep
        logger.info("Initialized secret backend: %s (type=%s)", scheme, backend_type)

    deferred: list[tuple[str, dict[str, Any]]] = []
    # Backend configs are platform-admin managed, so env()/file() stay allowed.
    builtin_resolver = TemplateResolver(
        backends={}, secrets_dir=secrets_dir, allow_env_and_file=True
    )
    for scheme, entry in backends_data.items():
        if not isinstance(entry, dict):
            logger.warning(
                "Skipping invalid backend entry '%s': expected dict, got %s",
                scheme,
                type(entry).__name__,
            )
            continue

        backend_type = entry.get("type", "")
        if not is_known_backend_type(backend_type):
            # Semgrep FP: logs backend scheme/type or error text, never secret values.
            # nosemgrep
            logger.debug("Skipping unknown secret backend: %s (type=%s)", scheme, backend_type)
            continue

        raw_config = entry.get("config", {})
        if not isinstance(raw_config, dict):
            logger.warning(
                "Skipping backend '%s': config must be a dict, got %s",
                scheme,
                type(raw_config).__name__,
            )
            continue

        if find_secret_ref_schemes(raw_config):
            deferred.append((scheme, entry))
            continue
        _build_one(scheme, entry, builtin_resolver)

    if deferred:
        tier0_resolver = TemplateResolver(
            backends=backends, secrets_dir=secrets_dir, allow_env_and_file=True
        )
        for scheme, entry in deferred:
            _build_one(scheme, entry, tier0_resolver)

    # Deleted/disabled backends must not keep live clients around.
    with _backend_clients_lock:
        for scheme in list(_backend_clients):
            if scheme not in backends_data:
                del _backend_clients[scheme]

    return backends


async def _fetch_internal_json(endpoint: str, label: str) -> dict[str, Any] | None:
    """Generic async GET to an internal API endpoint returning JSON.

    Returns ``None`` when the fetch fails, so callers can distinguish an unreachable
    API (keep serving last-known-good data) from a legitimately empty payload.

    Args:
        endpoint: URL path (e.g. ``/internal/secrets-backends``)
        label: Human-readable label for log messages
    """
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.api_base_url,
            timeout=10,
            auth=internal_auth(),
        ) as client:
            response = await client.get(endpoint)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as e:
        logger.error("Failed to fetch %s from API: HTTP %s", label, e.response.status_code)
    except httpx.RequestError as e:
        logger.error("Failed to connect to API for %s: %s", label, e)
    except Exception as e:
        logger.error("Unexpected error while fetching %s: %s", label, e)
    return None


def _fetch_internal_json_sync(endpoint: str, label: str) -> dict[str, Any] | None:
    """Generic sync GET to an internal API endpoint returning JSON.

    Returns ``None`` when the fetch fails (see :func:`_fetch_internal_json`).
    """
    settings = get_settings()
    try:
        with httpx.Client(
            base_url=settings.api_base_url,
            timeout=10,
            auth=internal_auth(),
        ) as client:
            response = client.get(endpoint)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as e:
        logger.error("Failed to fetch %s from API (sync): HTTP %s", label, e.response.status_code)
    except httpx.RequestError as e:
        logger.error("Failed to connect to API for %s (sync): %s", label, e)
    except Exception as e:
        logger.error("Unexpected error while fetching %s (sync): %s", label, e)
    return None


async def _fetch_backends_from_api() -> dict[str, Any] | None:
    """Fetch configured backends from API and resolve config placeholders.

    Returns ``None`` when the fetch fails or the payload is malformed, so the caller
    keeps its last-known-good backends instead of caching an empty set.
    """
    data = await _fetch_internal_json("/internal/secrets-backends", "backend configuration")
    if data is None:
        return None
    backends_data = data.get("backends", {})
    if not isinstance(backends_data, dict):
        logger.error(
            "Invalid backends payload: expected dict, got %s", type(backends_data).__name__
        )
        return None
    # Client building resolves tier-1 configs against tier-0 backends (network reads);
    # run it off the event loop.
    return await asyncio.to_thread(
        _build_backends_from_payload, backends_data, secrets_dir=get_settings().secrets_dir
    )


def _variables_endpoint(org_id: str | None) -> str:
    """Endpoint for one org's variables.

    Passing no ``org_id`` is reserved for legacy pre-tenancy runs: the API
    then serves the default organization's variables (where all
    pre-migration data lives).
    """
    if org_id is None:
        return "/internal/variables"
    return f"/internal/variables?org_id={org_id}"


async def _fetch_variables_from_api(org_id: str | None) -> dict[str, Any] | None:
    """Fetch one org's variables from API for {{ vars.NAME }} Jinja resolution.

    Returns ``None`` when the fetch fails or the payload is malformed.
    """
    data = await _fetch_internal_json(_variables_endpoint(org_id), "variables")
    if data is None:
        return None
    variables_data = data.get("variables", {})
    if not isinstance(variables_data, dict):
        logger.error(
            "Invalid variables payload: expected dict, got %s", type(variables_data).__name__
        )
        return None
    return {str(k): v for k, v in variables_data.items()}


def _fetch_backends_from_api_sync(*, secrets_dir: str) -> dict[str, Any] | None:
    """Sync variant for thread-pool code paths (e.g., SSH transport).

    Returns ``None`` when the fetch fails or the payload is malformed.
    """
    data = _fetch_internal_json_sync("/internal/secrets-backends", "backend configuration")
    if data is None:
        return None
    backends_data = data.get("backends", {})
    if not isinstance(backends_data, dict):
        logger.error(
            "Invalid backends payload (sync): expected dict, got %s", type(backends_data).__name__
        )
        return None
    return _build_backends_from_payload(backends_data, secrets_dir=secrets_dir)


def _fetch_variables_from_api_sync(org_id: str | None) -> dict[str, Any] | None:
    """Sync variant for fetching one org's variables.

    Returns ``None`` when the fetch fails or the payload is malformed.
    """
    data = _fetch_internal_json_sync(_variables_endpoint(org_id), "variables")
    if data is None:
        return None
    variables_data = data.get("variables", {})
    if not isinstance(variables_data, dict):
        logger.error(
            "Invalid variables payload (sync): expected dict, got %s", type(variables_data).__name__
        )
        return None
    return {str(k): v for k, v in variables_data.items()}


async def _get_secret_backends() -> dict[str, Any]:
    """Get configured secret backends (cached after first fetch).

    Returns:
        Dictionary mapping backend schemes to backend client instances
    """
    global _cached_backends, _cached_backends_at
    now = time.monotonic()
    if _cached_backends is not None and (now - _cached_backends_at) < _BACKEND_CACHE_TTL_SECONDS:
        logger.debug(
            "Worker backend cache hit (mode=async, backends=%s)",
            len(_cached_backends),
        )
        return _cached_backends

    async with _cache_lock:
        # Double-check inside lock to prevent duplicate refreshes.
        now = time.monotonic()
        if (
            _cached_backends is not None
            and (now - _cached_backends_at) < _BACKEND_CACHE_TTL_SECONDS
        ):
            logger.debug(
                "Worker backend cache hit after lock (mode=async, backends=%s)",
                len(_cached_backends),
            )
            return _cached_backends

        refresh_started = time.monotonic()
        built: dict[str, Any] | None = None
        try:
            built = await _fetch_backends_from_api()
        except Exception:
            logger.exception("Worker backend cache refresh failed (mode=async)")
        if built is None:
            # A transient API outage must not blank out secret resolution for
            # running flows: keep serving the last-known-good clients and retry
            # after the next TTL expiry.
            if _cached_backends is not None:
                logger.warning(
                    "Worker backend refresh failed; keeping last-known-good backends "
                    "(mode=async, backends=%s)",
                    len(_cached_backends),
                )
            else:
                logger.warning("Worker backend refresh failed with no previous cache (mode=async)")
                _cached_backends = {}
        else:
            _cached_backends = built
        _cached_backends_at = time.monotonic()
        logger.info(
            "Worker backend cache refreshed (mode=async, backends=%s, elapsed_ms=%.1f)",
            len(_cached_backends),
            (_cached_backends_at - refresh_started) * 1000,
        )
        return _cached_backends


def _prune_org_variable_cache() -> None:
    """Drop the stalest per-org entries when the safety bound is exceeded."""
    while len(_cached_variables_by_org) > _MAX_ORG_CACHE_ENTRIES:
        oldest = min(_cached_variables_by_org, key=lambda k: _cached_variables_by_org[k][0])
        _cached_variables_by_org.pop(oldest, None)
        _failed_variable_orgs.discard(oldest)


async def _get_org_variables(org_id: str | None, *, allow_default_fallback: bool) -> dict[str, Any]:
    """Get one org's variables (cached per org with TTL).

    ``org_id=None`` means the run's org is unknown. That is only legitimate
    for legacy pre-tenancy workflow histories, whose runs by definition belong
    to the default org — those callers pass ``allow_default_fallback=True``
    and get the API's default-org fallback. Every other caller fails closed
    to an empty set: without knowing the org there is no set of variables
    that can safely be exposed.

    A failed first fetch yields an empty set, cached for the TTL like a
    fetched one; use :func:`_try_get_org_variables` to tell that apart.
    """
    variables, _ = await _load_org_variables(
        org_id, allow_default_fallback=allow_default_fallback, refetch_failed=False
    )
    return variables


async def _try_get_org_variables(
    org_id: str | None, *, allow_default_fallback: bool
) -> dict[str, Any] | None:
    """:func:`_get_org_variables`, but ``None`` when the variables could not be loaded.

    The empty set cached after a failed first fetch is fetched again rather
    than served, so a caller that retries (approval rendering) sees the API
    come back. Last-known-good variables kept across a failed refresh count
    as loaded.
    """
    variables, loaded = await _load_org_variables(
        org_id, allow_default_fallback=allow_default_fallback, refetch_failed=True
    )
    return variables if loaded else None


async def _load_org_variables(
    org_id: str | None, *, allow_default_fallback: bool, refetch_failed: bool
) -> tuple[dict[str, Any], bool]:
    """One org's variables and whether they were loaded (see the two callers)."""
    if org_id is None and not allow_default_fallback:
        logger.warning(
            "Variable resolution requested without an org context; "
            "failing closed to an empty variable set"
        )
        return {}, True

    def _fresh(entry: tuple[float, dict[str, Any]]) -> bool:
        if (time.monotonic() - entry[0]) >= _BACKEND_CACHE_TTL_SECONDS:
            return False
        return not (refetch_failed and org_id in _failed_variable_orgs)

    cached = _cached_variables_by_org.get(org_id)
    if cached is not None and _fresh(cached):
        return cached[1], org_id not in _failed_variable_orgs

    async with _cache_lock:
        cached = _cached_variables_by_org.get(org_id)
        if cached is not None and _fresh(cached):
            return cached[1], org_id not in _failed_variable_orgs

        fetched: dict[str, Any] | None = None
        try:
            fetched = await _fetch_variables_from_api(org_id)
        except Exception:
            logger.exception("Worker variable cache refresh failed (mode=async)")
        loaded = True
        if fetched is None:
            # Keep last-known-good variables across transient API outages.
            if cached is None or org_id in _failed_variable_orgs:
                fetched = {}
                loaded = False
                _failed_variable_orgs.add(org_id)
            else:
                logger.warning(
                    "Worker variable refresh failed; keeping last-known-good variables "
                    "(mode=async, org_id=%s, variables=%s)",
                    org_id,
                    len(cached[1]),
                )
                fetched = cached[1]
        else:
            _failed_variable_orgs.discard(org_id)
        _cached_variables_by_org[org_id] = (time.monotonic(), fetched)
        _prune_org_variable_cache()
        return fetched, loaded


async def get_template_resolver(
    *,
    org_id: str | None = None,
    org_slug: str | None = None,
    allow_default_fallback: bool = False,
) -> TemplateResolver:
    """Get a TemplateResolver scoped to the executing run's organization.

    This creates a resolver that can handle:
    - Backend references: ``{{ secret('vault_local://path/to/secret/key') }}``
    - Environment references: ``{{ env('VAR_NAME') }}`` (backend config only)

    Org scoping: when ``org_id``/``org_slug`` are not passed explicitly they
    are read from the activity's run-org context (see
    :func:`set_run_org_context`). Variables are the org's own set (the API
    merges the shared org's underneath, own wins); ``secret()`` refs are
    confined to the org's ``orgs/<slug>/…`` namespace plus the shared
    org's, and the default organization also reaches the paths outside
    ``orgs/``. With no org context at all, variables fail closed to empty
    (unless ``allow_default_fallback`` marks a legacy pre-tenancy caller)
    and every secret path is denied.
    """
    ctx_org_id, ctx_org_slug, shared_org_slug = get_run_org_context()
    if org_id is None and org_slug is None:
        org_id, org_slug = ctx_org_id, ctx_org_slug
    backends = await _get_secret_backends()
    variables = await _get_org_variables(org_id, allow_default_fallback=allow_default_fallback)
    settings = get_settings()
    return _build_resolver_from_backends(
        backends,
        variables,
        settings.secrets_dir,
        org_slug=org_slug,
        shared_org_slug=shared_org_slug,
        org_id=org_id,
    )


def get_template_resolver_sync(
    *,
    secrets_dir: str | None = None,
    org_id: str | None = None,
    org_slug: str | None = None,
    shared_org_slug: str | None = None,
) -> TemplateResolver:
    """Get sync TemplateResolver with TTL-based backend refresh.

    This is for synchronous code paths running in thread pools. Org scoping
    follows :func:`get_template_resolver`; resolvers embed per-org variables
    and the org secret scope, so the cache is keyed per org and an
    unknown-org caller fails closed (empty variables, every secret path
    denied). Threads that pass the org explicitly (bare executors do not
    copy contextvars) should pass ``shared_org_slug`` from the same run-org
    context; ambient callers inherit it automatically.
    """
    global _sync_resolvers

    settings = get_settings()
    effective_secrets_dir = secrets_dir or settings.secrets_dir
    ctx_org_id, ctx_org_slug, ctx_shared = get_run_org_context()
    if org_id is None and org_slug is None:
        org_id, org_slug = ctx_org_id, ctx_org_slug
    if shared_org_slug is None:
        shared_org_slug = ctx_shared
    cache_key = (effective_secrets_dir, org_id, org_slug, shared_org_slug)

    now = time.monotonic()
    cached = _sync_resolvers.get(cache_key)
    if cached is not None and (now - cached[0]) < _BACKEND_CACHE_TTL_SECONDS:
        logger.debug("Worker backend cache hit (mode=sync)")
        return cached[1]

    with _sync_cache_lock:
        now = time.monotonic()
        cached = _sync_resolvers.get(cache_key)
        if cached is not None and (now - cached[0]) < _BACKEND_CACHE_TTL_SECONDS:
            logger.debug("Worker backend cache hit after lock (mode=sync)")
            return cached[1]

        refresh_started = time.monotonic()
        backends: dict[str, Any] | None = None
        variables: dict[str, Any] | None = None
        try:
            backends = _fetch_backends_from_api_sync(secrets_dir=effective_secrets_dir)
            # No org context → fail closed to an empty variable set rather
            # than fetching (which would serve the default org's values to a
            # run whose org we cannot identify).
            variables = _fetch_variables_from_api_sync(org_id) if org_id is not None else {}
        except Exception:
            logger.exception("Worker backend cache refresh failed (mode=sync)")
        if backends is None or variables is None:
            # A transient API outage must not blank out secret resolution: keep the
            # expired resolver as last-known-good and retry after the next TTL expiry.
            if cached is not None:
                logger.warning(
                    "Worker backend refresh failed; keeping last-known-good resolver (mode=sync)"
                )
                _sync_resolvers[cache_key] = (time.monotonic(), cached[1])
                return cached[1]
            logger.warning("Worker backend refresh failed with no previous cache (mode=sync)")
            backends = backends or {}
            variables = variables or {}
        refreshed_at = time.monotonic()
        resolver = _build_resolver_from_backends(
            backends,
            variables,
            effective_secrets_dir,
            org_slug=org_slug,
            shared_org_slug=shared_org_slug,
            org_id=org_id,
        )
        _sync_resolvers[cache_key] = (refreshed_at, resolver)
        while len(_sync_resolvers) > _MAX_ORG_CACHE_ENTRIES:
            oldest = min(_sync_resolvers, key=lambda k: _sync_resolvers[k][0])
            _sync_resolvers.pop(oldest, None)
        logger.info(
            "Worker backend cache refreshed (mode=sync, backends=%s, elapsed_ms=%.1f)",
            len(backends),
            (refreshed_at - refresh_started) * 1000,
        )
        return resolver


def resolve_template_ref_sync(
    value: str,
    *,
    secrets_dir: str | None = None,
    source: str = "worker.sync",
    run_id: str | None = None,
    step_id: str | None = None,
    device_id: str | None = None,
    org_id: str | None = None,
    org_slug: str | None = None,
    shared_org_slug: str | None = None,
) -> str | None:
    """Resolve a secret reference synchronously.

    Any string containing Jinja template syntax is rendered. Non-template
    values are returned as literal strings.

    Pass ``org_id``/``org_slug`` (and ``shared_org_slug``) explicitly when
    calling from threads that may not inherit the activity's context (bare
    executors do not copy contextvars); otherwise the run-org context is
    read ambiently. With neither available the resolution fails closed
    (empty variables, every secret path denied).
    """
    if not contains_jinja(value):
        return value

    log_fields = {
        "mode": "sync",
        "source": source,
        "scheme": "jinja",
        "run_id": run_id,
        "step_id": step_id,
        "device_id": device_id,
    }
    logger.debug("Resolving protected reference", extra=log_fields)

    try:
        resolver = get_template_resolver_sync(
            secrets_dir=secrets_dir,
            org_id=org_id,
            org_slug=org_slug,
            shared_org_slug=shared_org_slug,
        )
        resolved = resolver.resolve_string(value)
        if resolved is None:
            logger.warning("Protected reference resolved empty", extra=log_fields)
        else:
            logger.info("Protected reference resolved", extra=log_fields)
        return str(resolved) if resolved is not None else None
    except Exception as exc:
        logger.warning(
            "Failed to resolve protected ref",
            extra={**log_fields, "error": type(exc).__name__},
        )
        return None


async def resolve_template_ref(
    value: str,
    *,
    source: str = "worker.async",
    run_id: str | None = None,
    step_id: str | None = None,
    device_id: str | None = None,
) -> str | None:
    """Resolve a secret reference asynchronously.

    Any string containing Jinja template syntax is rendered. Non-template
    values are returned as literal strings.
    """
    if not contains_jinja(value):
        return value

    log_fields = {
        "mode": "async",
        "source": source,
        "scheme": "jinja",
        "run_id": run_id,
        "step_id": step_id,
        "device_id": device_id,
    }
    logger.debug("Resolving protected reference", extra=log_fields)

    try:
        resolver = await get_template_resolver()
        resolved = resolver.resolve_string(value)
        if resolved is None:
            logger.warning("Protected reference resolved empty", extra=log_fields)
        else:
            logger.info("Protected reference resolved", extra=log_fields)
        return str(resolved) if resolved is not None else None
    except Exception as exc:
        logger.warning(
            "Failed to resolve protected ref",
            extra={**log_fields, "error": type(exc).__name__},
        )
        return None


async def resolve_step_secret_ref(value: str | None, *, source: str) -> str | None:
    """Resolve a secret field a step handler kept raw, with the step's values.

    ``services.resolve_secret_ref`` lands here. A reference that names no
    step value (``{{ secret('vault://…') }}``, ``{{ vars.X }}``) resolves
    exactly as :func:`resolve_template_ref` always did. A reference that
    does is held to the contract in :mod:`apps.worker.step_secret_refs`,
    rendered once with the names the step's other settings rendered with,
    and refused with a message instead of resolving to nothing.

    Raises:
        SecretReferenceError: a reference that uses step values breaks the
            contract or cannot be resolved. The message names paths and
            how values are written, never a value.
    """
    from .step_secret_refs import (
        SecretReferenceError,
        current_step_secret_scope,
        describe_failure,
        log_detail,
        render_step_secret_ref,
        uses_step_values,
    )

    if value is None:
        return None
    if not contains_jinja(value):
        return value
    scope = current_step_secret_scope()
    try:
        step_values = scope is not None and uses_step_values(value)
    except Exception:
        # Unparseable: the original path reports it as it always has.
        step_values = False
    if scope is None or not step_values:
        return await resolve_template_ref(value, source=source)

    log_fields = {"mode": "async", "source": source, "scheme": "jinja", "step_values": True}
    logger.debug("Resolving protected reference", extra=log_fields)
    _, org_slug, _ = get_run_org_context()
    try:
        resolver = await get_template_resolver()
        # secret() reads the backend synchronously; the copied context keeps
        # the step's redaction registry visible to the pool thread.
        resolved = await _run_blocking_resolution(
            render_step_secret_ref, resolver, scope, value, org_slug
        )
    except Exception as exc:
        # Step values in a lookup error's path are already written by name;
        # the step's known secrets are redacted as well.
        logger.warning(
            "Failed to resolve protected ref (source=%s): %s",
            source,
            redact_text(log_detail(exc), current_step_secrets() or ()),
            extra={**log_fields, "error": type(exc).__name__},
        )
        raise SecretReferenceError(f"{source}: {describe_failure(exc)}") from None
    logger.info("Protected reference resolved", extra=log_fields)
    return resolved


async def resolve_step_templates(
    config: dict[str, Any],
    params: dict[str, Any],
    *,
    run_id: str | None = None,
    step_id: str | None = None,
    tags: dict[str, str] | None = None,
    flow_name: str | None = None,
    run_name: str | None = None,
    org_id: str | None = None,
    org_slug: str | None = None,
    step_outputs: dict[str, Any] | None = None,
    resolved_inputs: dict[str, Any] | None = None,
    literal_input_keys: frozenset[str] = frozenset(),
    target_devices: list[dict[str, Any]] | None = None,
    target_devices_by_role: dict[str, list[dict[str, Any]]] | None = None,
    native_config_keys: set[str] | None = None,
    run_vars: dict[str, Any] | None = None,
    loop_frames: list[dict[str, Any]] | None = None,
    secret_scope: StepSecretScope | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve all secret references in step config and params.

    This function recursively resolves:
    - Jinja templates containing secret(), env(), file(), vars, inputs, steps
    - Nested dicts and lists

    Args:
        config: Step configuration (handler-specific settings)
        params: Flow parameters (template variables)
        org_id: Organization the run belongs to; scopes ``{{ vars.* }}``.
        org_slug: Organization slug; confines ``secret()`` refs to the org's
            ``orgs/<slug>/…`` namespace. Both empty only for legacy
            pre-tenancy workflow histories, which by definition belong to the
            default organization — variables then use the API's default-org
            fallback, while every secret path is denied.
        step_outputs: Completed step outputs keyed by step_id for chaining
        resolved_inputs: Resolved flow input values (with defaults applied)
        literal_input_keys: Inputs and params a webhook or a parent flow sent.
            They are data: their values reach templates as they are and are
            never rendered themselves.
        target_devices: Flat list of device dicts for ``{{ device.* }}``
            / ``{{ devices }}`` injection. The first device is exposed as
            ``device``; the full list as ``devices``.
        target_devices_by_role: Run-level bound devices per target role,
            exposed as ``{{ targets.<role> }}``. Empty/None exposes an empty
            ``targets`` namespace.
        tags: The step's key=value tags, exposed as ``{{ tags.<key> }}``
            (``{{ tags.phase }}``, ``{{ tags.kind }}`` for the two conventional
            keys). Absent/empty leaves the ``tags`` name undefined so a
            reference fails loud instead of inventing a value.
        run_vars: Run-scoped variables exposed as ``{{ run.vars.NAME }}``.
        loop_frames: Active loop frames (``loop_id``/``index``/``item``),
            innermost last, exposed as ``{{ loop.* }}`` and
            ``{{ loops.<loop_id>.* }}``. Absent/empty means the step runs
            outside any loop and the ``loop``/``loops`` names are not defined.
        secret_scope: Filled with the names the step's settings rendered
            with, for the secret fields its handler resolves itself
            (:func:`resolve_step_secret_ref`).

    Returns:
        Tuple of (resolved_config, resolved_params)

    Note:
        Resolved values should never be logged or persisted.
        Use redact_for_logging() before logging any resolved data.
    """
    resolver = await get_template_resolver(
        org_id=org_id or None,
        org_slug=org_slug or None,
        # Only step inputs from pre-tenancy histories can lack org fields;
        # those runs are default-org by migration definition.
        allow_default_fallback=not org_id and not org_slug,
    )

    # Build typed context
    step_ctx = StepTemplateContext(
        run_id=run_id,
        step_id=step_id,
        tags=dict(tags or {}),
        flow_name=flow_name,
        run_name=run_name,
    )

    # Inject step outputs for chaining: {{ steps.NODE_ID.summary }}
    if step_outputs:
        step_ctx.steps = {k: v if v is not None else {} for k, v in step_outputs.items()}

    # Expose global variables as {{ vars.NAME }} in Jinja context
    if resolver.variables:
        step_ctx.vars = dict(resolver.variables)

    # Inject device context: {{ device.hostname }}, {{ devices[0].ip }}, etc.
    if target_devices:
        step_ctx.devices = target_devices
        step_ctx.device = target_devices[0]

    # Run-level bound devices by target role: {{ targets.<role> }} — available
    # to every step regardless of its own targeting (e.g. a container step
    # rendering the names of a launch form's device selection into env vars).
    if target_devices_by_role:
        step_ctx.targets = target_devices_by_role

    # Inject run-scoped variables: {{ run.vars.NAME }}
    if run_vars:
        step_ctx.run_vars = dict(run_vars)

    # Inject loop iteration context: {{ loop.index }}, {{ loop.item }},
    # {{ loops.<loop_id>.index }}. Innermost frame is authoritative for `loop`.
    if loop_frames:
        by_id = {
            f["loop_id"]: {"index": f.get("index", 0), "item": f.get("item")}
            for f in loop_frames
            if isinstance(f, dict) and f.get("loop_id")
        }
        step_ctx.loops = by_id
        innermost = loop_frames[-1]
        if isinstance(innermost, dict):
            step_ctx.loop = {
                "index": innermost.get("index", 0),
                "item": innermost.get("item"),
            }

    # Expose flow params as {{ inputs.NAME }} (namespaced access).
    # When the API resolver produced `resolved_inputs`, it is authoritative:
    # fields it deliberately skipped (hidden/disabled by conditions) must NOT
    # be backfilled from the raw submitted params, or a tampered client could
    # inject values for fields the form never showed. Cross-referencing inputs
    # (e.g. a value of "192.168.{{ inputs['vlan_id'] }}.1") still work because
    # the resolver passes templated strings through verbatim.
    raw_inputs: dict[str, Any] = dict(resolved_inputs or {})

    # Build Jinja env *without* inputs first so we can resolve input defaults
    # that themselves contain {{ vars.X }} references.
    jinja_env = create_jinja_env(resolver)

    # Propagate pre-resolved vars back to context so the globals.update
    # below doesn't overwrite with raw values.
    if "vars" in jinja_env.globals:
        step_ctx.vars = jinja_env.globals["vars"]

    # Merge params with the typed context; the runtime context wins, and a
    # param named like a runtime name is left out even where the step has no
    # value for it (RUNTIME_CONTEXT_NAMES). Both random aliases intentionally
    # share one value so a single template can reference it more than once
    # without producing multiple suffixes.
    random_short_hash = secrets.token_hex(3)
    template_context = {
        **{key: value for key, value in params.items() if key not in RUNTIME_CONTEXT_NAMES},
        **step_ctx.to_dict(),
        "random_short_hash": random_short_hash,
        "some_random_short_hash": random_short_hash,
    }
    template_context["parent_run_name"] = run_name
    reserved_global_keys = set(jinja_env.globals.keys())
    safe_template_context = {
        key: value for key, value in template_context.items() if key not in reserved_global_keys
    }
    jinja_env.globals.update(safe_template_context)

    # Control-flow context must NOT be shadowable by a same-named flow param
    # (params never reach these names above). Re-assert run/loop/loops/tags as
    # authoritative, mirroring how inputs/vars are protected. AttrNamespace
    # keeps a var/loop-id named like a dict method from resolving to that
    # method. Where the step has none, the name is still reserved: pop it so a
    # param named "loop"/"loops"/"tags" cannot masquerade as that context —
    # {{ loop.* }} / {{ tags.* }} then fails loud (StrictUndefined) and the
    # param stays reachable as {{ inputs.loop }} / {{ inputs.tags }}.
    jinja_env.globals["run"] = build_run_namespace(step_ctx.run_vars)
    if step_ctx.tags:
        jinja_env.globals["tags"] = AttrNamespace(step_ctx.tags)
    else:
        jinja_env.globals.pop("tags", None)
    if step_ctx.loop:
        jinja_env.globals["loop"] = AttrNamespace(step_ctx.loop)
    else:
        jinja_env.globals.pop("loop", None)
    if step_ctx.loops:
        jinja_env.globals["loops"] = wrap_loops_namespace(step_ctx.loops)
    else:
        jinja_env.globals.pop("loops", None)
    resolver.set_jinja_env(jinja_env)

    started = time.monotonic()

    try:
        # Seed `inputs` with the raw (unresolved) values *before* pre-resolving
        # them. Input values/defaults may legitimately reference other inputs
        # (e.g. "{{ inputs.region }}"); without this seed the pre-resolution
        # pass below renders against an undefined `inputs` global and fails with
        # "'inputs' is undefined". After resolution we replace it with the
        # fully-resolved values.
        jinja_env.globals["inputs"] = raw_inputs

        # Pre-resolve input values (e.g. default "{{ vars.SMTP_FROM }}")
        resolved_input_values = await _resolve_except_literal(
            resolver, raw_inputs, literal_input_keys, path="inputs"
        )
        jinja_env.globals["inputs"] = resolved_input_values

        # Protected refs may perform synchronous I/O (hvac -> requests); those
        # stay offloaded, while ordinary metadata/input templates render inline.
        # A native key renders once, to its value: rendering it as text too
        # would read any secret() or file() in it twice.
        native_keys = native_config_keys or set()
        resolved_config = await _resolve_value_async(
            resolver,
            {key: value for key, value in config.items() if key not in native_keys},
            path="config",
        )
        for key in native_keys:
            if key in config:
                resolved_config[key] = await _resolve_value_native_async(
                    resolver,
                    config[key],
                    path=f"config.{key}",
                )
        resolved_params = await _resolve_except_literal(
            resolver, params, literal_input_keys, path="params"
        )
        if secret_scope is not None:
            secret_scope.capture(jinja_env.globals)

        logger.debug(
            "Resolved references in step (run_id=%s, step_id=%s, config keys: %s, params keys: %s, elapsed_ms=%.1f)",
            run_id,
            step_id,
            list(config.keys()),
            list(params.keys()),
            (time.monotonic() - started) * 1000,
        )

        return resolved_config, resolved_params

    except Exception as exc:
        extra: dict[str, Any] = {}
        template_path = getattr(exc, "template_path", None)
        template_preview = getattr(exc, "template_preview", None)
        if isinstance(template_path, str):
            extra["template_path"] = template_path
        if isinstance(template_preview, str):
            extra["template_preview"] = template_preview
        logger.exception(
            "Reference resolution failed (run_id=%s, step_id=%s)",
            run_id,
            step_id,
            extra=extra or None,
        )
        raise


def redact_for_logging(data: dict[str, Any]) -> dict[str, Any]:
    """Redact sensitive data for safe logging.

    Use this function to create a safe-to-log version of data
    that may contain resolved secrets.

    Args:
        data: Dictionary that may contain secrets

    Returns:
        New dictionary with secrets redacted
    """
    return redact_secrets_in_dict(data)


def clear_resolver_cache() -> None:
    """Clear all cached resolvers and their backing data.

    Clears backend clients, global variables, and sync resolver caches.
    Call this if backend or variable configuration changes at runtime.
    """
    global _cached_backends, _cached_backends_at
    global _sync_resolvers
    _cached_backends = None
    _cached_backends_at = 0.0
    _cached_variables_by_org.clear()
    _failed_variable_orgs.clear()
    _sync_resolvers = {}
    with _backend_clients_lock:
        _backend_clients.clear()
