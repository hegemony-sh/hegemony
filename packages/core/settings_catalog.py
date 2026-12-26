# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the platform knows about each of its settings, beyond type and default.

:class:`packages.core.settings.Settings` says what a setting is and how it
validates. This catalog adds what a platform admin needs to see it in
Settings -> Platform Configuration, and what will decide how it may be changed
there:

- ``group``: the section it is listed under.
- ``secret``: its value is never shown, exported or logged, only whether it
  is set. There is no way to reveal it, by design.
- ``env_only``: why it can only come from the environment, or None when a
  platform admin will be able to change it from the UI. A setting the
  platform needs before it can read its database, one that differs from
  process to process, one that names a mount or the network layout, and key
  material that must stay out of the database are environment-only.
- ``security``: changing it weakens or strengthens a security boundary, so the
  UI warns before it is changed.
- ``restart_required``: editable, but read once when a process starts, so a
  change applies only after a restart. Every other editable setting applies
  within seconds (``packages.core.settings_overrides``).

Every :class:`Settings` field must be in the catalog, and nothing else may be:
``catalog_problems`` lists the gaps and tests/core/test_settings_catalog.py
fails on any. A new setting therefore has to be classified when it is added.

Any string value that is not secret is still passed through
``redact_credentials`` before it leaves the process, so a password inside a
URL (``postgresql://user:password@host``) never does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "ENV_ONLY_REASONS",
    "GROUPS",
    "EnvOnlyReason",
    "SettingMeta",
    "catalog_problems",
    "editable_setting_names",
    "restart_required_setting_names",
    "env_var_names",
    "is_secret_name",
    "redact_credentials",
    "render_annotation",
    "render_constraints",
    "setting_meta",
]

EnvOnlyReason = Literal["bootstrap", "per_process", "deployment", "key_material", "sign_in"]

#: Why a setting stays environment-only, as the UI explains it.
ENV_ONLY_REASONS: dict[str, str] = {
    "bootstrap": "Needed before the platform can read its database.",
    "per_process": "Differs between processes or hosts, so one shared value cannot work.",
    "deployment": "Names a mount, a service or the network layout of the deployment.",
    "key_material": "Key material that must stay outside the database it protects.",
    "sign_in": "Sign-in depends on it: a wrong value would lock every admin out.",
}

#: Sections in the order the UI lists them: (id, title).
GROUPS: tuple[tuple[str, str], ...] = (
    ("general", "General"),
    ("tracing", "Tracing and metrics"),
    ("database", "Database"),
    ("temporal", "Temporal"),
    ("auth", "Sign-in and access"),
    ("organizations", "Organizations"),
    ("workers", "Workers and container sandbox"),
    ("scheduler", "Scheduler and maintenance jobs"),
    ("audit", "Audit log"),
    ("storage", "Storage and artifacts"),
    ("tf_state", "Terraform state"),
    ("inventory", "Inventory"),
    ("webhooks", "Webhooks"),
    ("config_exchange", "Configuration exchange and bootstrap"),
    ("extensions", "Extensions"),
    ("bundled_services", "Bundled services"),
)

_GROUP_FIELDS: dict[str, tuple[str, ...]] = {
    "general": (
        "environment",
        "log_level",
        "port",
        "api_workers",
        "cors_origins",
        "api_base_url",
        "api_external_url",
        "ui_base_url",
        "docs_base_url",
    ),
    "tracing": (
        "otel_exporter_otlp_endpoint",
        "otel_exporter_otlp_metrics_endpoint",
        "otel_traces_exporter",
        "otel_excluded_urls",
    ),
    "database": (
        "database_url",
        "db_pool_size",
        "db_max_overflow",
        "db_pool_timeout",
        "db_pool_recycle",
        "db_pool_pre_ping",
    ),
    "temporal": ("temporal_host", "temporal_namespace", "temporal_task_queue"),
    "auth": (
        "keycloak_issuer",
        "keycloak_public_issuer",
        "keycloak_audience",
        "keycloak_ui_client_id",
        "keycloak_jwks_cache_ttl",
        "auth_disabled",
        "step_up_max_age_seconds",
        "step_up_allow_tokens",
        "trust_proxy_headers",
        "trusted_proxy_hops",
        "trusted_proxy_peers",
        "worker_client_id",
        "worker_client_secret",
        "scheduler_client_id",
        "scheduler_client_secret",
        "pat_pepper",
        "pat_pepper_previous",
        "pat_max_lifetime_days",
        "bff_ticket_store",
        "bff_ticket_valkey_url",
        "bff_ticket_valkey_socket_connect_timeout_seconds",
        "bff_ticket_valkey_socket_timeout_seconds",
    ),
    "organizations": (
        "default_org_slug",
        "org_auto_join",
        "org_idp_sync",
        "org_idp_group_claim",
        "org_idp_sync_authoritative",
        "shared_org_secret_scope",
    ),
    "workers": (
        "docker_bin",
        "container_docker_host",
        "container_docker_wait_seconds",
        "container_sweep_interval_seconds",
        "container_sandbox_token",
        "container_egress_helper_image",
        "container_egress_nflog_group",
        "container_egress_nflog_file",
        "stack_name",
        "worker_id",
        "shared_workspaces_enabled",
        "shared_workspace_root",
        "shared_workspace_volume",
        "worker_heartbeat_interval_seconds",
        "worker_heartbeat_stale_seconds",
        "sandbox_api_base_url",
    ),
    "scheduler": (
        "schedule_poll_interval_seconds",
        "maintenance_enabled",
        "maintenance_tick_interval_seconds",
        "maintenance_tick_timeout_seconds",
        "maintenance_job_lease_seconds",
        "maintenance_run_status_sync_interval_seconds",
        "maintenance_run_status_sync_batch_size",
        "maintenance_approval_timeouts_interval_seconds",
        "maintenance_approval_timeouts_batch_size",
        "maintenance_stale_monitors_interval_seconds",
        "maintenance_stale_monitors_batch_size",
        "maintenance_run_event_pruning_interval_seconds",
        "maintenance_file_repository_backfill_interval_seconds",
        "maintenance_run_event_retention_days",
        "maintenance_run_event_pruning_batch_size",
        "maintenance_run_event_pruning_max_batches",
        "maintenance_audit_log_retention_interval_seconds",
        "maintenance_audit_log_retention_batch_size",
        "maintenance_audit_log_retention_max_batches",
        "maintenance_file_upload_expiry_interval_seconds",
        "maintenance_internal_idempotency_key_pruning_interval_seconds",
        "maintenance_internal_idempotency_key_pruning_batch_size",
        "maintenance_internal_idempotency_key_pruning_max_batches",
        "internal_idempotency_retention_hours",
        "maintenance_inventory_sync_history_retention_interval_seconds",
        "maintenance_inventory_sync_history_retention_batch_size",
        "maintenance_inventory_sync_history_retention_max_batches",
        "maintenance_sandbox_image_pruning_interval_seconds",
        "maintenance_sandbox_prune_build_cache",
        "maintenance_platform_sync_export_interval_seconds",
        "maintenance_platform_sync_batch_size",
        "maintenance_connection_check_interval_seconds",
        "maintenance_inventory_provider_sync_interval_seconds",
        "maintenance_inventory_provider_sync_batch_size",
    ),
    "audit": (
        "audit_retention_days",
        "audit_strict_vocabulary",
        "audit_details_max_bytes",
        "audit_log_mirror",
        "audit_denial_throttle_seconds",
        "audit_stream_enabled",
        "audit_stream_poll_seconds",
        "audit_stream_lease_seconds",
        "audit_stream_send_timeout_seconds",
        "audit_stream_max_backoff_seconds",
        "audit_stream_max_hold_days",
        "audit_stream_instance_id",
        "audit_stream_allow_local_destinations",
    ),
    "storage": (
        "secrets_dir",
        "artifact_dir",
        "run_artifact_max_file_size_bytes",
        "run_source_max_bytes",
        "run_source_max_files",
        "run_source_max_links",
        "s3_endpoint_url",
        "s3_external_url",
        "s3_region",
        "s3_access_key_id",
        "s3_secret_access_key",
        "s3_bucket",
        "s3_prefix",
        "s3_presign_expiry_seconds",
        "s3_extra_buckets",
        "s3_seed_dir",
        "registry_host",
        "git_cache_max_size_mb",
        "git_cache_dir",
        "image_repo_request_timeout_seconds",
        "image_repo_max_image_size_bytes",
        "file_upload_expiry_hours",
    ),
    "tf_state": (
        "tf_state_key_backend",
        "tf_state_encryption_key",
        "tf_state_max_bytes",
        "tf_state_keep_versions",
        "tf_state_keep_events",
        "tf_state_refusal_window_seconds",
        "run_token_end_grace_seconds",
    ),
    "inventory": (
        "inventory_cache_default_ttl_seconds",
        "inventory_cache_max_entries",
        "inventory_max_preview_devices",
        "inventory_max_run_targets",
        "inventory_max_provider_pages",
        "inventory_max_git_files",
        "inventory_max_git_file_bytes",
        "inventory_provider_allowed_hosts",
        "inventory_provider_allowed_cidrs",
        "inventory_sync_history_retention_days",
        "inventory_sync_history_keep_last",
        "inventory_sync_deadline_seconds",
    ),
    "webhooks": (
        "webhook_max_body_bytes",
        "webhook_global_ingress_per_minute",
        "webhook_ingress_limit_multiplier",
    ),
    "config_exchange": (
        "config_exchange_plan_ttl_seconds",
        "config_exchange_plan_inline_bytes",
        "bootstrap_enabled",
        "bootstrap_dir",
        "bootstrap_enable_schedules",
    ),
    "extensions": ("extension_reconcile_seconds", "extensions_enable"),
    "bundled_services": ("openbao_internal_enabled", "s3_internal_enabled"),
}

#: Never shown, exported or logged; only whether they are set.
_SECRETS: frozenset[str] = frozenset(
    {
        "container_sandbox_token",
        "worker_client_secret",
        "scheduler_client_secret",
        "pat_pepper",
        "pat_pepper_previous",
        "tf_state_encryption_key",
        "s3_access_key_id",
        "s3_secret_access_key",
    }
)

_ENV_ONLY: dict[str, EnvOnlyReason] = {
    # Read before the database is reachable, or to reach it.
    "environment": "bootstrap",
    "port": "bootstrap",
    "api_workers": "bootstrap",
    "database_url": "bootstrap",
    "db_pool_size": "bootstrap",
    "db_max_overflow": "bootstrap",
    "db_pool_timeout": "bootstrap",
    "db_pool_recycle": "bootstrap",
    "db_pool_pre_ping": "bootstrap",
    "temporal_host": "bootstrap",
    "temporal_namespace": "bootstrap",
    "temporal_task_queue": "bootstrap",
    # Tracing and metrics are set up when a process starts, before it reads the database.
    "otel_exporter_otlp_endpoint": "bootstrap",
    "otel_exporter_otlp_metrics_endpoint": "bootstrap",
    "otel_traces_exporter": "bootstrap",
    "otel_excluded_urls": "bootstrap",
    # Workers and the scheduler reach the API at this address, logged in as these
    # Keycloak clients, before they can read anything from it.
    "api_base_url": "bootstrap",
    "worker_client_id": "bootstrap",
    "worker_client_secret": "bootstrap",
    "scheduler_client_id": "bootstrap",
    "scheduler_client_secret": "bootstrap",
    # One value per process or host.
    "worker_id": "per_process",
    # Mounts, services and network layout.
    "secrets_dir": "deployment",
    "artifact_dir": "deployment",
    "docker_bin": "deployment",
    "container_docker_host": "deployment",
    "container_egress_nflog_file": "deployment",
    "stack_name": "deployment",
    "shared_workspace_root": "deployment",
    "shared_workspace_volume": "deployment",
    "git_cache_dir": "deployment",
    "s3_seed_dir": "deployment",
    "bootstrap_dir": "deployment",
    "registry_host": "deployment",
    "s3_endpoint_url": "deployment",
    "bff_ticket_store": "deployment",
    "bff_ticket_valkey_url": "deployment",
    "openbao_internal_enabled": "deployment",
    "s3_internal_enabled": "deployment",
    # Keys and credentials that protect what the database holds.
    "container_sandbox_token": "key_material",
    "pat_pepper": "key_material",
    "pat_pepper_previous": "key_material",
    "tf_state_key_backend": "key_material",
    "tf_state_encryption_key": "key_material",
    "s3_access_key_id": "key_material",
    "s3_secret_access_key": "key_material",
    # Sign-in.
    "keycloak_issuer": "sign_in",
    "keycloak_public_issuer": "sign_in",
    "keycloak_audience": "sign_in",
    "keycloak_ui_client_id": "sign_in",
    "auth_disabled": "sign_in",
}

#: Editable, but the UI warns: they move a security boundary.
_SECURITY: frozenset[str] = frozenset(
    {
        "cors_origins",
        "trust_proxy_headers",
        "trusted_proxy_hops",
        "trusted_proxy_peers",
        "step_up_max_age_seconds",
        "step_up_allow_tokens",
        "pat_max_lifetime_days",
        "org_auto_join",
        "org_idp_sync",
        "org_idp_group_claim",
        "org_idp_sync_authoritative",
        "default_org_slug",
        "shared_org_secret_scope",
        "container_egress_helper_image",
        "shared_workspaces_enabled",
        "audit_retention_days",
        "audit_strict_vocabulary",
        "audit_log_mirror",
        "audit_stream_max_hold_days",
        "audit_stream_allow_local_destinations",
        "maintenance_audit_log_retention_interval_seconds",
        "inventory_provider_allowed_hosts",
        "inventory_provider_allowed_cidrs",
        "webhook_max_body_bytes",
        "webhook_global_ingress_per_minute",
        "webhook_ingress_limit_multiplier",
        "bootstrap_enabled",
        "extensions_enable",
        # Environment-only today, but flagged so the UI says why it matters.
        "auth_disabled",
        "container_docker_host",
        "container_sandbox_token",
    }
)


#: Editable, but read once when a process starts (a middleware, a client, a
#: startup step), so a value changed in the UI applies only after the
#: processes that read it restart. Every other editable setting is read where
#: it is used and applies within seconds.
_RESTART_REQUIRED: frozenset[str] = frozenset(
    {
        "keycloak_jwks_cache_ttl",
        "bff_ticket_valkey_socket_connect_timeout_seconds",
        "bff_ticket_valkey_socket_timeout_seconds",
        "bootstrap_enabled",
        "bootstrap_enable_schedules",
        "extensions_enable",
        "maintenance_enabled",
        "audit_stream_enabled",
        "container_sweep_interval_seconds",
        "container_docker_wait_seconds",
        "shared_workspaces_enabled",
    }
)


@dataclass(frozen=True)
class SettingMeta:
    """How the platform treats one setting in the UI."""

    group: str
    secret: bool = False
    env_only: EnvOnlyReason | None = None
    security: bool = False
    restart_required: bool = False

    @property
    def editable(self) -> bool:
        """Whether a platform admin may change it from the UI."""
        return self.env_only is None


def _build_catalog() -> dict[str, SettingMeta]:
    catalog: dict[str, SettingMeta] = {}
    for group, names in _GROUP_FIELDS.items():
        for name in names:
            catalog[name] = SettingMeta(
                group=group,
                secret=name in _SECRETS,
                env_only=_ENV_ONLY.get(name),
                security=name in _SECURITY,
                restart_required=name in _RESTART_REQUIRED,
            )
    return catalog


_CATALOG = _build_catalog()


def setting_meta(name: str) -> SettingMeta:
    """The catalog entry for a :class:`Settings` field.

    A field missing from the catalog is treated as secret and environment-only,
    so a gap can only hide a value, never expose one.
    """
    return _CATALOG.get(name) or SettingMeta(group="general", secret=True, env_only="bootstrap")


def restart_required_setting_names() -> frozenset[str]:
    """Editable settings a process reads once at startup (see ``_RESTART_REQUIRED``)."""
    return _RESTART_REQUIRED


def editable_setting_names() -> frozenset[str]:
    """Every platform setting a platform admin may change from the UI."""
    return frozenset(name for name, meta in _CATALOG.items() if meta.editable and not meta.secret)


def catalog_problems(field_names: set[str]) -> list[str]:
    """What is wrong with the catalog for these :class:`Settings` fields, if anything."""
    problems: list[str] = []
    group_ids = {group_id for group_id, _title in GROUPS}
    listed: list[str] = [name for names in _GROUP_FIELDS.values() for name in names]
    for group in _GROUP_FIELDS:
        if group not in group_ids:
            problems.append(f"group {group!r} has no title in GROUPS")
    seen: set[str] = set()
    for name in listed:
        if name in seen:
            problems.append(f"{name} is listed in more than one group")
        seen.add(name)
    for name in sorted(field_names - seen):
        problems.append(f"{name} is a setting but has no group in the catalog")
    for name in sorted(seen - field_names):
        problems.append(f"{name} is in the catalog but is not a setting")
    for label, names in (
        ("restart-required", set(_RESTART_REQUIRED)),
        ("secret", set(_SECRETS)),
        ("env-only", set(_ENV_ONLY)),
        ("security", set(_SECURITY)),
    ):
        for name in sorted(names - field_names):
            problems.append(f"{name} is marked {label} but is not a setting")
    return problems


# Extension settings carry no catalog entry; a field marked
# ``json_schema_extra={"secret": True}`` is secret, and so is any field whose
# name says it holds key material, so an unmarked token is hidden, not shown.
_SECRET_NAME = re.compile(r"(^|_)(token|secret|password|passphrase|pepper|key)(_|$)")
_NOT_SECRET_SUFFIX = ("_path", "_file", "_dir", "_url", "_id")


def is_secret_name(name: str) -> bool:
    """Whether a setting's name says it holds a secret."""
    return bool(_SECRET_NAME.search(name)) and not name.endswith(_NOT_SECRET_SUFFIX)


# scheme://user:password@host -> scheme://user:***@host, anywhere in the text.
# The password runs to the last "@" before the next "/" or whitespace, so a
# comma or an unencoded "@" in it is masked too; in a comma-separated list of
# URLs each URL with credentials is still matched on its own.
_URL_PASSWORD = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*:)[^/\s]*@")


def redact_credentials(value: Any) -> Any:
    """``value`` with any password inside a URL replaced by ``***``."""
    if isinstance(value, str):
        return _URL_PASSWORD.sub(r"\1***@", value)
    return value


def env_var_names(settings_class: Any, name: str) -> list[str]:
    """The environment variables a field reads, the canonical one first."""
    field = settings_class.model_fields[name]
    alias = field.validation_alias
    choices = getattr(alias, "choices", None)
    if choices:
        return [str(choice) for choice in choices]
    if isinstance(alias, str):
        return [alias]
    prefix = settings_class.model_config.get("env_prefix", "")
    return [f"{prefix}{name.upper()}"]


def render_annotation(annotation: Any) -> str:
    """A field annotation as a compact type name (``int``, ``int | None``)."""
    if annotation is None:
        return "None"
    if isinstance(annotation, type):
        return annotation.__name__
    return str(annotation).replace("typing.", "")


def render_constraints(field: Any) -> str:
    """A field's validation bounds as a parenthesised suffix, or ``""``.

    Read from ``FieldInfo.metadata`` rather than restated in each field's
    description: the model is the only place a bound is declared.
    """
    import annotated_types as at

    bounds: list[str] = []
    for meta in field.metadata:
        if isinstance(meta, at.Ge):
            bounds.append(f"≥ {meta.ge}")
        elif isinstance(meta, at.Gt):
            bounds.append(f"> {meta.gt}")
        elif isinstance(meta, at.Le):
            bounds.append(f"≤ {meta.le}")
        elif isinstance(meta, at.Lt):
            bounds.append(f"< {meta.lt}")
        elif isinstance(meta, at.MinLen):
            bounds.append(f"length ≥ {meta.min_length}")
        elif isinstance(meta, at.MaxLen):
            bounds.append(f"length ≤ {meta.max_length}")
    return f" ({', '.join(bounds)})" if bounds else ""
