# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""FastAPI application for Hegemony API."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware import Middleware

from packages.core import (
    HEGEMONY_VERSION,
    get_build_info,
    get_settings,
    setup_logging,
    setup_metrics,
    setup_tracing,
)
from packages.core.tls import accept_private_cas_as_in_1_0

from .audit_context import bind_audit_context, system_audit_context
from .auth import RBACMiddleware
from .auth.permissions import (
    OVERRIDE_CACHE_TTL_SECONDS,
    lookup_permission,
    refresh_permission_overrides_cache,
)
from .db import async_session_factory, engine, init_db
from .internal_idempotency import InternalIdempotencyMiddleware
from .openapi_docs import API_DESCRIPTION, OPENAPI_TAGS, apply_presentation
from .path_redaction import trace_excluded_urls
from .routers import (
    access_review_router,
    api_tokens_router,
    audit_sinks_router,
    auth_router,
    bff_router,
    bff_runs_router,
    binary_artifacts_router,
    config_exchange_router,
    dashboard_router,
    devices_router,
    docs_router,
    extensions_router,
    file_links_download_router,
    file_links_internal_router,
    file_repositories_router,
    file_uploads_router,
    files_router,
    flow_interface_router,
    flow_subscriptions_router,
    flow_versions_router,
    flows_router,
    git_repositories_router,
    hooks_router,
    internal_router,
    inventory_router,
    monitors_internal_router,
    monitors_router,
    notifications_router,
    orgs_router,
    permissions_router,
    platform_health_router,
    platform_sync_router,
    registry_credentials_router,
    runs_router,
    runtime_router,
    schedules_router,
    secrets_router,
    settings_router,
    sites_router,
    ssh_host_keys_internal_router,
    ssh_host_keys_router,
    step_access_internal_router,
    step_inventory_internal_router,
    step_secrets_internal_router,
    step_secrets_router,
    system_router,
    tf_states_internal_router,
    tf_states_router,
    trusted_cas_internal_router,
    trusted_cas_router,
    variable_contexts_router,
    variables_router,
    webhooks_router,
    workers_router,
)
from .routers.approvals import router as approvals_router
from .routers.audit_log import router as audit_log_router
from .routers.repositories import ensure_default_file_repository
from .routers.settings import ensure_internal_vault_backend
from .services import extensions as extension_service
from .services.inventory.sync import release_expired_sync_claims
from .services.startup_bootstrap import run_startup_bootstrap
from .services.storage.bootstrap import ensure_internal_buckets
from .services.ticket_store import close_ticket_store
from .temporal_client import get_temporal_client

# Initialize settings, logging, and tracing
settings = get_settings()
setup_logging(settings.log_level)
accept_private_cas_as_in_1_0()
setup_tracing("hegemony-api")
setup_metrics("hegemony-api")

logger = logging.getLogger(__name__)

_OPENAPI_HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
_PRODUCTION_LIKE_ENVIRONMENTS = {"staging", "prod", "production"}
_SSE_STREAM_PATHS = {
    "/bff/runs/{run_id}/events/stream",
    "/runs/{run_id}/monitors/stream",
}
_TAG_FILTER_PATHS = {
    "/devices/search",
    "/devices/search/ids",
    "/files",
}

ASGIApp = Callable[
    [Any, Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]],
    Awaitable[None],
]


async def _run_optional_startup_provisioner(
    *,
    enabled: bool,
    disabled_message: str,
    success_message: str,
    failure_message: str,
    provisioner: Callable[[Any], Awaitable[Any]],
) -> None:
    """Run optional startup provisioning and fail fast on unexpected errors."""
    if not enabled:
        logger.info(disabled_message)
        return

    try:
        async with async_session_factory() as session:
            await provisioner(session)
    except Exception:
        logger.exception(failure_message)
        raise

    logger.info(success_message)


async def _recover_interrupted_inventory_syncs_on_startup() -> None:
    """Release orphaned inventory provider sync claims after an API restart.

    Expired leases are released like on every tick; claims with no lease at all
    predate the lease column and are released here, once, because no running
    process can hold them.
    """
    try:
        async with async_session_factory() as session:
            await release_expired_sync_claims(session, include_unleased=True)
    except Exception:
        logger.exception("Inventory provider sync recovery failed; aborting startup")
        raise


async def _run_startup_bootstrap() -> None:
    """Run optional one-shot instance bootstrap from mounted YAML."""
    if not settings.bootstrap_enabled:
        logger.info("Instance bootstrap disabled (HEGEMONY_BOOTSTRAP_ENABLED=false)")
        return

    try:
        async with (
            bind_audit_context(system_audit_context("bootstrap")),
            async_session_factory() as session,
        ):
            result = await run_startup_bootstrap(
                session,
                bootstrap_dir=settings.bootstrap_dir,
                enable_schedules=settings.bootstrap_enable_schedules,
            )
    except Exception:
        logger.exception("Instance bootstrap import failed; aborting startup")
        raise

    logger.info("Instance bootstrap: %s", result.message)


def _strip_http_bearer_security(operation: dict[str, Any]) -> None:
    """Remove HTTPBearer requirement while preserving other security schemes."""
    security = operation.get("security")
    if not isinstance(security, list):
        return

    filtered: list[dict[str, Any]] = []
    for requirement in security:
        if not isinstance(requirement, dict):
            filtered.append(requirement)
            continue

        non_bearer = {key: value for key, value in requirement.items() if key != "HTTPBearer"}
        if non_bearer:
            filtered.append(non_bearer)

    if filtered:
        operation["security"] = filtered
    else:
        operation.pop("security", None)


def _enrich_openapi_security(schema: dict[str, Any]) -> dict[str, Any]:
    """Apply OpenAPI auth metadata from centralized permission registry."""
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return schema

    uses_http_bearer = False
    uses_service_token = False

    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue

        for method, operation in path_item.items():
            if method not in _OPENAPI_HTTP_METHODS or not isinstance(operation, dict):
                continue

            rule = lookup_permission(method.upper(), path)

            # Fail-closed contract: unmatched routes require auth at runtime.
            if rule is None or rule.policy in {"authenticated", "roles"}:
                operation["security"] = [{"HTTPBearer": []}]
                uses_http_bearer = True
                continue

            if rule.policy == "public":
                operation.pop("security", None)
                continue

            if rule.policy == "service":
                _strip_http_bearer_security(operation)
                operation["security"] = [{"ServiceToken": []}]
                uses_service_token = True
                continue

            if rule.policy == "custom":
                # Leave custom-auth endpoints unchanged: a scheme of their own
                # (the registry extension's run-token Basic credential) comes
                # with the route, which FastAPI lists under securitySchemes.
                existing_security = operation.get("security")
                if isinstance(existing_security, list):
                    for requirement in existing_security:
                        if isinstance(requirement, dict) and "HTTPBearer" in requirement:
                            uses_http_bearer = True

    components = schema.setdefault("components", {})
    if isinstance(components, dict):
        security_schemes = components.setdefault("securitySchemes", {})
        if isinstance(security_schemes, dict):
            if uses_http_bearer:
                security_schemes["HTTPBearer"] = {
                    "type": "http",
                    "scheme": "bearer",
                }
                oauth_scheme = _build_oauth2_security_scheme()
                if oauth_scheme is not None:
                    security_schemes["OAuth2"] = oauth_scheme
                    _add_oauth2_to_bearer_operations(paths)
            if uses_service_token:
                security_schemes["ServiceToken"] = {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                }

    return schema


def _build_oauth2_security_scheme() -> dict[str, Any] | None:
    """Build the OAuth2 Authorization Code + PKCE scheme pointing at Keycloak."""
    current_settings = get_settings()
    issuer = (
        current_settings.keycloak_public_issuer or current_settings.keycloak_issuer or ""
    ).rstrip("/")
    if not issuer:
        return None
    return {
        "type": "oauth2",
        "description": (
            "Sign in through Keycloak (OpenID Connect, Authorization Code with PKCE). "
            "In Swagger UI, use the Authorize button. The URLs are those of the "
            "instance that serves the contract; the contract published with the "
            "documentation carries the placeholder host `keycloak.example.com`."
        ),
        "flows": {
            "authorizationCode": {
                "authorizationUrl": f"{issuer}/protocol/openid-connect/auth",
                "tokenUrl": f"{issuer}/protocol/openid-connect/token",
                "scopes": {
                    "openid": "OpenID Connect",
                    "profile": "User profile",
                    "email": "User email",
                },
            }
        },
    }


def _add_oauth2_to_bearer_operations(paths: dict[str, Any]) -> None:
    """Offer OAuth2 alongside HTTPBearer on every protected operation."""
    for path_item in paths.values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method not in _OPENAPI_HTTP_METHODS or not isinstance(operation, dict):
                continue
            security = operation.get("security")
            if not isinstance(security, list):
                continue
            if any(isinstance(req, dict) and "HTTPBearer" in req for req in security) and not any(
                isinstance(req, dict) and "OAuth2" in req for req in security
            ):
                security.append({"OAuth2": ["openid", "profile", "email"]})


def _enrich_openapi_sse_contracts(schema: dict[str, Any]) -> dict[str, Any]:
    """Normalize SSE routes so generated clients/docs reflect the actual contract."""
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return schema

    for path in _SSE_STREAM_PATHS:
        path_item = paths.get(path)
        if not isinstance(path_item, dict):
            continue

        operation = path_item.get("get")
        if not isinstance(operation, dict):
            continue

        parameters = operation.get("parameters")
        if isinstance(parameters, list):
            for parameter in parameters:
                if not isinstance(parameter, dict):
                    continue
                if parameter.get("name") == "ticket" and parameter.get("in") == "query":
                    parameter["required"] = True
                    schema_obj = parameter.get("schema")
                    if isinstance(schema_obj, dict):
                        any_of = schema_obj.get("anyOf")
                        if isinstance(any_of, list):
                            non_null_variants = [
                                variant
                                for variant in any_of
                                if not (isinstance(variant, dict) and variant.get("type") == "null")
                            ]
                            if len(non_null_variants) == 1 and isinstance(
                                non_null_variants[0], dict
                            ):
                                merged_schema = dict(non_null_variants[0])
                                for key in ("title", "description"):
                                    if key in schema_obj and key not in merged_schema:
                                        merged_schema[key] = schema_obj[key]
                                parameter["schema"] = merged_schema

        responses = operation.get("responses")
        if not isinstance(responses, dict):
            continue

        success = responses.get("200")
        if not isinstance(success, dict):
            continue

        success["content"] = {
            "text/event-stream": {
                "schema": {
                    "type": "string",
                }
            }
        }

    return schema


def _enrich_openapi_tag_filters(schema: dict[str, Any]) -> dict[str, Any]:
    """Expose typed deepObject tag filters (devices, files) for generated clients."""
    from .schemas import TagFilters

    components = schema.setdefault("components", {})
    if isinstance(components, dict):
        schemas = components.setdefault("schemas", {})
        if isinstance(schemas, dict):
            schemas["TagFilters"] = TagFilters.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )

    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return schema

    for path in _TAG_FILTER_PATHS:
        path_item = paths.get(path)
        if not isinstance(path_item, dict):
            continue
        operation = path_item.get("get")
        if not isinstance(operation, dict):
            continue
        parameters = operation.setdefault("parameters", [])
        if not isinstance(parameters, list):
            continue
        for parameter in parameters:
            if not isinstance(parameter, dict):
                continue
            if parameter.get("name") == "tags" and parameter.get("in") == "query":
                parameter.update(
                    {
                        "style": "deepObject",
                        "explode": True,
                        "required": False,
                        "schema": {"$ref": "#/components/schemas/TagFilters"},
                    }
                )
                break

    return schema


def _rbac_middleware_factory(
    app: ASGIApp,
    /,
    *args: object,
    **kwargs: object,
) -> ASGIApp:
    """Build RBAC ASGI middleware stack entry."""
    return RBACMiddleware(app)


def _should_warn_for_memory_ticket_store(ticket_store: str, environment: str) -> bool:
    """Return whether startup should warn about the single-instance ticket store."""
    return ticket_store.lower() == "memory" and environment.lower() in _PRODUCTION_LIKE_ENVIRONMENTS


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler with graceful shutdown."""
    logger.info(
        "Starting Hegemony API",
        extra={"action": "api_starting", **get_build_info().log_fields()},
    )

    # Warn if auth is disabled (dev mode only)
    if settings.auth_disabled:
        logger.warning(
            "Authentication is DISABLED (HEGEMONY_AUTH_DISABLED=true). "
            "This should only be used for local development!"
        )

    # With the in-memory backend, tickets created on one API instance are
    # invisible to others, so SSE auth breaks behind a load balancer.
    if _should_warn_for_memory_ticket_store(settings.bff_ticket_store, settings.environment):
        logger.warning(
            "BFF session tickets use the in-memory store, which only supports a single "
            "API instance. Running multiple API replicas will cause intermittent SSE "
            "auth failures. Set HEGEMONY_BFF_TICKET_STORE=valkey for multi-replica "
            "deployments. See docs/deployment/production-hardening.md."
        )

    await init_db()
    logger.info("Database initialized")

    # Platform settings a platform admin stored in the UI win over the
    # environment; apply them before anything below reads a setting.
    from packages.core.settings_overrides import add_change_listener, apply_log_level

    from .services.platform_configuration import refresh_overrides

    add_change_listener(apply_log_level)
    try:
        await refresh_overrides(async_session_factory, at_startup=True)
    except Exception:
        logger.warning("Could not load the platform settings stored in the UI", exc_info=True)

    await _recover_interrupted_inventory_syncs_on_startup()

    # Snapshot API process env var names (names only, never values) for picker
    from .services import env_registry

    env_registry.snapshot_api_keys()

    # Startup provisioning and bootstrap create org-scoped rows (default file
    # repository, Configuration Exchange bundle imports) outside any request.
    # Run them under the default organization so the tenancy flush guard
    # stamps org_id — pre-existing single-tenant deployments keep their data
    # exactly where migration 027 backfilled it.
    from .auth.org_cache import get_org_by_ref
    from .tenancy import DEFAULT_ORG_ID, current_org_id

    startup_org_id = DEFAULT_ORG_ID
    try:
        default_org = await get_org_by_ref(settings.default_org_slug, async_session_factory)
        if default_org is not None:
            startup_org_id = default_org.id
    except Exception as e:
        logger.warning("Default org lookup failed at startup; using fixed id: %s", e)

    org_token = current_org_id.set(startup_org_id)
    try:
        await _run_optional_startup_provisioner(
            enabled=settings.openbao_internal_enabled,
            disabled_message=(
                "Internal OpenBao backend provisioning disabled "
                "(HEGEMONY_OPENBAO_INTERNAL_ENABLED=false)"
            ),
            success_message="Internal OpenBao backend ensured",
            failure_message="Internal OpenBao backend initialization failed; aborting startup",
            provisioner=ensure_internal_vault_backend,
        )

        # Buckets first: the repository bootstrap below probes the endpoint,
        # and instance bootstrap later catalogs the seeded objects.
        await _run_optional_startup_provisioner(
            enabled=settings.s3_internal_enabled,
            disabled_message=(
                "Object store bucket bootstrap disabled (HEGEMONY_S3_INTERNAL_ENABLED=false)"
            ),
            # The bootstrap logs its own outcome (buckets created, store
            # unreachable, creation refused); this line only marks the step.
            success_message="Object store bucket bootstrap finished",
            failure_message="Object store bucket bootstrap failed; aborting startup",
            provisioner=ensure_internal_buckets,
        )

        await _run_optional_startup_provisioner(
            enabled=settings.s3_internal_enabled,
            disabled_message=(
                "Default file repository provisioning disabled (HEGEMONY_S3_INTERNAL_ENABLED=false)"
            ),
            success_message="Default file repository ensured",
            failure_message="Default file repository initialization failed; aborting startup",
            provisioner=ensure_default_file_repository,
        )

        # Per-org file repositories are backfilled by the recurring
        # file_repository_backfill maintenance job (new orgs are provisioned
        # at creation time) — startup stays application wiring only, and a
        # partially failed sweep surfaces as a FAILED job run.

        await _run_startup_bootstrap()
    finally:
        current_org_id.reset(org_token)

    # Load permission overrides cache once at startup (best-effort)
    try:
        await refresh_permission_overrides_cache(async_session_factory)
        logger.info("Permission overrides cache refreshed at startup")
    except Exception as e:
        logger.warning("Permission overrides cache initial refresh failed: %s", e)

    # Pre-warm Temporal client connection
    app.state.temporal_client = None
    try:
        app.state.temporal_client = await get_temporal_client()
        logger.info("Temporal client connected")
    except Exception as e:
        logger.warning(f"Temporal client connection failed on startup: {e}")
        # Don't fail startup - readiness probe will return 503

    # Start async git push dispatcher
    import asyncio

    from .services.sync.flow_git.queue import run_dispatcher_loop

    git_push_task = asyncio.create_task(run_dispatcher_loop(async_session_factory))

    _restart_count = 0
    _max_restarts = 1
    _restart_cooldown = 5.0  # seconds

    def _on_dispatcher_done(task: asyncio.Task) -> None:
        nonlocal _restart_count, git_push_task
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("Git push dispatcher crashed: %s", exc, exc_info=exc)
            if _restart_count < _max_restarts:
                _restart_count += 1
                logger.info("Restarting git push dispatcher (attempt %d)", _restart_count)

                async def _delayed_restart() -> None:
                    await asyncio.sleep(_restart_cooldown)
                    await run_dispatcher_loop(async_session_factory)

                git_push_task = asyncio.create_task(_delayed_restart())
                git_push_task.add_done_callback(_on_dispatcher_done)
            else:
                logger.error("Git push dispatcher exceeded max restarts, not restarting")

    git_push_task.add_done_callback(_on_dispatcher_done)
    logger.info("Git push dispatcher started")

    # Start background task to periodically refresh permission overrides cache
    async def _permission_refresh_loop() -> None:
        while True:
            try:
                await refresh_permission_overrides_cache(async_session_factory)
            except Exception as e:  # pragma: no cover - runtime resilience
                logger.warning("Permission overrides cache refresh failed: %s", e)
            await asyncio.sleep(OVERRIDE_CACHE_TTL_SECONDS)

    permission_refresh_task = asyncio.create_task(_permission_refresh_loop())
    logger.info("Permission overrides refresh task started")

    # Follow the platform settings other replicas store in the UI.
    from packages.core.settings_overrides import REFRESH_SECONDS

    async def _platform_settings_refresh_loop() -> None:
        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            try:
                await refresh_overrides(async_session_factory)
            except Exception as e:  # pragma: no cover - runtime resilience
                logger.warning("Platform settings refresh failed: %s", e)

    platform_settings_task = asyncio.create_task(_platform_settings_refresh_loop())

    # An extension whose own tables are behind its newest revision is refused
    # before any of its hooks run; the migrate command upgrades them.
    from .extension_migrations import refuse_extensions_behind

    await refuse_extensions_behind(engine)

    # HEGEMONY_EXTENSIONS_ENABLE switches on the extensions it names that were
    # never switched, with their enable checks; a failing one stays off.
    await extension_service.enable_listed_extensions(settings)
    # Enabled extensions get their per-process setup; a failing one is logged
    # and the platform still starts.
    await extension_service.start_extensions(settings)
    # Then this replica follows the switches the other replicas make.
    extension_reconcile_task = asyncio.create_task(extension_service.reconcile_loop(settings))

    # The audit stream: one instance at a time sends (a lease), the rest wait.
    from .services.audit_stream.dispatcher import run_dispatcher_loop as run_audit_stream_loop

    audit_stream_stop = asyncio.Event()
    audit_stream_task: asyncio.Task | None = None
    if settings.audit_stream_enabled:
        audit_stream_task = asyncio.create_task(
            run_audit_stream_loop(async_session_factory, audit_stream_stop)
        )

    yield

    # Graceful shutdown
    logger.info("Shutting down Hegemony API")

    extension_reconcile_task.cancel()
    with suppress(asyncio.CancelledError):
        await extension_reconcile_task
    platform_settings_task.cancel()
    with suppress(asyncio.CancelledError):
        await platform_settings_task
    await extension_service.stop_extensions(settings)

    # Stop the audit stream; it gives its lease up so another instance takes over.
    if audit_stream_task is not None:
        audit_stream_stop.set()
        try:
            await asyncio.wait_for(audit_stream_task, timeout=10)
        except TimeoutError:
            audit_stream_task.cancel()
            with suppress(asyncio.CancelledError):
                await audit_stream_task
        logger.info("Audit stream dispatcher stopped")

    # Cancel git push dispatcher
    git_push_task.cancel()
    with suppress(asyncio.CancelledError):
        await git_push_task
    logger.info("Git push dispatcher stopped")
    # Cancel permission refresh task
    permission_refresh_task.cancel()
    with suppress(asyncio.CancelledError):
        await permission_refresh_task
    logger.info("Permission overrides refresh task stopped")

    await close_ticket_store()
    logger.info("BFF ticket store closed")

    # Temporal SDK handles connection cleanup automatically
    # No explicit close() needed - temporalio.client.Client doesn't expose close() in v1.4.0+

    # Dispose SQLAlchemy engine
    try:
        await engine.dispose()
        logger.info("Database engine disposed")
    except Exception as e:
        logger.warning(f"Error disposing database engine: {e}")


app = FastAPI(
    title="Hegemony API",
    description=API_DESCRIPTION,
    version=HEGEMONY_VERSION,
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
    # RBAC first: the idempotency middleware keeps answers per verified service.
    middleware=[
        Middleware(_rbac_middleware_factory),
        Middleware(InternalIdempotencyMiddleware),  # type: ignore[arg-type]
    ],
    # Disable built-in docs UI; we re-register below so the bundled JS fetches
    # the schema through the UI's /api proxy (which strips /api/ before reaching
    # FastAPI). Schema itself is still served at /openapi.json by default.
    docs_url=None,
    redoc_url=None,
)


def custom_openapi() -> dict[str, Any]:
    """Generate OpenAPI schema enriched from centralized RBAC permissions."""
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    schema = _enrich_openapi_tag_filters(
        _enrich_openapi_sse_contracts(_enrich_openapi_security(schema))
    )
    # Servers, tag groups and the x-internal marks: see openapi_docs.py.
    app.openapi_schema = apply_presentation(schema, ticket_stream_paths=_SSE_STREAM_PATHS)
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]

# Instrument FastAPI with OpenTelemetry. High-frequency health/heartbeat/tick
# endpoints carry no debugging value and would otherwise flood traces (and the
# console exporter) with a span per poll, so they are excluded. So are file
# download links (/dl/<token>/<filename>): a span records the request path,
# and the token in it is the link's credential. Operators extend the list
# with OTEL_PYTHON_FASTAPI_EXCLUDED_URLS (or OTEL_PYTHON_EXCLUDED_URLS), read
# as Settings.otel_excluded_urls; the list passed here would otherwise replace
# theirs.
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app, excluded_urls=trace_excluded_urls(settings.otel_excluded_urls)
    )
except ImportError:
    logger.warning("OpenTelemetry FastAPI instrumentation not available")


# CORS middleware for UI
# Parse comma-separated origins or use wildcard for dev
# Added after constructor middleware so CORS wraps all responses including auth failures
def _cors_origin_list(value: str) -> list[str]:
    return ["*"] if value == "*" else [o.strip() for o in value.split(",")]


class _SettingsCORSMiddleware(CORSMiddleware):
    """CORS that checks an origin against the current ``cors_origins`` setting.

    A value changed under Settings -> Platform Configuration applies to the
    next request. The middleware is always built without Starlette's
    allow-all mode (which it fixes at startup and which skips this check),
    so ``*`` (development only) is honoured here by answering every origin
    with that origin, as Starlette does for ``*`` with credentials anyway.
    """

    def is_allowed_origin(self, origin: str) -> bool:
        origins = _cors_origin_list(get_settings().cors_origins)
        if "*" in origins:
            return True
        return origin in origins


app.add_middleware(
    _SettingsCORSMiddleware,  # type: ignore[arg-type]  # starlette typing issue
    # Empty on purpose: the origin check reads the current setting per request.
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # A UI on another origin can read only the headers named here.
    expose_headers=["Retry-After"],
)


@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    """Liveness probe - is the process running?"""
    return {"status": "healthy", "timestamp": datetime.now(UTC).isoformat()}


# Each dependency gets this long per /ready call. Two of them fit inside the
# 5-second budget of the compose healthchecks and the scheduler's poll, so a
# hung dependency reads as "not ready" instead of a probe that never answers.
READY_PROBE_TIMEOUT_SECONDS = 2.0


async def _probe_database() -> None:
    async with asyncio.timeout(READY_PROBE_TIMEOUT_SECONDS):
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))


async def _probe_temporal(request: Request) -> None:
    """Check Temporal, reconnecting first when the startup client is missing.

    The reconnect and the health check share one deadline: ``Client.connect``
    takes no timeout of its own, and without one an anonymous caller could
    hold a request open on an outbound connect for as long as it hangs.
    """
    async with asyncio.timeout(READY_PROBE_TIMEOUT_SECONDS):
        temporal_client = getattr(request.app.state, "temporal_client", None)
        if temporal_client is None:
            temporal_client = await get_temporal_client()
            request.app.state.temporal_client = temporal_client
            logger.info("Temporal client reconnected during readiness check")
        await temporal_client.service_client.check_health()


# ``/ready`` is ``policy: public`` (auth/actions.yaml: system:health), so anyone
# who can reach the deployment can call it. The body therefore says only ready or
# not ready: which dependency failed, and why, goes to the log, and the admin-only
# ``/platform/health`` reports each subsystem. The docstring below is published in
# the OpenAPI schema.
@app.get("/ready", tags=["Health"])
async def readiness_check(request: Request) -> JSONResponse:
    """Readiness probe - can we serve traffic?

    Checks the database and Temporal, each within a short deadline. Returns
    200 (`ready`) if both pass and 503 (`not_ready`) if either fails. The body
    does not say which one failed: the API log does, and the admin-only
    `GET /platform/health` reports each subsystem.
    """
    all_healthy = True

    try:
        await _probe_database()
    except Exception as e:
        all_healthy = False
        logger.warning(f"Database readiness check failed: {type(e).__name__}: {e}")

    try:
        await _probe_temporal(request)
    except Exception as e:
        all_healthy = False
        logger.warning(f"Temporal readiness check failed: {type(e).__name__}: {e}")

    return JSONResponse(
        status_code=200 if all_healthy else 503,
        content={
            "status": "ready" if all_healthy else "not_ready",
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )


# Include routers
app.include_router(docs_router)
app.include_router(auth_router)
app.include_router(system_router)
app.include_router(audit_log_router)
app.include_router(api_tokens_router)
app.include_router(bff_router)
app.include_router(sites_router)
app.include_router(devices_router)
app.include_router(flows_router)
app.include_router(flow_interface_router)
app.include_router(flow_versions_router)
app.include_router(workers_router)
app.include_router(runs_router)
app.include_router(bff_runs_router)
app.include_router(schedules_router)
app.include_router(approvals_router)
app.include_router(internal_router)
app.include_router(inventory_router)
app.include_router(runtime_router)
app.include_router(monitors_router)
app.include_router(monitors_internal_router)
app.include_router(file_repositories_router)
app.include_router(file_uploads_router)
app.include_router(files_router)
app.include_router(git_repositories_router)
app.include_router(registry_credentials_router)
app.include_router(ssh_host_keys_router)
app.include_router(ssh_host_keys_internal_router)
app.include_router(file_links_internal_router)
app.include_router(file_links_download_router)
app.include_router(step_access_internal_router)
app.include_router(step_inventory_internal_router)
app.include_router(step_secrets_internal_router)
app.include_router(notifications_router)
app.include_router(orgs_router)
app.include_router(flow_subscriptions_router)
# Before secrets_router: /secrets/step-writes must match before /secrets/{secret_id}.
app.include_router(step_secrets_router)
app.include_router(secrets_router)
app.include_router(tf_states_router)
app.include_router(tf_states_internal_router)
app.include_router(trusted_cas_router)
app.include_router(trusted_cas_internal_router)
app.include_router(settings_router)
app.include_router(audit_sinks_router)
app.include_router(permissions_router)
app.include_router(platform_sync_router)
app.include_router(variable_contexts_router)
app.include_router(variables_router)
app.include_router(webhooks_router)
app.include_router(hooks_router)
app.include_router(config_exchange_router)
app.include_router(binary_artifacts_router)
app.include_router(dashboard_router)
app.include_router(platform_health_router)
app.include_router(access_review_router)
app.include_router(extensions_router)

# Installed extensions last: their routes must not shadow the platform's, and
# each answers 404 while a platform admin has the extension disabled.
extension_service.mount_extensions(app)


# Note: Use apps/api/run.py as the canonical entrypoint
# No __main__ block here to avoid port configuration drift
