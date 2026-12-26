<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

<!-- GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate. Sources: apps/api/services/maintenance/__init__.py, packages/core/settings.py -->

# Maintenance Jobs

Background jobs registered in `apps/api/services/maintenance/` and executed by the API on its maintenance tick; the scheduler service polls the tick endpoint on the configured interval. Live state is available under **Settings → Maintenance** in the UI.

Intervals below are the defaults; each is configurable through its `HEGEMONY_MAINTENANCE_*` environment variable (see the [environment variable reference](environment-variables.md)), and an interval of 0 disables the job (negative values are rejected by settings validation). Every job run takes a lease of 600 s (default) so exactly one instance runs at a time.

| Job | Default interval | What it does |
| --- | --- | --- |
| `run_status_sync` | 300 s | Reconciles stale non-terminal run rows with Temporal workflow state. |
| `approval_timeouts` | 300 s | Expires pending approval requests whose configured timeout elapsed. |
| `stale_monitors` | 300 s | Stops monitor rows whose parent run is already terminal. |
| `run_event_pruning` | 0 s | Deletes old run events for terminal runs after the retention window. |
| `platform_sync_export` | 300 s | Exports the platform's configuration to Git for platform sync profiles whose schedule is due. |
| `inventory_provider_sync` | 60 s | Refreshes external inventory providers whose per-provider sync interval has elapsed, after releasing sync claims whose lease expired. |
| `connection_checks` | 60 s | Tests the connection of each enabled secret backend and each file repository whose last test is older than HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS, and keeps the outcome as its health. |
| `file_repository_backfill` | 3600 s | Ensures every active organization has its internal file repository provisioned and the bundled object store has its buckets. |
| `sandbox_image_pruning` | 21600 s | Reclaims dangling images and build cache on the container sandbox daemon. |
| `file_upload_expiry` | 3600 s | Discards resumable file uploads left unfinished for HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS, with the parts they sent to the object store. |
| `internal_idempotency_key_pruning` | 3600 s | Deletes the kept answers of services' internal writes (Idempotency-Key) older than HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS. |
| `audit_log_retention` | 86400 s | Deletes audit log entries older than HEGEMONY_AUDIT_RETENTION_DAYS in bounded batches; no-op while unset. |
| `inventory_sync_history_retention` | 86400 s | Deletes inventory sync history rows older than HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS in bounded batches, keeping each provider's newest runs and any running row. |
