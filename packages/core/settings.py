# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# packages/core/settings.py
"""Central configuration for Hegemony API + Worker.

Uses pydantic-settings for typed config with ENV var validation.
All settings use HEGEMONY_* prefix (via env_prefix).
"""

from __future__ import annotations

import ipaddress
from typing import Any

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The session-ticket store's older name and variables, still accepted so a
# deployment set up before the store moved to Valkey keeps working.
_LEGACY_TICKET_STORE = "redis"
_LEGACY_TICKET_STORE_ENV = {
    suffix: f"HEGEMONY_BFF_TICKET_REDIS_{suffix}"
    for suffix in ("URL", "SOCKET_CONNECT_TIMEOUT_SECONDS", "SOCKET_TIMEOUT_SECONDS")
}

# Settings renamed since 1.0 that can be stored under Settings -> Platform
# Configuration: old name -> new name. An export made before the rename, or a
# script that writes the setting, still uses the old one.
_RENAMED_SETTINGS = {
    f"bff_ticket_redis_{suffix}": f"bff_ticket_valkey_{suffix}"
    for suffix in ("socket_connect_timeout_seconds", "socket_timeout_seconds")
}


def current_setting_name(name: str) -> str:
    """The name of a setting today, given that name or the one it had in 1.0."""
    return _RENAMED_SETTINGS.get(name, name)


# Placeholder tokens shipped in .env examples and the demo stack.
# Production must never run with one of these well-known values.
KNOWN_PLACEHOLDER_TOKENS = frozenset(
    {
        "dev-worker-client-secret-change-in-prod",
        "dev-scheduler-client-secret-change-in-prod",
        "demo-worker-client-secret-not-for-production",
        "demo-scheduler-client-secret-not-for-production",
    }
)


class Settings(BaseSettings):
    """Central config for API + worker."""

    model_config = SettingsConfigDict(
        env_prefix="HEGEMONY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Core runtime
    environment: str = Field(
        default="dev",
        description="Deployment environment name (dev, test, or prod); prod enables stricter validation",
    )
    log_level: str = Field(
        default="INFO",
        description=(
            "Python logging level for all processes (DEBUG, INFO, WARNING, ERROR, CRITICAL); "
            "any letter case. The SSH libraries (scrapli, netmiko, paramiko, asyncssh) stay at "
            "INFO even at DEBUG: they would log every command and answer of a session, secrets "
            "and download-link tokens included"
        ),
    )

    @field_validator("log_level")
    @classmethod
    def _log_level_is_a_level(cls, value: str) -> str:
        """Refuse a level the logging module cannot set (a typo would fail at startup)."""
        level = value.strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(
                f"log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL, got {value!r}"
            )
        return level

    # ================================
    # Tracing (OpenTelemetry)
    # ================================
    # These keep the standard OpenTelemetry variable names, so an explicit
    # validation_alias replaces env_prefix resolution for each of them.

    otel_exporter_otlp_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_ENDPOINT"),
        description=(
            "Full URL that every process sends its trace spans to over OTLP/HTTP, "
            "path included (http://otel-collector:4318/v1/traces). Unset sends no spans. "
            "Env: OTEL_EXPORTER_OTLP_ENDPOINT"
        ),
    )
    otel_exporter_otlp_metrics_endpoint: str | None = Field(
        default=None,
        validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"),
        description=(
            "Full URL that every process sends its metrics to over OTLP/HTTP, path included "
            "(http://otel-collector:4318/v1/metrics), once a minute unless "
            "OTEL_METRIC_EXPORT_INTERVAL (milliseconds) says otherwise. Unset sends no "
            "metrics. Env: OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"
        ),
    )
    otel_traces_exporter: str = Field(
        default="",
        validation_alias=AliasChoices("OTEL_TRACES_EXPORTER"),
        description=(
            "Set to console to print trace spans to standard output when "
            "OTEL_EXPORTER_OTLP_ENDPOINT is unset; any other value sends none. "
            "Env: OTEL_TRACES_EXPORTER"
        ),
    )
    otel_excluded_urls: str = Field(
        default="",
        # The FastAPI instrumentation's own variable first, then the one for every
        # instrumentation, as the instrumentation itself reads them.
        validation_alias=AliasChoices(
            "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS",
            "OTEL_PYTHON_EXCLUDED_URLS",
        ),
        description=(
            "Comma-separated request paths the API leaves out of traces, added to its own "
            "list (health checks, heartbeats, maintenance ticks and file download links). "
            "Env: OTEL_PYTHON_FASTAPI_EXCLUDED_URLS (or OTEL_PYTHON_EXCLUDED_URLS)"
        ),
    )

    # Port binding
    port: int = Field(
        default=8000,
        description="TCP port the API process binds to",
    )
    api_workers: int = Field(
        default=1,
        ge=1,
        le=64,
        description=(
            "Number of API server processes. One Python process uses at most one CPU, so "
            "more processes let the API use more of the machine. They share the port, and "
            "the kernel hands each new connection to one of them. Each process keeps its "
            "own database pool (HEGEMONY_DB_POOL_SIZE plus HEGEMONY_DB_MAX_OVERFLOW), and, "
            "like several replicas, needs HEGEMONY_BFF_TICKET_STORE='valkey' in production. "
            "Ignored in dev, where the API reloads on code changes. Env: HEGEMONY_API_WORKERS"
        ),
    )

    # CORS origins (comma-separated list or * for dev)
    cors_origins: str = Field(
        default="http://localhost:5173,http://localhost:3000",
        description="Comma-separated list of allowed CORS origins. Use '*' only in dev.",
    )

    # Database - required, no default
    database_url: str = Field(
        default="",
        description="Async PostgreSQL connection URL (postgresql+asyncpg://...)",
    )

    # Database connection pool configuration
    db_pool_size: int = Field(
        default=20,
        description="Number of connections to keep open persistently in the pool",
    )
    db_max_overflow: int = Field(
        default=30,
        description="Additional connections allowed when pool is exhausted",
    )
    db_pool_timeout: int = Field(
        default=30,
        description="Seconds to wait for a connection before raising an error",
    )
    db_pool_recycle: int = Field(
        default=1800,
        description="Seconds before a connection is recycled to prevent stale connections",
    )
    db_pool_pre_ping: bool = Field(
        default=True,
        description="Verify connections are alive before checkout",
    )

    # Temporal - required, no default
    temporal_host: str = Field(
        default="",
        description="Temporal server address (e.g., temporal:7233)",
    )
    temporal_namespace: str = Field(
        default="default",
        description="Temporal namespace used for all workflows",
    )
    temporal_task_queue: str = Field(
        default="hegemony-tasks",
        description="Temporal task queue shared by workers and workflow starters",
    )

    # Secret files (optional)
    secrets_dir: str = Field(
        default="/run/secrets",
        description=(
            "Directory read by the {{ file() }} template helper in platform configuration "
            "(secret backend and inventory provider settings); organization content cannot read it"
        ),
    )

    # Evidence/artifacts (if you store to FS later)
    artifact_dir: str = Field(
        default="/data/artifacts",
        description="Filesystem directory for run artifacts when file storage is used",
    )

    # ================================
    # Container Execution (DinD)
    # ================================

    docker_bin: str = Field(
        default="docker",
        description="Path to Docker CLI binary. Env: HEGEMONY_DOCKER_BIN",
    )

    container_docker_host: str = Field(
        default="",
        description=(
            "Docker daemon that runs flow container.run steps: the "
            "Docker-in-Docker sandbox, which docker-compose.dind.yml provides "
            "and points this at (tcp://dind:2375). Required: the worker "
            "refuses to start while it is empty, and there is no fallback to "
            "the host Docker daemon. The container handler, its cleanup "
            "janitor, and egress enforcement point DOCKER_HOST at this daemon "
            "on each docker invocation, so flow containers, images, and the "
            "lab estate live in the sandbox and never on the host. The "
            "override is applied per invocation and never process-wide. "
            "Env: HEGEMONY_CONTAINER_DOCKER_HOST"
        ),
    )

    container_docker_wait_seconds: int = Field(
        default=120,
        ge=0,
        description=(
            "How long the worker waits at startup for the sandbox daemon "
            "(container_docker_host) to answer before starting its Temporal "
            "pollers anyway. Matters at host boot, where the "
            "Docker daemon auto-starts every container at once and the dind "
            "sandbox can lag the worker by a minute or more; without the "
            "wait, container steps dispatched in that window fail on daemon "
            "connection errors. Once the daemon answers, the worker attests "
            "it against container_sandbox_token and refuses to start on a "
            "mismatch. A daemon still silent at the deadline degrades only "
            "container steps: the worker starts, refuses every container step, "
            "and keeps probing in the background until the daemon answers, "
            "then attests it; container steps run from then on, and a failed "
            "attestation stops the worker with a non-zero exit. Orphaned flow "
            "containers and egress networks are swept only on an attested "
            "daemon, at startup or right after a late attestation. 0 disables "
            "the wait but not the probe: the worker asks the daemon once, "
            "attests it (or refuses to start) if it answers, and otherwise "
            "starts at once and attests it in the background the same way. "
            "Env: HEGEMONY_CONTAINER_DOCKER_WAIT_SECONDS"
        ),
    )

    container_sweep_interval_seconds: int = Field(
        default=60,
        ge=0,
        description=(
            "How often the worker looks for step containers on the sandbox daemon "
            "whose run ended at least two minutes ago, and stops and removes them. "
            "A step's own worker removes its container when the step ends or is "
            "cancelled; a container still there that long after the run ended "
            "belongs to a worker that died, and would otherwise run on (a "
            "tf.apply until its step deadline). The sweep sends SIGTERM and waits "
            "the container's stop timeout, at most two minutes, before it removes "
            "the container. For a tf step that is its stop grace period, and the "
            "tool gets the SIGTERM to save its state and unlock. Runs only while "
            "the sandbox daemon is attested. 0 disables it. "
            "Env: HEGEMONY_CONTAINER_SWEEP_INTERVAL_SECONDS"
        ),
    )

    container_sandbox_token: str = Field(
        default="",
        description=(
            "Deployment-scoped attestation token proving container_docker_host "
            "points at the provisioned sandbox daemon. dind-init stamps the "
            "same value into the daemon's marker volume label "
            "(hegemony.sandbox.token); compose sets both from "
            "HEGEMONY_SANDBOX_TOKEN. Required: the worker refuses to start "
            "without it, stops on a daemon whose label differs (at startup, or "
            "once a sandbox that was late at startup answers), runs no "
            "container step before the daemon has attested, and compares the "
            "label again before programming any egress firewall rule; the "
            "sandbox image-pruning job fails without it or on a daemon whose "
            "label differs, pruning nothing. So a mispointed endpoint never "
            "runs flow containers or has its firewalling or images mutated. "
            "Env: HEGEMONY_CONTAINER_SANDBOX_TOKEN"
        ),
    )

    container_egress_helper_image: str = Field(
        default="docker:29-dind",
        description=(
            "Image for the short-lived helper container that programs "
            "DOCKER-USER egress rules inside the sandbox daemon's netns. "
            "Deliberately the same pinned image as the dind service so the "
            "iptables binary and backend cannot diverge from the tables "
            "dockerd writes. Env: HEGEMONY_CONTAINER_EGRESS_HELPER_IMAGE"
        ),
    )

    container_egress_nflog_group: int = Field(
        default=0,
        description=(
            "nfnetlink_log group for per-destination egress denial detail. "
            "When non-zero, each policied step's accounting mirror gains a "
            "rate-limited NFLOG sampler ahead of every drop-role rule, tagged "
            "with a per-step prefix, and the egress-nflog sidecar (ulogd2 "
            "sharing the sandbox daemon's netns, started with the sandbox by "
            "docker-compose.dind.yml) writes the sampled packets as JSON. The "
            "compose stack sets 32. 0, the default outside compose, emits no "
            "NFLOG rules — reports then carry rule-level counters only. A "
            "sandbox kernel without the NFLOG target rejects each step's "
            "accounting mirror along with its samplers: the step still "
            "launches enforced, and its report falls back to the policy "
            "network's shared counters and says why. "
            "Env: HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP"
        ),
    )

    container_egress_nflog_file: str = Field(
        default="",
        description=(
            "Path where the egress-nflog sidecar's JSON stream is readable "
            "from inside the worker container (docker-compose.dind.yml mounts "
            "the shared volume read-only at /var/log/hegemony-egress). Empty disables "
            "the read: enforcement and NFLOG emission are unaffected, the "
            "step report simply carries no per-destination denial detail. "
            "Deliberately separate from container_egress_nflog_group — the "
            "rules and the reader can be rolled out independently. "
            "Env: HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE"
        ),
    )

    stack_name: str = Field(
        default="",
        description=(
            "Deployment stack identifier (compose project name, e.g. "
            "hegemony-dev). Step handlers stamp it on flow containers as the "
            "hegemony.stack label, and container cleanup skips containers "
            "labeled with a different stack, so stacks pointed at one sandbox "
            "daemon never reap each other's containers. Empty disables stack "
            "scoping. "
            "Env: HEGEMONY_STACK_NAME"
        ),
    )

    # ================================
    # Worker identity & shared workspaces (execution affinity)
    # ================================

    worker_id: str = Field(
        default="",
        description=(
            "Stable identifier for this worker host. Used to build the per-host "
            "Temporal task queue (hegemony-host-<worker_id>) for shared/explicit "
            "execution affinity. When empty, the worker derives its stable Compose "
            "container name from a reverse DNS lookup of its own address, which the "
            "container engine answers on a Compose network, then falls back to the "
            "OS hostname. "
            "Env: HEGEMONY_WORKER_ID"
        ),
    )
    shared_workspaces_enabled: bool = Field(
        default=True,
        description=(
            "Enable shared-workspace execution affinity (worker pinning + per-run "
            "shared volume). When disabled, all steps run distributed regardless of "
            "their declared affinity. Env: HEGEMONY_SHARED_WORKSPACES_ENABLED"
        ),
    )
    shared_workspace_root: str = Field(
        default="/data/shared",
        description=(
            "Directory inside the worker container that holds per-run shared "
            "workspaces (<root>/<run_id>/). Normally the mount point of the "
            "shared-workspace Docker volume (see shared_workspace_volume). The "
            "worker creates <root>/<run_id> here before each pinned step runs "
            "and removes it when the run ends. At worker start, a directory older "
            "than 24 hours is removed too, but only once the API reports its run "
            "ended, so a run waiting at an approval keeps its workspace however "
            "long it waits. Env: HEGEMONY_SHARED_WORKSPACE_ROOT"
        ),
    )
    shared_workspace_volume: str = Field(
        default="",
        description=(
            "Name of the Docker volume backing per-run shared workspaces. When "
            "set, pinned steps mount only their run's subdirectory at /shared via "
            "`--mount type=volume,...,volume-subpath=<run_id>` (requires Docker "
            "Engine 26.1+); docker-compose.dind.yml sets it, and dind-init "
            "registers the volume on the sandbox daemon. When empty, the worker "
            "falls back to bind-mounting shared_workspace_root/<run_id> at "
            "/shared, a path the sandbox daemon resolves on its own filesystem "
            "rather than the worker's. Env: HEGEMONY_SHARED_WORKSPACE_VOLUME"
        ),
    )
    worker_heartbeat_interval_seconds: int = Field(
        default=15,
        ge=1,
        description=(
            "Interval at which the worker refreshes its heartbeat row used for "
            "shared-worker assignment. Env: HEGEMONY_WORKER_HEARTBEAT_INTERVAL_SECONDS"
        ),
    )
    worker_heartbeat_stale_seconds: int = Field(
        default=60,
        ge=1,
        description=(
            "Age after which a worker heartbeat is considered stale and the worker "
            "is excluded from shared-worker assignment. "
            "Env: HEGEMONY_WORKER_HEARTBEAT_STALE_SECONDS"
        ),
    )

    extension_reconcile_seconds: int = Field(
        default=10,
        ge=1,
        description=(
            "How often each API replica compares the extensions' stored on/off switches "
            "with what it runs, and runs the startup or shutdown hook of one an admin "
            "switched in another replica. On PostgreSQL a switch also wakes every "
            "replica at once; this is the fallback. "
            "Env: HEGEMONY_EXTENSION_RECONCILE_SECONDS"
        ),
    )
    extensions_enable: str = Field(
        default="",
        description=(
            "Installed extensions to switch on at API start, by id, comma-separated "
            "(registry). Only an extension never switched before: once a platform admin "
            "has switched it in Settings -> Extensions, that switch wins. Each is switched "
            "on as the Settings switch does it, with its enable checks and an audit entry; "
            "one whose checks fail stays off, and the next start tries again. "
            "Env: HEGEMONY_EXTENSIONS_ENABLE"
        ),
    )

    # API base URL (for worker callbacks)
    api_base_url: str = Field(
        default="http://api:8000",
        description="Base URL workers use to call back into the internal API",
    )

    # Documentation base URL (for "full documentation" links in the UI)
    docs_base_url: str = Field(
        default="https://hegemony.sh",
        description=(
            "Base URL the UI's Help drawer links to for the full documentation "
            "site. Point at an internally hosted docs copy for air-gapped "
            "deployments, or set to an empty string to hide external "
            "documentation links entirely; page-level help is bundled into the "
            "UI and works offline regardless"
        ),
    )

    # UI base URL (for notification links back to the UI). Falls back to
    # HEGEMONY_UI_PUBLIC_URL, the UI's public address the auth setup already
    # needs, so a deployment that sets only that one gets working links.
    ui_base_url: str = Field(
        default="http://localhost:5173",
        validation_alias=AliasChoices("HEGEMONY_UI_BASE_URL", "HEGEMONY_UI_PUBLIC_URL"),
        description=(
            "Base URL for Hegemony UI (used in notification messages for deep links). "
            "Env: HEGEMONY_UI_BASE_URL (or HEGEMONY_UI_PUBLIC_URL when that is unset)"
        ),
    )

    # Schedule poll interval (worker scheduler loop)
    schedule_poll_interval_seconds: int = Field(
        default=15,
        ge=1,
        description="Polling interval for schedule execution loop",
    )

    # Internal maintenance jobs (scheduler -> API tick)
    maintenance_enabled: bool = Field(
        default=True,
        description="Enable the scheduler maintenance loop. Env: HEGEMONY_MAINTENANCE_ENABLED",
    )
    maintenance_tick_interval_seconds: int = Field(
        default=30,
        ge=1,
        description=(
            "Polling interval for the scheduler maintenance loop in seconds. "
            "Env: HEGEMONY_MAINTENANCE_TICK_INTERVAL_SECONDS"
        ),
    )
    maintenance_tick_timeout_seconds: int = Field(
        default=120,
        ge=1,
        description=(
            "HTTP timeout for a single maintenance tick request in seconds. "
            "Env: HEGEMONY_MAINTENANCE_TICK_TIMEOUT_SECONDS"
        ),
    )
    maintenance_job_lease_seconds: int = Field(
        default=600,
        ge=30,
        description=(
            "Lease duration for a claimed maintenance job in seconds. "
            "Expired leases may be reclaimed. Env: HEGEMONY_MAINTENANCE_JOB_LEASE_SECONDS"
        ),
    )
    maintenance_run_status_sync_interval_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Interval for run status reconciliation in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_RUN_STATUS_SYNC_INTERVAL_SECONDS"
        ),
    )
    maintenance_run_status_sync_batch_size: int = Field(
        default=200,
        ge=1,
        le=1000,
        description=(
            "Maximum runs reconciled per run status sync job execution. "
            "Env: HEGEMONY_MAINTENANCE_RUN_STATUS_SYNC_BATCH_SIZE"
        ),
    )
    maintenance_approval_timeouts_interval_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Interval for approval timeout reconciliation in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_APPROVAL_TIMEOUTS_INTERVAL_SECONDS"
        ),
    )
    maintenance_approval_timeouts_batch_size: int = Field(
        default=200,
        ge=1,
        le=1000,
        description=(
            "Maximum pending approvals scanned per approval timeout job execution. "
            "Env: HEGEMONY_MAINTENANCE_APPROVAL_TIMEOUTS_BATCH_SIZE"
        ),
    )
    maintenance_stale_monitors_interval_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Interval for stale monitor cleanup in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_STALE_MONITORS_INTERVAL_SECONDS"
        ),
    )
    maintenance_stale_monitors_batch_size: int = Field(
        default=500,
        ge=1,
        le=5000,
        description=(
            "Maximum stale monitors stopped per job execution. "
            "Env: HEGEMONY_MAINTENANCE_STALE_MONITORS_BATCH_SIZE"
        ),
    )
    maintenance_run_event_pruning_interval_seconds: int = Field(
        default=0,
        ge=0,
        description=(
            "Interval for RunEvent pruning in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_INTERVAL_SECONDS"
        ),
    )
    maintenance_file_repository_backfill_interval_seconds: int = Field(
        default=3600,
        ge=0,
        description=(
            "Interval for the per-org internal file-repository backfill in "
            "seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_FILE_REPOSITORY_BACKFILL_INTERVAL_SECONDS"
        ),
    )
    maintenance_run_event_retention_days: int = Field(
        default=90,
        ge=1,
        description=(
            "RunEvent retention window in days for terminal runs. "
            "Env: HEGEMONY_MAINTENANCE_RUN_EVENT_RETENTION_DAYS"
        ),
    )
    maintenance_run_event_pruning_batch_size: int = Field(
        default=5000,
        ge=1,
        le=50000,
        description=(
            "Maximum RunEvent rows deleted per pruning batch. "
            "Env: HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_BATCH_SIZE"
        ),
    )
    maintenance_run_event_pruning_max_batches: int = Field(
        default=5,
        ge=1,
        le=100,
        description=(
            "Maximum RunEvent pruning batches per job execution. "
            "Env: HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_MAX_BATCHES"
        ),
    )
    maintenance_audit_log_retention_interval_seconds: int = Field(
        default=86400,
        ge=0,
        description=(
            "Interval for the audit log retention job in seconds. 0 disables the job; "
            "it is also a no-op while HEGEMONY_AUDIT_RETENTION_DAYS is unset. "
            "Env: HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_INTERVAL_SECONDS"
        ),
    )
    maintenance_audit_log_retention_batch_size: int = Field(
        default=5000,
        ge=1,
        le=50000,
        description=(
            "Maximum audit log rows deleted per retention batch. "
            "Env: HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_BATCH_SIZE"
        ),
    )
    maintenance_audit_log_retention_max_batches: int = Field(
        default=20,
        ge=1,
        le=100,
        description=(
            "Maximum audit log retention batches per job execution. "
            "Env: HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_MAX_BATCHES"
        ),
    )
    maintenance_file_upload_expiry_interval_seconds: int = Field(
        default=3600,
        ge=0,
        description=(
            "Interval for the job that discards resumable file uploads left unfinished "
            "for HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS, in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_FILE_UPLOAD_EXPIRY_INTERVAL_SECONDS"
        ),
    )
    maintenance_internal_idempotency_key_pruning_interval_seconds: int = Field(
        default=3600,
        ge=0,
        description=(
            "Interval for the job that deletes the kept answers of services' internal writes "
            "(Idempotency-Key) once HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS have passed, "
            "in seconds. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_INTERNAL_IDEMPOTENCY_KEY_PRUNING_INTERVAL_SECONDS"
        ),
    )
    maintenance_internal_idempotency_key_pruning_batch_size: int = Field(
        default=5000,
        ge=1,
        # Two bound parameters per key in the delete, plus two for its
        # predicates; asyncpg allows 32767 (tested at the maximum).
        le=16382,
        description=(
            "Maximum kept internal-write answers deleted per pruning batch. "
            "Env: HEGEMONY_MAINTENANCE_INTERNAL_IDEMPOTENCY_KEY_PRUNING_BATCH_SIZE"
        ),
    )
    maintenance_internal_idempotency_key_pruning_max_batches: int = Field(
        default=20,
        ge=1,
        le=100,
        description=(
            "Maximum pruning batches of kept internal-write answers per job execution. "
            "Env: HEGEMONY_MAINTENANCE_INTERNAL_IDEMPOTENCY_KEY_PRUNING_MAX_BATCHES"
        ),
    )
    internal_idempotency_retention_hours: int = Field(
        default=24,
        ge=1,
        le=720,
        description=(
            "How long the API keeps the answer of a worker's or the scheduler's internal write "
            "sent with an Idempotency-Key, so a retry of it gets that answer instead of writing "
            "again. Keep it longer than a worker retries a write. "
            "Env: HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS"
        ),
    )
    maintenance_inventory_sync_history_retention_interval_seconds: int = Field(
        default=86400,
        ge=0,
        description=(
            "Interval for the inventory sync history retention job in seconds. 0 disables "
            "the job; it is also a no-op while HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS "
            "is 0. Env: HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_INTERVAL_SECONDS"
        ),
    )
    maintenance_inventory_sync_history_retention_batch_size: int = Field(
        default=5000,
        ge=1,
        le=50000,
        description=(
            "Maximum inventory sync history rows deleted per retention batch. "
            "Env: HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_BATCH_SIZE"
        ),
    )
    maintenance_inventory_sync_history_retention_max_batches: int = Field(
        default=20,
        ge=1,
        le=100,
        description=(
            "Maximum inventory sync history retention batches per job execution. "
            "Env: HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_MAX_BATCHES"
        ),
    )
    maintenance_sandbox_image_pruning_interval_seconds: int = Field(
        default=21600,
        ge=0,
        description=(
            "Interval in seconds for reclaiming dangling images and build "
            "cache on the Docker-in-Docker sandbox daemon, which otherwise "
            "grow without bound (docs/architecture/container-sandbox.md). 0 disables the "
            "job. It deletes nothing unless container_docker_host points at a "
            "tcp:// daemon that attests with container_sandbox_token; a "
            "missing endpoint or token, or a daemon that does not attest, "
            "fails the job run rather than skipping it, so a sandbox that is "
            "never pruned shows in platform health. "
            "Env: HEGEMONY_MAINTENANCE_SANDBOX_IMAGE_PRUNING_INTERVAL_SECONDS"
        ),
    )
    maintenance_sandbox_prune_build_cache: bool = Field(
        default=True,
        description=(
            "Prune the sandbox daemon's build cache alongside dangling images. "
            "The cache is regenerable, so dropping it costs a slower next "
            "`docker build` and nothing else. "
            "Env: HEGEMONY_MAINTENANCE_SANDBOX_PRUNE_BUILD_CACHE"
        ),
    )

    # Configuration Exchange (CX) façade
    config_exchange_plan_ttl_seconds: int = Field(
        default=1800,
        ge=60,
        description=(
            "Two-step preview/apply plan validity window for the CX façade in seconds. "
            "Env: HEGEMONY_CONFIG_EXCHANGE_PLAN_TTL_SECONDS"
        ),
    )
    config_exchange_plan_inline_bytes: int = Field(
        default=1_048_576,
        ge=1,
        description=(
            "Maximum payload size (in bytes) stored inline in config_exchange_import_plans.content_bytes. "
            "Larger payloads are rejected in v1 (object-store key reserved for v2). "
            "Env: HEGEMONY_CONFIG_EXCHANGE_PLAN_INLINE_BYTES"
        ),
    )

    # Optional one-shot instance bootstrap from mounted Configuration Exchange
    # YAML bundles. Missing/empty directories are treated as no-op.
    bootstrap_enabled: bool = Field(
        default=False,
        description=(
            "Import mounted Configuration Exchange YAML bundles once per database during API startup. "
            "Disabled by default so production instances never auto-import mounted files; "
            "the demo compose overlay enables it explicitly. "
            "Env: HEGEMONY_BOOTSTRAP_ENABLED"
        ),
    )
    bootstrap_dir: str = Field(
        default="/bootstrap",
        description=(
            "Directory scanned for instance bootstrap *.yaml/*.yml bundles. "
            "Env: HEGEMONY_BOOTSTRAP_DIR"
        ),
    )
    bootstrap_enable_schedules: bool = Field(
        default=False,
        description=(
            "Allow instance bootstrap imports to preserve enabled schedules from YAML. "
            "Normal Config Exchange imports still disable schedules by default. "
            "Env: HEGEMONY_BOOTSTRAP_ENABLE_SCHEDULES"
        ),
    )
    maintenance_platform_sync_export_interval_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Interval for platform sync export maintenance job in seconds. "
            "0 disables the job. Env: HEGEMONY_MAINTENANCE_PLATFORM_SYNC_EXPORT_INTERVAL_SECONDS"
        ),
    )
    maintenance_platform_sync_batch_size: int = Field(
        default=10,
        ge=1,
        le=1000,
        description=(
            "Profiles processed per platform sync maintenance tick. "
            "Env: HEGEMONY_MAINTENANCE_PLATFORM_SYNC_BATCH_SIZE"
        ),
    )
    maintenance_connection_check_interval_seconds: int = Field(
        default=900,
        ge=0,
        description=(
            "How often each enabled secret backend and each file repository has its "
            "connection tested, in seconds. The result is the health shown in Settings. "
            "Each test calls the external service, so raise this for a service that limits "
            "or charges for calls. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS"
        ),
    )
    maintenance_inventory_provider_sync_interval_seconds: int = Field(
        default=60,
        ge=0,
        description=(
            "Interval for the inventory provider sync maintenance job in seconds. "
            "The job scans for provider configs whose per-provider sync_interval_seconds "
            "has elapsed. 0 disables the job. "
            "Env: HEGEMONY_MAINTENANCE_INVENTORY_PROVIDER_SYNC_INTERVAL_SECONDS"
        ),
    )
    maintenance_inventory_provider_sync_batch_size: int = Field(
        default=20,
        ge=1,
        le=1000,
        description=(
            "Provider configs processed per inventory provider sync maintenance tick. "
            "Env: HEGEMONY_MAINTENANCE_INVENTORY_PROVIDER_SYNC_BATCH_SIZE"
        ),
    )

    # Public webhook trigger request body size guard
    webhook_max_body_bytes: int = Field(
        default=1_048_576,
        ge=1_024,
        le=10_485_760,
        description="Maximum allowed inbound webhook body size in bytes",
    )

    # Ingress shedding for the public webhook endpoint.
    #
    # The per-endpoint rate limit only meters requests that already
    # authenticated and are not duplicates, so rejected traffic -- bad
    # signatures, replayed idempotency keys -- costs database work without
    # ever spending a token. This budget is charged before the body is read
    # and before the endpoint secret is resolved, so a flood is shed without
    # touching Postgres or the secret backend.
    #
    # Expressed as a multiple of the endpoint's own rate_limit_per_minute so
    # it scales with configuration and stays well clear of legitimate
    # traffic: retries that would correctly get 409 or 429 must not be
    # converted into ingress rejections.
    # Global backstop, charged before the endpoint lookup.
    #
    # webhook_ingress_limit_multiplier is per-endpoint, so it cannot be charged
    # until the endpoint row is loaded -- which means a flood aimed at the
    # public path still costs one indexed SELECT per request. This cap bounds
    # that too, at the price of being shared across every endpoint.
    #
    # Default deliberately high: it is a backstop against floods, not a
    # throughput limit. 6000/minute is 100 requests/second of endpoint lookups
    # on one API instance, far above realistic webhook traffic, so legitimate
    # callers never reach it while an unauthenticated flood is still bounded.
    webhook_global_ingress_per_minute: int = Field(
        default=6_000,
        ge=1,
        le=1_000_000,
        description=(
            "Global ceiling on public webhook requests per minute for this API "
            "instance, charged before the endpoint lookup. Shared across all "
            "endpoints; a backstop, not a per-endpoint throughput limit."
        ),
    )

    webhook_ingress_limit_multiplier: int = Field(
        default=10,
        ge=1,
        le=1_000,
        description=(
            "Ingress budget for public webhook deliveries, as a multiple of an "
            "endpoint's rate_limit_per_minute. Sized from the endpoint row, so "
            "it is charged just after that lookup and before authentication, "
            "the body read, the secret backend and any delivery write."
        ),
    )

    # ================================
    # Keycloak / OIDC Configuration
    # ================================

    # Keycloak issuer URL (e.g., http://keycloak:8081/realms/hegemony)
    # This is the base URL used to construct JWKS endpoint and validate token `iss` claim
    # For Docker environments, use the internal service name (keycloak:8081)
    keycloak_issuer: str = Field(
        default="",
        description="Keycloak realm issuer URL for API validation (e.g., http://keycloak:8081/realms/hegemony)",
    )

    # Public Keycloak issuer URL for browser redirects (e.g., http://localhost:8081/realms/hegemony)
    # If not set, falls back to keycloak_issuer (works when API and browser use same URL)
    keycloak_public_issuer: str = Field(
        default="",
        description="Keycloak realm URL for browser (e.g., http://localhost:8081/realms/hegemony)",
    )

    # Expected audience for API tokens (validates `aud` claim)
    keycloak_audience: str = Field(
        default="hegemony-api",
        description="Expected audience claim in access tokens",
    )

    # JWKS cache TTL in seconds (default: 1 hour)
    keycloak_jwks_cache_ttl: int = Field(
        default=3600,
        description="JWKS cache TTL in seconds",
    )

    # Skip auth in dev mode (ONLY for local development without Keycloak)
    auth_disabled: bool = Field(
        default=False,
        description="Disable authentication (for local dev only, NEVER in production)",
    )

    # Step-up authentication: routes the permission registry marks need a
    # recent sign-in on top of the caller's role.
    step_up_max_age_seconds: int = Field(
        default=300,
        ge=0,
        le=86_400,
        description=(
            "How recently a person must have signed in to call a route that needs "
            "step-up authentication (creating, changing or deleting a secret backend, "
            "changing permission overrides or organization members, issuing a personal "
            "access token). An older sign-in is answered 401 with an "
            "insufficient_user_authentication challenge, and the web app asks the user "
            "to sign in again. 0 turns step-up authentication off. "
            "Env: HEGEMONY_STEP_UP_MAX_AGE_SECONDS"
        ),
    )
    step_up_allow_tokens: bool = Field(
        default=False,
        description=(
            "Let personal access tokens and service accounts call routes that need "
            "step-up authentication. They cannot sign in again, so by default those "
            "routes refuse them (403). Env: HEGEMONY_STEP_UP_ALLOW_TOKENS"
        ),
    )

    # ================================
    # Multi-Tenancy (Organizations)
    # ================================

    default_org_slug: str = Field(
        default="default",
        description=(
            "Slug of the bootstrap organization: new users auto-join it (when "
            "enabled) and platform admins fall back to it when no X-Org-Id "
            "header is sent. Env: HEGEMONY_DEFAULT_ORG_SLUG"
        ),
    )
    org_auto_join: bool = Field(
        default=True,
        description=(
            "Auto-join users with no org memberships to the default org on "
            "first login, with a role mapped from their Keycloak realm roles. "
            "Disable once multi-org onboarding is managed explicitly. "
            "Env: HEGEMONY_ORG_AUTO_JOIN"
        ),
    )
    org_idp_sync: bool = Field(
        default=False,
        description=(
            "Derive org memberships from an identity-provider group claim on "
            "each login (JIT provisioning), reconciled against the admin-managed "
            "IdP mapping table. Works with Keycloak groups and any brokered IdP "
            "(Azure AD, Okta, ...) whose groups Keycloak maps into the token. "
            "Manual memberships are never touched. Opt-in. "
            "Env: HEGEMONY_ORG_IDP_SYNC"
        ),
    )
    org_idp_group_claim: str = Field(
        default="groups",
        # An empty claim would make authoritative reconciliation see every
        # mapped group as absent and revoke IdP-derived access — fail at load.
        min_length=1,
        description=(
            "Token claim carrying the caller's IdP group/org identifiers used "
            "for IdP-driven membership sync. Defaults to the standard Keycloak "
            "'groups' claim. Env: HEGEMONY_ORG_IDP_GROUP_CLAIM"
        ),
    )
    org_idp_sync_authoritative: bool = Field(
        default=True,
        description=(
            "When IdP sync is on, treat the IdP as authoritative for "
            "IdP-sourced memberships: remove an IdP-granted membership once its "
            "mapped group disappears from the token. Set false for additive-only "
            "sync (never auto-remove). Env: HEGEMONY_ORG_IDP_SYNC_AUTHORITATIVE"
        ),
    )
    shared_org_secret_scope: str = Field(
        default="shared_resources",
        description=(
            "Which runs may resolve secrets from the designated shared "
            "organization's namespace (orgs/<shared-slug>/...). "
            "'shared_resources' (default): only runs that execute a shared-org "
            "flow, target a shared-org device, or notify a shared-org "
            "destination, plus notifications of such runs or sent to a "
            "shared-org destination. 'always': every run and notification in "
            "every organization - the behaviour before this setting existed, "
            "where any flow author can read any shared-org secret value; set "
            "it explicitly to keep it. Env: HEGEMONY_SHARED_ORG_SECRET_SCOPE"
        ),
    )

    # BFF session-ticket storage backend
    # Ticket store variables used the older store's name until 1.1. Those
    # names are still read when the new ones are unset, so an existing
    # deployment keeps working; the docs list them as deprecated aliases.
    bff_ticket_store: str = Field(
        default="memory",
        description=(
            "Backend for BFF session tickets: 'memory' (single API instance only) or "
            "'valkey' (required for load-balanced/multi-replica deployments); 'redis' is a "
            "deprecated alias of 'valkey'. "
            "Env: HEGEMONY_BFF_TICKET_STORE"
        ),
    )

    @field_validator("bff_ticket_store", mode="before")
    @classmethod
    def _ticket_store_legacy_name(cls, value: Any) -> Any:
        """Read the older store's name as ``valkey`` (see ``_LEGACY_TICKET_STORE``)."""
        if isinstance(value, str) and value.strip().lower() == _LEGACY_TICKET_STORE:
            return "valkey"
        return value

    bff_ticket_valkey_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "HEGEMONY_BFF_TICKET_VALKEY_URL", _LEGACY_TICKET_STORE_ENV["URL"]
        ),
        description=(
            "Valkey connection URL for the BFF ticket store, e.g. valkey://valkey:6379/0. "
            "Required when bff_ticket_store='valkey'. Env: HEGEMONY_BFF_TICKET_VALKEY_URL "
            f"(deprecated alias: {_LEGACY_TICKET_STORE_ENV['URL']})"
        ),
    )
    bff_ticket_valkey_socket_connect_timeout_seconds: float = Field(
        default=2.0,
        gt=0,
        validation_alias=AliasChoices(
            "HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS",
            _LEGACY_TICKET_STORE_ENV["SOCKET_CONNECT_TIMEOUT_SECONDS"],
        ),
        description=(
            "Socket connect timeout in seconds for the Valkey-backed BFF ticket store. "
            "Keep this short so ticket issuance/consumption fails fast when Valkey is "
            "unreachable. Env: HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS "
            f"(deprecated alias: {_LEGACY_TICKET_STORE_ENV['SOCKET_CONNECT_TIMEOUT_SECONDS']})"
        ),
    )
    bff_ticket_valkey_socket_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias=AliasChoices(
            "HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS",
            _LEGACY_TICKET_STORE_ENV["SOCKET_TIMEOUT_SECONDS"],
        ),
        description=(
            "Socket read/write timeout in seconds for the Valkey-backed BFF ticket store. "
            "Keep this short so SSE auth degrades quickly when Valkey is unhealthy. "
            "Env: HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS "
            f"(deprecated alias: {_LEGACY_TICKET_STORE_ENV['SOCKET_TIMEOUT_SECONDS']})"
        ),
    )

    # ================================
    # Audit Log Configuration
    # ================================

    # Audit log retention in days (None = no automatic cleanup)
    audit_retention_days: int | None = Field(
        default=None,
        ge=0,
        description="Number of days to retain audit log entries. None = keep forever. "
        "Set to e.g., 90 for 90-day rolling window. Must be non-negative if set.",
    )

    audit_strict_vocabulary: bool = Field(
        default=False,
        description=(
            "Reject audit entries whose action, resource type, or event type is not in the "
            "audit vocabulary (AuditAction, AuditResourceType, and the event namespaces in "
            "packages.core.audit) instead of logging a warning and storing them as given. "
            "On in the test suite; leave off in production so a stray literal never blocks "
            "the change it describes. Env: HEGEMONY_AUDIT_STRICT_VOCABULARY"
        ),
    )

    audit_details_max_bytes: int = Field(
        default=65536,
        ge=4096,
        description=(
            "Upper bound in bytes for one audit entry's details. Above it the before/after "
            "snapshots are replaced by their sha256 digests and the entry is marked truncated; "
            "the field-level changes are always kept. Env: HEGEMONY_AUDIT_DETAILS_MAX_BYTES"
        ),
    )

    trust_proxy_headers: bool = Field(
        default=False,
        description=(
            "Take the client address recorded on audit entries from X-Forwarded-For, counting "
            "HEGEMONY_TRUSTED_PROXY_HOPS entries from the right. Enable only when the API sits "
            "behind a proxy that adds the address it received the request from; without it the "
            "recorded address is the proxy's. Env: HEGEMONY_TRUST_PROXY_HEADERS"
        ),
    )

    trusted_proxy_hops: int = Field(
        default=1,
        ge=1,
        le=10,
        description=(
            "How many proxies in front of the API append to X-Forwarded-For. The client "
            "address is the entry this many places from the right, because a caller can only "
            "add entries on the left. 1 for the bundled UI nginx alone. The count is only right "
            "when every request passes every proxy, so with more than one, either make the "
            "inner ones unreachable except through the outer one, or set "
            "HEGEMONY_TRUSTED_PROXY_PEERS, which replaces the count. A header with fewer "
            "entries is ignored in favour of the socket peer. Used only with "
            "HEGEMONY_TRUST_PROXY_HEADERS. Env: HEGEMONY_TRUSTED_PROXY_HOPS"
        ),
    )

    trusted_proxy_peers: str = Field(
        default="",
        description=(
            "Comma-separated addresses or CIDR ranges of the proxies in front of the API. When "
            "set, X-Forwarded-For is read only from a socket peer inside them, and the client "
            "is the right-most entry outside them, however many of these proxies a request "
            "passed; HEGEMONY_TRUSTED_PROXY_HOPS is then not used. Empty accepts the header "
            "from any peer and counts hops instead. Used only with "
            "HEGEMONY_TRUST_PROXY_HEADERS. Env: HEGEMONY_TRUSTED_PROXY_PEERS"
        ),
    )

    audit_log_mirror: bool = Field(
        default=False,
        description=(
            "Also write every committed audit entry to the structured log (logger "
            "hegemony.audit) for log shipping. Entries lost to a rollback and failed "
            "writes are always logged, mirror or not. Env: HEGEMONY_AUDIT_LOG_MIRROR"
        ),
    )

    audit_stream_enabled: bool = Field(
        default=True,
        description=(
            "Run the audit stream dispatcher in this API process. It sends the audit log to "
            "the sinks configured under Settings; with none configured it does no work. "
            "Every instance runs it and one at a time sends (a lease in the database). "
            "Env: HEGEMONY_AUDIT_STREAM_ENABLED"
        ),
    )

    audit_stream_poll_seconds: float = Field(
        default=2.0,
        gt=0,
        le=300,
        description=(
            "Seconds the audit stream dispatcher waits between passes when it has nothing "
            "left to send. Env: HEGEMONY_AUDIT_STREAM_POLL_SECONDS"
        ),
    )

    audit_stream_lease_seconds: int = Field(
        default=30,
        ge=5,
        le=3600,
        description=(
            "How long the API instance running the audit stream dispatcher holds its lease "
            "without renewing it; another instance takes over after that. "
            "Env: HEGEMONY_AUDIT_STREAM_LEASE_SECONDS"
        ),
    )

    audit_stream_send_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=600,
        description=(
            "Upper bound in seconds for one batch sent to an audit sink; a send that takes "
            "longer counts as a failure that may pass and is retried. "
            "Env: HEGEMONY_AUDIT_STREAM_SEND_TIMEOUT_SECONDS"
        ),
    )

    audit_stream_max_backoff_seconds: int = Field(
        default=300,
        ge=1,
        le=86400,
        description=(
            "Longest wait in seconds between retries to an audit sink that keeps failing. "
            "Env: HEGEMONY_AUDIT_STREAM_MAX_BACKOFF_SECONDS"
        ),
    )

    audit_stream_max_hold_days: int = Field(
        default=30,
        ge=1,
        description=(
            "Retention keeps audit entries an enabled sink has not received yet, for at "
            "most this many days past their retention period. After that they are deleted "
            "and the sink's next delivery records an audit_stream.gap entry. "
            "Env: HEGEMONY_AUDIT_STREAM_MAX_HOLD_DAYS"
        ),
    )

    audit_stream_instance_id: str = Field(
        default="hegemony",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._-]+$",
        description=(
            "Names this installation in streamed audit events: the CloudEvents source "
            "(urn:hegemony:<id>), the syslog host name and request headers. "
            "Env: HEGEMONY_AUDIT_STREAM_INSTANCE_ID"
        ),
    )

    audit_stream_allow_local_destinations: bool = Field(
        default=False,
        description=(
            "Let audit sinks connect to loopback and link-local addresses, cloud metadata "
            "endpoints included. Off by default; turn on only for a receiver on the API's "
            "own host. Env: HEGEMONY_AUDIT_STREAM_ALLOW_LOCAL_DESTINATIONS"
        ),
    )

    audit_denial_throttle_seconds: int = Field(
        default=10,
        ge=0,
        description=(
            "Window in seconds during which repeated access denials by the same caller on "
            "the same route are counted instead of each getting an audit entry; the first "
            "entry after the window carries the count as suppressed_count. 0 records every "
            "denial. Env: HEGEMONY_AUDIT_DENIAL_THROTTLE_SECONDS"
        ),
    )

    # Keycloak UI client ID (public client for SPA)
    keycloak_ui_client_id: str = Field(
        default="hegemony-ui",
        description="OIDC client ID for the UI (public client). Env: HEGEMONY_KEYCLOAK_UI_CLIENT_ID",
    )

    # Service identities: the worker and the scheduler each log in to Keycloak
    # with their own confidential client (OAuth 2.0 client credentials) and send
    # the short-lived access token on the API's internal routes. The API learns
    # which kind of service is calling from the token, never from the request.
    worker_client_id: str = Field(
        default="hegemony-worker",
        description=(
            "Keycloak client the workers log in with to call the API's internal routes. "
            "The API accepts only this client's tokens as a worker. "
            "Env: HEGEMONY_WORKER_CLIENT_ID"
        ),
    )
    worker_client_secret: str = Field(
        default="",
        description=(
            "Secret of the workers' Keycloak client. keycloak-init sets it on the client; "
            "workers use it to get their access tokens. Required when authentication is on. "
            "Env: HEGEMONY_WORKER_CLIENT_SECRET"
        ),
    )
    scheduler_client_id: str = Field(
        default="hegemony-scheduler",
        description=(
            "Keycloak client the scheduler logs in with to call the API's internal routes. "
            "The API accepts only this client's tokens as the scheduler. "
            "Env: HEGEMONY_SCHEDULER_CLIENT_ID"
        ),
    )
    scheduler_client_secret: str = Field(
        default="",
        description=(
            "Secret of the scheduler's Keycloak client. keycloak-init sets it on the client; "
            "the scheduler uses it to get its access tokens. Required when authentication is on. "
            "Env: HEGEMONY_SCHEDULER_CLIENT_SECRET"
        ),
    )

    # ================================
    # Terraform / OpenTofu managed state
    # ================================

    tf_state_key_backend: str = Field(
        default="",
        description=(
            "Tag of the secret backend whose Transit engine wraps managed state keys "
            "(OpenBao or Vault). Empty uses the internal OpenBao when it is set up, "
            "otherwise HEGEMONY_TF_STATE_ENCRYPTION_KEY; 'none' always uses that key. A "
            "Transit failure is a 503, never a switch to another key. "
            "Env: HEGEMONY_TF_STATE_KEY_BACKEND"
        ),
    )
    tf_state_encryption_key: str = Field(
        default="",
        description=(
            "Base64 of a 32-byte key that encrypts managed state when no Transit backend "
            "is configured (no internal OpenBao, or HEGEMONY_TF_STATE_KEY_BACKEND=none). "
            "Losing or changing it loses every state encrypted with it: back it up with "
            "the database. Env: HEGEMONY_TF_STATE_ENCRYPTION_KEY"
        ),
    )
    tf_state_max_bytes: int = Field(
        default=33_554_432,  # 32 MiB
        ge=1_048_576,
        le=134_217_728,  # 128 MiB: the API holds a few copies of each write in memory
        description=(
            "Largest managed state accepted, in bytes (uncompressed), at most 128 MiB. "
            "The API needs about 2.5 times this in memory for each state saved at once. "
            "Env: HEGEMONY_TF_STATE_MAX_BYTES"
        ),
    )
    tf_state_keep_versions: int = Field(
        default=50,
        ge=0,
        description=(
            "Versions kept per managed state; older ones are deleted when a new one is "
            "written. 0 keeps all. Env: HEGEMONY_TF_STATE_KEEP_VERSIONS"
        ),
    )
    tf_state_keep_events: int = Field(
        default=500,
        ge=0,
        description=(
            "Lock activity entries kept per managed state (locks taken, released and "
            "refused, shown on the state's page); the oldest go when a new one is "
            "written. 0 keeps all. Env: HEGEMONY_TF_STATE_KEEP_EVENTS"
        ),
    )
    tf_state_refusal_window_seconds: int = Field(
        default=300,
        ge=1,
        le=3600,
        description=(
            "How long repeated refusals of the same state lock, unlock or write by the "
            "same caller are counted instead of recorded one by one: the first refusal "
            "is recorded in the state's activity, the run's events and the audit log, "
            "and the next entry carries the count. Terraform and OpenTofu retry a "
            "refused lock every few seconds until their lock timeout. "
            "Env: HEGEMONY_TF_STATE_REFUSAL_WINDOW_SECONDS"
        ),
    )
    sandbox_api_base_url: str = Field(
        default="",
        description=(
            "Base URL step containers use to reach the API (managed state, download links "
            "for run source files). Empty uses "
            "HEGEMONY_API_BASE_URL; the worker resolves its host name and hands the "
            "address to the container. Env: HEGEMONY_SANDBOX_API_BASE_URL"
        ),
    )

    # ================================
    # Run step tokens
    # ================================

    run_token_end_grace_seconds: int = Field(
        default=600,
        ge=0,
        le=86_400,
        description=(
            "How long a run step's tokens keep working after its run ends, so a step "
            "still stopping after a cancel can finish: a managed-state step can still "
            "save its state and keeps its lock, a container step can still reach the "
            "platform registry. A step's token is revoked as soon as the worker reports "
            "the step's container gone; this only bounds a worker that never does. "
            "After a worker crash the run can end within minutes while the tool still "
            "runs, and the workers' container sweep stops the tool 120 s after the "
            "run's end at the earliest, plus up to one "
            "HEGEMONY_CONTAINER_SWEEP_INTERVAL_SECONDS, plus its stop timeout (at most "
            "120 s), plus the time its API and Docker calls take. Keep the grace longer "
            "than that: at 480 or more with the default sweep interval. A shorter grace "
            "can free a state's lock while the tool still runs. "
            "Env: HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS"
        ),
    )

    # ================================
    # Personal Access Tokens (PATs)
    # ================================

    # Pepper mixed into PAT hashing via HMAC-SHA-256. Required in production.
    pat_pepper: str = Field(
        default="",
        description=(
            "Server-side pepper mixed into PAT hashing via HMAC-SHA-256. "
            "Required in production. Env: HEGEMONY_PAT_PEPPER"
        ),
    )

    # The pepper being rotated out: tokens stored under it still match.
    pat_pepper_previous: str = Field(
        default="",
        description=(
            "A second pepper accepted alongside HEGEMONY_PAT_PEPPER while the "
            "pepper is rotated. Tokens stored under it keep working, and a "
            "personal access token moves to HEGEMONY_PAT_PEPPER the next time "
            "it is used. Env: HEGEMONY_PAT_PEPPER_PREVIOUS"
        ),
    )

    # Maximum lifetime (in days) a PAT can be issued for at creation. 0 = unlimited.
    pat_max_lifetime_days: int = Field(
        default=365,
        ge=0,
        description=(
            "Maximum days a PAT can be valid for at creation time. "
            "0 disables the cap. Env: HEGEMONY_PAT_MAX_LIFETIME_DAYS"
        ),
    )

    # ================================
    # API External URL / File Repository
    # ================================

    # The address targets (devices, servers) reach this API at, for download links.
    api_external_url: str = Field(
        default="",
        description="Base URL at which targets of a flow (network devices, servers) reach "
        "this API, used to build the download links steps hand them for file-repository "
        "files (<base>/dl/<token>/<filename>). Example: https://hegemony.example.com/api or "
        "http://192.168.1.100:8000. A link's token is its only credential and plain HTTP "
        "shows it to anyone on the path: prefer HTTPS, and where devices cannot validate "
        "the certificate keep HTTP on the management network. If not set, steps cannot "
        "issue such links.",
    )

    # File repository settings (used by the repository APIs)
    image_repo_request_timeout_seconds: int = Field(
        default=600,
        description="HTTP request timeout for file downloads",
    )
    image_repo_max_image_size_bytes: int = Field(
        default=4_294_967_296,  # 4 GB
        description="Maximum allowed file size in bytes",
    )
    file_upload_expiry_hours: int = Field(
        default=24,
        ge=1,
        le=720,
        description=(
            "How long a resumable file upload may stay unfinished, in hours. After it, "
            "the upload and the parts it sent are discarded and the file must be sent again. "
            "Env: HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS"
        ),
    )

    run_artifact_max_file_size_bytes: int = Field(
        default=52_428_800,  # 50 MB
        gt=0,
        description="Maximum size in bytes for a downloadable binary run artifact. "
        "Generated files larger than this are skipped. "
        "Env: HEGEMONY_RUN_ARTIFACT_MAX_FILE_SIZE_BYTES",
    )

    run_source_max_bytes: int = Field(
        default=268_435_456,  # 256 MiB
        gt=0,
        description="Maximum size in bytes of one run source a step copies into its "
        "container: the files of a Git repository folder at the commit a run pins (symbolic "
        "links left out), or of a file-repository folder. A run whose source is larger is "
        "refused before it starts. Files a step takes by download link do not count. "
        "Env: HEGEMONY_RUN_SOURCE_MAX_BYTES",
    )
    run_source_max_files: int = Field(
        default=10_000,
        gt=0,
        description="Maximum number of files in one file-repository run source. A run whose "
        "source holds more is refused before it starts. "
        "Env: HEGEMONY_RUN_SOURCE_MAX_FILES",
    )
    run_source_max_links: int = Field(
        default=100,
        gt=0,
        description="Maximum number of files in one file-repository run source that a step "
        "takes by download link (one link per file). A run whose source holds more is "
        "refused before it starts; copy larger folders instead. "
        "Env: HEGEMONY_RUN_SOURCE_MAX_LINKS",
    )

    # ================================
    # S3 / bundled object store settings
    # ================================

    # S3 settings (file repositories and binary run artifacts)
    s3_endpoint_url: str = Field(
        default="http://objectstore:9000",
        description="S3-compatible endpoint URL (the bundled object store in dev)",
    )
    s3_external_url: str = Field(
        default="",
        description="Client-reachable base URL of the platform object store, substituted "
        "into presigned browser download URLs. If not set, the API answers 503 for them. "
        "Example: https://files.example.com",
    )
    s3_region: str = Field(
        default="us-east-1",
        description="S3 region (the bundled object store uses us-east-1 by default)",
    )
    s3_access_key_id: str = Field(
        default="",
        description="S3 access key ID (from env, never log)",
    )
    s3_secret_access_key: str = Field(
        default="",
        description="S3 secret access key (from env, never log)",
    )
    s3_bucket: str = Field(
        default="hegemony",
        description="S3 bucket name for file storage",
    )
    s3_prefix: str = Field(
        default="files",
        description="Object key prefix for stored files",
    )
    s3_presign_expiry_seconds: int = Field(
        default=3600,
        description="Expiry time for presigned URLs in seconds",
    )
    s3_extra_buckets: str = Field(
        default="",
        description=(
            "Comma-separated additional buckets the API creates in the bundled object "
            "store at startup, e.g. buckets referenced by extra file repositories seeded "
            "via Configuration Exchange. Only with HEGEMONY_S3_INTERNAL_ENABLED. "
            "Env: HEGEMONY_S3_EXTRA_BUCKETS"
        ),
    )
    s3_seed_dir: str = Field(
        default="/seed",
        description=(
            "Directory whose <bucket>/<key...> tree the API uploads into the bundled "
            "object store at startup when it exists (demo golden artifacts). Existing "
            "objects of the same size are skipped. Only with HEGEMONY_S3_INTERNAL_ENABLED. "
            "Env: HEGEMONY_S3_SEED_DIR"
        ),
    )

    # ================================
    # Container registry host name (the registry extension and image builds)
    # ================================
    # The registry extension's own settings (HEGEMONY_REGISTRY_URL, _TOKEN_KEY,
    # _BUCKET, ...) are its own (extensions/registry); the host name stays here
    # because the worker names a build kept in the sandbox under it too.

    registry_host: str = Field(
        default="registry.hegemony.internal",
        description=(
            "Host name image references use for the platform registry (the registry "
            "extension), as the sandbox daemon reaches it: a network alias of the registry "
            "service, which the overlay lists in the daemon's insecure registries. Without "
            "the registry, images a build step keeps in the sandbox are named under it too. "
            "No scheme, no path; a dot, a port or localhost, so Docker reads it as a "
            "registry. Env: HEGEMONY_REGISTRY_HOST"
        ),
    )

    # Git repository integration cache
    git_cache_max_size_mb: int = Field(
        default=500,
        ge=1,
        description="Maximum size of the on-disk git cache in megabytes. Env: HEGEMONY_GIT_CACHE_MAX_SIZE_MB",
    )

    git_cache_dir: str = Field(
        default="",
        description="Directory path for on-disk git cache. Env: HEGEMONY_GIT_CACHE_DIR",
    )

    # Pluggable inventory provider limits/cache/security
    inventory_cache_default_ttl_seconds: int = Field(
        default=300,
        ge=0,
        description="Default inventory preview cache TTL in seconds. Env: HEGEMONY_INVENTORY_CACHE_DEFAULT_TTL_SECONDS",
    )
    inventory_cache_max_entries: int = Field(
        default=256,
        ge=1,
        description="Maximum process-local inventory preview cache entries. Env: HEGEMONY_INVENTORY_CACHE_MAX_ENTRIES",
    )
    inventory_max_preview_devices: int = Field(
        default=500,
        ge=1,
        description="Maximum devices returned by inventory preview APIs. Env: HEGEMONY_INVENTORY_MAX_PREVIEW_DEVICES",
    )
    inventory_max_run_targets: int = Field(
        default=10000,
        ge=1,
        description="Maximum devices targetable by one run. Env: HEGEMONY_INVENTORY_MAX_RUN_TARGETS",
    )
    inventory_max_provider_pages: int = Field(
        default=100,
        ge=1,
        description="Maximum pages fetched from an inventory provider per operation. Env: HEGEMONY_INVENTORY_MAX_PROVIDER_PAGES",
    )
    inventory_max_git_files: int = Field(
        default=50000,
        ge=1,
        description="Maximum YAML files scanned by the Git inventory provider. Env: HEGEMONY_INVENTORY_MAX_GIT_FILES",
    )
    inventory_max_git_file_bytes: int = Field(
        default=1_048_576,
        ge=1,
        description="Maximum bytes per Git inventory YAML file. Env: HEGEMONY_INVENTORY_MAX_GIT_FILE_BYTES",
    )
    inventory_provider_allowed_hosts: str = Field(
        default="",
        description="Optional CSV hostname allow-list for HTTP inventory providers. Env: HEGEMONY_INVENTORY_PROVIDER_ALLOWED_HOSTS",
    )
    inventory_provider_allowed_cidrs: str = Field(
        default="",
        description="Optional CSV CIDR allow-list for HTTP inventory providers. Env: HEGEMONY_INVENTORY_PROVIDER_ALLOWED_CIDRS",
    )
    inventory_sync_history_retention_days: int = Field(
        default=30,
        ge=0,
        description=(
            "Days of inventory sync history kept per provider; older runs are deleted by the "
            "inventory_sync_history_retention job. 0 keeps every run forever. "
            "Env: HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS"
        ),
    )
    inventory_sync_history_keep_last: int = Field(
        default=20,
        ge=1,
        description=(
            "Newest sync history rows kept per provider regardless of age, so a provider that "
            "has not synced in a long time keeps the record of its last runs. "
            "Env: HEGEMONY_INVENTORY_SYNC_HISTORY_KEEP_LAST"
        ),
    )
    inventory_sync_deadline_seconds: int = Field(
        default=900,
        ge=0,
        description=(
            "Cumulative time budget for one inventory provider sync's calls to the provider "
            "(listing sites, devices and objects). A sync past it is recorded as a timeout "
            "error and its claim released for the next run. 0 disables the deadline. "
            "Env: HEGEMONY_INVENTORY_SYNC_DEADLINE_SECONDS"
        ),
    )

    # ================================
    # Internal Backend Provisioning
    # ================================

    openbao_internal_enabled: bool = Field(
        default=False,
        description=(
            "Auto-provision and reconcile the bundled Internal OpenBao backend on API "
            "startup. The compose openbao-internal overlay sets this to true. "
            "Env: HEGEMONY_OPENBAO_INTERNAL_ENABLED"
        ),
    )
    s3_internal_enabled: bool = Field(
        default=True,
        description=(
            "Treat the HEGEMONY_S3_* endpoint as the bundled object store: create its "
            "buckets, seed it, and auto-provision and reconcile the managed file "
            "repository on API startup. Env: HEGEMONY_S3_INTERNAL_ENABLED"
        ),
    )

    # ================================
    # Secrets Configuration
    # ================================
    # Secrets backends are stored in the database and managed via the
    # Settings UI at /settings/secrets-backends. Individual sensitive
    # config values (like tokens) should be set as environment variables
    # and referenced by name in the backend config.

    @model_validator(mode="after")
    def validate_required_config(self) -> Settings:
        """Fail fast if required config is missing."""
        missing: list[str] = []

        if not self.database_url:
            missing.append("HEGEMONY_DATABASE_URL")
        if not self.temporal_host:
            missing.append("HEGEMONY_TEMPORAL_HOST")

        if missing:
            raise ValueError(
                f"Missing required configuration: {', '.join(missing)}. "
                "Provide these via environment variables or .env file."
            )

        # Safety rail: prevent auth_disabled in production
        if self.auth_disabled and self.environment.lower() in ("prod", "production"):
            raise ValueError(
                "HEGEMONY_AUTH_DISABLED=true is not allowed when HEGEMONY_ENVIRONMENT is 'prod' or 'production'. "
                "Authentication must be enabled in production environments."
            )

        # Production: no service logs in with a client secret published in the
        # .env examples or the demo stack. A missing secret is reported by the
        # worker or scheduler that needs it (packages.core.service_auth), so a
        # deployment can keep it out of the API's environment.
        if self.environment.lower() in ("prod", "production"):
            for env_name, secret in (
                ("HEGEMONY_WORKER_CLIENT_SECRET", self.worker_client_secret),
                ("HEGEMONY_SCHEDULER_CLIENT_SECRET", self.scheduler_client_secret),
            ):
                if secret in KNOWN_PLACEHOLDER_TOKENS:
                    raise ValueError(
                        f"{env_name} is set to a well-known placeholder value from the "
                        ".env examples or the demo stack. Generate a unique secret for "
                        "production: openssl rand -base64 32"
                    )

        # A typo in the peer list must not quietly turn the check off or trust nothing:
        # refuse to start instead, naming the entry.
        for peer in (p.strip() for p in self.trusted_proxy_peers.split(",")):
            if not peer:
                continue
            try:
                ipaddress.ip_network(peer, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"HEGEMONY_TRUSTED_PROXY_PEERS entry {peer!r} is not an IP address or "
                    "CIDR range."
                ) from exc

        # Safety rail: prevent wildcard CORS in production (allow_credentials=True makes
        # '*' reflect any request origin, enabling cross-site credentialed requests)
        parsed_cors_origins = [origin.strip() for origin in self.cors_origins.split(",")]
        if any(origin == "*" for origin in parsed_cors_origins) and self.environment.lower() in (
            "prod",
            "production",
        ):
            raise ValueError(
                "HEGEMONY_CORS_ORIGINS must not contain '*' when HEGEMONY_ENVIRONMENT is "
                "'prod' or 'production'. Set an explicit comma-separated list of allowed origins."
            )

        if self.shared_org_secret_scope not in ("always", "shared_resources"):
            raise ValueError(
                "HEGEMONY_SHARED_ORG_SECRET_SCOPE must be 'always' or 'shared_resources', "
                f"got '{self.shared_org_secret_scope}'."
            )

        # The registry's host names images with or without the registry: a
        # container.build step pushes under it when the registry runs, and keeps
        # its image in the sandbox under it when it does not. So it is checked
        # either way, and it must read as a registry to Docker (a dot, a port,
        # or localhost): a bare word is a Docker Hub namespace.
        host = self.registry_host.strip()
        if (
            not host
            or "/" in host
            or "://" in host
            or not ("." in host or ":" in host or host == "localhost")
        ):
            raise ValueError(
                "HEGEMONY_REGISTRY_HOST must be a bare host name, optionally with a port, "
                "that Docker reads as a registry (with a dot or a port, or localhost), "
                f"got '{self.registry_host}'."
            )

        # Validate BFF ticket store selection
        if self.bff_ticket_store.lower() not in ("memory", "valkey"):
            raise ValueError(
                f"HEGEMONY_BFF_TICKET_STORE must be 'memory' or 'valkey', "
                f"got '{self.bff_ticket_store}'."
            )
        if self.bff_ticket_store.lower() == "valkey" and not self.bff_ticket_valkey_url.strip():
            raise ValueError(
                "HEGEMONY_BFF_TICKET_VALKEY_URL is required when HEGEMONY_BFF_TICKET_STORE='valkey'. "
                "Example: valkey://valkey:6379/0"
            )
        # Several API processes never see each other's in-memory tickets, so
        # SSE sign-ins would fail whenever a stream lands on another process.
        if (
            self.api_workers > 1
            and self.bff_ticket_store.lower() == "memory"
            and self.environment.lower() in ("prod", "production")
        ):
            raise ValueError(
                "HEGEMONY_API_WORKERS above 1 needs HEGEMONY_BFF_TICKET_STORE='valkey' in "
                "production: each API process keeps its own in-memory tickets, so a live "
                "update stream would fail whenever it reaches another process."
            )

        # Production: require PAT pepper for HMAC-based PAT hashing
        if not self.pat_pepper and self.environment.lower() in ("prod", "production"):
            raise ValueError(
                "HEGEMONY_PAT_PEPPER is required in production. "
                "Personal Access Tokens must be hashed with HMAC + pepper. "
                "Generate a secure pepper: openssl rand -base64 32"
            )

        # Validate Keycloak settings when auth is enabled
        if not self.auth_disabled:
            keycloak_missing = []
            if not self.keycloak_issuer:
                keycloak_missing.append("HEGEMONY_KEYCLOAK_ISSUER")
            # keycloak_audience has a default, but verify it's set
            if not self.keycloak_audience:
                keycloak_missing.append("HEGEMONY_KEYCLOAK_AUDIENCE")

            if keycloak_missing:
                raise ValueError(
                    f"Keycloak configuration incomplete. Missing: {', '.join(keycloak_missing)}. "
                    "Required when authentication is enabled (HEGEMONY_AUTH_DISABLED=false). "
                    "Set HEGEMONY_KEYCLOAK_ISSUER to your realm URL (e.g., http://keycloak:8081/realms/hegemony)."
                )

        return self


_settings: Settings | None = None


def get_settings() -> Settings:
    """Get singleton settings instance, validating on first load."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Reset the settings singleton for testing purposes.

    This allows tests to reinitialize settings with different env vars.
    Should only be used in tests, not in production code.
    """
    global _settings
    _settings = None
