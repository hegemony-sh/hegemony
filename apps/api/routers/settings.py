# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Settings management endpoints.

This module provides endpoints for managing application settings stored in DB.
Currently supports:
- Secrets backends configuration (OpenBao, etc.)

Sensitive configuration values use Jinja template syntax:
- {{ env('VAR_NAME') }} - resolved from environment variable
- {{ file('FILENAME') }} - resolved from Docker secrets directory (/run/secrets/)

These templates are stored as-is in the database and resolved JIT by the worker.
"""

import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import AuditResourceType, InstalledPluginState
from packages.core.secret_backends.registry import (
    deep_thaw,
    is_known_backend_type,
    list_backend_types,
)
from packages.core.settings import current_setting_name
from packages.core.settings_catalog import redact_credentials
from packages.core.templates import find_secret_ref_schemes

from ..audit import emit_audit_log, entity_to_dict, get_actor_info
from ..auth import CurrentPrincipal, Principal, is_platform_admin, lookup_permission
from ..auth.org_resolution import platform_roles
from ..db import get_db
from ..models import SecretBackend
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ConflictDetail,
    EnvironmentVariablesAdminResponse,
    InstalledPluginGroup,
    InstalledPluginInfo,
    InstalledPluginsResponse,
    InstalledPluginTypeInfo,
    MaintenanceJobRead,
    MaintenanceJobsResponse,
    PlatformConfigurationExport,
    PlatformConfigurationResponse,
    PlatformSettingProblem,
    PlatformSettingRead,
    PlatformSettingUpdate,
    SecretBackendCreate,
    SecretBackendInfo,
    SecretBackendItemsResponse,
    SecretBackendRead,
    SecretBackendTestResponse,
    SecretBackendTypeInfo,
    SecretBackendTypesResponse,
    SecretBackendUpdate,
    WorkerEnvironmentReport,
)
from ..services import env_registry, platform_configuration as platform_config
from ..services.connection_checks import record_connection_test
from ..services.maintenance import list_job_states as list_maintenance_job_states
from ..services.platform_configuration import build_platform_configuration
from ..services.secret_backend_validation import (
    INTERNAL_VAULT_TAG,
    SecretBackendConflictError,
    SecretBackendValidationError,
    contains_secret_reference as _contains_secret_reference,
    escape_like as _escape_like,
    redact_sensitive_config,
    scheme_referenced_by_other_backend_configs,
    secret_reference_pattern as _secret_reference_pattern,
    validate_placeholder_refs,
    validate_scheme_not_reserved,
    validate_scheme_unique,
    validate_tier0_secret_refs,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

# Fields to include in audit log snapshots
SECRETS_BACKEND_AUDIT_FIELDS = [
    "id",
    "tag",
    "name",
    "type",
    "schema_type",
    "is_default",
    "enabled",
    "read_only",
    "description",
    # Note: config is NOT included to avoid leaking sensitive placeholder names
]

# Internal OpenBao backend (auto-provisioned). INTERNAL_VAULT_TAG lives in
# services.secret_backend_validation (the tier-0 rules need it) and is re-exported here.
#
# The bundled backend is OpenBao (the Linux Foundation fork of HashiCorp Vault), served
# by the openbao-internal compose overlay. The tag and the reference scheme deliberately
# stay "vault_internal" and "vault": they are the address every existing
# {{ secret('vault://...') }} reference resolves through, and renaming them would break
# every stored reference for a cosmetic gain. ensure_internal_vault_backend reconciles
# the type, name and config below on every startup, so an instance that previously ran
# an older overlay migrates itself with no database migration.
INTERNAL_VAULT_NAME = "Internal OpenBao"
# ensure_internal_vault_backend migrates rows still carrying the older "vault"/"vault_kv2"
# types (both stay registered so manually created rows keep resolving).
INTERNAL_VAULT_TYPE = "openbao"
INTERNAL_VAULT_SCHEMA = "vault_approle"
INTERNAL_VAULT_DESCRIPTION = "Managed internal OpenBao backend (auto-provisioned)"
INTERNAL_VAULT_SCHEME = "vault"
INTERNAL_VAULT_ADDRESS = "https://openbao:8200"
INTERNAL_VAULT_KV_MOUNT = "hegemony"
# The CA the openbao-prep container generates on first boot. Mounted read-only into the
# API and worker; only the certificate, never a key.
INTERNAL_VAULT_CA_CERT_FILE = "/openbao/tls/ca.crt"
# Credential files written by openbao-init, mounted read-only from the shared creds
# volume. These are passed as *paths*, not as {{ file(...) }} placeholders, and that is
# load-bearing: a placeholder is resolved to a literal value once, when the host builds
# the backend client, so a rotated credential would never be picked up. The plugin
# re-reads a *_file path on every authentication, which is what makes openbao-init's
# secret-ID rotation work without restarting the API or worker.
#
# The directory is not hardcoded: it follows HEGEMONY_SECRETS_DIR, the same setting the
# builtin file() resolver reads from, so a deployment that moves its mount point does
# not end up with the two pointing at different places.
INTERNAL_VAULT_ROLE_ID_FILE = "hegemony_vault_api_role_id"
INTERNAL_VAULT_SECRET_ID_FILE = "hegemony_vault_api_secret_id"
INTERNAL_VAULT_WORKER_ROLE_ID_FILE = "hegemony_vault_worker_role_id"
INTERNAL_VAULT_WORKER_SECRET_ID_FILE = "hegemony_vault_worker_secret_id"


def build_internal_vault_backend_config() -> dict:
    """Build config for the internal OpenBao backend using credential file paths."""
    import posixpath

    from packages.core import get_settings

    # posixpath.join rather than an f-string over a stripped prefix: it is correct for a
    # trailing slash, for no trailing slash, and for "/" itself without the reader having
    # to check. Container paths, so posixpath even if the API ever runs on Windows.
    creds_dir = get_settings().secrets_dir
    return {
        "address": INTERNAL_VAULT_ADDRESS,
        "kv_mount": INTERNAL_VAULT_KV_MOUNT,
        "ca_cert_file": INTERNAL_VAULT_CA_CERT_FILE,
        "verify_ssl": True,
        "api_role_id_file": posixpath.join(creds_dir, INTERNAL_VAULT_ROLE_ID_FILE),
        "api_secret_id_file": posixpath.join(creds_dir, INTERNAL_VAULT_SECRET_ID_FILE),
        "worker_role_id_file": posixpath.join(creds_dir, INTERNAL_VAULT_WORKER_ROLE_ID_FILE),
        "worker_secret_id_file": posixpath.join(creds_dir, INTERNAL_VAULT_WORKER_SECRET_ID_FILE),
    }


# =============================================================================
# Environment Variables (read-only discovery)
# =============================================================================


@router.get(
    "/environment-variables",
    response_model=EnvironmentVariablesAdminResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_environment_variables() -> EnvironmentVariablesAdminResponse:
    """Return all env var *names* discovered across API and worker processes.

    Names only — values are intentionally never exposed. Worker entries are
    populated by self-registration POSTs to ``/internal/runtime/env-keys`` and
    cleared by graceful-shutdown DELETE requests.
    """
    return EnvironmentVariablesAdminResponse(
        api_keys=env_registry.get_api_keys(),
        workers=[
            WorkerEnvironmentReport(worker_id=worker_id, keys=keys)
            for worker_id, keys in env_registry.get_worker_reports()
        ],
        merged=env_registry.merged_entries(),
    )


@router.get(
    "/platform-configuration",
    response_model=PlatformConfigurationResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_platform_configuration(
    db: AsyncSession = Depends(get_db),
) -> PlatformConfigurationResponse:
    """Return every platform setting, by section, as the API process runs with it.

    Secrets are masked: their value and default are always null, and only
    ``is_set`` says whether they have a value. Passwords inside URLs are
    replaced by ``***``. Each setting says where its value came from and
    whether it can only be set in the environment.
    """
    return build_platform_configuration(rows=await platform_config.stored_overrides(db))


@router.get(
    "/platform-configuration/export",
    response_model=PlatformConfigurationExport,
    responses=AUTH_ERROR_RESPONSES,
)
async def export_platform_configuration(
    response: Response,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformConfigurationExport:
    """Download every platform setting as a JSON file.

    Values are as the page shows them: a secret is never included (only
    whether it is set), and passwords inside URLs are replaced by ``***``.
    Each entry says whether an import may set it.
    """
    _actor_sub, actor_username = get_actor_info(principal)
    configuration = build_platform_configuration(rows=await platform_config.stored_overrides(db))
    export = platform_config.build_export(configuration, exported_by=actor_username)
    stamp = export.exported_at.strftime("%Y%m%dT%H%M%SZ")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="hegemony-platform-configuration-{stamp}.json"'
    )
    return export


def _setting_read(key: str, configuration: PlatformConfigurationResponse) -> PlatformSettingRead:
    return next(
        setting
        for group in configuration.groups
        for setting in group.settings
        if setting.key == key
    )


def _setting_error(exc: Exception) -> HTTPException | JSONResponse:
    if isinstance(exc, platform_config.UnknownSettingError):
        return HTTPException(status_code=404, detail="No platform setting has this name")
    if isinstance(exc, platform_config.NotEditableError):
        return HTTPException(
            status_code=409,
            detail=f"This setting can only be set in the environment: {exc}",
        )
    assert isinstance(exc, platform_config.SettingsOverrideError)
    return JSONResponse(
        status_code=422,
        content=PlatformSettingProblem(
            detail="The value was refused", problems=exc.problems
        ).model_dump(),
    )


async def _apply_stored(db: AsyncSession) -> None:
    """Apply what is now stored to this API process at once.

    Other replicas, the workers and the scheduler apply it on their next
    refresh, within seconds.
    """
    rows = await platform_config.stored_overrides(db)
    platform_config.apply_overrides({key: row.value for key, row in rows.items()})


_SETTING_RESPONSES: dict[int | str, dict[str, Any]] = {
    **AUTH_ERROR_RESPONSES,
    404: {"description": "No platform setting has this name"},
    409: {"description": "The setting can only be set in the environment"},
    422: {"description": "The value does not validate", "model": PlatformSettingProblem},
}


@router.put(
    "/platform-configuration/{key}",
    response_model=PlatformSettingRead,
    responses=_SETTING_RESPONSES,
)
async def update_platform_setting(
    key: str,
    body: PlatformSettingUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformSettingRead | JSONResponse:
    """Store a value for an editable platform setting; it wins over the environment.

    The value is validated together with every other setting, as at startup.
    This API process applies it at once; the other processes within seconds. A
    setting marked ``restart_required`` applies after a restart.
    """
    key = current_setting_name(key)
    actor_sub, actor_username = get_actor_info(principal)
    try:
        previous, previous_stored, row = await platform_config.set_setting(
            db, key, body.value, updated_by=actor_username
        )
    except (
        platform_config.UnknownSettingError,
        platform_config.NotEditableError,
        platform_config.SettingsOverrideError,
    ) as exc:
        await db.rollback()
        error = _setting_error(exc)
        if isinstance(error, HTTPException):
            raise error from exc
        return error
    await emit_audit_log(
        db=db,
        event_type="entity.updated" if previous_stored else "entity.created",
        action="update" if previous_stored else "create",
        outcome="success",
        resource_type=AuditResourceType.PLATFORM_SETTING,
        resource_id=key,
        resource_name=key,
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"value": redact_credentials(previous), "stored": previous_stored},
        after_state={"value": redact_credentials(row.value), "stored": True},
    )
    await db.commit()
    await _apply_stored(db)
    rows = await platform_config.stored_overrides(db)
    return _setting_read(key, build_platform_configuration(rows=rows))


@router.delete(
    "/platform-configuration/{key}",
    response_model=PlatformSettingRead,
    responses=_SETTING_RESPONSES,
)
async def reset_platform_setting(
    key: str,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PlatformSettingRead | JSONResponse:
    """Remove the stored value: the environment variable or the default applies again.

    Removing a value that is not stored changes nothing.
    """
    key = current_setting_name(key)
    try:
        row = await platform_config.clear_setting(db, key)
    except (
        platform_config.UnknownSettingError,
        platform_config.NotEditableError,
        platform_config.SettingsOverrideError,
    ) as exc:
        await db.rollback()
        error = _setting_error(exc)
        if isinstance(error, HTTPException):
            raise error from exc
        return error
    if row is not None:
        actor_sub, actor_username = get_actor_info(principal)
        await emit_audit_log(
            db=db,
            event_type="entity.deleted",
            action="delete",
            outcome="success",
            resource_type=AuditResourceType.PLATFORM_SETTING,
            resource_id=key,
            resource_name=key,
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state={"value": redact_credentials(row.value), "stored": True},
        )
        await db.commit()
        await _apply_stored(db)
    rows = await platform_config.stored_overrides(db)
    return _setting_read(key, build_platform_configuration(rows=rows))


@router.get(
    "/maintenance/jobs",
    response_model=MaintenanceJobsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_maintenance_jobs(
    db: AsyncSession = Depends(get_db),
) -> MaintenanceJobsResponse:
    """Return registered maintenance jobs with last-run and derived health state."""
    states = await list_maintenance_job_states(db, now=datetime.now(UTC))
    return MaintenanceJobsResponse(
        jobs=[
            MaintenanceJobRead(
                name=state.name,
                description=state.description,
                enabled=state.enabled,
                interval_seconds=state.interval_seconds,
                lease_seconds=state.lease_seconds,
                last_status=state.last_status,
                last_started_at=state.last_started_at,
                last_finished_at=state.last_finished_at,
                next_run_at=state.next_run_at,
                last_duration_ms=state.last_duration_ms,
                last_scanned=state.last_scanned,
                last_affected=state.last_affected,
                last_error=state.last_error,
                notes=state.notes,
                is_overdue=state.is_overdue,
                is_running_stale=state.is_running_stale,
                health=state.health,
            )
            for state in states
        ]
    )


# =============================================================================
# Secrets Backends Endpoints
# =============================================================================


def _may_test_backends(principal: Principal) -> bool:
    """Whether the caller may test secret backends, and so read why a test failed.

    Backends are shared by every organization and the list is open to viewers;
    the failure text is the external store's own and can name its internals.
    Resolved through the registry, so an allocation of ``secret_backend:test``
    moves this with it.
    """
    rule = lookup_permission("POST", f"/settings/secrets-backends/{UUID(int=0)}/test")
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    return rule.policy == "roles" and bool(platform_roles(principal) & set(rule.required_roles))


@router.get(
    "/secrets-backends",
    response_model=list[SecretBackendInfo],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_secrets_backends(
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> list[SecretBackendInfo]:
    """List all configured secrets backends.

    Returns summary info for use in dropdowns and secret creation forms.
    """
    result = await db.execute(
        select(SecretBackend).order_by(
            SecretBackend.is_default.desc(),
            SecretBackend.name,
        )
    )
    infos = [SecretBackendInfo.model_validate(b) for b in result.scalars().all()]
    if not _may_test_backends(principal):
        for info in infos:
            info.last_test_error = None
    return infos


@router.get(
    "/secret-backend-types",
    response_model=SecretBackendTypesResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_secret_backend_types() -> SecretBackendTypesResponse:
    """List registered secret backend types and configuration schemas."""
    infos = [
        SecretBackendTypeInfo(
            backend_type=item.backend_type,
            display_name=item.display_name,
            description=item.description,
            config_schema=deep_thaw(item.config_schema),
            default_config=deep_thaw(item.default_config),
            hidden=item.hidden,
        )
        for item in list_backend_types()
    ]
    return SecretBackendTypesResponse(items=infos)


@router.get(
    "/plugins",
    response_model=InstalledPluginsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_installed_plugins(principal: CurrentPrincipal) -> InstalledPluginsResponse:
    """List installed out-of-tree plugin wheels and the types they register, per subsystem.

    This is the single consolidated view for plugin-provided types (the dedicated
    per-subsystem type endpoints stay for the forms that render config schemas).
    Only a platform admin sees why a plugin failed to load.
    """
    from packages.core import plugin_docs
    from packages.core.approval_providers import (
        APPROVAL_PROVIDER_ENTRY_POINT_GROUP,
        list_approval_providers,
    )
    from packages.core.plugin_loader import (
        LoadedPluginInfo,
        get_loaded_entry_points,
        get_plugin_load_failure,
        get_type_owners,
        list_entry_point_plugins,
    )
    from packages.core.probes.registry import PROBE_ENTRY_POINT_GROUP, list_probe_ids
    from packages.core.secret_backends.registry import SECRET_BACKEND_ENTRY_POINT_GROUP
    from packages.core.step_handlers.registry import (
        STEP_HANDLER_ENTRY_POINT_GROUP,
        list_handler_types,
    )
    from packages.core.transports.registry import (
        TRANSPORT_ENTRY_POINT_GROUP,
        list_transport_ids,
    )

    from ..services import notification_registry
    from ..services.audit_stream import registry as audit_sink_registry
    from ..services.inventory.registry import (
        INVENTORY_PLUGIN_ENTRY_POINT_GROUP,
        list_provider_types,
    )

    def _config_fields(config_schema: Any) -> list[str]:
        properties = config_schema.get("properties") if isinstance(config_schema, Mapping) else {}
        return [str(name) for name in (properties or {})]

    def _id_as_label(type_id: str) -> str:
        """Friendly label for registries that only expose bare ids.

        ``icmp_ping`` -> ``Icmp Ping``; the raw id stays in ``type_name``.
        """
        return type_id.replace("_", " ").title()

    show_errors = is_platform_admin(principal)
    documented_handlers = plugin_docs.handler_ids_with_docs()

    def _plugin(
        group: str, plugin: LoadedPluginInfo, loaded: dict[str, str | None]
    ) -> InstalledPluginInfo:
        failure = get_plugin_load_failure(group, plugin.name, plugin.distribution)
        # A version installed after the failure has not been tried yet, so there a
        # restart is the next step.
        if failure is not None and failure.version == plugin.version:
            return InstalledPluginInfo(
                name=plugin.name,
                distribution=plugin.distribution,
                version=plugin.version,
                summary=plugin.summary,
                state=InstalledPluginState.FAILED,
                load_error=failure.error if show_errors else None,
            )
        # An unknown on-disk version (missing dist metadata) is not comparable;
        # only a present-but-different version means the process is stale.
        restart_required = plugin.name not in loaded or (
            plugin.version is not None and loaded[plugin.name] != plugin.version
        )
        return InstalledPluginInfo(
            name=plugin.name,
            distribution=plugin.distribution,
            version=plugin.version,
            summary=plugin.summary,
            state=(
                InstalledPluginState.RESTART_REQUIRED
                if restart_required
                else InstalledPluginState.LOADED
            ),
            loaded=plugin.name in loaded,
            loaded_version=loaded.get(plugin.name),
            restart_required=restart_required,
        )

    def _group(
        group: str, label: str, types: list[InstalledPluginTypeInfo]
    ) -> InstalledPluginGroup:
        # list_entry_point_plugins reads current disk state; loaded reflects this process.
        installed = list_entry_point_plugins(group)
        loaded = get_loaded_entry_points(group)
        owners = get_type_owners(group)
        on_disk = {plugin.name for plugin in installed}
        removed = [
            InstalledPluginInfo(
                name=name,
                state=InstalledPluginState.RESTART_REQUIRED,
                loaded=True,
                loaded_version=version,
                restart_required=True,
            )
            for name, version in loaded.items()
            if name not in on_disk
        ]
        return InstalledPluginGroup(
            group=group,
            label=label,
            plugins=sorted(
                [*(_plugin(group, plugin, loaded) for plugin in installed), *removed],
                key=lambda plugin: plugin.name,
            ),
            types=[t.model_copy(update={"plugin": owners.get(t.type_name)}) for t in types],
        )

    return InstalledPluginsResponse(
        groups=[
            _group(
                STEP_HANDLER_ENTRY_POINT_GROUP,
                "Step handlers",
                [
                    InstalledPluginTypeInfo(
                        type_name=t.handler_id,
                        display_name=t.display_name,
                        description=t.description,
                        config_fields=_config_fields(t.config_schema),
                        hidden=t.hidden,
                        capabilities=list(t.supported_kinds),
                        has_docs=t.handler_id in documented_handlers,
                    )
                    for t in list_handler_types()
                ],
            ),
            _group(
                INVENTORY_PLUGIN_ENTRY_POINT_GROUP,
                "Inventory providers",
                [
                    InstalledPluginTypeInfo(
                        type_name=t.provider_type,
                        display_name=t.display_name,
                        description=t.description,
                        config_fields=_config_fields(t.config_schema),
                        capabilities=list(t.capabilities),
                        supported_resources=list(t.supported_resources),
                    )
                    for t in list_provider_types()
                ],
            ),
            _group(
                notification_registry.NOTIFICATION_PLUGIN_ENTRY_POINT_GROUP,
                "Notification transports",
                [
                    InstalledPluginTypeInfo(
                        type_name=t.destination_type,
                        display_name=t.display_name,
                        description=t.description,
                        config_fields=_config_fields(t.config_schema),
                        base_transport=t.base_transport,
                    )
                    for t in notification_registry.list_destination_types()
                ],
            ),
            _group(
                SECRET_BACKEND_ENTRY_POINT_GROUP,
                "Secret backends",
                [
                    InstalledPluginTypeInfo(
                        type_name=info.backend_type,
                        display_name=info.display_name,
                        description=info.description,
                        config_fields=_config_fields(info.config_schema),
                        hidden=info.hidden,
                    )
                    for info in list_backend_types()
                ],
            ),
            _group(
                APPROVAL_PROVIDER_ENTRY_POINT_GROUP,
                "Approval providers",
                [
                    InstalledPluginTypeInfo(
                        type_name=info.provider_id,
                        display_name=info.title,
                        description=info.description or None,
                        config_fields=_config_fields(info.config_schema),
                    )
                    for info in list_approval_providers()
                ],
            ),
            _group(
                audit_sink_registry.AUDIT_SINK_PLUGIN_ENTRY_POINT_GROUP,
                "Audit sinks",
                [
                    InstalledPluginTypeInfo(
                        type_name=t.sink_type,
                        display_name=t.display_name,
                        description=t.description,
                        config_fields=_config_fields(t.config_schema),
                        base_transport=t.base_sink_type,
                    )
                    for t in audit_sink_registry.list_sink_types()
                ],
            ),
            _group(
                PROBE_ENTRY_POINT_GROUP,
                "Probes",
                [
                    InstalledPluginTypeInfo(type_name=probe_id, display_name=_id_as_label(probe_id))
                    for probe_id in list_probe_ids()
                ],
            ),
            _group(
                TRANSPORT_ENTRY_POINT_GROUP,
                "Device transports",
                [
                    InstalledPluginTypeInfo(
                        type_name=transport_id, display_name=_id_as_label(transport_id)
                    )
                    for transport_id in list_transport_ids()
                ],
            ),
        ]
    )


# Interactive browsing must not hang on a stalled backend; a slow provider gets a 504
# instead of tying up the request (and its thread-pool worker) indefinitely.
_BACKEND_LIST_TIMEOUT_S = 10.0


@router.get(
    "/secrets-backends/{backend_id}/items",
    response_model=SecretBackendItemsResponse,
    responses={
        **AUTH_ERROR_RESPONSES,
        501: {"description": "Not Implemented - this backend type does not support browsing"},
    },
)
async def list_secrets_backend_items(
    backend_id: UUID,
    path: str = "",
    db: AsyncSession = Depends(get_db),
) -> SecretBackendItemsResponse:
    """Browse one level of a backend's contents (admin only).

    Returns the immediate children under ``path``; entries ending with "/" are
    containers. Only names are listed — values are never read. Backend types whose
    client does not implement ``list`` return 501.
    """
    result = await db.execute(select(SecretBackend).where(SecretBackend.id == backend_id))
    backend = result.scalar_one_or_none()
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")

    from ..services.secret_clients import get_backend_client_for
    from .secrets import _ensure_backend_enabled

    _ensure_backend_enabled(backend)
    backend_client = await get_backend_client_for(db, backend)
    if backend_client is None:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to initialize secrets backend '{backend.tag}'. Check backend configuration.",
        )
    if not hasattr(backend_client, "list"):
        raise HTTPException(
            status_code=501,
            detail=f"Backend type '{backend.type}' does not support browsing its contents.",
        )

    # Names come from the backend itself so the charset is deliberately open, but
    # traversal/null/backslash sequences must never reach a (possibly filesystem-backed)
    # plugin. URL-decode first to catch encoded variants like %2e%2e.
    decoded_path = unquote(path)
    if "\x00" in decoded_path or "\\" in decoded_path or ".." in decoded_path:
        raise HTTPException(status_code=400, detail="Invalid path: path traversal not allowed")

    normalized_path = decoded_path.strip("/")
    try:
        entries = await asyncio.wait_for(
            asyncio.to_thread(backend_client.list, normalized_path),
            timeout=_BACKEND_LIST_TIMEOUT_S,
        )
    except TimeoutError as e:
        logger.error("Backend listing timed out for '%s' at path '%s'", backend.tag, path)
        raise HTTPException(status_code=504, detail="Backend listing timed out") from e
    except Exception as e:
        logger.error("Backend listing failed for '%s' at path '%s': %s", backend.tag, path, e)
        raise HTTPException(
            status_code=503, detail=f"Backend listing failed: {e.__class__.__name__}"
        ) from e
    return SecretBackendItemsResponse(
        path=normalized_path, entries=[str(entry) for entry in entries]
    )


@router.post(
    "/secrets-backends/{backend_id}/test",
    response_model=SecretBackendTestResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def test_secrets_backend(
    backend_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SecretBackendTestResponse:
    """Run the backend's connectivity/authentication self-test (admin only).

    Builds the client from the stored config and calls the plugin's ``test()``.
    The outcome always comes back with HTTP 200 (``success`` + ``message``) so the
    UI renders pass/fail uniformly; only an unknown backend (404) or a disabled one
    (409) is an HTTP error. It is kept as the backend's health.
    """
    result = await db.execute(select(SecretBackend).where(SecretBackend.id == backend_id))
    backend = result.scalar_one_or_none()
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")

    from ..services.secret_clients import check_backend_client, get_backend_client_for
    from .secrets import _backend_error_detail, _ensure_backend_enabled

    _ensure_backend_enabled(backend)

    async def run_test(backend_client: Any) -> None:
        await asyncio.wait_for(
            asyncio.to_thread(backend_client.test),
            timeout=_BACKEND_LIST_TIMEOUT_S,
        )

    message = None
    try:
        if not await check_backend_client(
            backend.id, lambda: get_backend_client_for(db, backend), run_test
        ):
            message = (
                f"Failed to initialize secrets backend '{backend.tag}'. "
                "Check backend configuration."
            )
    except TimeoutError:
        logger.error("Backend connectivity test timed out for '%s'", backend.tag)
        message = "Connectivity test timed out"
    except Exception as e:
        logger.warning("Backend connectivity test failed for '%s': %s", backend.tag, e)
        message = _backend_error_detail("Connectivity test failed", e)
    await record_connection_test(db, backend, message)
    return SecretBackendTestResponse(success=message is None, message=message)


@router.get(
    "/secrets-backends/{backend_id}",
    response_model=SecretBackendRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_secrets_backend(
    backend_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SecretBackendRead:
    """Get a secrets backend by ID (admin only - includes config)."""
    result = await db.execute(select(SecretBackend).where(SecretBackend.id == backend_id))
    backend = result.scalar_one_or_none()
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")

    return _backend_to_read(backend, principal)


@router.post(
    "/secrets-backends",
    response_model=SecretBackendRead,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_secrets_backend(
    request: SecretBackendCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SecretBackendRead:
    """Create a new secrets backend configuration.

    For sensitive values like tokens, use Jinja template syntax in config:
    - {{ env('VAR_NAME') }} - resolved from environment variable
    - {{ file('FILENAME') }} - resolved from Docker secrets directory

    Example config:
        {"address": "https://vault.example.com:8200", "token": "{{ env('VAULT_TOKEN') }}"}

    The templates are resolved just-in-time by the worker when connecting.
    """
    # Check for duplicate tag
    existing = await db.execute(select(SecretBackend).where(SecretBackend.tag == request.tag))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail=f"Backend with tag '{request.tag}' already exists",
        )

    # Validate tag is not a reserved scheme (would conflict with URL parsing)
    try:
        validate_scheme_not_reserved(request.tag, label="Backend tag")
    except SecretBackendValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # A typo'd type would otherwise only surface as a 503 at first client build.
    # (Platform-sync imports deliberately skip this check — bundles may arrive
    # before the plugin providing the type is installed.)
    if not is_known_backend_type(request.type):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown secret backend type '{request.type}'. Install the plugin "
                "providing it, or pick one of the registered types from "
                "GET /settings/secret-backend-types."
            ),
        )

    # Validate placeholder reference syntax and sensitive field policy
    _validate_placeholder_refs(request.config, backend_type=request.type)

    scheme = request.scheme.lower()
    await _validate_backend_scheme(db, scheme)
    await _validate_tier0_secret_refs(db, request.config, own_scheme=scheme)

    # If this is marked as default, unset other defaults
    if request.is_default:
        await _unset_other_defaults(db)

    backend = SecretBackend(
        tag=request.tag,
        scheme=scheme,
        name=request.name,
        type=request.type,
        schema_type=request.schema_type,
        is_default=request.is_default,
        read_only=request.read_only,
        config=request.config,
        description=request.description,
    )
    db.add(backend)

    # Emit audit log
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="secret_backend",
        resource_id=str(backend.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(backend, SECRETS_BACKEND_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(backend)

    # Invalidate secrets backend client cache so new backend can be picked up immediately.
    from ..services.secret_clients import clear_backend_client_cache

    clear_backend_client_cache(backend.id)

    logger.info("Backend created: tag=%s, type=%s", backend.tag, backend.type)
    return _backend_to_read(backend, principal)


@router.patch(
    "/secrets-backends/{backend_id}",
    response_model=SecretBackendRead,
    responses=AUTH_ERROR_RESPONSES,
)
async def update_secrets_backend(
    backend_id: UUID,
    request: SecretBackendUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> SecretBackendRead:
    """Update a secrets backend configuration.

    Note: 'tag' and 'type' cannot be changed after creation.
    """
    result = await db.execute(select(SecretBackend).where(SecretBackend.id == backend_id))
    backend = result.scalar_one_or_none()
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")

    # Capture before state for audit
    before_state = entity_to_dict(backend, SECRETS_BACKEND_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    # Apply updates
    if request.name is not None:
        backend.name = request.name
    scheme = request.scheme.lower()
    await _validate_backend_scheme(db, scheme, exclude_id=backend_id)
    backend.scheme = scheme
    if request.schema_type is not None:
        backend.schema_type = request.schema_type
    if request.description is not None:
        backend.description = request.description
    if request.config is not None:
        # The internal backend is the bootstrap (tier-0) one: its config must stay
        # resolvable with env/file alone, since other backends may reference it.
        _validate_placeholder_refs(
            request.config,
            backend_type=backend.type,
            allow_secret_refs=backend.tag != INTERNAL_VAULT_TAG,
        )
        # Merge with existing config (so partial updates work), then drop any
        # key explicitly set to null -- that's how the UI asks for a field to
        # be cleared instead of silently retaining its previously stored value.
        merged_config = {**backend.config, **request.config}
        merged_config = {key: value for key, value in merged_config.items() if value is not None}
        await _validate_tier0_secret_refs(db, merged_config, own_scheme=scheme)
        if find_secret_ref_schemes(merged_config):
            # Adding secret() refs would demote this backend from tier 0 and break
            # any backend whose config references it.
            dependent_tag = await _scheme_referenced_by_other_backend_configs(
                db, scheme, exclude_id=backend_id
            )
            if dependent_tag is not None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Backend '{backend.tag}' is referenced by backend "
                        f"'{dependent_tag}' and must keep an env()/file()-only config"
                    ),
                )
        backend.config = merged_config
    if request.is_default is not None:
        if request.is_default:
            await _unset_other_defaults(db, exclude_id=backend_id)
        backend.is_default = request.is_default
    if request.enabled is not None:
        if not request.enabled:
            # Tier-1 backends resolve their credentials through this backend at client
            # build time; disabling it would break them the same way deleting would.
            dependent_tag = await _scheme_referenced_by_other_backend_configs(
                db, scheme, exclude_id=backend_id
            )
            if dependent_tag is not None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Backend '{backend.tag}' cannot be disabled: backend "
                        f"'{dependent_tag}' resolves its config through it"
                    ),
                )
        backend.enabled = request.enabled
    if request.read_only is not None:
        backend.read_only = request.read_only

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="secret_backend",
        resource_id=str(backend.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(backend, SECRETS_BACKEND_AUDIT_FIELDS),
    )

    await db.commit()
    await db.refresh(backend)

    # Invalidate ALL cached backend clients: tier-1 clients embed secrets resolved
    # from other backends, so a change here can affect clients beyond this one.
    from ..services.secret_clients import clear_backend_client_cache

    clear_backend_client_cache()

    logger.info("Backend updated: tag=%s", backend.tag)
    return _backend_to_read(backend, principal)


@router.delete(
    "/secrets-backends/{backend_id}",
    status_code=204,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {"description": "Secret backend is still referenced", "model": ConflictDetail},
    },
)
async def delete_secrets_backend(
    backend_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a secrets backend.

    Fails if any secrets, device access refs, or notification destinations are still
    referencing this backend.
    """
    from ..models import Secret

    result = await db.execute(select(SecretBackend).where(SecretBackend.id == backend_id))
    backend = result.scalar_one_or_none()
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")

    if backend.tag == INTERNAL_VAULT_TAG:
        raise HTTPException(
            status_code=403,
            detail="Internal OpenBao backend cannot be deleted",
        )

    # Capture before state for audit
    before_state = entity_to_dict(backend, SECRETS_BACKEND_AUDIT_FIELDS)
    actor_sub, actor_username = get_actor_info(principal)

    # Check for secrets using this backend
    secrets_count = await db.execute(select(Secret).where(Secret.backend_id == backend_id).limit(1))
    if secrets_count.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Cannot delete backend: secrets are still using it. "
            "Delete or migrate secrets first.",
        )

    # Secret references use the {{ secret('scheme://...') }} Jinja form.
    # Match only full Jinja secret() expressions so bare scheme:// literals
    # are not treated as backend references.
    backend_scheme = backend.scheme

    device_refs = await _find_backend_references_in_device_access_config(db, backend_scheme)
    if device_refs:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete backend: {len(device_refs)} device access config(s) reference it. "
            "Update devices to use a different backend first.",
        )

    # Check for notification destinations referencing this backend
    notif_refs = await _find_backend_references_in_notifications(db, backend_scheme)
    if notif_refs:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete backend: {len(notif_refs)} notification destination(s) reference it. "
            "Update notifications to use a different backend first.",
        )

    # Check for flow definitions (drafts + committed versions) referencing this backend
    flow_names = await _find_backend_references_in_flows(db, backend_scheme)
    if flow_names:
        listed = ", ".join(f"'{name}'" for name in flow_names[:5])
        if len(flow_names) > 5:
            listed += ", …"
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete backend: {len(flow_names)} flow definition(s) reference it "
            f"({listed}). Update those flows to use a different backend first.",
        )

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="delete",
        outcome="success",
        resource_type="secret_backend",
        resource_id=str(backend.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(backend)
    await db.commit()

    # Ensure stale clients are removed from cache (all of them: tier-1 clients may
    # embed secrets resolved from the deleted backend).
    from ..services.secret_clients import clear_backend_client_cache

    clear_backend_client_cache()

    logger.info("Backend deleted: tag=%s", backend.tag)


async def _find_backend_references_in_device_access_config(
    db: AsyncSession, backend_scheme: str
) -> list[UUID]:
    """Find device access configs that reference a specific backend.

    Matches the ``{{ secret('scheme://...') }}`` Jinja form (single- or
    double-quoted).  Bare ``scheme://`` strings are treated as plain
    literals and are not considered references.

    Args:
        db: Database session
        backend_scheme: Backend scheme to search for (e.g., ``vault``)

    Returns:
        List of device IDs that reference this backend
    """
    from sqlalchemy import String, cast

    from ..models import Device

    fragments = [_secret_scheme_uri_fragment(backend_scheme)]
    reference_pattern = _secret_reference_pattern(backend_scheme)
    access_config_str = cast(Device.access_config, String)
    conditions = [access_config_str.like(frag, escape="\\") for frag in fragments]

    result = await db.execute(select(Device.id, Device.access_config).where(or_(*conditions)))
    return [
        row[0] for row in result.fetchall() if _contains_secret_reference(row[1], reference_pattern)
    ]


async def _find_backend_references_in_notifications(
    db: AsyncSession, backend_scheme: str
) -> list[UUID]:
    """Find notification destinations that reference a specific backend.

    Matches the ``{{ secret('scheme://...') }}`` Jinja form (single- or
    double-quoted).  Bare ``scheme://`` strings are treated as plain
    literals and are not considered references.

    Args:
        db: Database session
        backend_scheme: Backend scheme to search for (e.g., ``vault``)

    Returns:
        List of notification destination IDs that reference this backend
    """
    from sqlalchemy import String, cast

    from ..models import NotificationDestination

    config_str = cast(NotificationDestination.config_json, String)
    fragments = [_secret_scheme_uri_fragment(backend_scheme)]
    reference_pattern = _secret_reference_pattern(backend_scheme)
    conditions = [config_str.like(frag, escape="\\") for frag in fragments]

    result = await db.execute(
        select(NotificationDestination.id, NotificationDestination.config_json).where(
            or_(*conditions)
        )
    )
    return [
        row[0] for row in result.fetchall() if _contains_secret_reference(row[1], reference_pattern)
    ]


async def _find_backend_references_in_flows(db: AsyncSession, backend_scheme: str) -> list[str]:
    """Find flow definitions whose steps reference a specific backend.

    Scans live drafts plus each flow's *committed* version (what runs execute) —
    but not historical versions, which are immutable audit records and would block
    deletion forever. Matches the ``{{ secret('scheme://...') }}`` Jinja form; bare
    ``scheme://`` strings are treated as plain literals.

    Args:
        db: Database session
        backend_scheme: Backend scheme to search for (e.g., ``vault``)

    Returns:
        Sorted, de-duplicated names of flows that reference this backend
    """
    from sqlalchemy import String, and_, cast

    from ..models import FlowDefinition, FlowDefinitionVersion

    fragment = _secret_scheme_uri_fragment(backend_scheme)
    reference_pattern = _secret_reference_pattern(backend_scheme)
    names: set[str] = set()

    drafts = await db.execute(
        select(FlowDefinition.name, FlowDefinition.definition_json).where(
            FlowDefinition.deleted_at.is_(None),
            cast(FlowDefinition.definition_json, String).like(fragment, escape="\\"),
        )
    )
    for name, definition in drafts.fetchall():
        if _contains_secret_reference(definition, reference_pattern):
            names.add(name)

    committed = await db.execute(
        select(FlowDefinition.name, FlowDefinitionVersion.definition_json)
        .join(
            FlowDefinitionVersion,
            and_(
                FlowDefinitionVersion.flow_id == FlowDefinition.id,
                FlowDefinitionVersion.version == FlowDefinition.committed_version,
            ),
        )
        .where(
            FlowDefinition.deleted_at.is_(None),
            cast(FlowDefinitionVersion.definition_json, String).like(fragment, escape="\\"),
        )
    )
    for name, definition in committed.fetchall():
        if _contains_secret_reference(definition, reference_pattern):
            names.add(name)

    return sorted(names)


def _secret_call_fragments(backend_scheme: str) -> list[str]:
    """Build LIKE prefilter fragments for quoted ``{{ secret('scheme://...') }}`` refs.

    Returns one fragment per supported quote style (single, double).  Final
    matching is done with :func:`_secret_reference_pattern` so loose fragments
    such as ``secret('scheme://`` do not count as references.
    """

    scheme_escaped = _escape_like(backend_scheme)
    return [
        f"%{{{{%secret%'{scheme_escaped}://%}}}}%",
        f'%{{{{%secret%"{scheme_escaped}://%}}}}%',
    ]


def _secret_scheme_uri_fragment(backend_scheme: str) -> str:
    """Build a broad LIKE prefilter for any JSON value containing ``scheme://``."""
    return f"%{_escape_like(backend_scheme)}://%"


async def _has_enabled_default_backend(
    db: AsyncSession,
    exclude_id: UUID | None = None,
) -> bool:
    """Return True when an enabled default backend exists."""
    query = select(SecretBackend.id).where(
        SecretBackend.is_default.is_(True),
        SecretBackend.enabled.is_(True),
    )
    if exclude_id is not None:
        query = query.where(SecretBackend.id != exclude_id)

    result = await db.execute(query.limit(1))
    return result.scalar_one_or_none() is not None


async def ensure_internal_vault_backend(db: AsyncSession) -> SecretBackend:
    """Ensure the internal OpenBao backend exists and stays internally consistent.

    Bootstrap-only default semantics:
    - On first creation, the internal backend becomes default only when no default exists.
    - On subsequent runs, admin-selected defaults are preserved.
    """
    config = build_internal_vault_backend_config()
    _validate_placeholder_refs(config, backend_type=INTERNAL_VAULT_TYPE, allow_secret_refs=False)

    result = await db.execute(select(SecretBackend).where(SecretBackend.tag == INTERNAL_VAULT_TAG))
    backend = result.scalar_one_or_none()
    should_set_default = False
    recovered_from_create_race = False

    if backend is None:
        should_set_default = not await _has_enabled_default_backend(db)

        if should_set_default:
            await _unset_other_defaults(db)

        backend = SecretBackend(
            tag=INTERNAL_VAULT_TAG,
            scheme=INTERNAL_VAULT_SCHEME,
            name=INTERNAL_VAULT_NAME,
            type=INTERNAL_VAULT_TYPE,
            schema_type=INTERNAL_VAULT_SCHEMA,
            is_default=should_set_default,
            enabled=True,
            config=config,
            description=INTERNAL_VAULT_DESCRIPTION,
            created_by="system",
            updated_by="system",
        )
        db.add(backend)
        try:
            await db.commit()
            await db.refresh(backend)
        except IntegrityError:
            await db.rollback()
            recovered = await db.execute(
                select(SecretBackend).where(
                    SecretBackend.tag == INTERNAL_VAULT_TAG,
                )
            )
            backend = recovered.scalar_one_or_none()
            if backend is None:
                raise
            recovered_from_create_race = True
        else:
            logger.info(
                "Created internal OpenBao backend: tag=%s, is_default=%s",
                backend.tag,
                backend.is_default,
            )
            return backend

    updated = False

    if recovered_from_create_race and should_set_default:
        has_other_enabled_default = await _has_enabled_default_backend(db, exclude_id=backend.id)
        if not has_other_enabled_default:
            await _unset_other_defaults(db, exclude_id=backend.id)
            if not backend.is_default:
                backend.is_default = True
            updated = True

    if backend.name != INTERNAL_VAULT_NAME:
        backend.name = INTERNAL_VAULT_NAME
        updated = True
    if backend.type != INTERNAL_VAULT_TYPE:
        backend.type = INTERNAL_VAULT_TYPE
        updated = True
    if backend.schema_type != INTERNAL_VAULT_SCHEMA:
        backend.schema_type = INTERNAL_VAULT_SCHEMA
        updated = True
    if backend.scheme != INTERNAL_VAULT_SCHEME:
        backend.scheme = INTERNAL_VAULT_SCHEME
        updated = True
    if backend.description != INTERNAL_VAULT_DESCRIPTION:
        backend.description = INTERNAL_VAULT_DESCRIPTION
        updated = True
    if backend.config != config:
        backend.config = config
        updated = True

    if updated:
        backend.updated_by = "system"
        await db.commit()
        await db.refresh(backend)
        logger.info(
            "Updated internal OpenBao backend: tag=%s, is_default=%s",
            backend.tag,
            backend.is_default,
        )
    elif recovered_from_create_race:
        logger.info(
            "Recovered internal OpenBao backend after concurrent create race: tag=%s, is_default=%s",
            backend.tag,
            backend.is_default,
        )

    return backend


# =============================================================================
# Helper Functions
# =============================================================================


def _backend_to_read(backend: SecretBackend, principal: Principal) -> SecretBackendRead:
    """Build the read model, redacting stored credential values in ``config``.

    Credential fields only accept placeholders now, but a config saved earlier
    may still hold a literal ``env()`` fallback; it keeps working at run time and
    is never returned.
    """
    response = SecretBackendRead.model_validate(backend)
    config, redacted = redact_sensitive_config(backend.config, backend_type=backend.type)
    if redacted:
        logger.warning(  # nosemgrep: python-logger-credential-disclosure
            "Secret backend '%s' stores literal values in credential fields %s; "
            "they are redacted from responses. Replace them with env()/file()/secret() "
            "references and rotate the credentials.",
            backend.tag,
            ", ".join(redacted),
        )
    response.config = config
    if not _may_test_backends(principal):
        response.last_test_error = None
    return response


def _validate_placeholder_refs(
    config: dict, *, backend_type: str | None = None, allow_secret_refs: bool = True
) -> None:
    """HTTP wrapper over :func:`services.secret_backend_validation.validate_placeholder_refs`."""
    try:
        validate_placeholder_refs(
            config, backend_type=backend_type, allow_secret_refs=allow_secret_refs
        )
    except SecretBackendValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _validate_tier0_secret_refs(
    db: AsyncSession,
    config: dict,
    *,
    own_scheme: str,
) -> None:
    """HTTP wrapper over :func:`services.secret_backend_validation.validate_tier0_secret_refs`."""
    try:
        await validate_tier0_secret_refs(db, config, own_scheme=own_scheme)
    except SecretBackendValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


async def _scheme_referenced_by_other_backend_configs(
    db: AsyncSession,
    scheme: str,
    *,
    exclude_id: UUID,
) -> str | None:
    """Return the tag of another enabled backend whose config references ``scheme``."""
    return await scheme_referenced_by_other_backend_configs(db, scheme, exclude_id=exclude_id)


async def _validate_backend_scheme(
    db: AsyncSession,
    scheme: str,
    exclude_id: UUID | None = None,
) -> None:
    """Validate scheme is not reserved (400) and is unique among backends (409)."""
    try:
        validate_scheme_not_reserved(scheme)
    except SecretBackendValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        await validate_scheme_unique(db, scheme, exclude_id=exclude_id)
    except SecretBackendConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


async def _unset_other_defaults(db: AsyncSession, exclude_id: UUID | None = None) -> None:
    """Unset is_default on all backends except the excluded one."""
    query = select(SecretBackend).where(SecretBackend.is_default == True)  # noqa: E712
    if exclude_id:
        query = query.where(SecretBackend.id != exclude_id)

    result = await db.execute(query)
    for backend in result.scalars().all():
        backend.is_default = False
