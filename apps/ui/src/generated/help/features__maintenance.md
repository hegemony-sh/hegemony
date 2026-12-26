<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/maintenance.md (transformed for the in-app Help drawer).
-->

# Internal Maintenance Jobs

Hegemony runs internal maintenance from the scheduler service. The
scheduler periodically calls the API endpoint `POST /internal/maintenance/tick`
with its own service token (the `hegemony-scheduler` Keycloak client); the API owns job due checks, leases, execution, and
last-run state in the `maintenance_jobs` table.

## Jobs

- `run_status_sync` reconciles stale non-terminal run rows with Temporal.
  When more runs are stale than one batch holds, each execution starts at a
  different place in the list, so runs that stay non-terminal for long (for
  example ones waiting for a maintenance window) do not keep newer runs from
  being checked.
- `approval_timeouts` expires pending approval requests whose DB timeout has
  elapsed. Temporal normally handles active approval steps; this job repairs
  drift. Each expiry is recorded as an `approval.expired` audit entry carrying
  the request's state before and after, so an approval that lapsed is told
  apart from one a person decided.
- `stale_monitors` marks non-terminal monitor rows as `STOPPED` when their
  parent run is terminal. Monitor workers observe this DB stop signal and stop
  their in-memory probe loops.
- `run_event_pruning` deletes old `run_events` rows for terminal runs. It is
  disabled by default with interval `0`.
- `audit_log_retention` deletes audit entries older than
  `HEGEMONY_AUDIT_RETENTION_DAYS` in bounded batches, and records each pass as
  an `audit_log.pruned` entry. It is a no-op until that retention is set, so
  nothing is deleted by default.
- `internal_idempotency_key_pruning` deletes the answers the API keeps for
  services' internal writes sent with an `Idempotency-Key` once they are
  older than `HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS` (24 by default;
  see [Repeated Writes](../architecture/auth.md#repeated-writes)). It runs
  hourly.
- `file_upload_expiry` discards resumable file uploads left unfinished past
  `HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS` (24 by default) and the parts that
  arrived of them in the store, and forgets finished ones after the same
  time. It also aborts multipart uploads older than that in each repository's
  `.uploads/` staging prefix that no upload record names. It runs hourly.
- `inventory_sync_history_retention` deletes inventory sync history rows
  older than `HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS` (30 by default,
  `0` keeps every row) in bounded batches. Each provider's newest
  `HEGEMONY_INVENTORY_SYNC_HISTORY_KEEP_LAST` rows (20 by default) and any
  `running` row always stay.
- `platform_sync_export` exports the platform's configuration to Git for the
  platform sync profiles whose schedule is due (see below).
- `inventory_provider_sync` scans configured inventory providers whose
  per-provider sync interval has elapsed and materializes provider-backed
  devices/sites. Rows a provider stops reporting are marked stale rather than
  deleted, and restored if it reports them again; each tick logs those counts,
  with sites counted apart from devices.
- `connection_checks` tests the connection of each enabled secret backend and
  each file repository, and keeps the outcome as the health shown in Settings.
  Each one is tested about every
  `HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS` (15 minutes by
  default); the job itself runs every minute, so a new or edited one is tested
  within about a minute. A manual **Test Connection** counts as a test. The
  tests only read: "Healthy" means the service answers, accepts the
  credentials and can be listed, not that a write would succeed. A secret
  backend whose plugin offers a light `check_health()` gets that instead of the
  full test. A failing service does not fail the job; the run's notes count
  them.
- `file_repository_backfill` provisions the managed internal file repository
  for organizations that predate that wiring or whose creation-time
  provisioning failed, and re-runs the bundled object store's bucket bootstrap
  (`HEGEMONY_S3_BUCKET`, `HEGEMONY_S3_EXTRA_BUCKETS`, the seed directory) so a
  store that was down at API startup gets its buckets without a restart. It
  never waits on the store: an unreachable endpoint is recorded in the run's
  notes rather than failing the run, since uploads already surface that.
- `sandbox_image_pruning` reclaims dangling images and build cache on the
  Docker-in-Docker sandbox daemon, whose `dind-data` volume otherwise grows
  without bound. It touches only regenerable data — tagged images, containers,
  and volumes are left to their owners — and deletes nothing on a daemon that
  does not carry the sandbox marker volume with this stack's
  `HEGEMONY_SANDBOX_TOKEN`. Every stack runs the sandbox, so each way of not
  reaching it is a broken deployment rather than one without the feature: a
  missing or non-`tcp://` `HEGEMONY_CONTAINER_DOCKER_HOST`, a missing token, a
  daemon that cannot be reached, and a daemon that answers without the marker
  or with a different token (`sandbox marker token mismatch`, typically a token
  rotated without restamping the marker; see
  [Rotating the sandbox token](../deployment/production-hardening.md#rotating-the-sandbox-token)).
  In each case the job fails, with the reason in `last_error`, and platform
  health turns `degraded`, where a skip would report a clean sweep of a sandbox
  that is never pruned.

Enabled [extensions](extensions.md) add jobs of their own, listed as
`<extension id>:<job>` next to the platform's and run the same way, with the
same lease, while the extension is on. The container registry extension's
`registry:image_retention` is its daily image cleanup
([Retention](container-registries.md#retention)).

Anything a job changes is recorded in the audit log as `system:maintenance`, so
a change no person made is still attributable to the job that made it. The job
runner binds that actor around every handler, so a job needs no audit wiring of
its own.

The platform sync export job is the exception. It drives the same export a
person starts from the UI, and it binds `system:scheduler` around its own work
so a scheduled export is attributed to the scheduler rather than to maintenance
in general. Each export is recorded whoever started it, with `trigger_source`
in the entry's details telling a scheduled run apart from a manual one.

## Configuration

All settings use the `HEGEMONY_` prefix and are read from environment variables:

| Setting | Default | Notes |
| --- | ---: | --- |
| `HEGEMONY_MAINTENANCE_ENABLED` | `true` | Enables the scheduler loop. |
| `HEGEMONY_MAINTENANCE_TICK_INTERVAL_SECONDS` | `30` | Scheduler tick cadence. |
| `HEGEMONY_MAINTENANCE_TICK_TIMEOUT_SECONDS` | `120` | HTTP timeout for one tick. |
| `HEGEMONY_MAINTENANCE_JOB_LEASE_SECONDS` | `600` | Reclaim stale running jobs after this lease. |
| `HEGEMONY_MAINTENANCE_RUN_STATUS_SYNC_INTERVAL_SECONDS` | `300` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_RUN_STATUS_SYNC_BATCH_SIZE` | `200` | Maximum runs reconciled per run status sync execution. |
| `HEGEMONY_MAINTENANCE_APPROVAL_TIMEOUTS_INTERVAL_SECONDS` | `300` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_APPROVAL_TIMEOUTS_BATCH_SIZE` | `200` | Maximum pending approvals scanned per approval timeout execution. |
| `HEGEMONY_MAINTENANCE_STALE_MONITORS_INTERVAL_SECONDS` | `300` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_STALE_MONITORS_BATCH_SIZE` | `500` | Maximum stale monitors stopped per job execution. |
| `HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_INTERVAL_SECONDS` | `0` | Disabled by default. |
| `HEGEMONY_MAINTENANCE_RUN_EVENT_RETENTION_DAYS` | `90` | Applies only to terminal runs. |
| `HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_BATCH_SIZE` | `5000` | Maximum `run_events` rows deleted per pruning batch. |
| `HEGEMONY_MAINTENANCE_RUN_EVENT_PRUNING_MAX_BATCHES` | `5` | Maximum pruning batches per job execution. |
| `HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_INTERVAL_SECONDS` | `86400` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_BATCH_SIZE` | `5000` | Maximum audit entries deleted per batch. |
| `HEGEMONY_MAINTENANCE_AUDIT_LOG_RETENTION_MAX_BATCHES` | `20` | Maximum batches per job execution. |
| `HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_INTERVAL_SECONDS` | `86400` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_BATCH_SIZE` | `5000` | Maximum sync history rows deleted per batch. |
| `HEGEMONY_MAINTENANCE_INVENTORY_SYNC_HISTORY_RETENTION_MAX_BATCHES` | `20` | Maximum batches per job execution. |
| `HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS` | `900` | How often each secret backend and file repository is tested. Each test calls the external service. `0` disables the job; health then changes only with a manual test. |
| `HEGEMONY_MAINTENANCE_FILE_REPOSITORY_BACKFILL_INTERVAL_SECONDS` | `3600` | `0` disables the job. |
| `HEGEMONY_MAINTENANCE_FILE_UPLOAD_EXPIRY_INTERVAL_SECONDS` | `3600` | `0` disables the job; unfinished uploads then keep their parts in the store. |
| `HEGEMONY_MAINTENANCE_PLATFORM_SYNC_EXPORT_INTERVAL_SECONDS` | `300` | `0` disables platform sync export maintenance. |
| `HEGEMONY_MAINTENANCE_PLATFORM_SYNC_BATCH_SIZE` | `10` | Profiles processed per platform sync maintenance tick. |
| `HEGEMONY_MAINTENANCE_INVENTORY_PROVIDER_SYNC_INTERVAL_SECONDS` | `60` | `0` disables inventory provider auto-sync maintenance. |
| `HEGEMONY_MAINTENANCE_INVENTORY_PROVIDER_SYNC_BATCH_SIZE` | `20` | Provider configs processed per inventory sync maintenance tick. |
| `HEGEMONY_MAINTENANCE_SANDBOX_IMAGE_PRUNING_INTERVAL_SECONDS` | `21600` | `0` disables the job. Fails, pruning nothing, when the sandbox endpoint or token is missing, the daemon is unreachable, or it is not the attested sandbox. |
| `HEGEMONY_MAINTENANCE_SANDBOX_PRUNE_BUILD_CACHE` | `true` | Also prune the sandbox daemon's build cache. |

The scheduler needs `HEGEMONY_SCHEDULER_CLIENT_SECRET`, the same value
`keycloak-init` set on the `hegemony-scheduler` client. Without it the scheduler
cannot get a token and its ticks fail; with a wrong one Keycloak refuses its
login. Only the scheduler may call the tick route
(`apps/api/auth/internal_access.yaml`): a worker's token gets 403. See
[Internal API Protection](../architecture/auth.md#internal-api-protection).

## Admin UI

Admins can inspect maintenance health from **Settings → Maintenance Jobs**. The
page is read-only: it lists the registered jobs, derived health state, last run,
next scheduled run, counters, duration, and persisted diagnostics from the last
execution. It intentionally does **not** call `POST /internal/maintenance/tick`
or trigger jobs manually; scheduling remains owned by the scheduler service.
A feature can still ask for one of its jobs to run at the next tick (the
registry's Retention page has **Run now**): the job's row records the request
(`run_requested_at`), the next tick runs the job whatever its interval, and
claiming the run clears the request.

Health states are derived by the API from registry configuration plus the
`maintenance_jobs` row:

| Health | Meaning |
| --- | --- |
| `healthy` | Last completed run succeeded and the next run is not due yet. |
| `failed` | Last completed run failed; inspect `last_error`. |
| `overdue` | The job is enabled and past its next expected run time. |
| `running` | A current API worker lease is active. |
| `stale_running` | A previous running lease expired and can be reclaimed. |
| `disabled` | Global maintenance is disabled or the job interval is `0`. |
| `never_run` | The job is registered but has no completed run yet. |
